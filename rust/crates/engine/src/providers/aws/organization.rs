//! Management-account inventory of organizational units, accounts and attached controls.
use super::{Invocation, RegionalSession, RunResult, TaskResult};
use aws_sdk_controltower::Client as ControlTower;
use aws_sdk_organizations::{
    Client,
    types::{Account, PolicyType},
};
use chrono::{DateTime, Local, SecondsFormat};
use futures_util::{StreamExt, TryStreamExt, stream};
use serde_json::{Value, json};

const MAX_WORKERS: usize = 5;

async fn policies(client: &Client, id: &str) -> RunResult<Vec<Value>> {
    let mut pages = client
        .list_policies_for_target()
        .target_id(id)
        .filter(PolicyType::ServiceControlPolicy)
        .into_paginator()
        .send();
    let mut rows = Vec::new();
    while let Some(page) = pages.next().await {
        for policy in page?.policies() {
            let mut row = json!({
                "Id": policy.id(), "Arn": policy.arn(), "Name": policy.name(),
                "Description": policy.description(), "Type": policy.r#type().map(|kind| kind.as_str()),
                "AwsManaged": policy.aws_managed(),
            });
            row.as_object_mut()
                .unwrap()
                .retain(|_, value| !value.is_null());
            rows.push(row);
        }
    }
    Ok(rows)
}

async fn controls(client: &ControlTower, arn: &str) -> RunResult<Vec<String>> {
    let mut pages = client
        .list_enabled_controls()
        .target_identifier(arn)
        .into_paginator()
        .send();
    let mut names = Vec::new();
    while let Some(page) = pages.next().await {
        let page = match page {
            Err(error)
                if error.as_service_error().is_some_and(|service_error| {
                    service_error.is_resource_not_found_exception()
                }) =>
            {
                anvil_task_contract::log(
                    "WARNING",
                    format_args!("OU '{arn}' is not registered with AWS Control Tower. Skipping."),
                );
                return Ok(Vec::new());
            }
            Err(error) => {
                anvil_task_contract::log(
                    "ERROR",
                    format_args!("Unexpected error while listing controls for OU '{arn}'"),
                );
                return Err(error.into());
            }
            other => other?,
        };
        for control in page.enabled_controls() {
            let id = control
                .control_identifier()
                .ok_or("Missing Control Tower control identifier")?;
            names.push(id.rsplit('/').next().unwrap_or(id).to_owned());
        }
    }
    Ok(names)
}

struct Unit {
    id: String,
    name: String,
    parent: String,
}

async fn units(client: &Client, root: &str) -> RunResult<Vec<Unit>> {
    let mut pending = vec![root.to_owned()];
    let mut units = Vec::new();
    while let Some(parent) = pending.pop() {
        let mut pages = client
            .list_organizational_units_for_parent()
            .parent_id(&parent)
            .into_paginator()
            .send();
        while let Some(page) = pages.next().await {
            for unit in page?.organizational_units() {
                let id = unit
                    .id()
                    .ok_or("Missing organizational unit ID")?
                    .to_owned();
                pending.push(id.clone());
                units.push(Unit {
                    id,
                    parent: parent.clone(),
                    name: unit
                        .name()
                        .ok_or("Missing organizational unit name")?
                        .to_owned(),
                });
            }
        }
    }
    units.sort_by(|left, right| left.id.cmp(&right.id));
    Ok(units)
}

async fn enrich_unit(client: &Client, tower: &ControlTower, unit: Unit) -> RunResult<Value> {
    let attached = policies(client, &unit.id).await?;
    let details = client
        .describe_organizational_unit()
        .organizational_unit_id(&unit.id)
        .send()
        .await?;
    let arn = details
        .organizational_unit()
        .and_then(|ou| ou.arn())
        .ok_or("Missing organizational unit ARN")?;
    let enabled = controls(tower, arn).await?;
    Ok(json!({
        "Name": unit.name, "Id": unit.id, "ParentId": unit.parent,
        "Policies": attached, "Arn": arn, "EnabledControls": enabled,
    }))
}

async fn accounts(client: &Client, parent: &str) -> RunResult<Vec<(String, Account)>> {
    let mut pages = client
        .list_accounts_for_parent()
        .parent_id(parent)
        .into_paginator()
        .send();
    let mut rows = Vec::new();
    while let Some(page) = pages.next().await {
        for account in page?.accounts.unwrap_or_default() {
            rows.push((parent.to_owned(), account));
        }
    }
    Ok(rows)
}

async fn enrich_account(client: &Client, parent: String, account: Account) -> RunResult<Value> {
    let id = account.id().ok_or("Missing AWS account ID")?;
    let attached = policies(client, id).await?;
    let joined = account
        .joined_timestamp()
        .and_then(|time| DateTime::from_timestamp(time.secs(), time.subsec_nanos()))
        .map(|time| {
            let precision = if time.timestamp_subsec_micros() == 0 {
                SecondsFormat::Secs
            } else {
                SecondsFormat::Micros
            };
            time.with_timezone(&Local).to_rfc3339_opts(precision, false)
        });
    // Keep both status fields during the AWS Organizations transition.
    #[allow(deprecated)]
    let status = account.status().map(|value| value.as_str());
    let mut row = json!({
        "Id": id, "Arn": account.arn(), "Email": account.email(), "Name": account.name(),
        "Status": status, "State": account.state().map(|value| value.as_str()),
        "Paths": account.paths, "JoinedMethod": account.joined_method().map(|value| value.as_str()),
        "JoinedTimestamp": joined, "ParentId": parent, "Policies": attached,
    });
    row.as_object_mut()
        .unwrap()
        .retain(|_, value| !value.is_null());
    Ok(row)
}

pub(super) async fn run(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let client = session.client(Client::new);
    let description = client.describe_organization().send().await?;
    let org = description
        .organization()
        .ok_or("Missing AWS organization")?;
    let management = org
        .master_account_id()
        .ok_or("Missing management account ID")?;
    if management != call.execution_target_id {
        anvil_task_contract::log(
            "INFO",
            format_args!(
                "Skipping account '{}' because it is not the management account",
                call.execution_target_id
            ),
        );
        return Ok(TaskResult::success(call, json!({"skipped": true})));
    }
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Gathering organization structure in management account '{}'",
            call.execution_target_id
        ),
    );
    let organization_id = org.id().ok_or("Missing organization ID")?;
    let roots = client.list_roots().send().await?;
    let root = roots
        .roots()
        .first()
        .and_then(|root| root.id())
        .ok_or("Missing organization root ID")?;
    anvil_task_contract::log("DEBUG", format_args!("Resolved root ID '{root}'"));
    let discovered = units(&client, root).await?;
    let parents = std::iter::once(root).chain(discovered.iter().map(|unit| unit.id.as_str()));
    let children: Vec<_> = stream::iter(parents)
        .map(|parent| accounts(&client, parent))
        .buffer_unordered(MAX_WORKERS)
        .try_collect()
        .await?;
    let tower = session.client(ControlTower::new);
    let ous: Vec<_> = stream::iter(discovered)
        .map(|unit| enrich_unit(&client, &tower, unit))
        .buffered(MAX_WORKERS)
        .try_collect()
        .await?;
    let mut members: Vec<_> = stream::iter(children.into_iter().flatten())
        .map(|(parent, account)| enrich_account(&client, parent, account))
        .buffer_unordered(MAX_WORKERS)
        .try_collect()
        .await?;
    members.sort_by(|left, right| left["Id"].as_str().cmp(&right["Id"].as_str()));
    let action = format!("Collected {} OUs and {} accounts", ous.len(), members.len());
    let mut result = TaskResult::success(
        call,
        json!({
            "organization_id": organization_id, "organizational_units": ous, "accounts": members,
        }),
    );
    result.actions.push(action);
    Ok(result)
}
