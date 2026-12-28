use super::*;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Target);
pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let vaults = session.selected(call)?;
    let limit = match call.metadata.get("max_age_days") {
        None => 90,
        Some(v) => v.as_i64().filter(|n| *n >= 1).ok_or(
            "detect_stale_item metadata.max_age_days must be an integer greater than or equal to 1",
        )?,
    };
    let categories = selectors(call, "categories", false)?;
    let tags = selectors(call, "tags", false)?;
    let now = chrono::Utc::now();
    let mut checked = 0;
    let mut findings = vec![];
    let rule = json!({"id":"1password.item.stale","name":"Stale 1Password item","short_description":"An active 1Password item has gone unchanged beyond the age threshold.","full_description":"Item age is measured from the last modification timestamp.","help_markdown":"Review whether the item is still in use and whether its credentials need rotation.","level":"warning","precision":"high","tags":["1password","inventory"]});
    for vault in vaults {
        for item in session.items(&vault, false).await? {
            if !item.matches(&categories, &tags) {
                continue;
            }
            checked += 1;
            let age = (now - item.updated_at).num_days();
            if age <= limit {
                continue;
            }
            let id = item.id;
            let properties = json!({"vault_id":vault,"item_id":id,"updated_at":timestamp(item.updated_at),"age_days":age,"max_age_days":limit});
            let uri = format!("anvil/1password/{vault}/items/{id}.json");
            findings.push(json!({"rule":rule,"message":format!("Item {id} in vault {vault} has gone unchanged for {age} days."),"locations":[{"uri":uri,"properties":properties}],"fingerprint":format!("1password.item.stale:{uri}"),"properties":properties}));
        }
    }
    Ok(success(
        call,
        json!({"checked_count":checked,"finding_count":findings.len(),"sarif_findings":findings}),
        format!("Detected {} stale 1Password items", findings.len()),
    ))
}
