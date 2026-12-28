use super::*;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Target);
pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let items = selectors(call, "items", true)?;
    let vaults = session.selected(call)?;
    let [vault] = vaults.as_slice() else {
        return Err("archive_item requires exactly one selected vault".into());
    };
    let inventory = session.items(vault, true).await?;
    // Some CLI versions omit state on active overviews. Confirm membership
    // in the active list before mutating an item with an unspecified state.
    let active = if inventory.iter().any(|i| i.state.is_none()) {
        session
            .items(vault, false)
            .await?
            .into_iter()
            .map(|i| i.id)
            .collect::<std::collections::HashSet<_>>()
    } else {
        Default::default()
    };
    let mut states = std::collections::HashMap::new();
    for item in inventory {
        let archived = match item.state.as_deref() {
            None => !active.contains(&item.id),
            Some(state) if state.eq_ignore_ascii_case("active") => false,
            Some(_) if item.archived() => true,
            _ => return Err("unexpected 1Password item state".into()),
        };
        if states.insert(item.id, archived).is_some() {
            return Err("duplicate 1Password item ID".into());
        }
    }
    let mut missing: Vec<_> = items
        .iter()
        .filter(|i| !states.contains_key(*i))
        .cloned()
        .collect();
    if !missing.is_empty() {
        missing.sort();
        return Err(format!(
            "archive_item could not find item IDs in vault '{vault}': {}",
            missing.join(", ")
        )
        .into());
    }
    let mut actions = vec![];
    let mut rows = vec![];
    for id in items {
        let (status, message) = if states[&id] {
            (
                "already_archived",
                format!("Item {id} in 1Password vault {vault} is already archived"),
            )
        } else if call.dry_run {
            (
                "planned",
                format!("(dry-run) Would archive item {id} in 1Password vault {vault}"),
            )
        } else {
            if session
                .request(&["item", "delete", &id, "--archive", "--vault", vault])
                .await
                .is_err()
            {
                let mut failure = TaskResult::failure(
                    call,
                    format!("1Password could not archive item '{id}' in vault '{vault}'"),
                );
                failure.actions = actions;
                return Ok(failure);
            }
            (
                "archived",
                format!("Archived item {id} in 1Password vault {vault}"),
            )
        };
        anvil_task_contract::log("INFO", &message);
        actions.push(message);
        rows.push(json!({"id":id,"status":status}));
    }
    let mut result = TaskResult::success(call, json!({"vault_id":vault,"items":rows}));
    result.actions = actions;
    Ok(result)
}
