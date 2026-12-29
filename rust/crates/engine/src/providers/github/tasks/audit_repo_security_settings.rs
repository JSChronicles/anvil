use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Region);

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let target = &call.execution_target_id;
    let path = format!("/repos/{target}");
    let (data, message) = {
        let repo = session
            .get(&path)
            .await?
            .ok_or("GitHub repository not found")?;
        let settings = project(
            &repo,
            &[
                "full_name",
                "private",
                "visibility",
                "archived",
                "disabled",
                "default_branch",
                "has_issues",
                "has_projects",
                "has_wiki",
                "allow_forking",
                "allow_squash_merge",
                "allow_merge_commit",
                "allow_rebase_merge",
                "allow_auto_merge",
                "delete_branch_on_merge",
                "web_commit_signoff_required",
                "security_and_analysis",
            ],
        )?;
        (
            json!({"settings":settings}),
            format!("Audited GitHub repository security settings for {target}"),
        )
    };
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Audited GitHub repository security settings for {} region={}",
            call.execution_target_name, call.region
        ),
    );
    let mut result = TaskResult::success(call, data);
    result
        .actions
        .push(format!("{message} region {}", call.region));
    Ok(result)
}
