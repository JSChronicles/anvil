use anvil_task_contract::{Invocation, TaskResult};

pub(super) const TASK_SCOPE: super::Scope = super::Scope::Region;

pub(super) fn run(invocation: &Invocation) -> TaskResult {
    TaskResult::failure(invocation, "Intentional noop failure for testing".into())
}
