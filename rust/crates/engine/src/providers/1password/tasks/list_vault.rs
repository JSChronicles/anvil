use super::*;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Target);
pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    if call.execution_target_type != "account" {
        return Err("list_vault requires a account target".into());
    }
    let discovered;
    let vaults = match &session.selection {
        Some(rows) => rows,
        None => {
            discovered = session.vaults().await?;
            &discovered
        }
    };
    let mut rows = vec![];
    for vault in vaults {
        let title = if let Some(title) = &vault.title {
            title.clone()
        } else {
            check_id(&vault.id)?;
            let row: Vault = session
                .read(&["vault", "get", &vault.id, "--format=json"])
                .await?;
            if row.id != vault.id {
                return Err("unexpected 1Password vault ID".into());
            }
            row.title.ok_or("missing 1Password vault name")?
        };
        rows.push(json!({"id":vault.id,"title":title}));
    }
    Ok(success(
        call,
        json!({"vault_count":rows.len(),"vaults":rows}),
        format!("Listed {} 1Password vaults", rows.len()),
    ))
}
