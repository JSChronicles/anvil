use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Region);

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let target = &call.execution_target_id;
    let path = format!("/repos/{target}");
    let meta = &call.metadata;
    let (data, message) = {
        let branch = match meta.get("branch") {
            Some(value) => value.clone(),
            None => session
                .get(&path)
                .await?
                .ok_or("GitHub repository not found")?["default_branch"]
                .clone(),
        };
        let branch = branch
            .as_str()
            .map(str::trim)
            .filter(|segment| !matches!(*segment, "" | "." | ".."))
            .ok_or("missing GitHub branch")?;
        let mut url = Url::parse("https://api.github.com")?;
        url.path_segments_mut()
            .map_err(|_| "invalid GitHub URL")?
            .push(branch);
        let protection = session
            .get(&format!("{path}/branches{}/protection", url.path()))
            .await?;
        anvil_task_contract::log(
            "INFO",
            format_args!(
                "Audited GitHub branch protection for repository {} branch={branch} protected={} region={}",
                call.execution_target_name,
                if protection.is_some() {
                    "True"
                } else {
                    "False"
                },
                call.region
            ),
        );
        (
            json!({"branch":branch,"protected":protection.is_some(),"protection":protection}),
            format!("Audited GitHub branch protection for repository {target} branch {branch}"),
        )
    };

    let mut result = TaskResult::success(call, data);
    result
        .actions
        .push(format!("{message} region {}", call.region));
    Ok(result)
}
