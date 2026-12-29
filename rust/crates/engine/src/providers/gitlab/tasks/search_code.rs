use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Region);

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let root = task_path(call, false)?;
    let target = format!("{} region {}", call.execution_target_id, call.region);
    let limit = max_results(call)?;
    let (data, action) = {
        let query = metadata_string(call, "query", true)?.ok_or("missing query")?;
        let rows = session
            .list(
                &format!("{root}/search"),
                &[("scope", "blobs"), ("search", query)],
                limit,
                |_| true,
            )
            .await?;
        (
            json!({"query":query,"match_count":rows.len(),"matches":rows}),
            format!("Searched GitLab code for {target}"),
        )
    };
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Found {} GitLab code match(es) for {}",
            data["match_count"], call.execution_target_name
        ),
    );
    let mut result = TaskResult::success(call, data);
    result.actions.push(action);
    Ok(result)
}
