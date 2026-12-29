//! Inspect every default VPC dependency before allowing any deletion.
use super::{
    Invocation, RegionalSession, RunResult, TaskResult,
    cleanup::{finish, selectors},
    service_error,
};
use aws_sdk_ec2::{Client, types::Filter};
use serde_json::{Map, Value, json};
use std::collections::{BTreeMap, BTreeSet};

fn filter(name: &str, value: &str) -> Filter {
    Filter::builder().name(name).values(value).build()
}

macro_rules! collect {
    ($request:expr,$operation:literal,$field:ident) => {{
        let mut rows = Vec::new();
        let mut pages = $request.into_paginator().send();
        while let Some(page) = pages.next().await {
            rows.extend(
                page.map_err(|error| service_error($operation, error))?
                    .$field()
                    .iter()
                    .cloned(),
            );
        }
        rows
    }};
}
macro_rules! ids {
    ($rows:expr,$item:ident,$condition:expr,$id:ident) => {{
        let mut found = Vec::new();
        for $item in $rows {
            if $condition {
                found.push($item.$id().ok_or("missing EC2 resource ID")?.to_owned());
            }
        }
        found
    }};
}

async fn inspect(client: &Client, id: &str) -> RunResult<Value> {
    let subnets = collect!(
        client.describe_subnets().filters(filter("vpc-id", id)),
        "DescribeSubnets",
        subnets
    );
    let defaults = ids!(
        &subnets,
        item,
        item.default_for_az() == Some(true),
        subnet_id
    );
    let mut blockers: Map<String, Value> = Map::new();
    let mut add = |key: &str, mut entries: Vec<String>| {
        if !entries.is_empty() {
            entries.sort();
            blockers.insert(key.into(), json!(entries));
        }
    };
    add(
        "non_default_subnets",
        ids!(
            &subnets,
            item,
            item.default_for_az() != Some(true),
            subnet_id
        ),
    );
    add(
        "vpc_endpoints",
        ids!(
            collect!(
                client
                    .describe_vpc_endpoints()
                    .filters(filter("vpc-id", id)),
                "DescribeVpcEndpoints",
                vpc_endpoints
            ),
            item,
            item.state().map(|state| state.as_str()) != Some("deleted"),
            vpc_endpoint_id
        ),
    );
    add(
        "transit_gateway_attachments",
        ids!(
            collect!(
                client
                    .describe_transit_gateway_vpc_attachments()
                    .filters(filter("vpc-id", id)),
                "DescribeTransitGatewayVpcAttachments",
                transit_gateway_vpc_attachments
            ),
            item,
            item.state().map(|state| state.as_str()) != Some("deleted"),
            transit_gateway_attachment_id
        ),
    );
    add(
        "network_interfaces",
        ids!(
            collect!(
                client
                    .describe_network_interfaces()
                    .filters(filter("vpc-id", id))
                    .include_managed_resources(true),
                "DescribeNetworkInterfaces",
                network_interfaces
            ),
            item,
            true,
            network_interface_id
        ),
    );
    add(
        "nat_gateways",
        ids!(
            collect!(
                client.describe_nat_gateways().filter(filter("vpc-id", id)),
                "DescribeNatGateways",
                nat_gateways
            ),
            item,
            item.state().map(|state| state.as_str()) != Some("deleted"),
            nat_gateway_id
        ),
    );
    add(
        "egress_only_internet_gateways",
        ids!(
            collect!(
                client.describe_egress_only_internet_gateways(),
                "DescribeEgressOnlyInternetGateways",
                egress_only_internet_gateways
            ),
            item,
            item.attachments()
                .iter()
                .any(|attachment| attachment.vpc_id() == Some(id)
                    && attachment.state().map(|state| state.as_str()) != Some("detached")),
            egress_only_internet_gateway_id
        ),
    );
    add(
        "custom_security_groups",
        ids!(
            collect!(
                client
                    .describe_security_groups()
                    .filters(filter("vpc-id", id)),
                "DescribeSecurityGroups",
                security_groups
            ),
            item,
            item.group_name() != Some("default"),
            group_id
        ),
    );
    add(
        "custom_network_acls",
        ids!(
            collect!(
                client.describe_network_acls().filters(filter("vpc-id", id)),
                "DescribeNetworkAcls",
                network_acls
            ),
            item,
            item.is_default() != Some(true),
            network_acl_id
        ),
    );
    add(
        "non_main_route_tables",
        ids!(
            collect!(
                client.describe_route_tables().filters(filter("vpc-id", id)),
                "DescribeRouteTables",
                route_tables
            ),
            item,
            !item
                .associations()
                .iter()
                .any(|association| association.main() == Some(true)),
            route_table_id
        ),
    );
    let vpn = client
        .describe_vpn_gateways()
        .filters(filter("attachment.vpc-id", id))
        .send()
        .await
        .map_err(|error| service_error("DescribeVpnGateways", error))?;
    add(
        "vpn_gateways",
        ids!(
            vpn.vpn_gateways(),
            item,
            item.vpc_attachments()
                .iter()
                .any(|attachment| attachment.vpc_id() == Some(id)
                    && attachment.state().map(|state| state.as_str()) != Some("detached")),
            vpn_gateway_id
        ),
    );
    let mut peers = BTreeSet::new();
    for side in ["requester", "accepter"] {
        peers.extend(ids!(
            collect!(
                client
                    .describe_vpc_peering_connections()
                    .filters(filter(&format!("{side}-vpc-info.vpc-id"), id)),
                "DescribeVpcPeeringConnections",
                vpc_peering_connections
            ),
            item,
            !matches!(
                item.status()
                    .and_then(|state| state.code())
                    .map(|state| state.as_str()),
                Some("deleted" | "failed" | "expired" | "rejected")
            ),
            vpc_peering_connection_id
        ));
    }
    add("peering_connections", peers.into_iter().collect());
    let gateways = ids!(
        collect!(
            client
                .describe_internet_gateways()
                .filters(filter("attachment.vpc-id", id)),
            "DescribeInternetGateways",
            internet_gateways
        ),
        item,
        true,
        internet_gateway_id
    );
    Ok(
        json!({"vpc_id":id,"default_subnets":defaults,"internet_gateways":gateways,"blockers":blockers,"completed_steps":[]}),
    )
}

async fn delete(
    client: &Client,
    id: &str,
    finding: &Value,
    steps: &mut Vec<String>,
) -> RunResult<()> {
    for subnet in finding["default_subnets"]
        .as_array()
        .ok_or("missing subnets")?
    {
        let subnet = subnet.as_str().ok_or("invalid subnet ID")?;
        client
            .delete_subnet()
            .subnet_id(subnet)
            .send()
            .await
            .map_err(|error| service_error("DeleteSubnet", error))?;
        steps.push(format!("Deleted subnet {subnet}"));
    }
    for gateway in finding["internet_gateways"]
        .as_array()
        .ok_or("missing internet gateways")?
    {
        let gateway = gateway.as_str().ok_or("invalid gateway ID")?;
        client
            .detach_internet_gateway()
            .internet_gateway_id(gateway)
            .vpc_id(id)
            .send()
            .await
            .map_err(|error| service_error("DetachInternetGateway", error))?;
        steps.push(format!("Detached internet gateway {gateway}"));
        client
            .delete_internet_gateway()
            .internet_gateway_id(gateway)
            .send()
            .await
            .map_err(|error| service_error("DeleteInternetGateway", error))?;
        steps.push(format!("Deleted internet gateway {gateway}"));
    }
    client
        .delete_vpc()
        .vpc_id(id)
        .send()
        .await
        .map_err(|error| service_error("DeleteVpc", error))?;
    steps.push(format!("Deleted VPC {id}"));
    Ok(())
}

pub(super) async fn run(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let selected = call
        .metadata
        .contains_key("vpcs")
        .then(|| selectors(call, "vpcs"))
        .transpose()?;
    let all = match call.metadata.get("all_default_vpcs") {
        None => true,
        Some(value) => value
            .as_bool()
            .ok_or("all_default_vpcs must be a boolean")?,
    };
    if !call.dry_run && selected.is_none() && !all {
        return Err("remove_default_vpc metadata.all_default_vpcs is false. Remove it or supply metadata.vpcs.".into());
    }
    let client = session.client(Client::new);
    let mut matches = BTreeMap::new();
    let mut unmatched: BTreeSet<_> = selected.iter().flatten().cloned().collect();
    for vpc in collect!(
        client.describe_vpcs().filters(filter("is-default", "true")),
        "DescribeVpcs",
        vpcs
    ) {
        if vpc.is_default() != Some(true) {
            continue;
        }
        let id = vpc.vpc_id().ok_or("missing VPC ID")?;
        let name = vpc
            .tags()
            .iter()
            .find(|tag| tag.key() == Some("Name"))
            .and_then(|tag| tag.value());
        if selected.as_ref().is_some_and(|selectors| {
            !selectors
                .iter()
                .any(|selector| selector == id || name == Some(selector.as_str()))
        }) {
            continue;
        }
        unmatched.remove(id);
        if let Some(name) = name {
            unmatched.remove(name);
        }
        matches.insert(id.to_owned(), name.map(str::to_owned));
    }
    let mut findings = Vec::new();
    let mut actions = Vec::new();
    let mut failure = None;
    for (id, name) in matches {
        let mut finding = match inspect(&client, &id).await {
            Ok(finding) => finding,
            Err(error) => {
                failure = Some(format!(
                    "Could not process default VPC {id} in {}: {error}",
                    call.region
                ));
                break;
            }
        };
        finding["vpc_name"] = json!(name);
        if finding["blockers"]
            .as_object()
            .is_some_and(|map| !map.is_empty())
        {
            anvil_task_contract::log(
                "WARNING",
                format_args!("Skipping default VPC {id}: {}", finding["blockers"]),
            );
            finding["status"] = json!("blocked");
        } else if call.dry_run {
            finding["status"] = json!("planned");
            actions.push(format!("(dry-run) Would delete default VPC {id}"));
        } else {
            let mut steps = Vec::new();
            let deleted = delete(&client, &id, &finding, &mut steps).await;
            finding["completed_steps"] = json!(steps);
            match deleted {
                Ok(()) => {
                    finding["status"] = json!("deleted");
                    actions.push(format!("Deleted default VPC {id}"));
                }
                Err(error) => {
                    finding["status"] = json!("error");
                    finding["error"] = json!(error.to_string());
                    failure = Some(format!(
                        "Could not process default VPC {id} in {}: {error}",
                        call.region
                    ));
                }
            }
        }
        findings.push(finding);
        if failure.is_some() {
            break;
        }
    }
    Ok(finish(
        call,
        json!({"vpcs":findings,"unmatched_vpcs":unmatched}),
        actions,
        failure,
    ))
}
