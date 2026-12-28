use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec {
    validate: |target, task| validate_task(target, task, false, true),
    ..TaskSpec::new(Scope::Region)
};

pub(super) async fn run(task: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    session.disable_users(task).await
}
