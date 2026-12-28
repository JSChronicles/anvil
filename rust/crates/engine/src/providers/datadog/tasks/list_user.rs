use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec {
    validate: |target, task| validate_task(target, task, true, false),
    ..TaskSpec::new(Scope::Region)
};

pub(super) async fn run(task: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let maximum = maximum(task)?;
    let (value, count, resource) = {
        let selectors = selectors(task, false)?;
        let users = session.users(maximum).await?;
        let (matched, unmatched): (Vec<_>, Vec<_>) = if let Some(selectors) = selectors {
            let mut matched = Vec::new();
            let mut unmatched = Vec::new();
            for selector in selectors {
                if let Some(user) = users
                    .iter()
                    .rev()
                    .find(|user| user["id"].as_str() == Some(selector))
                {
                    matched.push(user.clone());
                } else {
                    unmatched.push(selector);
                }
            }
            (matched, unmatched)
        } else {
            (users, Vec::new())
        };
        let count = matched.len();
        (
            json!({"user_count": count, "users": matched, "unmatched_users": unmatched}),
            count,
            "user",
        )
    };
    let mut result = TaskResult::success(task, value);
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Listed {count} Datadog {resource}(s) for {}",
            task.execution_target_name
        ),
    );
    result.actions.push(format!(
        "Listed {count} Datadog {resource}(s) for {} region {}",
        task.execution_target_id, task.region
    ));
    Ok(result)
}
