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
                Err(e) if e.as_service_error().and_then(|e| e.code()) == Some("NoSuchEntity") => {
                    keys.clear();
                    break;
                }
                Err(e) => return Err(service_error($operation, e).into()),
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
        Err(e) if e.as_service_error().and_then(|e| e.code()) == Some("NoSuchEntity") => {
            return Ok(None);
        }
        other => {
            other.map_err(|e| service_error("GetRole", e))?;
        }
    }
    let mut count = 0;
    for profile in resources!(
        "ListInstanceProfilesForRole",
        client.list_instance_profiles_for_role().role_name(name),
        instance_profiles,
        p => p.instance_profile_name()
    ) {
        count += 1;
        if !dry {
            client
                .remove_role_from_instance_profile()
                .role_name(name)
                .instance_profile_name(profile)
                .send()
                .await
                .map_err(|e| service_error("RemoveRoleFromInstanceProfile", e))?;
        }
    }
    for arn in resources!(
        "ListAttachedRolePolicies",
        client.list_attached_role_policies().role_name(name),
        attached_policies,
        p => p.policy_arn().ok_or("Missing policy ARN")?
    ) {
        count += 1;
        if !dry {
            client
                .detach_role_policy()
                .role_name(name)
                .policy_arn(arn)
                .send()
                .await
                .map_err(|e| service_error("DetachRolePolicy", e))?;
        }
    }
    for policy in resources!(
        "ListRolePolicies",
        client.list_role_policies().role_name(name),
        policy_names,
        p => p
    ) {
        count += 1;
        if !dry {
            client
                .delete_role_policy()
                .role_name(name)
                .policy_name(policy)
                .send()
                .await
                .map_err(|e| service_error("DeleteRolePolicy", e))?;
        }
    }
    let tags = resources!(
        "ListRoleTags",
        client.list_role_tags().role_name(name),
        tags,
        t => t.key()
    );
    count += tags.len();
    if !dry && !tags.is_empty() {
        client
            .untag_role()
            .role_name(name)
            .set_tag_keys(Some(tags))
            .send()
            .await
            .map_err(|e| service_error("UntagRole", e))?;
    }
    match client.get_role().role_name(name).send().await {
        Err(e) if e.as_service_error().and_then(|e| e.code()) == Some("NoSuchEntity") => (),
        other => {
            if other
                .map_err(|e| service_error("GetRole", e))?
                .role()
                .and_then(|r| r.permissions_boundary())
                .is_some()
            {
                count += 1;
                if !dry {
                    client
                        .delete_role_permissions_boundary()
                        .role_name(name)
                        .send()
                        .await
                        .map_err(|e| service_error("DeleteRolePermissionsBoundary", e))?;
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
            .map_err(|e| service_error("DeleteRole", e))?;
    }
    Ok(Some(count))
}

async fn user(client: &Client, name: &str, dry: bool) -> RunResult<Option<usize>> {
    match client.get_user().user_name(name).send().await {
        Err(e) if e.as_service_error().and_then(|e| e.code()) == Some("NoSuchEntity") => {
            return Ok(None);
        }
        other => {
            other.map_err(|e| service_error("GetUser", e))?;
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
                .map_err(|e| service_error("RemoveUserFromGroup", e))?;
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
                .map_err(|e| service_error("DeleteAccessKey", e))?;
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
                .map_err(|e| service_error("DeactivateMFADevice", e))?;
            if id.starts_with("arn:aws:iam") {
                client
                    .delete_virtual_mfa_device()
                    .serial_number(id)
                    .send()
                    .await
                    .map_err(|e| service_error("DeleteVirtualMFADevice", e))?;
            }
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
                .map_err(|e| service_error("DeleteSSHPublicKey", e))?;
        }
    }
    let credentials = match client
        .list_service_specific_credentials()
        .user_name(name)
        .send()
        .await
    {
        Ok(reply) => reply.service_specific_credentials.unwrap_or_default(),
        Err(e) if e.as_service_error().and_then(|e| e.code()) == Some("NoSuchEntity") => Vec::new(),
        Err(e) => return Err(service_error("ListServiceSpecificCredentials", e).into()),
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
                .map_err(|e| service_error("DeleteServiceSpecificCredential", e))?;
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
                .map_err(|e| service_error("DeleteSigningCertificate", e))?;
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
                .map_err(|e| service_error("DetachUserPolicy", e))?;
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
                .map_err(|e| service_error("DeleteUserPolicy", e))?;
        }
    }
    let tags = resources!(
        "ListUserTags",
        client.list_user_tags().user_name(name),
        tags,
        t => t.key()
    );
    count += tags.len();
    if !dry && !tags.is_empty() {
        client
            .untag_user()
            .user_name(name)
            .set_tag_keys(Some(tags))
            .send()
            .await
            .map_err(|e| service_error("UntagUser", e))?;
    }
    match client.get_login_profile().user_name(name).send().await {
        Err(e) if e.as_service_error().and_then(|e| e.code()) == Some("NoSuchEntity") => (),
        Err(e) => return Err(service_error("GetLoginProfile", e).into()),
        Ok(_) => {
            count += 1;
            if !dry
                && let Err(e) = client.delete_login_profile().user_name(name).send().await
                && e.as_service_error().and_then(|e| e.code()) != Some("NoSuchEntity")
            {
                return Err(service_error("DeleteLoginProfile", e).into());
            }
        }
    }
    if !dry {
        client
            .delete_user()
            .user_name(name)
            .send()
            .await
            .map_err(|e| service_error("DeleteUser", e))?;
    }
    Ok(Some(count))
}

pub(super) async fn remove(call: &Invocation, s: &RegionalSession) -> RunResult<TaskResult> {
    let roles = call.task_name == "remove_iam_role";
    let kind = if roles { "role" } else { "user" };
    let names = selectors(call, &format!("{kind}s"))?;
    let key = format!("{kind}_name");
    let client = Client::new(&s.config);
    let (mut planned, mut removed, mut skipped, mut failed) = (vec![], vec![], vec![], vec![]);
    for name in &names {
        let result = if roles {
            role(&client, name, call.dry_run).await
        } else {
            user(&client, name, call.dry_run).await
        };
        match result {
            Err(e) => failed.push(json!({(key.clone()):name, "error": e.to_string()})),
            Ok(None) => skipped.push(json!({(key.clone()):name, "reason": "not_found"})),
            Ok(Some(count)) => {
                let row = json!({(key.clone()):name, "attached_resource_count": count});
                if call.dry_run {
                    planned.push(row)
                } else {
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
        .split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|s| !s.is_empty())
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
        Err(e) if e.as_service_error().and_then(|e| e.code()) == Some("EntityAlreadyExists") => {
            Ok(false)
        }
        Err(e) => Err(service_error("CreateAccountAlias", e).into()),
    }
}

pub(super) async fn alias(call: &Invocation, s: &RegionalSession) -> RunResult<TaskResult> {
    let client = Client::new(&s.config);
    let id = &call.execution_target_id;
    let mut pages = client.list_account_aliases().into_paginator().send();
    while let Some(page) = pages.next().await {
        if let Some(existing) = page?.account_aliases().first() {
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
    let prefix =
        call.metadata
            .get("prefix")
            .filter(|v| !v.is_null())
            .map(|v| {
                v.as_str().map(normalize).filter(|v| !v.is_empty()).ok_or(
                    "set_iam_account_alias requires metadata.prefix to be a non-empty string",
                )
            })
            .transpose()?;
    let mut special = matches!(alias.as_str(), "audit" | "log-archive" | "sandbox");
    if let Some(value) = call
        .metadata
        .get("prefixed_account_names")
        .filter(|v| !v.is_null())
    {
        let err = "set_iam_account_alias requires metadata.prefixed_account_names to be a list of strings";
        for item in value.as_array().ok_or(err)? {
            let extra = normalize(item.as_str().ok_or(err)?);
            special |= !extra.is_empty() && alias == extra;
        }
    }
    if special {
        let p = prefix.as_deref().ok_or_else(|| {
            format!("set_iam_account_alias requires metadata.prefix for account name '{name}'")
        })?;
        alias = format!("{p}-{alias}");
    }
    alias = limit(&alias);
    if alias.len() < 3 {
        return Err(format!(
            "set_iam_account_alias cannot derive a valid alias from account name '{name}'"
        )
        .into());
    }
    if call.dry_run {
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
            .filter(|p| !alias.starts_with(&format!("{p}-")))
            .map(|p| limit(&format!("{p}-{alias}")));
        match fallback {
            Some(other) if other != alias => {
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
