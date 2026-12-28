use super::{
    Invocation, RegionalSession, RunResult, TaskResult,
    cleanup::{finish, selectors},
    service_error,
};
use aws_sdk_iam::{Client, error::ProvideErrorMetadata};
use serde_json::json;

// Finish listing before changing the collection. A disappearing principal can
// make an optional resource list return NoSuchEntity.
macro_rules! resources {
    ($operation:literal, $request:expr, $field:ident, $item:ident => $key:expr) => {{
        let mut pages = $request.into_paginator().send();
        let mut keys = Vec::<String>::new();
        while let Some(page) = pages.next().await {
            match page {
                Err(error)
                    if error
                        .as_service_error()
                        .and_then(|service_error| service_error.code())
                        == Some("NoSuchEntity") =>
                {
                    keys.clear();
                    break;
                }
                Err(error) => return Err(service_error($operation, error).into()),
                Ok(page) => {
                    for $item in page.$field() {
                        keys.push(($key).to_owned());
                    }
                }
            }
        }
        keys
    }};
}

async fn role(client: &Client, name: &str, dry: bool) -> RunResult<Option<usize>> {
    match client.get_role().role_name(name).send().await {
        Err(error)
            if error
                .as_service_error()
                .and_then(|service_error| service_error.code())
                == Some("NoSuchEntity") =>
        {
            return Ok(None);
        }
        other => {
            other.map_err(|error| service_error("GetRole", error))?;
        }
    }
    let mut count = 0;
    for profile in resources!(
        "ListInstanceProfilesForRole",
        client.list_instance_profiles_for_role().role_name(name),
        instance_profiles,
        profile => profile.instance_profile_name()
    ) {
        count += 1;
        if !dry {
            client
                .remove_role_from_instance_profile()
                .role_name(name)
                .instance_profile_name(&profile)
                .send()
                .await
                .map_err(|error| service_error("RemoveRoleFromInstanceProfile", error))?;
            anvil_task_contract::log(
                "DEBUG",
                format_args!("Removed role from instance profile: {profile}"),
            );
        } else {
            anvil_task_contract::log(
                "DEBUG",
                format_args!("(dry-run) Would remove role from instance profile: {profile}"),
            );
        }
    }
    for arn in resources!(
        "ListAttachedRolePolicies",
        client.list_attached_role_policies().role_name(name),
        attached_policies,
        policy => policy.policy_arn().ok_or("Missing policy ARN")?
    ) {
        count += 1;
        if !dry {
            client
                .detach_role_policy()
                .role_name(name)
                .policy_arn(&arn)
                .send()
                .await
                .map_err(|error| service_error("DetachRolePolicy", error))?;
            anvil_task_contract::log("DEBUG", format_args!("Detached policy: {arn}"));
        } else {
            anvil_task_contract::log(
                "DEBUG",
                format_args!("(dry-run) Would detach policy: {arn}"),
            );
        }
    }
    for policy in resources!(
        "ListRolePolicies",
        client.list_role_policies().role_name(name),
        policy_names,
        policy_name => policy_name
    ) {
        count += 1;
        if !dry {
            client
                .delete_role_policy()
                .role_name(name)
                .policy_name(&policy)
                .send()
                .await
                .map_err(|error| service_error("DeleteRolePolicy", error))?;
            anvil_task_contract::log("DEBUG", format_args!("Deleted inline policy: {policy}"));
        } else {
            anvil_task_contract::log(
                "DEBUG",
                format_args!("(dry-run) Would delete inline policy: {policy}"),
            );
        }
    }
    let tags = resources!(
        "ListRoleTags",
        client.list_role_tags().role_name(name),
        tags,
        tag => tag.key()
    );
    count += tags.len();
    if dry && !tags.is_empty() {
        anvil_task_contract::log(
            "DEBUG",
            format_args!("(dry-run) Would remove tags: {tags:?}"),
        );
    }
    if !dry && !tags.is_empty() {
        client
            .untag_role()
            .role_name(name)
            .set_tag_keys(Some(tags))
            .send()
            .await
            .map_err(|error| service_error("UntagRole", error))?;
        anvil_task_contract::log("DEBUG", format_args!("Removed tags from {name}"));
    }
    match client.get_role().role_name(name).send().await {
        Err(error)
            if error
                .as_service_error()
                .and_then(|service_error| service_error.code())
                == Some("NoSuchEntity") => {}
        other => {
            if other
                .map_err(|error| service_error("GetRole", error))?
                .role()
                .and_then(|role| role.permissions_boundary())
                .is_some()
            {
                count += 1;
                if !dry {
                    client
                        .delete_role_permissions_boundary()
                        .role_name(name)
                        .send()
                        .await
                        .map_err(|error| service_error("DeleteRolePermissionsBoundary", error))?;
                    anvil_task_contract::log("DEBUG", "Deleted permissions boundary");
                } else {
                    anvil_task_contract::log(
                        "DEBUG",
                        "(dry-run) Would delete permissions boundary",
                    );
                }
            }
        }
    }
    if !dry {
        client
            .delete_role()
            .role_name(name)
            .send()
            .await
            .map_err(|error| service_error("DeleteRole", error))?;
    }
    Ok(Some(count))
}

async fn user(client: &Client, name: &str, dry: bool) -> RunResult<Option<usize>> {
    match client.get_user().user_name(name).send().await {
        Err(error)
            if error
                .as_service_error()
                .and_then(|service_error| service_error.code())
                == Some("NoSuchEntity") =>
        {
            return Ok(None);
        }
        other => {
            other.map_err(|error| service_error("GetUser", error))?;
        }
    }
    let mut count = 0;
    for id in resources!(
        "ListGroupsForUser",
        client.list_groups_for_user().user_name(name),
        groups,
        item => item.group_name()
    ) {
        count += 1;
        if !dry {
            client
                .remove_user_from_group()
                .user_name(name)
                .group_name(&id)
                .send()
                .await
                .map_err(|error| service_error("RemoveUserFromGroup", error))?;
            anvil_task_contract::log("DEBUG", format_args!("Removed user from group: {id}"));
        } else {
            anvil_task_contract::log(
                "DEBUG",
                format_args!("(dry-run) Would remove user from group: {id}"),
            );
        }
    }
    for id in resources!(
        "ListAccessKeys",
        client.list_access_keys().user_name(name),
        access_key_metadata,
        item => item.access_key_id().ok_or("Missing access key ID")?
    ) {
        count += 1;
        if !dry {
            client
                .delete_access_key()
                .user_name(name)
                .access_key_id(&id)
                .send()
                .await
                .map_err(|error| service_error("DeleteAccessKey", error))?;
            anvil_task_contract::log("DEBUG", format_args!("Deleted access key: {id}"));
        } else {
            anvil_task_contract::log(
                "DEBUG",
                format_args!("(dry-run) Would delete access key: {id}"),
            );
        }
    }
    for id in resources!(
        "ListMFADevices",
        client.list_mfa_devices().user_name(name),
        mfa_devices,
        item => item.serial_number()
    ) {
        count += 1;
        if !dry {
            client
                .deactivate_mfa_device()
                .user_name(name)
                .serial_number(&id)
                .send()
                .await
                .map_err(|error| service_error("DeactivateMFADevice", error))?;
            if id.starts_with("arn:aws:iam") {
                client
                    .delete_virtual_mfa_device()
                    .serial_number(&id)
                    .send()
                    .await
                    .map_err(|error| service_error("DeleteVirtualMFADevice", error))?;
            }
            anvil_task_contract::log("DEBUG", format_args!("Deactivated MFA device: {id}"));
        } else {
            anvil_task_contract::log(
                "DEBUG",
                format_args!("(dry-run) Would deactivate MFA device: {id}"),
            );
        }
    }
    for id in resources!(
        "ListSSHPublicKeys",
        client.list_ssh_public_keys().user_name(name),
        ssh_public_keys,
        item => item.ssh_public_key_id()
    ) {
        count += 1;
        if !dry {
            client
                .delete_ssh_public_key()
                .user_name(name)
                .ssh_public_key_id(&id)
                .send()
                .await
                .map_err(|error| service_error("DeleteSSHPublicKey", error))?;
            anvil_task_contract::log("DEBUG", format_args!("Deleted SSH key: {id}"));
        } else {
            anvil_task_contract::log(
                "DEBUG",
                format_args!("(dry-run) Would delete SSH key: {id}"),
            );
        }
    }
    let credentials = match client
        .list_service_specific_credentials()
        .user_name(name)
        .send()
        .await
    {
        Ok(reply) => reply.service_specific_credentials.unwrap_or_default(),
        Err(error)
            if error
                .as_service_error()
                .and_then(|service_error| service_error.code())
                == Some("NoSuchEntity") =>
        {
            Vec::new()
        }
        Err(error) => return Err(service_error("ListServiceSpecificCredentials", error).into()),
    };
    for id in credentials
        .iter()
        .map(|credential| credential.service_specific_credential_id())
    {
        count += 1;
        if !dry {
            client
                .delete_service_specific_credential()
                .user_name(name)
                .service_specific_credential_id(id)
                .send()
                .await
                .map_err(|error| service_error("DeleteServiceSpecificCredential", error))?;
            anvil_task_contract::log("DEBUG", format_args!("Deleted service credential: {id}"));
        } else {
            anvil_task_contract::log(
                "DEBUG",
                format_args!("(dry-run) Would delete service credential: {id}"),
            );
        }
    }
    for id in resources!(
        "ListSigningCertificates",
        client.list_signing_certificates().user_name(name),
        certificates,
        item => item.certificate_id()
    ) {
        count += 1;
        if !dry {
            client
                .delete_signing_certificate()
                .user_name(name)
                .certificate_id(&id)
                .send()
                .await
                .map_err(|error| service_error("DeleteSigningCertificate", error))?;
            anvil_task_contract::log("DEBUG", format_args!("Deleted certificate: {id}"));
        } else {
            anvil_task_contract::log(
                "DEBUG",
                format_args!("(dry-run) Would delete certificate: {id}"),
            );
        }
    }
    for id in resources!(
        "ListAttachedUserPolicies",
        client.list_attached_user_policies().user_name(name),
        attached_policies,
        item => item.policy_arn().ok_or("Missing policy ARN")?
    ) {
        count += 1;
        if !dry {
            client
                .detach_user_policy()
                .user_name(name)
                .policy_arn(&id)
                .send()
                .await
                .map_err(|error| service_error("DetachUserPolicy", error))?;
            anvil_task_contract::log("DEBUG", format_args!("Detached policy: {id}"));
        } else {
            anvil_task_contract::log("DEBUG", format_args!("(dry-run) Would detach policy: {id}"));
        }
    }
    for id in resources!(
        "ListUserPolicies",
        client.list_user_policies().user_name(name),
        policy_names,
        item => item
    ) {
        count += 1;
        if !dry {
            client
                .delete_user_policy()
                .user_name(name)
                .policy_name(&id)
                .send()
                .await
                .map_err(|error| service_error("DeleteUserPolicy", error))?;
            anvil_task_contract::log("DEBUG", format_args!("Deleted inline policy: {id}"));
        } else {
            anvil_task_contract::log(
                "DEBUG",
                format_args!("(dry-run) Would delete inline policy: {id}"),
            );
        }
    }
    let tags = resources!(
        "ListUserTags",
        client.list_user_tags().user_name(name),
        tags,
        tag => tag.key()
    );
    count += tags.len();
    if dry && !tags.is_empty() {
        anvil_task_contract::log(
            "DEBUG",
            format_args!("(dry-run) Would remove tags: {tags:?}"),
        );
    }
    if !dry && !tags.is_empty() {
        client
            .untag_user()
            .user_name(name)
            .set_tag_keys(Some(tags))
            .send()
            .await
            .map_err(|error| service_error("UntagUser", error))?;
        anvil_task_contract::log("DEBUG", format_args!("Removed tags from {name}"));
    }
    match client.get_login_profile().user_name(name).send().await {
        Err(error)
            if error
                .as_service_error()
                .and_then(|service_error| service_error.code())
                == Some("NoSuchEntity") => {}
        Err(error) => return Err(service_error("GetLoginProfile", error).into()),
        Ok(_) => {
            count += 1;
            if !dry
                && let Err(error) = client.delete_login_profile().user_name(name).send().await
                && error
                    .as_service_error()
                    .and_then(|service_error| service_error.code())
                    != Some("NoSuchEntity")
            {
                anvil_task_contract::log(
                    "ERROR",
                    format_args!("Error deleting login profile for {name}"),
                );
                return Err(service_error("DeleteLoginProfile", error).into());
            }
            anvil_task_contract::log(
                "DEBUG",
                if dry {
                    "(dry-run) Would delete login profile"
                } else {
                    "Deleted login profile"
                },
            );
        }
    }
    if !dry {
        client
            .delete_user()
            .user_name(name)
            .send()
            .await
            .map_err(|error| service_error("DeleteUser", error))?;
    }
    Ok(Some(count))
}

pub(super) async fn remove(
    call: &Invocation,
    session: &RegionalSession,
    roles: bool,
) -> RunResult<TaskResult> {
    let kind = if roles { "role" } else { "user" };
    let names = selectors(call, &format!("{kind}s"))?;
    let key = format!("{kind}_name");
    let client = session.client(Client::new);
    let (mut planned, mut removed, mut skipped, mut failed) = (vec![], vec![], vec![], vec![]);
    for name in &names {
        let result = if roles {
            role(&client, name, call.dry_run).await
        } else {
            user(&client, name, call.dry_run).await
        };
        match result {
            Err(error) => {
                anvil_task_contract::log(
                    "WARNING",
                    format_args!("Failed to remove IAM {kind} '{name}'"),
                );
                failed.push(json!({(key.clone()):name, "error": error.to_string()}))
            }
            Ok(None) => {
                anvil_task_contract::log(
                    "INFO",
                    format_args!("IAM {kind} '{name}' does not exist; skipping"),
                );
                skipped.push(json!({(key.clone()):name, "reason": "not_found"}))
            }
            Ok(Some(count)) => {
                let row = json!({(key.clone()):name, "attached_resource_count": count});
                if call.dry_run {
                    anvil_task_contract::log(
                        "INFO",
                        format_args!("(dry-run) Would remove IAM {kind} '{name}'"),
                    );
                    planned.push(row)
                } else {
                    anvil_task_contract::log("INFO", format_args!("Removed IAM {kind} '{name}'"));
                    removed.push(row)
                }
            }
        }
    }
    let action = if call.dry_run {
        format!("(dry-run) Would remove {} IAM {kind}(s)", planned.len())
    } else {
        format!("Removed {} IAM {kind}(s)", removed.len())
    };
    let error = (!failed.is_empty()).then(|| {
        format!(
            "{} failed to remove {} of {} selected {kind}(s)",
            call.task_name,
            failed.len(),
            names.len()
        )
    });
    Ok(finish(
        call,
        json!({"selected_count":names.len(),"planned_count":planned.len(),"removed_count":removed.len(),"skipped_count":skipped.len(),"failed_count":failed.len(),
 (format!("planned_{kind}s")):planned,(format!("removed_{kind}s")):removed,(format!("skipped_{kind}s")):skipped,(format!("failed_{kind}s")):failed}),
        vec![action],
        error,
    ))
}

fn normalize(name: &str) -> String {
    name.to_lowercase()
        .split(|character: char| !character.is_ascii_alphanumeric())
        .filter(|part| !part.is_empty())
        .collect::<Vec<_>>()
        .join("-")
}

fn limit(alias: &str) -> String {
    alias[..63.min(alias.len())].trim_matches('-').to_owned()
}

async fn create(client: &Client, alias: &str) -> RunResult<bool> {
    match client
        .create_account_alias()
        .account_alias(alias)
        .send()
        .await
    {
        Ok(_) => Ok(true),
        Err(error)
            if error
                .as_service_error()
                .and_then(|service_error| service_error.code())
                == Some("EntityAlreadyExists") =>
        {
            Ok(false)
        }
        Err(error) => Err(service_error("CreateAccountAlias", error).into()),
    }
}

pub(super) async fn alias(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let client = session.client(Client::new);
    let id = &call.execution_target_id;
    let mut pages = client.list_account_aliases().into_paginator().send();
    while let Some(page) = pages.next().await {
        if let Some(existing) = page?.account_aliases().first() {
            anvil_task_contract::log(
                "INFO",
                format_args!("Account {id} already has alias '{existing}'"),
            );
            return Ok(finish(
                call,
                json!({"status": "exists", "alias": existing}),
                vec![format!("Account {id} already has an alias")],
                None,
            ));
        }
    }
    let name = &call.execution_target_name;
    let mut alias = normalize(name);
    let prefix = call
        .metadata
        .get("prefix")
        .filter(|prefix_value| !prefix_value.is_null())
        .map(|prefix_value| {
            prefix_value
                .as_str()
                .map(normalize)
                .filter(|normalized| !normalized.is_empty())
                .ok_or("set_iam_account_alias requires metadata.prefix to be a non-empty string")
        })
        .transpose()?;
    let mut special = matches!(alias.as_str(), "audit" | "log-archive" | "sandbox");
    if let Some(value) = call
        .metadata
        .get("prefixed_account_names")
        .filter(|aliases| !aliases.is_null())
    {
        let err = "set_iam_account_alias requires metadata.prefixed_account_names to be a list of strings";
        for item in value.as_array().ok_or(err)? {
            let extra = normalize(item.as_str().ok_or(err)?);
            special |= !extra.is_empty() && alias == extra;
        }
    }
    if special {
        let required_prefix = prefix.as_deref().ok_or_else(|| {
            format!("set_iam_account_alias requires metadata.prefix for account name '{name}'")
        })?;
        alias = format!("{required_prefix}-{alias}");
    }
    alias = limit(&alias);
    if alias.len() < 3 {
        return Err(format!(
            "set_iam_account_alias cannot derive a valid alias from account name '{name}'"
        )
        .into());
    }
    if call.dry_run {
        anvil_task_contract::log(
            "INFO",
            format_args!("(dry-run) Would create IAM alias '{alias}' for account {id}"),
        );
        return Ok(finish(
            call,
            json!({"status": "planned", "alias": alias}),
            vec![format!(
                "(dry-run) Would create IAM alias '{alias}' for account {id}"
            )],
            None,
        ));
    }
    let mut retried = false;
    if !create(&client, &alias).await? {
        let fallback = prefix
            .filter(|candidate_prefix| !alias.starts_with(&format!("{candidate_prefix}-")))
            .map(|candidate_prefix| limit(&format!("{candidate_prefix}-{alias}")));
        match fallback {
            Some(other) if other != alias => {
                anvil_task_contract::log(
                    "INFO",
                    format_args!("Alias '{alias}' is taken; retrying with '{other}'"),
                );
                if !create(&client, &other).await? {
                    return Ok(finish(
                        call,
                        json!({"status": "conflict", "alias": other}),
                        vec![],
                        Some(format!(
                            "set_iam_account_alias: aliases '{alias}' and '{other}' are already in use"
                        )),
                    ));
                }
                alias = other;
                retried = true;
            }
            _ => {
                return Ok(finish(
                    call,
                    json!({"status": "conflict", "alias": alias}),
                    vec![],
                    Some(format!(
                        "set_iam_account_alias: alias '{alias}' is already in use"
                    )),
                ));
            }
        }
    }
    anvil_task_contract::log(
        "INFO",
        format_args!("Created IAM alias '{alias}' for account {id}"),
    );
    let mut value = json!({"status": "created", "alias": alias});
    if retried {
        value["retried_with_prefix"] = json!(true);
    }
    Ok(finish(
        call,
        value,
        vec![format!("Created IAM alias '{alias}' for account {id}")],
        None,
    ))
}
