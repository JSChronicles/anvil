use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Region);

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let root = task_path(call, false)?;
    let target = format!("{} region {}", call.execution_target_id, call.region);
    let limit = max_results(call)?;
    let (data, action) = {
        let rules = session
            .list(&format!("{root}/protected_branches"), &[], limit, |_| true)
            .await?;
        (
            json!({"protected_branch_count":rules.len(),"protected_branches":rules}),
            format!(
                "Audited {} GitLab protected branch rule(s) for {target}",
                rules.len()
            ),
        )
    };
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Audited {} GitLab protected branch rule(s) for {}",
            data["protected_branch_count"], call.execution_target_name
        ),
    );
    let mut result = TaskResult::success(call, data);

    result.actions.push(action);
    Ok(result)
}
