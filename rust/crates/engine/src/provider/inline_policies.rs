//! Account-wide IAM inline policies. Keep at most five entity scans in flight.
use super::{Invocation, RegionalSession, RunResult, TaskResult};
use anvil_task_contract::TaskStatus;
use aws_sdk_iam::{
    Client,
    error::{ProvideErrorMetadata, SdkError},
};
use futures_util::{StreamExt, stream};
use percent_encoding::percent_decode_str;
use serde_json::{Map, Value, json};

#[derive(Clone, Copy, PartialEq)]
enum Kind {
    User,
    Role,
    Group,
}

impl Kind {
    fn label(self) -> &'static str {
        match self {
            Self::User => "User",
            Self::Role => "Role",
            Self::Group => "Group",
        }
    }
}

fn requested_types(call: &Invocation) -> RunResult<Vec<Kind>> {
    let Some(value) = call.metadata.get("types") else {
        return Ok(vec![Kind::User, Kind::Role, Kind::Group]);
    };
    let types = value
        .as_array()
        .filter(|values| !values.is_empty())
        .ok_or("get_aws_inline_policies expects metadata.types to be a non-empty array")?;
    let mut kinds = Vec::new();
    for value in types {
        let name = value
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .ok_or("get_aws_inline_policies expects metadata.types to contain strings")?;
        let kind = match name.trim().to_ascii_lowercase().as_str() {
            "user" => Kind::User,
            "role" => Kind::Role,
            "group" => Kind::Group,
            _ => return Err(format!("Unsupported IAM policy type '{name}'; expected one of ['group', 'role', 'user']. Use get_aws_sso_inline_policies for Identity Center permission sets.").into()),
        };
        if !kinds.contains(&kind) {
            kinds.push(kind);
        }
    }
    Ok(kinds)
}

fn failure<E: ProvideErrorMetadata>(operation: &str, error: SdkError<E>) -> String {
    if let Some(service) = error.as_service_error() {
        return format!(
            "An error occurred ({}) when calling the {operation} operation: {}",
            service.code().unwrap_or("Unknown"),
            service.message().unwrap_or("Unknown")
        );
    }
    format!("IAM {operation}: {error}")
}

async fn names(client: &Client, kind: Kind) -> Result<Vec<String>, String> {
    let mut names = Vec::new();
    macro_rules! list {
        ($list:ident, $operation:literal, $items:ident, $name:ident) => {{
            let mut pages = client.$list().into_paginator().send();
            while let Some(page) = pages.next().await {
                let page = page.map_err(|error| failure($operation, error))?;
                names.extend(page.$items().iter().map(|entry| entry.$name().to_owned()));
            }
        }};
    }
    match kind {
        Kind::User => list!(list_users, "ListUsers", users, user_name),
        Kind::Role => list!(list_roles, "ListRoles", roles, role_name),
        Kind::Group => list!(list_groups, "ListGroups", groups, group_name),
    }
    Ok(names)
}

async fn policy_names(client: &Client, kind: Kind, name: &str) -> Result<Vec<String>, String> {
    let mut names = Vec::new();
    macro_rules! list {
        ($list:ident, $operation:literal, $field:ident) => {{
            let mut pages = client.$list().$field(name).into_paginator().send();
            while let Some(page) = pages.next().await {
                let page = page.map_err(|error| failure($operation, error))?;
                names.extend_from_slice(page.policy_names());
            }
        }};
    }
    match kind {
        Kind::User => list!(list_user_policies, "ListUserPolicies", user_name),
        Kind::Role => list!(list_role_policies, "ListRolePolicies", role_name),
        Kind::Group => list!(list_group_policies, "ListGroupPolicies", group_name),
    }
    Ok(names)
}

async fn document(client: &Client, kind: Kind, name: &str, policy: &str) -> Result<Value, String> {
    macro_rules! get {
        ($get:ident,$operation:literal,$field:ident) => {
            client
                .$get()
                .$field(name)
                .policy_name(policy)
                .send()
                .await
                .map_err(|error| failure($operation, error))?
                .policy_document
        };
    }
    let raw = match kind {
        Kind::User => get!(get_user_policy, "GetUserPolicy", user_name),
        Kind::Role => get!(get_role_policy, "GetRolePolicy", role_name),
        Kind::Group => get!(get_group_policy, "GetGroupPolicy", group_name),
    };
    // Decode IAM's RFC 3986 response once. Already-decoded JSON may contain literal escapes.
    serde_json::from_str(&raw)
        .or_else(|_| serde_json::from_slice(&percent_decode_str(&raw).collect::<Vec<_>>()))
        .map_err(|_| "Invalid IAM policy document".to_owned())
}

#[derive(Default)]
struct Collection {
    policies: Vec<Value>,
    errors: Vec<Value>,
}

async fn collect_entity(client: &Client, kind: Kind, name: String) -> Collection {
    let mut batch = Collection::default();
    let mut policies = match policy_names(client, kind, &name).await {
        Ok(names) => names,
        Err(error) => {
            batch
                .errors
                .push(json!({"entity_type":kind.label(),"entity_name":name,"error":error}));
            return batch;
        }
    };
    policies.sort();
    for policy in policies {
        match document(client, kind, &name, &policy).await {
            Ok(doc) => batch.policies.push(json!({
                "EntityType": kind.label(),
                "EntityName": name,
                "PolicyType": "Inline",
                "PolicyName": policy,
                "PolicyDocument": doc,
            })),
            Err(error) => batch.errors.push(json!({
                "entity_type": kind.label(),
                "entity_name": name,
                "policy_name": policy,
                "error": error,
            })),
        }
    }
    batch
}

pub(super) async fn run(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let kinds = requested_types(call)?;
    let client = Client::new(&session.config);
    let mut policies = Map::new();
    let mut errors = Vec::new();
    let mut count = 0;
    for kind in kinds {
        let mut rows = Vec::new();
        match names(&client, kind).await {
            Err(error) => errors.push(json!({"entity_type":kind.label(),"error":error})),
            Ok(mut names) => {
                names.sort();
                let mut batches = stream::iter(names)
                    .map(|name| collect_entity(&client, kind, name))
                    .buffered(5);
                while let Some(batch) = batches.next().await {
                    rows.extend(batch.policies);
                    errors.extend(batch.errors);
                }
            }
        }
        count += rows.len();
        policies.insert(kind.label().to_owned(), Value::Array(rows));
    }
    let failures = errors.len();
    let mut result = TaskResult::success(
        call,
        json!({
            "policies": policies,
            "policy_count": count,
            "error_count": failures,
            "errors": errors,
        }),
    );
    result.actions.push(format!(
        "Collected {count} IAM inline polic(ies) with {failures} error(s)"
    ));
    if failures > 0 {
        result.status = TaskStatus::Error;
        result.error = Some(format!(
            "get_aws_inline_policies encountered {failures} collection error(s)"
        ));
    }
    Ok(result)
}
