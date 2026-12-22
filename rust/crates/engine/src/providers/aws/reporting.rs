//! Read-only AWS reporting tasks. Regional clients use the scheduler's scoped credentials.
use super::{Invocation, RegionalSession, RunResult, TaskResult, service_error};
use serde_json::{Value, json};
use std::collections::BTreeMap;
mod activity;
mod context;
mod costs;
mod report;
mod resources;

fn accounts(call: &Invocation) -> RunResult<&[Value]> {
    let accounts = call
        .dependency_data
        .get("accounts")
        .and_then(Value::as_array)
        .ok_or_else(|| format!("{} requires dependency_data.accounts", call.task_name))?;
    if accounts
        .iter()
        .any(|account| !account["account_id"].is_string())
    {
        return Err(format!(
            "{} dependency_data.accounts must contain account mappings with account_id",
            call.task_name
        )
        .into());
    }
    Ok(accounts)
}
fn owner_keys(call: &Invocation) -> RunResult<Vec<&str>> {
    let Some(value) = call
        .metadata
        .get("owner_tag_keys")
        .filter(|value| !value.is_null())
    else {
        return Ok(vec![
            "Owner",
            "TechnicalOwner",
            "BusinessOwner",
            "Application",
            "App",
            "CostCenter",
            "Purpose",
        ]);
    };
    let err =
        "inactive_account_context metadata.owner_tag_keys must be a list of non-empty strings";
    let mut keys = Vec::new();
    for key in value.as_array().ok_or(err)? {
        let key = key
            .as_str()
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .ok_or(err)?;
        if !keys.contains(&key) {
            keys.push(key);
        }
    }
    Ok(keys)
}
fn done(call: &Invocation, value: Value, action: String) -> RunResult<TaskResult> {
    let mut result = TaskResult::success(call, value);
    result.actions.push(action);
    Ok(result)
}
pub(super) async fn run(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    match call.task_name.as_str() {
        "list_non_org_cloudtrail" => costs::trails(call, session).await,
        "inactive_account_context" => context::run(call, session).await,
        "inactive_account_cost_signal" => costs::run(call, session).await,
        "inactive_account_resource_signal" => resources::run(call, session).await,
        "inactive_account_cloudtrail_signal" => activity::run(call, session).await,
        "inactive_account_report" => report::run(call),
        _ => Err("unsupported AWS task".into()),
    }
}
