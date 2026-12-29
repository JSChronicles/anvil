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
        for tag in page
            .map_err(|error| service_error("ListTagsForResource", error))?
            .tags()
        {
            tags[tag.key()] = json!(tag.value());
        }
    }
    Ok(tags)
}
fn clean(text: Option<&str>) -> Option<&str> {
    text.map(str::trim).filter(|trimmed| !trimmed.is_empty())
}
pub(in crate::providers::aws) async fn run(
    call: &Invocation,
    session: &RegionalSession,
) -> RunResult<TaskResult> {
    let keys = owner_keys(call)?;
    let org = session.client(aws_sdk_organizations::Client::new);
    let contacts = session.client(aws_sdk_account::Client::new);
    let mut pages = org.list_accounts().into_paginator().send();
    let mut accounts = Vec::new();
    while let Some(page) = pages.next().await {
        for account in page
            .map_err(|error| service_error("ListAccounts", error))?
            .accounts()
        {
            let id = account
                .id()
                .ok_or("AWS Organizations returned an account without an Id")?;
            #[allow(deprecated)]
            let state = account
                .state()
                .map(|state| state.as_str())
                .or_else(|| account.status().map(|status| status.as_str()));
            if state.is_some_and(|state| state != "ACTIVE") {
                continue;
            }
            let mut warnings = Vec::new();
            let tags = tags(&org, id).await.unwrap_or_else(|error| {
                warnings.push(format!(
                    "Unable to collect Organizations tags for account {id}: {error}"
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
                    if let Some(alternate_contact) = reply.alternate_contact() {
                        let fields = [
                            clean(alternate_contact.name()),
                            clean(alternate_contact.title()),
                            clean(alternate_contact.email_address()),
                        ];
                        if fields.iter().any(Option::is_some) {
                            contact = json!({"name":fields[0],"title":fields[1],"email":fields[2]});
                        }
                    }
                }
                Err(error)
                    if error.as_service_error().is_some_and(|service_error| {
                        service_error.is_resource_not_found_exception()
                    }) => {}
                Err(error) => warnings.push(format!(
                    "Unable to collect Operations contact for account {id}: {}",
                    service_error("GetAlternateContact", error)
                )),
            }
            accounts.push(json!({"account_id":id,"account_name":account.name().unwrap_or(id),"email":account.email(),"state":state,
            "tags":tags,"ownership_tags":owners,"operations_contact":contact,"warnings":warnings}));
        }
    }
    for account in &accounts {
        for warning in account["warnings"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
        {
            anvil_task_contract::log("WARNING", warning);
        }
    }
    accounts.sort_by(|left, right| {
        left["account_id"]
            .as_str()
            .cmp(&right["account_id"].as_str())
    });
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Collected inactive-account context from {} ({}) for {} accounts",
            call.execution_target_name,
            call.execution_target_id,
            accounts.len()
        ),
    );
    done(
        call,
        json!({"accounts":accounts}),
        format!(
            "Collected ownership context for {} AWS account(s)",
            accounts.len()
        ),
    )
}
