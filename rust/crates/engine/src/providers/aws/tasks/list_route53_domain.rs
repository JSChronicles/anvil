use super::{Invocation, RegionalSession, RunResult, TaskResult};
use crate::providers::TaskSpec;
use crate::workflow::Scope;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Target);

pub(super) async fn run(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    super::billing_inventory::domains(call, session).await
}
