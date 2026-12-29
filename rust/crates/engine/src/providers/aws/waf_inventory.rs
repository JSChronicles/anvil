//! Public-resource inventories and direct WAFv2 associations.
use super::{Invocation, RegionalSession, RunResult, TaskResult, cleanup::finish, service_error};
use aws_sdk_sts::error::{ProvideErrorMetadata, SdkError};
use aws_sdk_wafv2::{
    Client as Waf,
    types::{ResourceType, Scope},
};
use serde_json::{Value, json};
use std::collections::{BTreeSet, HashMap};

macro_rules! collect {
    ($request:expr,$operation:literal,$field:ident) => {{
        let mut rows = Vec::new();
        let mut pages = $request.into_paginator().send();
        while let Some(page) = pages.next().await {
            rows.extend(
                page.map_err(|error| inventory_error($operation, error))?
                    .$field()
                    .iter()
                    .cloned(),
            );
        }
        rows
    }};
}
fn required(value: Option<&str>) -> RunResult<&str> {
    value.ok_or_else(|| "missing AWS inventory field".into())
}
fn resource(service: &str, name: &str, arn: &str, hosts: Vec<String>, acl: &str) -> Value {
    let hosts: BTreeSet<_> = hosts.into_iter().filter(|host| !host.is_empty()).collect();
    json!({"service":service,"name":name,"arn":arn,"hostnames":hosts,"web_acl_arn":acl,"errors":[]})
}
fn partition(region: &str) -> &str {
    if region.starts_with("cn-") {
        "aws-cn"
    } else if region.starts_with("us-gov-") {
        "aws-us-gov"
    } else {
        "aws"
    }
}
fn host(url: &str) -> String {
    reqwest::Url::parse(url)
        .ok()
        .and_then(|url| url.host_str().map(str::to_owned))
        .unwrap_or_default()
}
fn unavailable(error: &str) -> bool {
    [
        "(InvalidAction)",
        "(UnknownOperationException)",
        "(UnsupportedOperation)",
        "(WAFInvalidParameterException)",
        "EndpointConnectionError:",
    ]
    .iter()
    .any(|code| error.contains(code))
}

fn inventory_error<E: ProvideErrorMetadata + std::error::Error + 'static>(
    operation: &str,
    error: SdkError<E>,
) -> String {
    if error.as_service_error().is_some() {
        return format!("ClientError: {}", service_error(operation, error));
    }
    let context = service_error(operation, error);
    let reason = context.to_ascii_lowercase();
    if reason.contains("dns error")
        || reason.contains("failed to lookup address")
        || reason.contains("no such host is known")
    {
        return format!("EndpointConnectionError: {context}");
    }
    context
}
fn issue(service: &str, error: &str, errors: &mut Vec<Value>, skipped: Option<&mut Vec<Value>>) {
    if unavailable(error)
        && let Some(skipped) = skipped
    {
        skipped.push(json!({"service":service,"reason":error}));
    } else {
        anvil_task_contract::log(
            "WARNING",
            format_args!("{service} collection failed: {error}"),
        );
        errors.push(json!({"service":service,"error":error}));
    }
}
fn merge(
    service: &str,
    result: RunResult<Vec<Value>>,
    rows: &mut Vec<Value>,
    errors: &mut Vec<Value>,
    skipped: &mut Vec<Value>,
) {
    match result {
        Ok(result) => rows.extend(result),
        Err(error) => issue(service, &error.to_string(), errors, Some(skipped)),
    }
}

async fn acl_list(client: &Waf, scope: Scope) -> RunResult<Vec<Value>> {
    let mut rows = Vec::new();
    let mut marker = None;
    let mut seen = BTreeSet::new();
    loop {
        let response = client
            .list_web_acls()
            .scope(scope.clone())
            .limit(100)
            .set_next_marker(marker)
            .send()
            .await
            .map_err(|error| inventory_error("ListWebACLs", error))?;
        for acl in response.web_acls() {
            rows.push(json!({"name":required(acl.name())?,"id":required(acl.id())?,"arn":required(acl.arn())?}));
        }
        marker = response
            .next_marker()
            .filter(|text| !text.is_empty())
            .map(str::to_owned);
        let Some(next) = &marker else { break };
        if !seen.insert(next.clone()) {
            return Err("WAF pagination loop".into());
        }
    }
    Ok(rows)
}

// ListDistributionsByWebACLId can omit HttpVersion, which the SDK requires
// for a full DistributionSummary. Only IDs and pagination are needed here.
fn association_page(body: &[u8]) -> RunResult<(Vec<String>, Option<String>)> {
    use aws_smithy_xml::decode::{Document, try_data};
    let mut document = Document::new(std::str::from_utf8(body)?);
    let mut list = document.root_element()?;
    if !list.start_el().matches("DistributionList") {
        return Err("missing CloudFront DistributionList".into());
    }
    let mut ids = Vec::new();
    let mut marker = None;
    let mut truncated = None;
    let mut quantity = None;
    while let Some(mut field) = list.next_tag() {
        match field.start_el().local() {
            "IsTruncated" => truncated = Some(try_data(&mut field)?.parse::<bool>()?),
            "NextMarker" => marker = Some(try_data(&mut field)?.into_owned()),
            "Quantity" => quantity = Some(try_data(&mut field)?.parse::<usize>()?),
            "Items" => {
                while let Some(mut item) = field.next_tag() {
                    if !item.start_el().matches("DistributionSummary") {
                        continue;
                    }
                    let mut id = None;
                    while let Some(mut tag) = item.next_tag() {
                        if tag.start_el().matches("Id") {
                            id = Some(try_data(&mut tag)?.into_owned());
                        }
                    }
                    ids.push(
                        id.filter(|id| !id.is_empty())
                            .ok_or("missing CloudFront distribution ID")?,
                    );
                }
            }
            _ => {}
        }
    }
    if quantity != Some(ids.len()) {
        return Err("incomplete CloudFront distribution list".into());
    }
    let next = if truncated.ok_or("missing CloudFront truncation flag")? {
        Some(
            marker
                .filter(|m| !m.is_empty())
                .ok_or("missing CloudFront marker")?,
        )
    } else {
        None
    };
    Ok((ids, next))
}

pub(super) async fn cloudfront(
    call: &Invocation,
    session: &RegionalSession,
) -> RunResult<TaskResult> {
    let client = session.client_in("us-east-1", aws_sdk_cloudfront::Client::new);
    let waf = session.client_in("us-east-1", Waf::new);
    let mut errors = Vec::new();
    let collect: RunResult<Vec<Value>> = async {
        let mut rows = Vec::new();
        let mut pages = client.list_distributions().into_paginator().send();
        while let Some(page) = pages.next().await {
            let page = page.map_err(|error| inventory_error("ListDistributions", error))?;
            for item in page
                .distribution_list()
                .into_iter()
                .flat_map(|list| list.items())
            {
                let mut hosts: BTreeSet<_> = item
                    .aliases()
                    .into_iter()
                    .flat_map(|aliases| aliases.items())
                    .cloned()
                    .collect();
                hosts.insert(item.domain_name().to_owned());
                let origins: BTreeSet<_> = item
                    .origins()
                    .into_iter()
                    .flat_map(|origins| origins.items())
                    .map(|origin| origin.domain_name())
                    .collect();
                rows.push(json!({
                    "service": "CloudFront", "name": item.id(), "arn": item.arn(),
                    "region": "global", "hostnames": hosts, "origins": origins,
                    "web_acl_arn": item.web_acl_id(), "errors": []
                }));
            }
        }
        Ok(rows)
    }
    .await;
    let mut resources = match collect {
        Ok(rows) => rows,
        Err(error) => {
            issue("CloudFront", &error.to_string(), &mut errors, None);
            vec![]
        }
    };
    let mut acls = Vec::new();
    let associations: RunResult<()> = async {
        acls = acl_list(&waf, Scope::Cloudfront).await?;
        let mut attached = HashMap::new();
        for acl in &acls {
            let arn = required(acl["arn"].as_str())?;
            let mut marker = None;
            let mut seen = BTreeSet::new();
            loop {
                let response = client
                    .list_distributions_by_web_acl_id()
                    .web_acl_id(arn)
                    .set_marker(marker)
                    .send()
                    .await;
                let next = match response {
                    Ok(response) => {
                        let Some(list) = response.distribution_list() else {
                            break;
                        };
                        for item in list.items() {
                            attached.insert(item.id().to_owned(), arn);
                        }
                        if !list.is_truncated() {
                            break;
                        }
                        list.next_marker()
                            .ok_or("missing CloudFront marker")?
                            .to_owned()
                    }
                    Err(error) => {
                        let message =
                            super::error_message("ListDistributionsByWebACLId", None, &error);
                        let Some(body) = error
                            .raw_response()
                            .filter(|r| {
                                r.status().is_success()
                                    && message.contains("http_version was missing")
                            })
                            .and_then(|r| r.body().bytes())
                        else {
                            return Err(
                                inventory_error("ListDistributionsByWebACLId", error).into()
                            );
                        };
                        let (ids, next) = association_page(body)
                            .map_err(|reason| format!("{message} ({reason})"))?;
                        for id in ids {
                            attached.insert(id, arn);
                        }
                        let Some(next) = next else { break };
                        next
                    }
                };
                if !seen.insert(next.clone()) {
                    return Err("CloudFront pagination loop".into());
                }
                marker = Some(next);
            }
        }
        for row in &mut resources {
            if row["web_acl_arn"] == "" {
                row["web_acl_arn"] = json!(
                    attached
                        .get(required(row["name"].as_str())?)
                        .copied()
                        .unwrap_or_default()
                );
            }
        }
        Ok(())
    }
    .await;
    if let Err(error) = associations {
        issue("WAF CLOUDFRONT", &error.to_string(), &mut errors, None);
    }
    let action = format!(
        "Found {} CloudFront distribution(s) and {} CLOUDFRONT web ACL(s) in account {} ({} error(s))",
        resources.len(),
        acls.len(),
        call.execution_target_id,
        errors.len()
    );
    Ok(finish(
        call,
        json!({"resource_count":resources.len(),"resources":resources,"web_acls":acls,"errors":errors}),
        vec![action],
        None,
    ))
}

async fn alb(session: &RegionalSession) -> RunResult<Vec<Value>> {
    let client = session.client(aws_sdk_elasticloadbalancingv2::Client::new);
    let mut rows = Vec::new();
    for lb in collect!(
        client.describe_load_balancers(),
        "DescribeLoadBalancers",
        load_balancers
    ) {
        if lb
            .r#type()
            .is_some_and(|kind| kind.as_str() == "application")
            && lb
                .scheme()
                .is_some_and(|scheme| scheme.as_str() == "internet-facing")
        {
            rows.push(resource(
                "ALB",
                required(lb.load_balancer_name())?,
                required(lb.load_balancer_arn())?,
                vec![lb.dns_name().unwrap_or_default().to_owned()],
                "",
            ));
        }
    }
    Ok(rows)
}
async fn gateway(call: &Invocation, session: &RegionalSession) -> RunResult<Vec<Value>> {
    let client = session.client(aws_sdk_apigateway::Client::new);
    let mut mappings: HashMap<String, Vec<(String, String)>> = HashMap::new();
    for domain in collect!(client.get_domain_names(), "GetDomainNames", items) {
        let name = required(domain.domain_name())?;
        for mapping in collect!(
            client.get_base_path_mappings().domain_name(name),
            "GetBasePathMappings",
            items
        ) {
            mappings
                .entry(required(mapping.rest_api_id())?.to_owned())
                .or_default()
                .push((
                    mapping.stage().unwrap_or_default().to_owned(),
                    name.to_owned(),
                ));
        }
    }
    let mut rows = Vec::new();
    for api in collect!(client.get_rest_apis(), "GetRestApis", items) {
        let types = api
            .endpoint_configuration()
            .map(|endpoint| endpoint.types())
            .unwrap_or_default();
        if !types.is_empty()
            && types
                .iter()
                .all(|endpoint_type| endpoint_type.as_str() == "PRIVATE")
        {
            continue;
        }
        let id = required(api.id())?;
        let reply = client
            .get_stages()
            .rest_api_id(id)
            .send()
            .await
            .map_err(|error| inventory_error("GetStages", error))?;
        for stage in reply.item() {
            let name = required(stage.stage_name())?;
            let mut hosts = vec![format!("{id}.execute-api.{}.amazonaws.com", call.region)];
            hosts.extend(
                mappings
                    .get(id)
                    .into_iter()
                    .flatten()
                    .filter(|(stage, _)| stage.is_empty() || stage == name)
                    .map(|(_, domain)| domain.clone()),
            );
            rows.push(resource(
                "API Gateway",
                &format!("{}/{name}", api.name().unwrap_or(id)),
                &format!(
                    "arn:{}:apigateway:{}::/restapis/{id}/stages/{name}",
                    partition(&call.region),
                    call.region
                ),
                hosts,
                stage.web_acl_arn().unwrap_or_default(),
            ));
        }
    }
    Ok(rows)
}
async fn appsync(session: &RegionalSession) -> RunResult<Vec<Value>> {
    let client = session.client(aws_sdk_appsync::Client::new);
    let mut domains: HashMap<String, Vec<String>> = HashMap::new();
    for item in collect!(
        client.list_domain_names(),
        "ListDomainNames",
        domain_name_configs
    ) {
        let name = required(item.domain_name())?;
        match client.get_api_association().domain_name(name).send().await {
            Ok(reply) => {
                if let Some(id) = reply.api_association().and_then(|api| api.api_id()) {
                    domains
                        .entry(id.to_owned())
                        .or_default()
                        .push(name.to_owned());
                }
            }
            Err(error)
                if error
                    .as_service_error()
                    .and_then(|service_error| service_error.code())
                    == Some("NotFoundException") => {}
            Err(error) => return Err(inventory_error("GetApiAssociation", error).into()),
        }
    }
    let mut rows = Vec::new();
    for api in collect!(client.list_graphql_apis(), "ListGraphqlApis", graphql_apis) {
        if api
            .visibility()
            .is_some_and(|scope| scope.as_str() != "GLOBAL")
        {
            continue;
        }
        let id = required(api.api_id())?;
        let mut hosts: Vec<_> = api
            .uris()
            .into_iter()
            .flat_map(|uris| uris.values())
            .map(|url| host(url))
            .collect();
        hosts.extend(domains.remove(id).unwrap_or_default());
        rows.push(resource(
            "AppSync",
            api.name().unwrap_or(id),
            required(api.arn())?,
            hosts,
            api.waf_web_acl_arn().unwrap_or_default(),
        ));
    }
    Ok(rows)
}
async fn cognito(call: &Invocation, session: &RegionalSession) -> RunResult<Vec<Value>> {
    let client = session.client(aws_sdk_cognitoidentityprovider::Client::new);
    let mut rows = Vec::new();
    for summary in collect!(
        client.list_user_pools().max_results(60),
        "ListUserPools",
        user_pools
    ) {
        let id = required(summary.id())?;
        let reply = client
            .describe_user_pool()
            .user_pool_id(id)
            .send()
            .await
            .map_err(|error| inventory_error("DescribeUserPool", error))?;
        let pool = reply.user_pool().ok_or("missing Cognito pool")?;
        let mut hosts = vec![pool.custom_domain().unwrap_or_default().to_owned()];
        if let Some(domain) = pool.domain() {
            hosts.push(format!("{domain}.auth.{}.amazoncognito.com", call.region));
        }
        rows.push(resource(
            "Cognito",
            pool.name().unwrap_or(id),
            required(pool.arn())?,
            hosts,
            "",
        ));
    }
    Ok(rows)
}
async fn runner(session: &RegionalSession) -> RunResult<Vec<Value>> {
    let client = session.client(aws_sdk_apprunner::Client::new);
    let mut rows = Vec::new();
    for summary in collect!(client.list_services(), "ListServices", service_summary_list) {
        let reply = client
            .describe_service()
            .service_arn(required(summary.service_arn())?)
            .send()
            .await
            .map_err(|error| inventory_error("DescribeService", error))?;
        let service = reply.service().ok_or("missing App Runner service")?;
        if service
            .network_configuration()
            .and_then(|config| config.ingress_configuration())
            .is_some_and(|ingress| !ingress.is_publicly_accessible())
        {
            continue;
        }
        let mut hosts = vec![service.service_url().unwrap_or_default().to_owned()];
        hosts.extend(
            collect!(
                client
                    .describe_custom_domains()
                    .service_arn(service.service_arn()),
                "DescribeCustomDomains",
                custom_domains
            )
            .iter()
            .map(|domain| domain.domain_name().to_owned()),
        );
        rows.push(resource(
            "App Runner",
            service.service_name(),
            service.service_arn(),
            hosts,
            "",
        ));
    }
    Ok(rows)
}
async fn agentcore(session: &RegionalSession) -> RunResult<Vec<Value>> {
    let client = session.client(aws_sdk_bedrockagentcorecontrol::Client::new);
    let mut rows = Vec::new();
    for summary in collect!(client.list_gateways(), "ListGateways", items) {
        let gateway = client
            .get_gateway()
            .gateway_identifier(summary.gateway_id())
            .send()
            .await
            .map_err(|error| inventory_error("GetGateway", error))?;
        let mut hosts = vec![host(gateway.gateway_url().unwrap_or_default())];
        if let Some(domain) = gateway.domain_override() {
            hosts.push(domain.default_domain().to_owned());
            hosts.extend_from_slice(domain.alternate_domains());
        }
        rows.push(resource(
            "AgentCore Gateway",
            gateway.name(),
            gateway.gateway_arn(),
            hosts,
            gateway.web_acl_arn().unwrap_or_default(),
        ));
    }
    Ok(rows)
}
async fn verified(call: &Invocation, session: &RegionalSession) -> RunResult<Vec<Value>> {
    let client = session.client(aws_sdk_ec2::Client::new);
    let mut hosts: HashMap<String, Vec<String>> = HashMap::new();
    for endpoint in collect!(
        client.describe_verified_access_endpoints(),
        "DescribeVerifiedAccessEndpoints",
        verified_access_endpoints
    ) {
        hosts
            .entry(required(endpoint.verified_access_instance_id())?.to_owned())
            .or_default()
            .extend([
                endpoint.application_domain().unwrap_or_default().to_owned(),
                endpoint.endpoint_domain().unwrap_or_default().to_owned(),
            ]);
    }
    let mut rows = Vec::new();
    for instance in collect!(
        client.describe_verified_access_instances(),
        "DescribeVerifiedAccessInstances",
        verified_access_instances
    ) {
        let id = required(instance.verified_access_instance_id())?;
        rows.push(resource(
            "Verified Access",
            id,
            &format!(
                "arn:{}:ec2:{}:{}:verified-access-instance/{id}",
                partition(&call.region),
                call.region,
                call.execution_target_id
            ),
            hosts.remove(id).unwrap_or_default(),
            "",
        ));
    }
    Ok(rows)
}
async fn amplify(session: &RegionalSession) -> RunResult<Vec<Value>> {
    let client = session.client(aws_sdk_amplify::Client::new);
    let mut rows = Vec::new();
    for app in collect!(client.list_apps(), "ListApps", apps) {
        let mut hosts = vec![app.default_domain().to_owned()];
        for branch in collect!(
            client.list_branches().app_id(app.app_id()),
            "ListBranches",
            branches
        ) {
            hosts.push(format!("{}.{}", branch.branch_name(), app.default_domain()));
        }
        for association in collect!(
            client.list_domain_associations().app_id(app.app_id()),
            "ListDomainAssociations",
            domain_associations
        ) {
            for subdomain in association.sub_domains() {
                let prefix = subdomain
                    .sub_domain_setting()
                    .map(|subnet| subnet.prefix())
                    .unwrap_or_default();
                hosts.push(if prefix.is_empty() {
                    association.domain_name().to_owned()
                } else {
                    format!("{prefix}.{}", association.domain_name())
                });
            }
        }
        rows.push(resource(
            "Amplify",
            app.name(),
            app.app_arn(),
            hosts,
            app.waf_configuration()
                .and_then(|config| config.web_acl_arn())
                .unwrap_or_default(),
        ));
    }
    Ok(rows)
}

pub(super) async fn regional(
    call: &Invocation,
    session: &RegionalSession,
) -> RunResult<TaskResult> {
    let mut rows = Vec::new();
    let mut errors = Vec::new();
    let mut skipped = Vec::new();
    merge(
        "ALB",
        alb(session).await,
        &mut rows,
        &mut errors,
        &mut skipped,
    );
    merge(
        "API Gateway",
        gateway(call, session).await,
        &mut rows,
        &mut errors,
        &mut skipped,
    );
    merge(
        "AppSync",
        appsync(session).await,
        &mut rows,
        &mut errors,
        &mut skipped,
    );
    merge(
        "Cognito",
        cognito(call, session).await,
        &mut rows,
        &mut errors,
        &mut skipped,
    );
    merge(
        "App Runner",
        runner(session).await,
        &mut rows,
        &mut errors,
        &mut skipped,
    );
    merge(
        "AgentCore Gateway",
        agentcore(session).await,
        &mut rows,
        &mut errors,
        &mut skipped,
    );
    merge(
        "Verified Access",
        verified(call, session).await,
        &mut rows,
        &mut errors,
        &mut skipped,
    );
    merge(
        "Amplify",
        amplify(session).await,
        &mut rows,
        &mut errors,
        &mut skipped,
    );
    let waf = session.client(Waf::new);
    let acls = match acl_list(&waf, Scope::Regional).await {
        Ok(rows) => rows,
        Err(error) => {
            issue("WAF ListWebACLs", &error.to_string(), &mut errors, None);
            vec![]
        }
    };
    let mut mapping = HashMap::new();
    for kind in [
        "APPLICATION_LOAD_BALANCER",
        "API_GATEWAY",
        "APPSYNC",
        "COGNITO_USER_POOL",
        "APP_RUNNER_SERVICE",
        "VERIFIED_ACCESS_INSTANCE",
        "AGENTCORE_GATEWAY",
    ] {
        for acl in &acls {
            let arn = required(acl["arn"].as_str())?;
            match waf
                .list_resources_for_web_acl()
                .web_acl_arn(arn)
                .resource_type(ResourceType::from(kind))
                .send()
                .await
            {
                Ok(response) => {
                    for resource in response.resource_arns() {
                        mapping.insert(resource.to_owned(), arn);
                    }
                }
                Err(error) => {
                    issue(
                        &format!("WAF {kind}"),
                        &inventory_error("ListResourcesForWebACL", error),
                        &mut errors,
                        Some(&mut skipped),
                    );
                    break;
                }
            }
        }
    }
    for row in &mut rows {
        let arn = required(row["arn"].as_str())?.to_owned();
        if row["web_acl_arn"] == "" {
            row["web_acl_arn"] = json!(mapping.get(&arn).copied().unwrap_or_default());
        }
        if row["web_acl_arn"] == "" && !acls.is_empty() && row["service"] != "Amplify" {
            match waf
                .get_web_acl_for_resource()
                .resource_arn(&arn)
                .send()
                .await
            {
                Ok(response) => {
                    row["web_acl_arn"] =
                        json!(response.web_acl().map(|acl| acl.arn()).unwrap_or_default())
                }
                Err(error)
                    if error
                        .as_service_error()
                        .and_then(|service_error| service_error.code())
                        == Some("WAFNonexistentItemException") => {}
                Err(error) => {
                    row["errors"] = json!([format!(
                        "GetWebACLForResource failed: {}",
                        inventory_error("GetWebACLForResource", error)
                    )])
                }
            }
        }
    }
    let action = format!(
        "Found {} public resource(s) and {} REGIONAL web ACL(s) in account {} region {} ({} error(s), {} service(s) not available)",
        rows.len(),
        acls.len(),
        call.execution_target_id,
        call.region,
        errors.len(),
        skipped.len()
    );
    Ok(finish(
        call,
        json!({"resource_count":rows.len(),"resources":rows,"web_acls":acls,"errors":errors,"skipped":skipped}),
        vec![action],
        None,
    ))
}
