use super::{Invocation, RunResult, TaskResult};
use anvil_task_contract::TaskStatus;
use serde_json::Value;

pub(super) fn selectors(call: &Invocation, key: &str) -> RunResult<Vec<String>> {
    let task = &call.task_name;
    let raw = call
        .metadata
        .get(key)
        .filter(|value| !value.is_null())
        .ok_or_else(|| format!("{task} requires metadata.{key} to be a non-empty array"))?;
    let values = raw
        .as_array()
        .filter(|items| !items.is_empty())
        .ok_or_else(|| format!("{task} expects metadata.{key} to be a non-empty array"))?;
    let mut names = Vec::new();
    for value in values {
        let name = value
            .as_str()
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .ok_or_else(|| {
                format!("{task} expects metadata.{key} to contain only non-empty strings")
            })?
            .to_owned();
        if !names.contains(&name) {
            names.push(name);
        }
    }
    Ok(names)
}

pub(super) fn finish(
    call: &Invocation,
    value: Value,
    actions: Vec<String>,
    error: Option<String>,
) -> TaskResult {
    let mut result = TaskResult::success(call, value);
    result.actions = actions;
    if error.is_some() {
        result.status = TaskStatus::Error;
        result.error = error;
    }
    result
}
