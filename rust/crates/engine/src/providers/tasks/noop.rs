use anvil_task_contract::{Invocation, TaskResult};
use serde_json::json;

pub(super) const TASK_SCOPE: super::Scope = super::Scope::Region;

pub(super) fn run(invocation: &Invocation) -> TaskResult {
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "No-op task executed for {} {} {} ({}), region={}, dry_run={}",
            invocation.provider,
            invocation.execution_target_type,
            invocation.execution_target_name,
            invocation.execution_target_id,
            invocation.region,
            if invocation.dry_run { "True" } else { "False" }
        ),
    );
    TaskResult::success(
        invocation,
        json!({
            "message":"noop", "execution_target_id": invocation.execution_target_id, "dry_run": invocation.dry_run
        }),
    )
}
