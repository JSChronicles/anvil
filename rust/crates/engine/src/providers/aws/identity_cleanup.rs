use super::{
    Invocation, RegionalSession, RunResult, TaskResult,
    cleanup::{finish, selectors},
    service_error,
    sso_policies::permission_sets,
};
use aws_sdk_identitystore::Client as Store;
use aws_sdk_ssoadmin::{
    Client,
    types::{PrincipalType, TargetType},
};
use futures_util::{StreamExt, TryStreamExt, stream};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    time::Duration,
};

struct Center<'a> {
    admin: Client,
    store: Store,
    region: &'a str,
    instance: &'a str,
    id: &'a str,
}

fn user_filters(call: &Invocation) -> RunResult<(Option<Vec<String>>, Option<String>)> {
    let names = call
        .metadata
        .get("users")
        .filter(|value| !value.is_null())
        .map(|_| selectors(call, "users"))
        .transpose()?;
    let invalid_status =
        "remove_idc_user expects metadata.status to be true, false, 'ENABLED', or 'DISABLED'";
    let status = match call.metadata.get("status") {
        None | Some(Value::Null) => None,
        Some(Value::Bool(value)) => Some(if *value { "ENABLED" } else { "DISABLED" }.to_owned()),
        Some(value) => Some(
            value
                .as_str()
                .map(|text| text.trim().to_ascii_uppercase())
                .filter(|status| matches!(status.as_str(), "ENABLED" | "DISABLED"))
                .ok_or(invalid_status)?,
        ),
    };
    if names.is_none() && status.is_none() {
        return Err("remove_idc_user requires metadata.users, metadata.status, or both".into());
    }
    Ok((names, status))
}

async fn users(
    call: &Invocation,
    center: &Center<'_>,
    names: Option<Vec<String>>,
    status: Option<String>,
) -> RunResult<TaskResult> {
    let mut pages = center
        .store
        .list_users()
        .identity_store_id(center.id)
        .into_paginator()
        .send();
    let mut seen = BTreeSet::new();
    let mut targets = Vec::new();
    let mut count = 0;
    while let Some(page) = pages.next().await {
        for user in page?.users() {
            count += 1;
            let emails: Vec<_> = user
                .emails()
                .iter()
                .filter_map(|email| email.value().filter(|address| !address.is_empty()))
                .collect();
            let values: BTreeSet<_> = emails
                .iter()
                .copied()
                .chain(user.user_name())
                .chain([user.user_id()])
                .map(str::to_lowercase)
                .collect();
            seen.extend(values.iter().cloned());
            let state = user.user_status().map(|status| status.as_str());
            if names.as_ref().is_some_and(|list| {
                !list
                    .iter()
                    .any(|candidate| values.contains(&candidate.to_lowercase()))
            }) || status
                .as_ref()
                .is_some_and(|requested_status| Some(requested_status.as_str()) != state)
            {
                continue;
            }
            targets.push(json!({
                "UserId": user.user_id(),
                "UserName": user.user_name(),
                "Emails": emails,
                "UserType": user.user_type(),
                "UserStatus": state
            }));
        }
    }
    let unmatched: Vec<_> = names
        .unwrap_or_default()
        .into_iter()
        .filter(|username| !seen.contains(&username.to_lowercase()))
        .collect();
    let mut failed = vec![];
    let mut actions = vec![];
    let mut requests = stream::iter(targets.iter())
        .map(|user| async move {
            let id = user["UserId"].as_str().unwrap();
            anvil_task_contract::log(
                "DEBUG",
                format_args!("Identity Center user found: {} ({id})", user["UserName"]),
            );
            if !call.dry_run
                && let Err(error) = center
                    .store
                    .delete_user()
                    .identity_store_id(center.id)
                    .user_id(id)
                    .send()
                    .await
            {
                let mut row = user.clone();
                row["error"] = json!(service_error("DeleteUser", error));
                return Err(row);
            }
            let verb = if call.dry_run {
                "(dry-run) Would remove"
            } else {
                "Removed"
            };
            let name = user["UserName"].as_str().unwrap_or("None");
            Ok(format!("{verb} Identity Center user '{name}' ({id})"))
        })
        .buffered(3);
    while let Some(row) = requests.next().await {
        match row {
            Ok(message) => {
                anvil_task_contract::log("INFO", &message);
                actions.push(message)
            }
            Err(row) => {
                anvil_task_contract::log(
                    "WARNING",
                    format_args!("Failed to remove disabled user {}", row["UserId"]),
                );
                failed.push(row)
            }
        }
    }
    let error = (!failed.is_empty()).then(|| {
        format!(
            "remove_idc_user failed to remove {} of {} targeted user(s)",
            failed.len(),
            targets.len()
        )
    });
    Ok(finish(
        call,
        json!({"identity_center_region":center.region,"status":status,"user_count":count,"targeted_count":targets.len(),
 "planned_count":if call.dry_run{targets.len()}else{0},"removed_count":if call.dry_run{0}else{actions.len()},
 "failed_count":failed.len(),"unmatched_users":unmatched,"failed_users":failed,"targeted_users":targets}),
        actions,
        error,
    ))
}

async fn assignments(
    center: &Center<'_>,
    accounts: &BTreeMap<String, String>,
    arn: String,
) -> RunResult<Vec<Value>> {
    let details = center
        .admin
        .describe_permission_set()
        .instance_arn(center.instance)
        .permission_set_arn(&arn)
        .send()
        .await;
    let name = match &details {
        Ok(reply) => reply
            .permission_set()
            .and_then(|permission_set| permission_set.name())
            .unwrap_or(&arn),
        Err(error) if error.as_service_error().is_some() => {
            anvil_task_contract::log(
                "WARNING",
                format_args!("Could not describe permission set '{arn}'"),
            );
            &arn
        }
        Err(error) => return Err(error.to_string().into()),
    };
    let mut rows = Vec::new();
    let mut pages = center
        .admin
        .list_accounts_for_provisioned_permission_set()
        .instance_arn(center.instance)
        .permission_set_arn(&arn)
        .into_paginator()
        .send();
    while let Some(page) = pages.next().await {
        for account in page?.account_ids() {
            let mut links = center
                .admin
                .list_account_assignments()
                .instance_arn(center.instance)
                .permission_set_arn(&arn)
                .account_id(account)
                .into_paginator()
                .send();
            while let Some(page) = links.next().await {
                for link in page?.account_assignments() {
                    if link.principal_type() == Some(&PrincipalType::Group) {
                        let group = link.principal_id().ok_or("Missing assignment group ID")?;
                        rows.push(json!({
                            "PermissionSetArn": arn,
                            "PermissionSetName": name,
                            "AccountId": account,
                            "AccountName": accounts.get(account).unwrap_or(account),
                            "GroupId": group
                        }));
                    }
                }
            }
        }
    }
    Ok(rows)
}

async fn delete_assignment(center: &Center<'_>, row: &Value) -> RunResult<()> {
    let reply = center
        .admin
        .delete_account_assignment()
        .instance_arn(center.instance)
        .target_type(TargetType::AwsAccount)
        .target_id(row["AccountId"].as_str().ok_or("Missing account ID")?)
        .principal_type(PrincipalType::Group)
        .principal_id(row["GroupId"].as_str().ok_or("Missing group ID")?)
        .permission_set_arn(
            row["PermissionSetArn"]
                .as_str()
                .ok_or("Missing permission set ARN")?,
        )
        .send()
        .await
        .map_err(|error| service_error("DeleteAccountAssignment", error))?;
    let mut current = reply.account_assignment_deletion_status;
    let mut request = None;
    for _ in 0..60 {
        let status = current
            .as_ref()
            .ok_or("AWS returned an invalid account-assignment deletion status")?;
        request = status.request_id().map(str::to_owned).or(request);
        match status.status().map(|status| status.as_str()) {
            Some("SUCCEEDED") => return Ok(()),
            Some("FAILED") => {
                let reason = status.failure_reason().unwrap_or("unknown failure");
                return Err(format!("AWS account-assignment deletion failed: {reason}").into());
            }
            Some("IN_PROGRESS") if request.is_some() => (),
            _ => return Err(
                "AWS account-assignment deletion returned neither a terminal status nor a request ID".into()
            ),
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
        current = center
            .admin
            .describe_account_assignment_deletion_status()
            .instance_arn(center.instance)
            .set_account_assignment_deletion_request_id(request.clone())
            .send()
            .await
            .map_err(|error| service_error("DescribeAccountAssignmentDeletionStatus", error))?
            .account_assignment_deletion_status;
    }
    Err("AWS account-assignment deletion did not finish after 60 status checks".into())
}

async fn groups(
    call: &Invocation,
    session: &RegionalSession,
    center: &Center<'_>,
) -> RunResult<TaskResult> {
    let mut accounts = BTreeMap::new();
    let mut pages = session
        .client(aws_sdk_organizations::Client::new)
        .list_accounts()
        .into_paginator()
        .send();
    while let Some(page) = pages.next().await {
        for account in page?.accounts() {
            let id = account.id().ok_or("Missing account ID")?;
            accounts.insert(id.to_owned(), account.name().unwrap_or(id).to_owned());
        }
    }
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Scanning Identity Center instance '{}' in owner account '{}'",
            center.instance, call.execution_target_id
        ),
    );
    let sets = permission_sets(&center.admin, center.instance).await?;
    let batches: Vec<_> = stream::iter(sets)
        .map(|arn| assignments(center, &accounts, arn))
        .buffered(5)
        .try_collect()
        .await?;
    let rows: Vec<_> = batches.into_iter().flatten().collect();
    // No deletion until every lookup succeeded or explicitly reported a missing group.
    let ids: BTreeSet<_> = rows
        .iter()
        .filter_map(|row| row["GroupId"].as_str())
        .collect();
    let missing_ids: BTreeSet<_> = stream::iter(ids)
        .map(|id| async move {
            match center
                .store
                .describe_group()
                .identity_store_id(center.id)
                .group_id(id)
                .send()
                .await
            {
                Ok(_) => Ok(None),
                Err(error)
                    if error.as_service_error().is_some_and(|service_error| {
                        service_error.is_resource_not_found_exception()
                    }) =>
                {
                    Ok(Some(id))
                }
                Err(error) => Err(service_error("DescribeGroup", error)),
            }
        })
        .buffer_unordered(5)
        .try_filter_map(|result| async move { Ok(result) })
        .try_collect()
        .await?;
    let missing: Vec<_> = rows
        .iter()
        .filter(|row| {
            row["GroupId"]
                .as_str()
                .is_some_and(|id| missing_ids.contains(id))
        })
        .collect();
    let mut failed = vec![];
    for row in &missing {
        anvil_task_contract::log(
            "WARNING",
            format_args!(
                "Missing group {} for permission set {}",
                row["GroupId"], row["PermissionSetArn"]
            ),
        );
        if call.dry_run {
            anvil_task_contract::log(
                "INFO",
                format_args!(
                    "(dry-run) Would remove GROUP {} from account {}",
                    row["GroupId"], row["AccountId"]
                ),
            );
        }
    }
    if !call.dry_run {
        let mut requests = stream::iter(missing.iter().copied())
            .map(|row| async move { (row, delete_assignment(center, row).await) })
            .buffered(5);
        while let Some((row, result)) = requests.next().await {
            if let Err(error) = result {
                let mut entry = row.clone();
                entry["Error"] = json!(error.to_string());
                anvil_task_contract::log(
                    "WARNING",
                    format_args!(
                        "Failed to remove GROUP {} from account {}",
                        row["GroupId"], row["AccountId"]
                    ),
                );
                failed.push(entry);
            } else {
                anvil_task_contract::log(
                    "INFO",
                    format_args!(
                        "Removed GROUP {} from account {}",
                        row["GroupId"], row["AccountId"]
                    ),
                );
            }
        }
    }
    let count = missing.len();
    let removed = if call.dry_run {
        0
    } else {
        count - failed.len()
    };
    let action = if call.dry_run {
        format!("(dry-run) Would remove {count} missing group assignment(s)")
    } else {
        format!("Removed {removed} missing group assignment(s)")
    };
    let error = (!failed.is_empty()).then(|| {
        format!(
            "remove_missing_group_assignments failed to remove {} of {count} assignment(s)",
            failed.len()
        )
    });
    Ok(finish(
        call,
        json!({"identity_center_region":center.region,"missing_count":count,"planned_count":if call.dry_run{count}else{0},
 "removed_count":removed,"failed_count":failed.len(),"missing":missing,"failed":failed}),
        vec![action],
        error,
    ))
}

pub(super) async fn run(
    call: &Invocation,
    session: &RegionalSession,
    remove_users: bool,
) -> RunResult<TaskResult> {
    let region = match call
        .metadata
        .get("identity_center_region")
        .filter(|value| !value.is_null())
    {
        Some(region_value) => region_value
            .as_str()
            .ok_or("metadata.identity_center_region must be a string")?,
        None => &call.region,
    };
    anvil_task_contract::log(
        "INFO",
        format_args!("Using Identity Center region '{region}'"),
    );
    let filters = remove_users.then(|| user_filters(call)).transpose()?;
    let admin = session.client_in(region, Client::new);
    let reply = admin.list_instances().send().await?;
    let instance = reply
        .instances()
        .iter()
        .find(|instance| {
            instance
                .status()
                .is_some_and(|status| status.as_str() == "ACTIVE")
        })
        .ok_or_else(|| {
            if filters.is_some() {
                "No active IAM Identity Center (SSO) instance found".to_owned()
            } else {
                format!("No active Identity Center instance found in region '{region}'")
            }
        })?;
    if instance
        .owner_account_id()
        .ok_or("Missing owner account ID")?
        != call.execution_target_id
    {
        anvil_task_contract::log(
            "INFO",
            format_args!(
                "Skipping account '{}' because it is not the Identity Center owner",
                call.execution_target_id
            ),
        );
        return Ok(TaskResult::success(call, json!({"skipped": true})));
    }
    let center = Center {
        admin,
        store: session.client_in(region, Store::new),
        region,
        instance: instance.instance_arn().ok_or("Missing instance ARN")?,
        id: instance
            .identity_store_id()
            .ok_or("Missing identity store ID")?,
    };
    match filters {
        Some((names, status)) => users(call, &center, names, status).await,
        None => groups(call, session, &center).await,
    }
}
