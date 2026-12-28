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
        users(field("users"), true)?;
        Ok(())
    },
    ..TaskSpec::new(Scope::Region)
};

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    remove(
        call,
        async |id| {
            session
                .request(session.client.rest().delete_user(id))
                .send()
                .await
                .map(|_| ())
        },
        anvil_cancellation::requested,
    )
    .await
}
