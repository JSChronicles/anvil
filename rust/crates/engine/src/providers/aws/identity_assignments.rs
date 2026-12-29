//! Identity Center assignment inventory and unused permission set deprovisioning.
use super::{
    Invocation, RegionalSession, RunResult, TaskResult,
    cleanup::{finish, selectors},
    service_error,
    sso_policies::permission_sets,
};
use aws_sdk_identitystore::Client as Store;
use aws_sdk_ssoadmin::{
    Client,
    types::{InstanceMetadata, PrincipalType, TargetType},
};
use aws_sdk_sts::error::ProvideErrorMetadata;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet, HashMap},
    time::Duration,
};

fn option<'a>(call: &'a Invocation, key: &str) -> RunResult<Option<&'a str>> {
    match call.metadata.get(key).filter(|value| !value.is_null()) {
        None => Ok(None),
        Some(value) => value
            .as_str()
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .map(Some)
            .ok_or_else(|| {
                format!(
                    "{} expects metadata.{key} to be a non-empty string",
                    call.task_name
                )
                .into()
            }),
    }
}

async fn active(client: &Client) -> RunResult<Option<InstanceMetadata>> {
    let mut pages = client.list_instances().into_paginator().send();
    while let Some(page) = pages.next().await {
        if let Some(instance) = page
            .map_err(|error| service_error("ListInstances", error))?
            .instances()
            .iter()
            .find(|instance| {
                instance
                    .status()
                    .is_some_and(|status| status.as_str() == "ACTIVE")
            })
        {
            return Ok(Some(instance.clone()));
        }
    }
    Ok(None)
}

async fn provisioned(client: &Client, instance: &str, account: &str) -> RunResult<Vec<String>> {
    let mut sets = Vec::new();
    let mut pages = client
        .list_permission_sets_provisioned_to_account()
        .instance_arn(instance)
        .account_id(account)
        .into_paginator()
        .send();
    while let Some(page) = pages.next().await {
        sets.extend_from_slice(
            page.map_err(|error| service_error("ListPermissionSetsProvisionedToAccount", error))?
                .permission_sets(),
        );
    }
    Ok(sets)
}

async fn has_assignments(
    client: &Client,
    instance: &str,
    account: &str,
    arn: &str,
) -> RunResult<bool> {
    let mut pages = client
        .list_account_assignments()
        .instance_arn(instance)
        .account_id(account)
        .permission_set_arn(arn)
        .into_paginator()
        .send();
    while let Some(page) = pages.next().await {
        if !page
            .map_err(|error| service_error("ListAccountAssignments", error))?
            .account_assignments()
            .is_empty()
        {
            return Ok(true);
        }
    }
    Ok(false)
}

async fn principal_name(
    store: &Store,
    store_id: &str,
    kind: &str,
    id: &str,
) -> RunResult<Option<String>> {
    if kind == "GROUP" {
        match store
            .describe_group()
            .identity_store_id(store_id)
            .group_id(id)
            .send()
            .await
        {
            Ok(response) => Ok(response.display_name().map(str::to_owned)),
            Err(error)
                if error
                    .as_service_error()
                    .and_then(|service_error| service_error.code())
                    == Some("ResourceNotFoundException") =>
            {
                anvil_task_contract::log("WARNING", format_args!("{kind} {id} not found"));
                Ok(None)
            }
            Err(error) => Err(service_error("DescribeGroup", error).into()),
        }
    } else {
        match store
            .describe_user()
            .identity_store_id(store_id)
            .user_id(id)
            .send()
            .await
        {
            Ok(response) => Ok(Some(
                format!(
                    "{} ({})",
                    response.user_name().unwrap_or_default(),
                    response.display_name().unwrap_or_default()
                )
                .trim()
                .to_owned(),
            )),
            Err(error)
                if error
                    .as_service_error()
                    .and_then(|service_error| service_error.code())
                    == Some("ResourceNotFoundException") =>
            {
                anvil_task_contract::log("WARNING", format_args!("{kind} {id} not found"));
                Ok(None)
            }
            Err(error) => Err(service_error("DescribeUser", error).into()),
        }
    }
}

async fn inventory(
    call: &Invocation,
    session: &RegionalSession,
    client: &Client,
) -> RunResult<TaskResult> {
    let organization_name = option(call, "organization_name")?;
    let Some(instance) = active(client).await? else {
        return Ok(finish(
            call,
            json!({"sso_instance":null,"accounts":[],"errors":[]}),
            vec![format!(
                "No active IAM Identity Center instance for account {}",
                call.execution_target_id
            )],
            None,
        ));
    };
    let instance_arn = instance.instance_arn().ok_or("missing instance ARN")?;
    let store_id = instance
        .identity_store_id()
        .ok_or("missing identity store ID")?;
    let owner = instance
        .owner_account_id()
        .unwrap_or(&call.execution_target_id);
    let store = session.client(Store::new);
    let organizations = session.client(aws_sdk_organizations::Client::new);
    let mut accounts = Vec::new();
    let mut pages = organizations.list_accounts().into_paginator().send();
    while let Some(page) = pages.next().await {
        for account in page
            .map_err(|error| service_error("ListAccounts", error))?
            .accounts()
        {
            #[allow(deprecated)]
            let state = account
                .state()
                .map(|state| state.as_str())
                .or_else(|| account.status().map(|status| status.as_str()));
            if state == Some("ACTIVE") {
                accounts.push((
                    account.id().ok_or("missing account ID")?.to_owned(),
                    account.name().ok_or("missing account name")?.to_owned(),
                ));
            }
        }
    }
    let owner_name = accounts
        .iter()
        .find(|(id, _)| id == owner)
        .map(|(_, name)| name.clone());
    let mut set_names = BTreeMap::new();
    for arn in permission_sets(client, instance_arn).await? {
        let response = client
            .describe_permission_set()
            .instance_arn(instance_arn)
            .permission_set_arn(&arn)
            .send()
            .await
            .map_err(|error| service_error("DescribePermissionSet", error))?;
        let name = response
            .permission_set()
            .and_then(|permission_set| permission_set.name())
            .unwrap_or(&arn)
            .to_owned();
        set_names.insert(arn, name);
    }
    let mut cache = HashMap::new();
    let mut result_accounts = Vec::new();
    let mut errors = Vec::new();
    for (account, name) in accounts {
        let collected: RunResult<Vec<Value>> = async {
            let mut sets = Vec::new();
            for arn in provisioned(client, instance_arn, &account).await? {
                let mut groups = BTreeSet::new();
                let mut users = BTreeSet::new();
                let mut pages = client
                    .list_account_assignments()
                    .instance_arn(instance_arn)
                    .account_id(&account)
                    .permission_set_arn(&arn)
                    .into_paginator()
                    .send();
                while let Some(page) = pages.next().await {
                    for assignment in page
                        .map_err(|error| service_error("ListAccountAssignments", error))?
                        .account_assignments()
                    {
                        let Some(kind) = assignment
                            .principal_type()
                            .map(|kind| kind.as_str())
                            .filter(|kind| matches!(*kind, "USER" | "GROUP"))
                        else {
                            continue;
                        };
                        let id = assignment.principal_id().ok_or("missing principal ID")?;
                        let key = (kind.to_owned(), id.to_owned());
                        if !cache.contains_key(&key) {
                            cache.insert(
                                key.clone(),
                                principal_name(&store, store_id, kind, id).await?,
                            );
                        }
                        if let Some(label) = cache
                            .get(&key)
                            .and_then(Option::as_ref)
                            .filter(|label| !label.is_empty())
                        {
                            if kind == "GROUP" {
                                groups.insert(label.clone());
                            } else {
                                users.insert(label.clone());
                            }
                        }
                    }
                }
                sets.push(json!({
                    "permission_set":set_names.get(&arn).unwrap_or(&arn), "arn":arn,
                    "assigned_to_groups":groups, "assigned_to_users":users
                }));
            }
            sets.sort_by(|left, right| {
                left["permission_set"]
                    .as_str()
                    .cmp(&right["permission_set"].as_str())
            });
            Ok(sets)
        }
        .await;
        match collected {
            Ok(sets) => result_accounts
                .push(json!({"account_id":account,"account_name":name,"permission_sets":sets})),
            Err(error) => {
                anvil_task_contract::log(
                    "ERROR",
                    format_args!("Identity Center assignments failed for account {account}"),
                );
                errors.push(json!({"account_name":name,"service":format!("account {account}"),"error":format!("ClientError: {error}")}))
            }
        }
    }
    result_accounts.sort_by_key(|account| {
        account["account_name"]
            .as_str()
            .unwrap_or_default()
            .to_lowercase()
    });
    Ok(finish(
        call,
        json!({"organization_name":organization_name,"sso_instance":{"arn":instance_arn,"identity_store_id":store_id,"owner_account_id":owner,"owner_account_name":owner_name},"accounts":result_accounts,"errors":errors}),
        vec![format!(
            "Listed Identity Center assignments for {} account(s) ({} error(s))",
            result_accounts.len(),
            errors.len()
        )],
        None,
    ))
}

async fn wait_assignment(
    client: &Client,
    instance: &str,
    request: &str,
    creation: bool,
) -> RunResult<()> {
    let operation = if creation { "creation" } else { "deletion" };
    for attempt in 0..60 {
        let (status, reason) = if creation {
            let response = client
                .describe_account_assignment_creation_status()
                .instance_arn(instance)
                .account_assignment_creation_request_id(request)
                .send()
                .await
                .map_err(|error| service_error("DescribeAccountAssignmentCreationStatus", error))?;
            let status = response
                .account_assignment_creation_status()
                .ok_or("missing creation status")?;
            (
                status.status().map(|status| status.as_str().to_owned()),
                status.failure_reason().map(str::to_owned),
            )
        } else {
            let response = client
                .describe_account_assignment_deletion_status()
                .instance_arn(instance)
                .account_assignment_deletion_request_id(request)
                .send()
                .await
                .map_err(|error| service_error("DescribeAccountAssignmentDeletionStatus", error))?;
            let status = response
                .account_assignment_deletion_status()
                .ok_or("missing deletion status")?;
            (
                status.status().map(|status| status.as_str().to_owned()),
                status.failure_reason().map(str::to_owned),
            )
        };
        match status.as_deref() {
            Some("SUCCEEDED") => return Ok(()),
            Some("FAILED") => {
                return Err(format!(
                    "{operation} request {request} failed: {}",
                    reason.as_deref().unwrap_or("No failure reason returned")
                )
                .into());
            }
            _ => (),
        }
        if attempt < 59 {
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
    }
    Err(format!("Timed out waiting for {operation} request {request}").into())
}

async fn remove(call: &Invocation, client: &Client) -> RunResult<TaskResult> {
    let accounts = selectors(call, "accounts")?;
    if accounts
        .iter()
        .any(|account| !super::is_account_id(account))
    {
        return Err("remove_unused_assigned_permission_set metadata.accounts must contain 12-digit AWS account IDs".into());
    }
    let principal_id = option(call, "temporary_principal_id")?;
    let principal_type = option(call, "temporary_principal_type")?;
    if (principal_type.is_some() || !call.dry_run)
        && !matches!(principal_type, Some("GROUP" | "USER"))
    {
        return Err("temporary_principal_type must be GROUP or USER".into());
    }
    if !call.dry_run && principal_id.is_none() {
        return Err("temporary_principal_id is required for live runs".into());
    }
    let instance=active(client).await?.filter(|instance|instance.owner_account_id()==Some(call.execution_target_id.as_str())).ok_or("remove_unused_assigned_permission_set requires the active Identity Center instance owner")?;
    let instance = instance.instance_arn().ok_or("missing instance ARN")?;
    let mut candidates = Vec::new();
    for account in accounts {
        for arn in provisioned(client, instance, &account).await? {
            if !has_assignments(client, instance, &account, &arn).await? {
                candidates.push(json!({"account_id":account,"permission_set_arn":arn}));
            }
        }
    }
    let mut removed = Vec::new();
    let mut skipped = Vec::new();
    let mut actions = Vec::new();
    let mut recovery = None;
    let mut failure = None;
    for candidate in &candidates {
        let account = candidate["account_id"]
            .as_str()
            .ok_or("missing candidate account")?;
        let arn = candidate["permission_set_arn"]
            .as_str()
            .ok_or("missing candidate ARN")?;
        let label = format!("{arn} in account {account}");
        if call.dry_run {
            actions.push(format!(
                "(dry-run) Would deprovision {label} via a temporary assignment"
            ));
            continue;
        }
        let principal_id = principal_id.ok_or("missing temporary principal ID")?;
        let kind = PrincipalType::from(principal_type.ok_or("missing temporary principal type")?);
        let mut assignment = json!({"InstanceArn":instance,"TargetId":account,"TargetType":"AWS_ACCOUNT","PermissionSetArn":arn,"PrincipalId":principal_id,"PrincipalType":kind.as_str()});
        let changed: RunResult<bool> = async {
            if has_assignments(client, instance, account, arn).await? {
                return Ok(false);
            }
            let creation = client
                .create_account_assignment()
                .instance_arn(instance)
                .target_id(account)
                .target_type(TargetType::AwsAccount)
                .permission_set_arn(arn)
                .principal_id(principal_id)
                .principal_type(kind.clone())
                .send()
                .await
                .map_err(|error| service_error("CreateAccountAssignment", error))?;
            let id = creation
                .account_assignment_creation_status()
                .and_then(|assignment| assignment.request_id())
                .ok_or("missing creation request ID")?;
            assignment["creation_request_id"] = json!(id);
            wait_assignment(client, instance, id, true).await?;
            actions.push(format!("Created temporary assignment for {label}"));
            let deletion = client
                .delete_account_assignment()
                .instance_arn(instance)
                .target_id(account)
                .target_type(TargetType::AwsAccount)
                .permission_set_arn(arn)
                .principal_id(principal_id)
                .principal_type(kind)
                .send()
                .await
                .map_err(|error| service_error("DeleteAccountAssignment", error))?;
            let id = deletion
                .account_assignment_deletion_status()
                .and_then(|assignment| assignment.request_id())
                .ok_or("missing deletion request ID")?;
            assignment["deletion_request_id"] = json!(id);
            wait_assignment(client, instance, id, false).await?;
            Ok(true)
        }
        .await;
        match changed {
            Ok(true) => {
                removed.push(candidate.clone());
                actions.push(format!("Removed temporary assignment for {label}"));
            }
            Ok(false) => {
                anvil_task_contract::log(
                    "INFO",
                    format_args!("Skipping {label} because it gained an assignment"),
                );
                skipped.push(candidate.clone())
            }
            Err(error) => {
                recovery = Some(assignment);
                failure = Some(format!(
                    "Could not deprovision {label}: {error}. Check the temporary assignment before retrying."
                ));
                break;
            }
        }
    }
    let mut result = json!({"instance_arn":instance,"planned":call.dry_run,"candidates":candidates,"removed":removed,"skipped":skipped});
    if let Some(assignment) = recovery {
        result["assignment_to_check"] = assignment;
    }
    Ok(finish(call, result, actions, failure))
}

pub(super) async fn list(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    inventory(call, session, &session.client(Client::new)).await
}
pub(super) async fn cleanup(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let region = option(call, "identity_center_region")?.unwrap_or(&call.region);
    remove(call, &session.client_in(region, Client::new)).await
}
