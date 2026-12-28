use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Target);

pub(super) async fn run(task: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    if task.execution_target_type != "subscription" {
        return Err("expected Azure subscription".into());
    }
    session.waf_inventory(task).await
}
