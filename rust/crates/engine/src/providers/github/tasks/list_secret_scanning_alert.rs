use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Region);

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let (suffix, label, keys): (&str, &str, &[&str]) = (
        "secret-scanning",
        "secret scanning",
        &[
            "state",
            "secret_type",
            "resolution",
            "validity",
            "before",
            "after",
            "sort",
            "direction",
            "is_publicly_leaked",
            "is_multi_repo",
        ],
    );
    session.alerts(call, suffix, label, keys).await
}
