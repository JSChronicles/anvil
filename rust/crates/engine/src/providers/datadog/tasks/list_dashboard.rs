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
            .get("api/v1/dashboard", &[("count", maximum)])
            .await?;
        let dashboards: Vec<_> = collection(payload, Some("dashboards"), "list_dashboard")?
            .into_iter()
            .take(maximum)
            .map(|mut row| {
                normalize_dates(&mut row, &["created_at", "modified_at"]);
                row
            })
            .collect();
        let count = dashboards.len();
        (
            json!({"dashboard_count": count, "dashboards": dashboards}),
            count,
            "dashboard",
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
