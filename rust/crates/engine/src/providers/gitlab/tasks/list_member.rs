use super::*;
use crate::workflow::Scope;

use crate::providers::TaskSpec;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Region);

pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let root = task_path(call, true)?;
    let target = format!("{} region {}", call.execution_target_id, call.region);
    let limit = max_results(call)?;
    let (data, action) = {
        let selectors = members(call, false)?;
        let mut rows = session
            .list(&format!("{root}/members/all"), &[], limit, |_| true)
            .await?;
        let mut unmatched = Vec::new();
        if let Some(selectors) = selectors {
            let mut by_id: HashMap<String, Value> = rows
                .into_iter()
                .filter_map(|row| {
                    let id = match &row["id"] {
                        Value::String(id) => id.clone(),
                        Value::Number(id) => id.to_string(),
                        _ => return None,
                    };
                    Some((id, row))
                })
                .collect();
            let mut matched = Vec::new();
            for selector in selectors {
                if let Some(row) = by_id.remove(selector) {
                    matched.push(row);
                } else {
                    unmatched.push(selector);
                }
            }
            rows = matched;
        }
        (
            json!({"member_count":rows.len(),"members":rows,"unmatched_members":unmatched}),
            format!("Listed {} GitLab member(s) for {target}", rows.len()),
        )
    };
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Listed {} GitLab member(s) for {}",
            data["member_count"], call.execution_target_name
        ),
    );
    let mut result = TaskResult::success(call, data);

    result.actions.push(action);
    Ok(result)
}
