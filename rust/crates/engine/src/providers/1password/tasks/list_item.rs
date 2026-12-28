use super::*;
pub(super) const SPEC: TaskSpec = TaskSpec::new(Scope::Target);
pub(super) async fn run(call: &Invocation, session: &Handle) -> ProtocolResult<TaskResult> {
    let vaults = session.selected(call)?;
    let ids = selectors(call, "items", false)?;
    let titles = selectors(call, "titles", false)?;
    let categories = selectors(call, "categories", false)?;
    let tags = selectors(call, "tags", false)?;
    let mut rows = vec![];
    for id in &vaults {
        for item in session.items(id, false).await? {
            if !item.matches(&categories, &tags)
                || (!ids.is_empty() && !ids.contains(&item.id))
                || (!titles.is_empty() && !titles.contains(&item.title))
            {
                continue;
            }
            rows.push(json!({"id":item.id,"vault_id":id,"title":item.title,"category":item.category(),"state":"active","tags":item.tags,"created_at":timestamp(item.created_at),"updated_at":timestamp(item.updated_at)}));
        }
    }
    Ok(success(
        call,
        json!({"vault_ids":vaults,"item_count":rows.len(),"items":rows}),
        format!(
            "Listed {} 1Password items across {} vaults",
            rows.len(),
            vaults.len()
        ),
    ))
}
