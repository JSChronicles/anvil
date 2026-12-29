use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec {
    target_kind: Some("organization"),
    ..TaskSpec::new(Scope::Region)
};

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let (data, message) = session
        .organization(call, OrganizationResource::Membership)
        .await?;
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Listed {} GitHub team membership(s) for {}",
            data["membership_count"], call.execution_target_name
        ),
    );
    let mut result = TaskResult::success(call, data);
    result
        .actions
        .push(format!("{message} region {}", call.region));
    Ok(result)
}
