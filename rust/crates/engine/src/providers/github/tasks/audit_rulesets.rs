use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Region);

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let target = &call.execution_target_id;
    let path = format!("/repos/{target}");
    let meta = &call.metadata;
    let (data, message) = {
        let parents = meta
            .get("includes_parents")
            .unwrap_or(&Value::Bool(true))
            .as_bool()
            .ok_or("includes_parents must be boolean")?;
        let rows = session
            .list(
                &format!("{path}/rulesets"),
                &json!({"includes_parents":parents}),
                maximum(meta, 100)?,
            )
            .await?;
        (
            json!({"ruleset_count":rows.len(),"rulesets":rows,"includes_parents":parents}),
            format!(
                "Audited {} GitHub ruleset(s) for repository {target}",
                rows.len()
            ),
        )
    };
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Audited {} GitHub ruleset(s) for repository {} region={}",
            data["ruleset_count"], call.execution_target_name, call.region
        ),
    );
    let mut result = TaskResult::success(call, data);
    result
        .actions
        .push(format!("{message} region {}", call.region));
    Ok(result)
}
