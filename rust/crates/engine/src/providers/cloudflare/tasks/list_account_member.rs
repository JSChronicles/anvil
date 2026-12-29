use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec {
    validate: |target, task| validate_task(target, task, "accounts", true, true),
    ..TaskSpec::new(Scope::Region)
};

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let target = &call.execution_target_id;
    let limit = call
        .metadata
        .get("max_results")
        .and_then(Value::as_u64)
        .unwrap_or(1000) as usize;
    let (data, action) = {
        let mut rows = session
            .list(&format!("accounts/{target}/members"), None, limit)
            .await?;
        let mut unmatched = Vec::new();
        if let Some(values) = call.metadata.get("members") {
            let mut matched = Vec::new();
            for member in members(Some(values))? {
                if let Some(row) = rows.iter().find(|record| record["id"] == member) {
                    matched.push(row.clone())
                } else {
                    unmatched.push(member)
                }
            }
            rows = matched;
        }
        (
            json!({"member_count":rows.len(),"members":rows,"unmatched_members":unmatched}),
            format!(
                "Listed {} Cloudflare account member(s) for {target} region global",
                rows.len()
            ),
        )
    };
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Listed {} Cloudflare account member(s) for {}",
            data["member_count"], call.execution_target_name
        ),
    );
    let mut result = TaskResult::success(call, data);

    result.actions.push(action);
    Ok(result)
}
