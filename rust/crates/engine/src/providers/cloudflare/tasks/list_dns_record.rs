use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec {
    validate: |target, task| validate_task(target, task, "zones", true, false),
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
        let rows = session
            .list(&format!("zones/{target}/dns_records"), None, limit)
            .await?;
        (
            json!({"record_count":rows.len(),"records":rows}),
            format!(
                "Listed {} Cloudflare DNS record(s) for zone {target} region global",
                rows.len()
            ),
        )
    };
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Listed {} Cloudflare DNS record(s) for zone {}",
            data["record_count"], call.execution_target_name
        ),
    );
    let mut result = TaskResult::success(call, data);

    result.actions.push(action);
    Ok(result)
}
