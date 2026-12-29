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
        for subnet in page
            .map_err(|error| super::service_error("DescribeSubnets", error))?
            .subnets()
        {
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
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Counted {} subnet(s) across {} VPC(s) in account {} ({}), region={}, dry_run={}",
            rows.len(),
            vpcs.len(),
            call.execution_target_name,
            call.execution_target_id,
            call.region,
            if call.dry_run { "True" } else { "False" }
        ),
    );
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Timing account={} region={}: client={}s describe_subnets={}s retries={} total={}s",
            call.execution_target_id,
            call.region,
            timing["client_seconds"],
            timing["describe_subnets_seconds"],
            timing["describe_subnets_retries"],
            timing["total_run_seconds"]
        ),
    );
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
    anvil_task_contract::log(
        "DEBUG",
        format_args!("Creating AWS clients in region '{region}'"),
    );
    let scaling = session.client_in(region, aws_sdk_autoscaling::Client::new);
    let ecs = session.client_in(region, aws_sdk_ecs::Client::new);
    let mut rows = Vec::new();
    let (mut missing, mut idle) = (0, 0);
    for cluster in clusters.iter().filter_map(|cluster| cluster.as_str()) {
        anvil_task_contract::log(
            "DEBUG",
            format_args!("Gathering autoscale group information for cluster '{cluster}'"),
        );
        let group = format!("{cluster}-asg");
        let reply = scaling
            .describe_auto_scaling_groups()
            .auto_scaling_group_names(&group)
            .send()
            .await
            .map_err(|error| super::service_error("DescribeAutoScalingGroups", error))
            .inspect_err(|_| {
                anvil_task_contract::log("ERROR", format_args!("Error describing ASG '{group}'"))
            })?;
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
        anvil_task_contract::log(
            "DEBUG",
            format_args!("Gathering container instance information for cluster '{cluster}'"),
        );
        let mut registered = BTreeSet::new();
        anvil_task_contract::log(
            "DEBUG",
            format_args!(
                "Initializing list for instances with 0 running tasks in cluster '{cluster}'"
            ),
        );
        let mut zero = BTreeSet::new();
        let mut pages = ecs
            .list_container_instances()
            .cluster(cluster)
            .into_paginator()
            .send();
        while let Some(page) = pages.next().await {
            for chunk in page
                .map_err(|error| super::service_error("ListContainerInstances", error))?
                .container_instance_arns()
                .chunks(100)
            {
                anvil_task_contract::log(
                    "DEBUG",
                    format_args!("Gathering ec2InstanceIds for cluster '{cluster}'"),
                );
                let response = ecs
                    .describe_container_instances()
                    .cluster(cluster)
                    .set_container_instances(Some(chunk.to_vec()))
                    .send()
                    .await
                    .map_err(|error| super::service_error("DescribeContainerInstances", error))?;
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
        if registered.is_empty() {
            anvil_task_contract::log(
                "INFO",
                format_args!("No container instances found in cluster '{cluster}'."),
            );
        } else {
            if diff.is_empty() {
                anvil_task_contract::log(
                    "INFO",
                    format_args!(
                        "All ECS instances in cluster '{cluster}' are part of the ASG '{group}'."
                    ),
                );
            } else {
                anvil_task_contract::log(
                    "INFO",
                    format_args!(
                        "EC2 Instance IDs in ECS but not in ASG for cluster '{cluster}': {diff:?}"
                    ),
                );
            }
            anvil_task_contract::log(
                "INFO",
                format_args!("ECS instances with 0 running tasks in cluster '{cluster}': {zero:?}"),
            );
        }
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
