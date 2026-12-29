use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Region);

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let root = task_path(call, false)?;
    let target = format!("{} region {}", call.execution_target_id, call.region);
    let (data, action) = {
        let settings = session
            .get(session.base.join(&root)?)
            .await?
            .ok_or("GitLab project not found")?;
        (
            json!({"settings":settings}),
            format!("Audited GitLab project security settings for {target}"),
        )
    };
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Audited GitLab project security settings for {}",
            call.execution_target_name
        ),
    );
    let mut result = TaskResult::success(call, data);

    result.actions.push(action);
    Ok(result)
}
