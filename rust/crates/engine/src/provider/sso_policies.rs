//! Identity Center policies belong to the configured target, not each member account.
use super::{Invocation, Region, RegionalSession, RunResult, TaskResult, service_error};
use anvil_task_contract::TaskStatus;
use aws_sdk_ssoadmin::Client;
use futures_util::{StreamExt, stream};
use serde_json::{Value, json};

pub(super) async fn permission_sets(
    client: &Client,
    instance: &str,
) -> Result<Vec<String>, String> {
    let mut pages = client
        .list_permission_sets()
        .instance_arn(instance)
        .into_paginator()
        .send();
    let mut sets = Vec::new();
    while let Some(page) = pages.next().await {
        let page = page.map_err(|e| service_error("ListPermissionSets", e))?;
        sets.extend_from_slice(page.permission_sets());
    }
    Ok(sets)
}

async fn collect(client: &Client, instance: &str, arn: &str) -> Result<Option<Value>, String> {
    let description = client
        .describe_permission_set()
        .instance_arn(instance)
        .permission_set_arn(arn)
        .send()
        .await
        .map_err(|e| service_error("DescribePermissionSet", e))?;
    let name = description
        .permission_set()
        .and_then(|set| set.name())
        .unwrap_or(arn);
    let response = client
        .get_inline_policy_for_permission_set()
        .instance_arn(instance)
        .permission_set_arn(arn)
        .send()
        .await
        .map_err(|e| service_error("GetInlinePolicyForPermissionSet", e))?;
    let Some(raw) = response.inline_policy().filter(|raw| !raw.is_empty()) else {
        return Ok(None);
    };
    let document: Value = serde_json::from_str(raw).map_err(|error| error.to_string())?;
    Ok(Some(json!({
        "EntityType": "SSOPermissionSet",
        "EntityName": name,
        "PolicyType": "Inline",
        "PermissionSetArn": arn,
        "PolicyDocument": document,
    })))
}

pub(super) async fn run(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let region = match call.metadata.get("identity_center_region") {
        None => call.region.as_str(),
        Some(value) => value.as_str().map(str::trim).filter(|name| !name.is_empty())
            .ok_or("get_aws_sso_inline_policies expects metadata.identity_center_region to be a non-empty string")?,
    };
    let config = aws_sdk_ssoadmin::config::Builder::from(&session.config)
        .region(Region::new(region.to_owned()))
        .build();
    let client = Client::from_conf(config);
    let mut pages = client.list_instances().into_paginator().send();
    let mut work = Vec::new();
    let mut errors = Vec::new();
    while let Some(page) = pages.next().await {
        let page = page.map_err(|e| service_error("ListInstances", e))?;
        for instance in page
            .instances()
            .iter()
            .filter_map(|item| item.instance_arn())
        {
            match permission_sets(&client, instance).await {
                Ok(sets) => work.extend(sets.into_iter().map(|arn| (instance.to_owned(), arn))),
                Err(error) => errors.push(json!({"instance_arn": instance, "error": error})),
            }
        }
    }
    let mut policies = Vec::new();
    let client = &client;
    let mut results = stream::iter(work.iter())
        .map(|(instance, arn)| async move { (arn, collect(client, instance, arn).await) })
        .buffer_unordered(5);
    while let Some((arn, result)) = results.next().await {
        match result {
            Ok(Some(policy)) => policies.push(policy),
            Ok(None) => (),
            Err(error) => errors.push(json!({"permission_set_arn": arn, "error": error})),
        }
    }
    policies.sort_by(|a, b| {
        a["PermissionSetArn"]
            .as_str()
            .cmp(&b["PermissionSetArn"].as_str())
    });
    errors.sort_by(|a, b| {
        a["instance_arn"]
            .as_str()
            .cmp(&b["instance_arn"].as_str())
            .then_with(|| {
                a["permission_set_arn"]
                    .as_str()
                    .cmp(&b["permission_set_arn"].as_str())
            })
    });
    let count = policies.len();
    let failures = errors.len();
    let mut result = TaskResult::success(
        call,
        json!({
            "identity_center_region": region, "policies": policies, "policy_count": count,
            "error_count": failures, "errors": errors,
        }),
    );
    result.actions.push(format!(
        "Collected {count} Identity Center inline polic(ies) with {failures} error(s)"
    ));
    if failures != 0 {
        result.status = TaskStatus::Error;
        result.error = Some(format!(
            "get_aws_sso_inline_policies encountered {failures} collection error(s)"
        ));
    }
    Ok(result)
}
