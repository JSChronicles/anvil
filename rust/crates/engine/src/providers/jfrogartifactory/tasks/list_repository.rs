use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Target);

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let (kind, label, rows): (&str, &str, Vec<Value>) = {
        let rows = session
            .repositories(Vec::new())
            .await?
            .into_iter()
            .map(|repo| json!({"key":repo.key,"type":repo.kind,"package_type":repo.package_type}))
            .collect();
        ("repository", "repositories", rows)
    };
    finish(call, kind, label, rows)
}
