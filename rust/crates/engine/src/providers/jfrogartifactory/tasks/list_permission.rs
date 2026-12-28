use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec {
    validate: |target, task| {
        let field = |key: &str| {
            task["metadata"]
                .get(key)
                .or_else(|| target["metadata"].get(key))
        };
        names(field("repositories"), "repositories")?;
        names(field("permissions"), "permissions")?;
        limit(field("max_results"))?;
        Ok(())
    },
    ..TaskSpec::new(Scope::Target)
};

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let metadata = &call.metadata;
    let select = |field: &str| names(metadata.get(field), field);
    let max = limit(metadata.get("max_results"))?;
    let (kind, label, rows): (&str, &str, Vec<Value>) = {
        let repos = session.repositories(select("repositories")?).await?;
        let skip = repos.is_empty() || anvil_cancellation::requested();
        (
            "permission",
            "repository permissions",
            if skip {
                vec![]
            } else {
                session
                    .permissions(&repos, select("permissions")?, max)
                    .await?
            },
        )
    };
    finish(call, kind, label, rows)
}
