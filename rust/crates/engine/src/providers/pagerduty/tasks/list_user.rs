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
        users(field("users"), false)?;
        limit(field("max_results"))?;
        Ok(())
    },
    ..TaskSpec::new(Scope::Region)
};

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    inventory(
        call,
        ("users", "user_count", "user(s)"),
        async |offset, size| {
            let rest = session.client.rest();
            let request = rest.list_users();
            session.page(request, offset, size).await
        },
    )
    .await
}
