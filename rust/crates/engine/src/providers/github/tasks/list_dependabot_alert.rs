use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Region);

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let (suffix, label, keys): (&str, &str, &[&str]) = (
        "dependabot",
        "Dependabot",
        &[
            "state",
            "severity",
            "ecosystem",
            "package",
            "manifest",
            "scope",
            "sort",
            "direction",
            "epss_percentage",
            "has",
        ],
    );
    session.alerts(call, suffix, label, keys).await
}
