use super::*;
use aws_sdk_account::types::AlternateContactType;
async fn tags(client: &aws_sdk_organizations::Client, id: &str) -> RunResult<Value> {
    let mut tags = json!({});
    let mut pages = client
        .list_tags_for_resource()
        .resource_id(id)
        .into_paginator()
        .send();
    while let Some(page) = pages.next().await {
        for tag in page?.tags() {
            tags[tag.key()] = json!(tag.value());
        }
    }
    Ok(tags)
}
fn clean(s: Option<&str>) -> Option<&str> {
    s.map(str::trim).filter(|v| !v.is_empty())
}
pub(super) async fn run(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let keys = owner_keys(call)?;
    let org = aws_sdk_organizations::Client::new(&session.config);
    let contacts = aws_sdk_account::Client::new(&session.config);
    let mut pages = org.list_accounts().into_paginator().send();
    let mut accounts = Vec::new();
    while let Some(page) = pages.next().await {
        for a in page?.accounts() {
            let id = a
                .id()
                .ok_or("AWS Organizations returned an account without an Id")?;
            #[allow(deprecated)]
            let state = a
                .state()
                .map(|s| s.as_str())
                .or_else(|| a.status().map(|s| s.as_str()));
            if state.is_some_and(|s| s != "ACTIVE") {
                continue;
            }
            let mut warnings = Vec::new();
            let tags = tags(&org, id).await.unwrap_or_else(|e| {
                warnings.push(format!(
                    "Unable to collect Organizations tags for account {id}: {e}"
                ));
                json!({})
            });
            let mut owners = json!({});
            for &key in &keys {
                if clean(tags[key].as_str()).is_some() {
                    owners[key] = tags[key].clone();
                }
            }
            let mut contact = Value::Null;
            let request = contacts
                .get_alternate_contact()
                .alternate_contact_type(AlternateContactType::Operations)
                .set_account_id((id != call.execution_target_id).then(|| id.to_owned()));
            match request.send().await {
                Ok(reply) => {
                    if let Some(c) = reply.alternate_contact() {
                        let fields = [clean(c.name()), clean(c.title()), clean(c.email_address())];
                        if fields.iter().any(Option::is_some) {
                            contact = json!({"name":fields[0],"title":fields[1],"email":fields[2]});
                        }
                    }
                }
                Err(e)
                    if e.as_service_error()
                        .is_some_and(|e| e.is_resource_not_found_exception()) => {}
                Err(e) => warnings.push(format!(
                    "Unable to collect Operations contact for account {id}: {}",
                    DisplayErrorContext(e)
                )),
            }
            accounts.push(json!({"account_id":id,"account_name":a.name().unwrap_or(id),"email":a.email(),"state":state,
            "tags":tags,"ownership_tags":owners,"operations_contact":contact,"warnings":warnings}));
        }
    }
    accounts.sort_by(|a, b| a["account_id"].as_str().cmp(&b["account_id"].as_str()));
    done(
        call,
        json!({"accounts":accounts}),
        format!(
            "Collected ownership context for {} AWS account(s)",
            accounts.len()
        ),
    )
}
