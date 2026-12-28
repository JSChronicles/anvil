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
        limit(field("max_results"))?;
        Ok(())
    },
    ..TaskSpec::new(Scope::Region)
};

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    inventory(
        call,
        ("services", "service_count", "service(s)"),
        async |offset, size| {
            let rest = session.client.rest();
            let request = rest.list_services();
            session.page(request, offset, size).await
        },
    )
    .await
}
