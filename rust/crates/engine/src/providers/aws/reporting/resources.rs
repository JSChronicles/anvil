use super::*;

pub(super) fn score(count: usize, complete: bool) -> u32 {
    if !complete {
        return 50;
    }
    match count {
        0 => 100,
        1..=2 => 85,
        3..=5 => 70,
        6..=10 => 50,
        11..=25 => 30,
        26..=50 => 15,
        _ => 0,
    }
}

fn kind(arn: &str) -> String {
    let parts: Vec<_> = arn.splitn(6, ':').collect();
    if parts.len() != 6 {
        return "unknown".into();
    }
    let sep = if parts[5].contains('/') { '/' } else { ':' };
    format!(
        "{}:{}",
        parts[2],
        parts[5].split(sep).next().unwrap_or_default()
    )
}

async fn ownership(session: &RegionalSession, keys: &[&str]) -> RunResult<Value> {
    let client = session.client(aws_sdk_resourcegroupstagging::Client::new);
    let mut query = client.get_resources();
    for filter in [
        "ec2:instance",
        "ec2:volume",
        "rds:db",
        "lambda:function",
        "ecs:cluster",
        "ecs:service",
        "eks:cluster",
        "elasticloadbalancing:loadbalancer",
    ] {
        query = query.resource_type_filters(filter);
    }
    let mut tagged = 0;
    let mut owned = Vec::new();
    let mut counts = BTreeMap::<String, usize>::new();
    let mut pages = query.into_paginator().send();
    while let Some(page) = pages.next().await {
        for entry in page
            .map_err(|error| service_error("GetResources", error))?
            .resource_tag_mapping_list()
        {
            let Some(arn) = entry.resource_arn() else {
                continue;
            };
            tagged += 1;
            let mut tags = json!({});
            for &key in keys {
                if let Some(tag) = entry
                    .tags()
                    .iter()
                    .find(|tag| tag.key() == key && !tag.value().trim().is_empty())
                {
                    if tags.as_object().unwrap().is_empty() {
                        *counts.entry(tag.value().to_owned()).or_default() += 1;
                    }
                    tags[key] = json!(tag.value());
                }
            }
            if !tags.as_object().unwrap().is_empty() {
                owned.push(
                    json!({"resource_arn":arn,"resource_type":kind(arn),"ownership_tags":tags}),
                );
            }
        }
    }
    owned.sort_by(|left, right| {
        left["resource_arn"]
            .as_str()
            .cmp(&right["resource_arn"].as_str())
    });
    Ok(
        json!({"owner_counts":counts,"tagged_resource_count":tagged,"recognized_owner_resource_count":owned.len(),"owned_resources":owned}),
    )
}

// A failed paginator must discard any partial count and mark the score neutral.
macro_rules! count_pages {
    ($operation:literal, $query:expr, $field:ident) => {{
        let mut pages = $query.into_paginator().send();
        let mut count = 0;
        while let Some(page) = pages.next().await {
            count += page
                .map_err(|error| service_error($operation, error))?
                .$field()
                .len();
        }
        count
    }};
}
pub(in crate::providers::aws) async fn run(
    call: &Invocation,
    session: &RegionalSession,
) -> RunResult<TaskResult> {
    let keys = owner_keys(call)?;
    let ec2 = session.client(aws_sdk_ec2::Client::new);
    let ecs = session.client(aws_sdk_ecs::Client::new);
    let mut warnings = Vec::new();
    let mut counts = BTreeMap::new();
    macro_rules! record {
        ($key:literal,$label:literal,$value:expr) => {{
            let result: RunResult<usize> = async { Ok($value) }.await;
            counts.insert(
                $key,
                result.unwrap_or_else(|error| {
                    warnings.push(format!("Unable to count {}: {error}", $label));
                    0
                }),
            );
        }};
    }
    record!("ec2_instances", "EC2 instances", {
        let filter = aws_sdk_ec2::types::Filter::builder()
            .name("instance-state-name")
            .values("pending")
            .values("running")
            .values("stopping")
            .values("stopped")
            .build();
        let mut pages = ec2
            .describe_instances()
            .filters(filter)
            .into_paginator()
            .send();
        let mut count = 0;
        while let Some(page) = pages.next().await {
            for reservation in page
                .map_err(|error| service_error("DescribeInstances", error))?
                .reservations()
            {
                count += reservation.instances().len();
            }
        }
        count
    });
    record!(
        "ebs_volumes",
        "EBS volumes",
        count_pages!("DescribeVolumes", ec2.describe_volumes(), volumes)
    );
    record!(
        "rds_instances",
        "RDS instances",
        count_pages!(
            "DescribeDBInstances",
            session
                .client(aws_sdk_rds::Client::new)
                .describe_db_instances(),
            db_instances
        )
    );
    record!(
        "lambda_functions",
        "Lambda functions",
        count_pages!(
            "ListFunctions",
            session.client(aws_sdk_lambda::Client::new).list_functions(),
            functions
        )
    );
    record!(
        "ecs_clusters",
        "ECS clusters",
        count_pages!("ListClusters", ecs.list_clusters(), cluster_arns)
    );
    record!("ecs_services", "ECS services", {
        let mut clusters = ecs.list_clusters().into_paginator().send();
        let mut total = 0;
        while let Some(page) = clusters.next().await {
            for arn in page
                .map_err(|error| service_error("ListClusters", error))?
                .cluster_arns()
            {
                total += count_pages!(
                    "ListServices",
                    ecs.list_services().cluster(arn),
                    service_arns
                );
            }
        }
        total
    });
    record!(
        "eks_clusters",
        "EKS clusters",
        count_pages!(
            "ListClusters",
            session.client(aws_sdk_eks::Client::new).list_clusters(),
            clusters
        )
    );
    record!(
        "load_balancers",
        "load balancers",
        count_pages!(
            "DescribeLoadBalancers",
            session
                .client(aws_sdk_elasticloadbalancingv2::Client::new)
                .describe_load_balancers(),
            load_balancers
        )
    );
    let total = counts.values().sum::<usize>();
    let complete = warnings.is_empty();
    let mut owners=ownership(session,&keys).await.unwrap_or_else(|error|{
        warnings.push(format!("Unable to collect resource ownership tags: {error}"));
        json!({"owner_counts":{},"tagged_resource_count":0,"recognized_owner_resource_count":0,"owned_resources":[]})
    });
    owners["resources_without_recognized_owner_count"] = json!(
        total.saturating_sub(
            owners["recognized_owner_resource_count"]
                .as_u64()
                .unwrap_or_default() as usize
        )
    );
    for warning in &warnings {
        anvil_task_contract::log("WARNING", warning);
    }
    done(
        call,
        json!({"account_id":call.execution_target_id,"account_name":call.execution_target_name,"region":call.region,
        "resource_count":total,"resource_counts":counts,"resource_score":score(total,complete),"resource_count_complete":complete,
        "resource_ownership":owners,"warnings":warnings}),
        format!(
            "Collected {total} resource(s) for account {} in {}",
            call.execution_target_id, call.region
        ),
    )
}
