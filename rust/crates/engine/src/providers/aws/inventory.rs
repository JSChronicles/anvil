use super::{Invocation, RegionalSession, RunResult, TaskResult};
use aws_smithy_runtime_api::client::{
    interceptors::{Intercept, context::BeforeTransmitInterceptorContextRef},
    runtime_components::RuntimeComponents,
};
use aws_smithy_types::config_bag::ConfigBag;
use serde_json::json;
use std::{
    collections::BTreeSet,
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
    time::Instant,
};

#[derive(Debug, Clone, Default)]
struct Attempts(Arc<AtomicUsize>);
impl Intercept for Attempts {
    fn name(&self) -> &'static str {
        "DescribeSubnetsAttempts"
    }
    fn read_before_transmit(
        &self,
        _: &BeforeTransmitInterceptorContextRef<'_>,
        _: &RuntimeComponents,
        _: &mut ConfigBag,
    ) -> RunResult<()> {
        self.0.fetch_add(1, Ordering::Relaxed);
        Ok(())
    }
}

fn seconds(start: Instant) -> f64 {
    (start.elapsed().as_secs_f64() * 1000.).round() / 1000.
}

pub(super) async fn subnets(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let start = Instant::now();
    let attempts = Attempts::default();
    let client = aws_sdk_ec2::Client::from_conf(
        aws_sdk_ec2::config::Builder::from(&session.config)
            .interceptor(attempts.clone())
            .build(),
    );
    let client_seconds = seconds(start);
    let query = Instant::now();
    let mut pages = client.describe_subnets().into_paginator().send();
    let mut count = 0;
    let mut vpcs = BTreeSet::new();
    let mut rows = Vec::new();
    while let Some(page) = pages.next().await {
        count += 1;
        for subnet in page?.subnets() {
            let (Some(id), Some(vpc)) = (subnet.subnet_id(), subnet.vpc_id()) else {
                continue;
            };
            if id.is_empty() || vpc.is_empty() {
                continue;
            }
            vpcs.insert(vpc.to_owned());
            rows.push(json!({
                "subnet_id": id,
                "vpc_id": vpc,
                "availability_zone": subnet.availability_zone().unwrap_or_default(),
                "cidr_block": subnet.cidr_block().unwrap_or_default(),
                "available_ip_address_count": subnet.available_ip_address_count().unwrap_or_default(),
                "map_public_ip_on_launch": subnet.map_public_ip_on_launch().unwrap_or_default()
            }));
        }
    }
    let timing = json!({
        "client_seconds": client_seconds,
        "describe_subnets_seconds": seconds(query),
        "total_run_seconds": seconds(start),
        "describe_subnets_retries": attempts.0.load(Ordering::Relaxed).saturating_sub(count)
    });
    let mut result = TaskResult::success(
        call,
        json!({"summary":{"total_subnets":rows.len(),"total_vpcs":vpcs.len()},"subnets":rows,"timing":timing}),
    );
    result.actions.push(format!(
        "Counted {} subnet(s) in account {} region {}",
        rows.len(),
        call.execution_target_id,
        call.region
    ));
    Ok(result)
}

pub(super) async fn compare(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let clusters = call
        .metadata
        .get("clusters")
        .filter(|value| !value.is_null())
        .ok_or("metadata.clusters is required")?
        .as_array()
        .ok_or("metadata.clusters must be a list[str]")?;
    if clusters.is_empty() {
        return Err("metadata.clusters must not be empty".into());
    }
    if clusters.iter().any(|cluster| !cluster.is_string()) {
        return Err("metadata.clusters must contain only strings".into());
    }
    let region = match call
        .metadata
        .get("ecs_region")
        .filter(|value| !value.is_null())
    {
        Some(region_value) => region_value
            .as_str()
            .ok_or("metadata.ecs_region must be a string")?,
        None => &call.region,
    };
    let scaling = session.client_in(region, aws_sdk_autoscaling::Client::new);
    let ecs = session.client_in(region, aws_sdk_ecs::Client::new);
    let mut rows = Vec::new();
    let (mut missing, mut idle) = (0, 0);
    for cluster in clusters.iter().filter_map(|cluster| cluster.as_str()) {
        let group = format!("{cluster}-asg");
        let reply = scaling
            .describe_auto_scaling_groups()
            .auto_scaling_group_names(&group)
            .send()
            .await?;
        let mut asg = BTreeSet::new();
        for instance in reply
            .auto_scaling_groups()
            .iter()
            .flat_map(|group| group.instances())
        {
            asg.insert(
                instance
                    .instance_id()
                    .ok_or("Missing ASG instance ID")?
                    .to_owned(),
            );
        }
        let mut registered = BTreeSet::new();
        let mut zero = BTreeSet::new();
        let mut pages = ecs
            .list_container_instances()
            .cluster(cluster)
            .into_paginator()
            .send();
        while let Some(page) = pages.next().await {
            for chunk in page?.container_instance_arns().chunks(100) {
                let response = ecs
                    .describe_container_instances()
                    .cluster(cluster)
                    .set_container_instances(Some(chunk.to_vec()))
                    .send()
                    .await?;
                for instance in response.container_instances() {
                    let id=instance.ec2_instance_id().ok_or("ECS describe_container_instances returned a container instance without a string ec2InstanceId")?;
                    registered.insert(id.to_owned());
                    if instance.running_tasks_count() == 0 {
                        zero.insert(id.to_owned());
                    }
                }
            }
        }
        let diff: Vec<_> = registered.difference(&asg).collect();
        missing += diff.len();
        idle += zero.len();
        rows.push(json!({
            "cluster": cluster,
            "asg_name": group,
            "ecs_instance_ids": registered,
            "asg_instance_ids": asg,
            "instances_missing_from_asg": diff,
            "instances_with_zero_tasks": zero
        }));
    }
    let mut result = TaskResult::success(
        call,
        json!({
            "cluster_count": rows.len(),
            "clusters": rows,
            "missing_from_asg_count": missing,
            "zero_task_instance_count": idle
        }),
    );
    result.actions.push(format!(
        "Completed ASG vs ECS comparison for {} clusters",
        rows.len()
    ));
    Ok(result)
}
