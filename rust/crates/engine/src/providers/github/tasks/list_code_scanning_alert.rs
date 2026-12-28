use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Region);

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let (suffix, label, keys): (&str, &str, &[&str]) = (
        "code-scanning",
        "code scanning",
        &[
            "tool_name",
            "tool_guid",
            "ref",
            "state",
            "severity",
            "sort",
            "direction",
        ],
    );
    session.alerts(call, suffix, label, keys).await
}
