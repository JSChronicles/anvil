use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Target);

pub(super) async fn run(task: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    if task.execution_target_type != "subscription" {
        return Err("expected Azure resource group count for a subscription".into());
    }
    let groups = session
        .list(
            Some(&task.execution_target_id),
            "resourcegroups",
            "2021-04-01",
        )
        .await?;
    let mut value = json!({"region":task.region,"resource_group_count":groups.len()});
    if groups.len() <= 100 {
        value["resource_groups"] = Value::Array(
                groups
                    .iter()
                    .map(|group| json!({"name":group["name"],"location":group["location"],"id":group["id"]}))
                    .collect(),
            );
    }
    let mut result = TaskResult::success(task, value);
    result.actions.push(format!(
        "Counted {} Azure resource group(s) in subscription {} region {}",
        groups.len(),
        task.execution_target_id,
        task.region
    ));
    Ok(result)
}
