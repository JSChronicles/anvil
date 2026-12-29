use super::{Invocation, RegionalSession, RunResult, TaskResult, cleanup::finish, service_error};
use aws_sdk_cloudformation::{Client, error::ProvideErrorMetadata, types::Stack};
use serde_json::{Value, json};
use std::time::Duration;

async fn describe(client: &Client, id: &str) -> RunResult<Option<Stack>> {
    match client.describe_stacks().stack_name(id).send().await {
        Ok(response) => Ok(response
            .stacks()
            .first()
            .filter(|stack| {
                stack.stack_status().map(|status| status.as_str()) != Some("DELETE_COMPLETE")
            })
            .cloned()),
        Err(error)
            if error
                .as_service_error()
                .and_then(|service_error| service_error.message())
                .is_some_and(|message| message.contains("does not exist")) =>
        {
            Ok(None)
        }
        Err(error) => Err(service_error("DescribeStacks", error).into()),
    }
}

async fn wait(client: &Client, id: &str) -> RunResult<()> {
    for attempt in 0..30 {
        if attempt > 0 {
            tokio::time::sleep(Duration::from_secs(20)).await;
        }
        let Some(stack) = describe(client, id).await? else {
            return Ok(());
        };
        if stack
            .stack_status()
            .is_some_and(|status| status.as_str() == "DELETE_FAILED")
        {
            return Err("DELETE_FAILED".into());
        }
    }
    Err("StackDeleteComplete exceeded 30 attempts".into())
}

async fn delete(client: &Client, id: &str, stack: &Stack, retain: bool) -> RunResult<Value> {
    let name = stack.stack_name().ok_or("Missing stack name")?;
    let status = stack.stack_status().ok_or("Missing stack status")?.as_str();
    client
        .delete_stack()
        .stack_name(id)
        .send()
        .await
        .map_err(|error| service_error("DeleteStack", error))?;
    anvil_task_contract::log("INFO", format_args!("Delete initiated for stack '{name}'"));
    let mut retained = Vec::new();
    if let Err(error) = wait(client, id).await {
        if !retain {
            return Err(
                format!("Timed out or failed waiting for '{name}' to delete: {error}").into(),
            );
        }
        let response = client
            .describe_stack_resources()
            .stack_name(id)
            .send()
            .await
            .map_err(|error| service_error("DescribeStackResources", error))?;
        for resource in response.stack_resources() {
            if resource
                .resource_status()
                .is_some_and(|status| status.as_str() == "DELETE_FAILED")
            {
                retained.push(
                    resource
                        .logical_resource_id()
                        .ok_or("Missing logical resource ID")?
                        .to_owned(),
                );
            }
        }
        if retained.is_empty() {
            return Err(format!("'{name}' failed to delete and no DELETE_FAILED resources were found to retain: {error}").into());
        }
        anvil_task_contract::log(
            "WARNING",
            format_args!("'{name}' failed to delete; retrying while retaining stuck resources"),
        );
        client
            .delete_stack()
            .stack_name(id)
            .set_retain_resources(Some(retained.clone()))
            .send()
            .await
            .map_err(|error| service_error("DeleteStack", error))?;
        wait(client, id).await.map_err(|error| {
            format!("'{name}' still failed to delete after retaining {retained:?}: {error}")
        })?;
    }
    if retained.is_empty() {
        anvil_task_contract::log("INFO", format_args!("Deleted stack '{name}'"));
    } else {
        anvil_task_contract::log(
            "WARNING",
            format_args!("Deleted stack '{name}', retaining: {retained:?}"),
        );
    }
    Ok(json!({
        "stack_id": id,
        "stack_name": name,
        "stack_status": status,
        "retained_resources": retained
    }))
}

pub(super) async fn run(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let account = &call.execution_target_id;
    let invalid_mapping = "remove_cloudformation_stack requires metadata.stack_ids_by_account to be a non-empty mapping of account ID to an array of stack IDs";
    let mapping = call
        .metadata
        .get("stack_ids_by_account")
        .and_then(Value::as_object)
        .filter(|metadata| !metadata.is_empty())
        .ok_or(invalid_mapping)?;
    let message = format!(
        "remove_cloudformation_stack requires metadata.stack_ids_by_account['{account}'] to be an array of non-empty strings"
    );
    let mut ids = Vec::new();
    if let Some(raw) = mapping.get(account) {
        for value in raw.as_array().ok_or_else(|| message.clone())? {
            ids.push(
                value
                    .as_str()
                    .map(str::trim)
                    .filter(|value| !value.is_empty())
                    .ok_or_else(|| message.clone())?,
            );
        }
    }
    let retain = call.metadata.get("force_retain_stuck_resources")
        .map(|value| value.as_bool().ok_or("remove_cloudformation_stack metadata.force_retain_stuck_resources must be a boolean"))
        .transpose()?.unwrap_or(false);
    let client = session.client(Client::new);
    let (mut planned, mut removed, mut skipped, mut failed) = (0, vec![], vec![], vec![]);
    for &id in &ids {
        let outcome = match describe(&client, id).await {
            Ok(None) => {
                anvil_task_contract::log(
                    "INFO",
                    format_args!("Stack '{id}' does not exist; skipping"),
                );
                skipped.push(json!({"stack_id": id, "reason": "not_found"}));
                continue;
            }
            Ok(Some(stack)) if call.dry_run => {
                anvil_task_contract::log(
                    "INFO",
                    format_args!(
                        "(dry-run) Would delete stack '{}' (currently {})",
                        stack.stack_name().unwrap_or(id),
                        stack.stack_status().map_or("unknown", |s| s.as_str())
                    ),
                );
                planned += 1;
                continue;
            }
            Ok(Some(stack)) => delete(&client, id, &stack, retain).await,
            Err(error) => Err(error),
        };
        match outcome {
            Ok(row) => removed.push(row),
            Err(error) => {
                anvil_task_contract::log("WARNING", format_args!("Failed to remove stack '{id}'"));
                failed.push(json!({"stack_id": id, "error": error.to_string()}))
            }
        }
    }
    let action = if call.dry_run {
        format!("(dry-run) Would remove {planned} stack(s)")
    } else {
        format!("Removed {} stack(s)", removed.len())
    };
    let error = (!failed.is_empty()).then(|| {
        format!(
            "remove_cloudformation_stack failed to remove {} of {} selected stack(s)",
            failed.len(),
            ids.len()
        )
    });
    Ok(finish(
        call,
        json!({"removed_stacks": removed, "skipped_stacks": skipped, "failed_stacks": failed}),
        vec![action],
        error,
    ))
}
