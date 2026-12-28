//! Account-wide IAM inventory and age-based access key cleanup.
use super::{
    Invocation, RunResult, TaskResult,
    cleanup::{finish, selectors},
    service_error,
};
use aws_sdk_iam::{
    Client,
    error::ProvideErrorMetadata,
    types::{AccessKeyMetadata, StatusType, User},
};
use aws_smithy_types::DateTime as AwsDate;
use chrono::{DateTime, SecondsFormat, Utc};
use serde_json::json;
use std::collections::BTreeSet;

fn date(date: &AwsDate) -> RunResult<DateTime<Utc>> {
    DateTime::from_timestamp(date.secs(), date.subsec_nanos())
        .ok_or_else(|| "invalid IAM date".into())
}

fn optional_date(value: Option<&AwsDate>) -> RunResult<Option<DateTime<Utc>>> {
    value.map(date).transpose()
}
fn iso(value: DateTime<Utc>) -> String {
    value.to_rfc3339_opts(
        if value.timestamp_subsec_micros() == 0 {
            SecondsFormat::Secs
        } else {
            SecondsFormat::Micros
        },
        false,
    )
}
fn days(now: DateTime<Utc>, then: DateTime<Utc>) -> i64 {
    (now - then).num_milliseconds().div_euclid(86_400_000)
}

fn threshold(call: &Invocation, key: &str, default: i64, minimum: i64) -> RunResult<i64> {
    match call.metadata.get(key) {
        None => Ok(default),
        Some(value) => value
            .as_i64()
            .filter(|number| *number >= minimum)
            .ok_or_else(|| {
                format!(
                    "{} metadata.{key} must be an integer greater than or equal to {minimum}",
                    call.task_name
                )
                .into()
            }),
    }
}

async fn users(client: &Client) -> RunResult<Vec<User>> {
    let mut pages = client.list_users().into_paginator().send();
    let mut users = Vec::new();
    while let Some(page) = pages.next().await {
        users.extend(
            page.map_err(|error| service_error("ListUsers", error))?
                .users()
                .iter()
                .cloned(),
        );
    }
    Ok(users)
}
async fn keys(client: &Client, user: &str) -> RunResult<Vec<AccessKeyMetadata>> {
    let mut pages = client
        .list_access_keys()
        .user_name(user)
        .into_paginator()
        .send();
    let mut keys = Vec::new();
    while let Some(page) = pages.next().await {
        keys.extend(
            page.map_err(|error| service_error("ListAccessKeys", error))?
                .access_key_metadata()
                .iter()
                .cloned(),
        );
    }
    Ok(keys)
}

pub(super) async fn roles(call: &Invocation, client: &Client) -> RunResult<TaskResult> {
    let selected = call
        .metadata
        .contains_key("roles")
        .then(|| selectors(call, "roles"))
        .transpose()?;
    let inactive = threshold(call, "inactive_days", 60, 1)?;
    let now = Utc::now();
    let mut rows = Vec::new();
    let mut pages = client.list_roles().into_paginator().send();
    while let Some(page) = pages.next().await {
        let page = page.map_err(|error| service_error("ListRoles", error))?;
        for listed in page.roles() {
            let name = listed.role_name();
            if selected
                .as_ref()
                .is_some_and(|names| !names.iter().any(|candidate| candidate == name))
            {
                continue;
            }
            anvil_task_contract::log(
                "DEBUG",
                format_args!("Reading last-use details for IAM role {name}"),
            );
            let response = client
                .get_role()
                .role_name(name)
                .send()
                .await
                .map_err(|error| service_error("GetRole", error))?;
            let role = response.role().ok_or("missing IAM role")?;
            let usage = role.role_last_used();
            let last = optional_date(usage.and_then(|usage| usage.last_used_date()))?;
            let age = last.map(|last| days(now, last));
            rows.push(json!({"role_name":name,"arn":role.arn(),"path":role.path(),"created":iso(date(role.create_date())?),"last_used_at":last.map(iso),"last_used_region":usage.and_then(|usage| usage.region()),"inactive_days":age,"inactive":age.map(|days| days>=inactive)}));
        }
    }
    Ok(finish(
        call,
        json!({"role_count":rows.len(),"inactive_days":inactive,"roles":rows}),
        vec![format!(
            "Found {} IAM role(s) in account {}",
            rows.len(),
            call.execution_target_id
        )],
        None,
    ))
}

pub(super) async fn user_inventory(call: &Invocation, client: &Client) -> RunResult<TaskResult> {
    let selected = call
        .metadata
        .contains_key("users")
        .then(|| selectors(call, "users"))
        .transpose()?;
    let inactive = threshold(call, "inactive_days", 60, 1)?;
    let now = Utc::now();
    let mut rows = Vec::new();
    for user in users(client).await? {
        let name = user.user_name();
        if selected
            .as_ref()
            .is_some_and(|names| !names.iter().any(|candidate| candidate == name))
        {
            continue;
        }
        let mut tags = Vec::new();
        let mut pages = client
            .list_user_tags()
            .user_name(name)
            .into_paginator()
            .send();
        while let Some(page) = pages.next().await {
            tags.extend(
                page.map_err(|error| service_error("ListUserTags", error))?
                    .tags()
                    .iter()
                    .map(|tag| json!({"key":tag.key(),"value":tag.value()})),
            );
        }
        let created = date(user.create_date())?;
        let last_login = optional_date(user.password_last_used())?;
        let profile = match client.get_login_profile().user_name(name).send().await {
            Ok(response) => Some(date(
                response
                    .login_profile()
                    .ok_or("missing IAM login profile")?
                    .create_date(),
            )?),
            Err(error)
                if error
                    .as_service_error()
                    .and_then(|service_error| service_error.code())
                    == Some("NoSuchEntity") =>
            {
                None
            }
            Err(error) => return Err(service_error("GetLoginProfile", error).into()),
        };
        let password_age = profile
            .map(|created| days(now, last_login.map_or(created, |login| login.max(created))));
        let mut access_keys = Vec::new();
        let mut latest = last_login;
        let mut active = false;
        for key in keys(client, name).await? {
            let id = key.access_key_id().ok_or("missing IAM access key ID")?;
            let status = key
                .status()
                .ok_or("missing IAM access key status")?
                .as_str();
            let created = date(
                key.create_date()
                    .ok_or("missing IAM access key creation date")?,
            )?;
            let response = client
                .get_access_key_last_used()
                .access_key_id(id)
                .send()
                .await
                .map_err(|error| service_error("GetAccessKeyLastUsed", error))?;
            let used = optional_date(
                response
                    .access_key_last_used()
                    .and_then(|usage| usage.last_used_date()),
            )?;
            latest = latest.max(used);
            active |= status == "Active";
            access_keys.push(json!({"access_key_id":id,"status":status,"created":iso(created),"last_used":used.map(iso),"age_days":days(now,created),"inactive_days":days(now,used.unwrap_or(created))}));
        }
        let age = days(now, latest.unwrap_or(created));
        rows.push(json!({"user_name":name,"arn":user.arn(),"created":iso(created),"tags":tags,"console_access":profile.is_some(),"password_last_used":last_login.map(iso),"password_inactive_days":password_age,"access_keys":access_keys,"last_used_at":latest.map(iso),"inactive_days":age,"inactive":age>=inactive,"no_console_or_active_keys":profile.is_none() && !active}));
    }
    Ok(finish(
        call,
        json!({"user_count":rows.len(),"inactive_days":inactive,"users":rows}),
        vec![format!(
            "Found {} IAM user(s) in account {}",
            rows.len(),
            call.execution_target_id
        )],
        None,
    ))
}

pub(super) async fn disable(call: &Invocation, client: &Client) -> RunResult<TaskResult> {
    let selected = call
        .metadata
        .contains_key("users")
        .then(|| selectors(call, "users"))
        .transpose()?;
    let min_age = threshold(call, "min_age_days", 120, 0)?;
    let delete = match call.metadata.get("delete") {
        None => false,
        Some(value) => value
            .as_bool()
            .ok_or("disable_old_access_key metadata.delete must be a boolean")?,
    };
    let operation = if delete { "delete" } else { "disable" };
    let available: BTreeSet<_> = users(client)
        .await?
        .into_iter()
        .map(|user| user.user_name().to_owned())
        .collect();
    let (names, missing): (Vec<_>, Vec<_>) = match selected {
        None => (available.into_iter().collect(), vec![]),
        Some(names) => names.into_iter().partition(|name| available.contains(name)),
    };
    let now = Utc::now();
    for name in &missing {
        anvil_task_contract::log(
            "WARNING",
            format_args!(
                "IAM user {name} does not exist in account {}",
                call.execution_target_id
            ),
        );
    }
    let mut changes = Vec::new();
    let mut actions = Vec::new();
    let mut failure = None;
    for name in names {
        let changed: RunResult<()> = async {
            for key in keys(client, &name).await? {
                let created = date(key.create_date().ok_or("missing IAM access key creation date")?)?;
                let age = days(now, created);
                let status = key.status().ok_or("missing IAM access key status")?.as_str();
                if age < min_age || !delete && status != "Active" { continue; }
                let id = key.access_key_id().ok_or("missing IAM access key ID")?;
                let message = if call.dry_run {
                    format!("(dry-run) Would {operation} IAM access key {id} for {name}")
                } else if delete {
                    client.delete_access_key().user_name(&name).access_key_id(id).send().await.map_err(|error| service_error("DeleteAccessKey", error))?;
                    format!("Deleted IAM access key {id} for {name}")
                } else {
                    client.update_access_key().user_name(&name).access_key_id(id).status(StatusType::Inactive).send().await.map_err(|error| service_error("UpdateAccessKey", error))?;
                    format!("Disabled IAM access key {id} for {name}")
                };
                changes.push(json!({"user_name":name,"access_key_id":id,"age_days":age,"previous_status":status}));
                anvil_task_contract::log("INFO", &message);
                actions.push(message);
            }
            Ok(())
        }.await;
        if let Err(error) = changed {
            failure = Some(format!(
                "Could not {operation} IAM access keys for {name}: {error}"
            ));
            break;
        }
    }
    Ok(finish(
        call,
        json!({"operation":operation,"min_age_days":min_age,"planned":call.dry_run,"keys":changes,"missing_users":missing}),
        actions,
        failure,
    ))
}
