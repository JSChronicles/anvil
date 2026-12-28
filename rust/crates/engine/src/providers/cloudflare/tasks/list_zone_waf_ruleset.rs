use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec {
    validate: |target, task| validate_task(target, task, "zones", false, false),
    ..TaskSpec::new(Scope::Target)
};

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    session.waf(call, "zone").await
}
