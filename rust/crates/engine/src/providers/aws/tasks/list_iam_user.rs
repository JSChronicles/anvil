use super::{Invocation, RegionalSession, RunResult, TaskResult};
use crate::providers::TaskSpec;
use crate::workflow::Scope;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Target);

pub(super) async fn run(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    super::iam_inventory::user_inventory(call, &session.client(aws_sdk_iam::Client::new)).await
}
