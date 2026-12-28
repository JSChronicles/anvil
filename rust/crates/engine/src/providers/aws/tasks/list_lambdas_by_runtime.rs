use super::{Invocation, RegionalSession, RunResult, TaskResult};
use crate::providers::TaskSpec;
use crate::workflow::Scope;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Region);

pub(super) async fn run(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    super::lambda_inventory::run(call, session, false).await
}
