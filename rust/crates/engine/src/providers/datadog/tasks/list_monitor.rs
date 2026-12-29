use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec {
    validate: |target, task| validate_task(target, task, false, false),
    ..TaskSpec::new(Scope::Region)
};

pub(super) async fn run(task: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let maximum = maximum(task)?;
    let (value, count, resource) = {
        let payload = session
            .get("api/v1/monitor", &[("page_size", maximum)])
            .await?;
        let monitors: Vec<_> = collection(payload, None, "list_monitor")?
            .into_iter()
            .take(maximum)
            .map(|mut row| {
                normalize_dates(&mut row, &["created", "modified", "deleted"]);
                row
            })
            .collect();
        let count = monitors.len();
        (
            json!({"monitor_count": count, "monitors": monitors}),
            count,
            "monitor",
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
