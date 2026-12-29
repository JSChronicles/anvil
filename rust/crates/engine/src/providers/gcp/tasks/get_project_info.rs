use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Region);

pub(super) async fn run(task: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let project = task.execution_target_id.trim();
    if project.is_empty() || task.execution_target_type != "project" {
        return Err("get_project_info requires a GCP project execution target".into());
    }
    let mut url = session.resource_manager.join("v3/projects/")?;
    url.path_segments_mut()
        .expect("Resource Manager base URL")
        .pop_if_empty()
        .push(project);
    let remote = session.get(url).await?;
    let mut payload = json!({
        "project_id": remote["projectId"].as_str().filter(|id| !id.is_empty()).unwrap_or(project),
        "region": task.region,
        "project_name": remote["name"].as_str().unwrap_or_default(),
        "display_name": remote["displayName"].as_str().unwrap_or_default(),
        "state": remote["state"].as_str().unwrap_or("STATE_UNSPECIFIED"),
        "parent": remote["parent"].as_str().unwrap_or_default(),
    });
    if let Some(state) = remote["state"].as_i64() {
        payload["state"] = json!(state.to_string());
    }
    let mut result = TaskResult::success(task, payload);
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Read GCP project metadata for {} ({project}) region={}{}; no mutations are performed by this read-only task",
            task.execution_target_name,
            task.region,
            if task.dry_run { " during dry-run" } else { "" }
        ),
    );
    result.actions.push(format!(
        "Read GCP project metadata for project {project} region {}",
        task.region
    ));
    Ok(result)
}
