use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Region);

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let root = task_path(call, false)?;
    let target = format!("{} region {}", call.execution_target_id, call.region);
    let limit = max_results(call)?;
    let (data, action) = {
        let protected = session
            .list(&format!("{root}/protected_branches"), &[], limit, |_| true)
            .await?;
        let approvals = session
            .list(&format!("{root}/approval_rules"), &[], limit, |_| true)
            .await?;
        let push = session
            .get(session.base.join(&format!("{root}/push_rule"))?)
            .await?;
        (
            json!({"push_rule":push,"approval_rules":approvals,"protected_branches":protected}),
            format!("Audited GitLab project rules for {target}"),
        )
    };
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Audited GitLab project rules for {}",
            call.execution_target_name
        ),
    );
    let mut result = TaskResult::success(call, data);

    result.actions.push(action);
    Ok(result)
}
