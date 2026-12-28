use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec {
    target_kind: Some("search"),
    ..TaskSpec::new(Scope::Region)
};

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    session.search(call).await
}
