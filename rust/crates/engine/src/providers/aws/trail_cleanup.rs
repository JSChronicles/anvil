//! Only remove non-organization trails in their home region. Collect the
//! account inventory before any linked cleanup so other regions see the same blockers.
use super::{
    Invocation, RegionalSession, RunResult, TaskResult, cleanup::finish, discover_regions,
};
use aws_sdk_cloudtrail::{Client, error::ProvideErrorMetadata, types::Trail};
use futures_util::{StreamExt, TryStreamExt, stream};
use serde_json::{Map, Value, json};
use std::collections::{BTreeMap, BTreeSet};

pub(super) type Snapshot = std::rc::Rc<tokio::sync::OnceCell<Result<Vec<Trail>, String>>>;

const LINKS: [&str; 5] = ["s3_bucket", "sns_topic", "log_group", "iam_role", "kms_key"];
fn resource<'a>(trail: &'a Trail, kind: &str) -> Option<&'a str> {
    match kind {
        "s3_bucket" => trail.s3_bucket_name(),
        "sns_topic" => trail.sns_topic_arn(),
        "log_group" => trail.cloud_watch_logs_log_group_arn(),
        "iam_role" => trail.cloud_watch_logs_role_arn(),
        "kms_key" => trail.kms_key_id(),
        _ => None,
    }
    .filter(|text| !text.is_empty())
}

struct Options {
    names: Option<BTreeSet<String>>,
    enabled: BTreeSet<&'static str>,
    window: i32,
}

impl Options {
    fn parse(call: &Invocation) -> RunResult<Self> {
        let flag = |key: &str, default: bool| {
            call.metadata.get(key).map_or(Ok(default), |value| {
                value.as_bool().ok_or_else(|| {
                    format!("remove_non_org_cloudtrail metadata.{key} must be a boolean")
                })
            })
        };
        let all = flag("all_non_org_trails", false)?;
        let names = if let Some(value) =
            call.metadata.get("trails").filter(|value| !value.is_null())
        {
            let err = "remove_non_org_cloudtrail metadata.trails must be a non-empty list of non-empty trail names";
            let mut names = BTreeSet::new();
            for raw in value
                .as_array()
                .filter(|items| !items.is_empty())
                .ok_or(err)?
            {
                names.insert(
                    raw.as_str()
                        .filter(|name| !name.is_empty())
                        .ok_or(err)?
                        .to_owned(),
                );
            }
            if all {
                return Err("remove_non_org_cloudtrail metadata.trails and metadata.all_non_org_trails are mutually exclusive".into());
            }
            Some(names)
        } else if all {
            None
        } else {
            return Err("remove_non_org_cloudtrail requires either metadata.trails (a non-empty list of trail names) or metadata.all_non_org_trails: true".into());
        };
        let default = flag("delete_linked_resources", false)?;
        let mut enabled = BTreeSet::new();
        for kind in LINKS {
            if flag(&format!("delete_{kind}"), default)? {
                enabled.insert(kind);
            }
        }
        let invalid_window = "remove_non_org_cloudtrail metadata.kms_deletion_window_days must be an integer from 7 to 30";
        let window = call
            .metadata
            .get("kms_deletion_window_days")
            .map_or(Some(7), Value::as_i64)
            .filter(|days| (7..=30).contains(days))
            .ok_or(invalid_window)? as i32;
        Ok(Self {
            names,
            enabled,
            window,
        })
    }
    fn selected(&self, trail: &Trail, region: &str) -> bool {
        !trail.is_organization_trail().unwrap_or(false)
            && trail.home_region().unwrap_or(region) == region
            && self
                .names
                .as_ref()
                .is_none_or(|set| trail.name().is_some_and(|name| set.contains(name)))
    }
}

async fn snapshot(session: &RegionalSession) -> Result<Vec<Trail>, String> {
    let regions = discover_regions(&session.config)
        .await
        .map_err(|error| error.to_string())?;
    let enabled = regions
        .into_iter()
        .filter_map(|(name, on)| on.then_some(name))
        .collect::<Vec<_>>();
    if enabled.is_empty() {
        return Err("no enabled regions returned by Account ListRegions".into());
    }
    let pages: Vec<_> = stream::iter(enabled)
        .map(|region| async move {
            let client = session.client_in(&region, Client::new);
            match client
                .describe_trails()
                .include_shadow_trails(true)
                .send()
                .await
            {
                Ok(response) => Ok(response.trail_list.unwrap_or_default()),
                Err(error) => Err(format!(
                    "cannot list trails in {region}: {}",
                    error
                        .as_service_error()
                        .and_then(|service_error| service_error.code())
                        .unwrap_or("request failed")
                )),
            }
        })
        .buffer_unordered(8)
        .try_collect()
        .await?;
    let mut trails = BTreeMap::new();
    for trail in pages.into_iter().flatten() {
        let key = trail
            .trail_arn()
            .or(trail.name())
            .ok_or("missing trail identity")?;
        trails.entry(key.to_owned()).or_insert(trail);
    }
    Ok(trails.into_values().collect())
}

fn outcome(action: &str, name: &str, reason: Option<&str>) -> Value {
    json!({"action": action, "name": name, "reason": reason})
}

fn skip(name: &str, reason: &str) -> Value {
    outcome("skipped", name, Some(reason))
}

fn done(name: &str, dry: bool) -> Value {
    outcome(if dry { "planned" } else { "deleted" }, name, None)
}

fn note(policy: &str, account: &str) -> Option<String> {
    let others: BTreeSet<_> = policy
        .split(|character: char| !character.is_ascii_digit())
        .filter(|digits| digits.len() == 12 && *digits != account)
        .collect();
    if !others.is_empty() {
        return Some(format!(
            "shared bucket: policy references other account(s) ({}); their trails will stop delivering",
            others.into_iter().collect::<Vec<_>>().join(", ")
        ));
    }
    policy
        .contains("/AWSLogs/o-")
        .then(|| "shared bucket: policy references an organization trail".to_owned())
}

async fn bucket(
    session: &RegionalSession,
    name: &str,
    account: &str,
    dry: bool,
) -> RunResult<Value> {
    use aws_sdk_s3::types::{Delete, ObjectIdentifier};
    let client = session.client(aws_sdk_s3::Client::new);
    if let Err(error) = client
        .head_bucket()
        .bucket(name)
        .expected_bucket_owner(account)
        .send()
        .await
    {
        match error
            .raw_response()
            .map(|response| response.status().as_u16())
        {
            Some(404) => return Ok(outcome("already_gone", name, None)),
            Some(403 | 301 | 400) => {
                return Ok(skip(
                    name,
                    "bucket is not owned by this account or is not accessible",
                ));
            }
            _ => return Err(error.into()),
        }
    }
    let warning = client
        .get_bucket_policy()
        .bucket(name)
        .expected_bucket_owner(account)
        .send()
        .await
        .ok()
        .and_then(|reply| reply.policy().and_then(|raw| note(raw, account)));
    if dry {
        return Ok(outcome("planned", name, warning.as_deref()));
    }
    // ListObjectVersions uses a pair of markers, so it has no generated paginator.
    let mut cursor = (None, None);
    loop {
        let page = client
            .list_object_versions()
            .bucket(name)
            .expected_bucket_owner(account)
            .set_key_marker(cursor.0.clone())
            .set_version_id_marker(cursor.1.clone())
            .send()
            .await?;
        let mut objects = Vec::new();
        for (key, version) in page
            .versions()
            .iter()
            .map(|version| (version.key(), version.version_id()))
            .chain(
                page.delete_markers()
                    .iter()
                    .map(|marker| (marker.key(), marker.version_id())),
            )
        {
            objects.push(
                ObjectIdentifier::builder()
                    .key(key.ok_or("missing object key")?)
                    .version_id(version.ok_or("missing version ID")?)
                    .build()?,
            );
        }
        for chunk in objects.chunks(1000) {
            let delete = Delete::builder()
                .set_objects(Some(chunk.to_vec()))
                .quiet(true)
                .build()?;
            let result = client
                .delete_objects()
                .bucket(name)
                .expected_bucket_owner(account)
                .delete(delete)
                .send()
                .await?;
            if let Some(error) = result.errors().first() {
                return Err(format!(
                    "could not empty bucket (e.g. {}: {})",
                    error.key().unwrap_or_default(),
                    error.code().unwrap_or_default()
                )
                .into());
            }
        }
        if page.is_truncated() != Some(true) {
            break;
        }
        let next = (page.next_key_marker, page.next_version_id_marker);
        if next.0.is_none() || next == cursor {
            return Err("S3 did not return a new version cursor".into());
        }
        cursor = next;
    }
    client
        .delete_bucket()
        .bucket(name)
        .expected_bucket_owner(account)
        .send()
        .await?;
    Ok(outcome("deleted", name, warning.as_deref()))
}

fn only_cloudtrail(doc: &Value) -> bool {
    let statements = match &doc["Statement"] {
        Value::Object(_) => std::slice::from_ref(&doc["Statement"]),
        Value::Array(values) => values.as_slice(),
        _ => return false,
    };
    !statements.is_empty()
        && statements.iter().all(|statement| {
            let principal = &statement["Principal"];
            let service = &principal["Service"];
            statement["Effect"] == "Allow"
                && principal
                    .as_object()
                    .is_some_and(|object| object.len() == 1)
                && (service == "cloudtrail.amazonaws.com"
                    || *service == json!(["cloudtrail.amazonaws.com"]))
        })
}

async fn role(session: &RegionalSession, name: &str, dry: bool) -> RunResult<Value> {
    let client = session.client(aws_sdk_iam::Client::new);
    let response = match client.get_role().role_name(name).send().await {
        Err(error)
            if error
                .as_service_error()
                .and_then(|service_error| service_error.code())
                == Some("NoSuchEntity") =>
        {
            return Ok(outcome("already_gone", name, None));
        }
        other => other?,
    };
    let raw = response
        .role()
        .and_then(|role| role.assume_role_policy_document())
        .unwrap_or_default();
    let doc = serde_json::from_str(raw)
        .or_else(|_| {
            serde_json::from_slice(&percent_encoding::percent_decode_str(raw).collect::<Vec<_>>())
        })
        .unwrap_or(Value::Null);
    if !only_cloudtrail(&doc) {
        return Ok(skip(name, "role trust policy allows more than CloudTrail"));
    }
    if !dry {
        let mut pages = client
            .list_attached_role_policies()
            .role_name(name)
            .into_paginator()
            .send();
        while let Some(page) = pages.next().await {
            for policy in page?.attached_policies() {
                client
                    .detach_role_policy()
                    .role_name(name)
                    .policy_arn(policy.policy_arn().ok_or("missing policy ARN")?)
                    .send()
                    .await?;
            }
        }
        let mut pages = client
            .list_role_policies()
            .role_name(name)
            .into_paginator()
            .send();
        while let Some(page) = pages.next().await {
            for policy in page?.policy_names() {
                client
                    .delete_role_policy()
                    .role_name(name)
                    .policy_name(policy)
                    .send()
                    .await?;
            }
        }
        client.delete_role().role_name(name).send().await?;
    }
    Ok(done(name, dry))
}

async fn linked(
    session: &RegionalSession,
    call: &Invocation,
    kind: &str,
    value: &str,
    window: i32,
) -> RunResult<Value> {
    let account = &call.execution_target_id;
    let dry = call.dry_run;
    if kind == "s3_bucket" {
        return bucket(session, value, account, dry).await;
    }
    let parts: Vec<_> = value.split(':').collect();
    let owned = parts.len() >= 6 && parts[0] == "arn" && parts[4] == account;
    match kind {
        "iam_role" => {
            if !owned || parts[2] != "iam" || !parts[5].starts_with("role/") {
                return Ok(skip(value, "role is not owned by this account"));
            }
            role(
                session,
                parts[5].rsplit('/').next().unwrap_or_default(),
                dry,
            )
            .await
        }
        "sns_topic" => {
            if !owned || parts[2] != "sns" {
                return Ok(skip(value, "topic is not owned by this account"));
            }
            if !dry {
                session
                    .client_in(parts[3], aws_sdk_sns::Client::new)
                    .delete_topic()
                    .topic_arn(value)
                    .send()
                    .await?;
            }
            Ok(done(value, dry))
        }
        "log_group" => {
            if !owned || parts[2] != "logs" || parts.len() < 7 || parts[5] != "log-group" {
                return Ok(skip(value, "log group is not owned by this account"));
            }
            let name = parts[6];
            if !dry
                && let Err(error) = session
                    .client_in(parts[3], aws_sdk_cloudwatchlogs::Client::new)
                    .delete_log_group()
                    .log_group_name(name)
                    .send()
                    .await
            {
                if error
                    .as_service_error()
                    .and_then(|service_error| service_error.code())
                    == Some("ResourceNotFoundException")
                {
                    return Ok(outcome("already_gone", name, None));
                }
                return Err(error.into());
            }
            Ok(done(name, dry))
        }
        "kms_key" => {
            if !owned || parts[2] != "kms" || !parts[5].starts_with("key/") {
                return Ok(skip(
                    value,
                    "key is not a KMS key ARN owned by this account",
                ));
            }
            let client = session.client_in(parts[3], aws_sdk_kms::Client::new);
            let response = match client.describe_key().key_id(value).send().await {
                Err(error)
                    if error
                        .as_service_error()
                        .and_then(|service_error| service_error.code())
                        == Some("NotFoundException") =>
                {
                    return Ok(outcome("already_gone", value, None));
                }
                other => other?,
            };
            let key = response.key_metadata().ok_or("missing key metadata")?;
            if !key
                .key_manager()
                .is_some_and(|manager| manager.as_str() == "CUSTOMER")
            {
                return Ok(skip(value, "AWS-managed key cannot be deleted"));
            }
            if key.key_state().is_some_and(|state| {
                matches!(state.as_str(), "PendingDeletion" | "PendingReplicaDeletion")
            }) {
                return Ok(outcome(
                    "already_gone",
                    value,
                    Some("already scheduled for deletion"),
                ));
            }
            if dry {
                return Ok(outcome(
                    "planned",
                    value,
                    Some(&format!("deletion scheduled after {window} days")),
                ));
            }
            client
                .schedule_key_deletion()
                .key_id(value)
                .pending_window_in_days(window)
                .send()
                .await?;
            Ok(outcome(
                "deleted",
                value,
                Some(&format!("scheduled for deletion in {window} days")),
            ))
        }
        _ => Err("unknown linked resource".into()),
    }
}

pub(super) async fn run(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let options = Options::parse(call)?;
    let region = &call.region;
    let client = session.client(Client::new);
    let response = client
        .describe_trails()
        .include_shadow_trails(false)
        .send()
        .await?;
    let candidates: Vec<_> = response
        .trail_list()
        .iter()
        .filter(|trail| options.selected(trail, region))
        .collect();
    let mut errors = Vec::new();
    let verb = if call.dry_run {
        "(dry-run) Would delete"
    } else {
        "Deleted"
    };
    let mut deleted = Vec::new();
    let mut kept = Vec::new();
    let mut linked_count = 0;
    let mut unmatched = options.names.clone().unwrap_or_default();
    let snapshot = if !options.enabled.is_empty() && !candidates.is_empty() {
        match session
            .trail_snapshot
            .get_or_init(|| snapshot(session))
            .await
        {
            Ok(trails) => Some(trails),
            Err(error) => {
                errors.push(format!("linked-resource cleanup skipped: {error}"));
                None
            }
        }
    } else {
        None
    };
    for trail in candidates {
        let name = trail.name().ok_or("missing trail name")?;
        unmatched.remove(name);
        let mut entry = json!({
            "trail_name": name,
            "trail_arn": trail.trail_arn(),
            "home_region": region,
            "is_multi_region": trail.is_multi_region_trail().unwrap_or(false)
        });
        let mut count = 0;
        if !options.enabled.is_empty() {
            let Some(trails) = snapshot else {
                entry["reason"] = json!(errors[0]);
                kept.push(entry);
                continue;
            };
            let before = errors.len();
            let mut outcomes = Map::new();
            for kind in LINKS {
                let Some(value) = resource(trail, kind) else {
                    continue;
                };
                let mut blockers: Vec<_> = trails
                    .iter()
                    .filter(|other| {
                        resource(other, kind) == Some(value) && !options.selected(other, region)
                    })
                    .map(|other| other.name().unwrap_or("unknown"))
                    .collect();
                blockers.sort();
                let result = if !options.enabled.contains(kind) {
                    outcome(
                        "left_in_place",
                        value,
                        Some(&format!("delete_{kind} not enabled")),
                    )
                } else if !blockers.is_empty() {
                    skip(
                        value,
                        &format!("still used by trail(s): {}", blockers.join(", ")),
                    )
                } else {
                    match linked(session, call, kind, value, options.window).await {
                        Ok(row) => row,
                        Err(error) => {
                            errors.push(format!("{kind} {value} (trail {name}): {error}"));
                            outcome("failed", value, Some(&error.to_string()))
                        }
                    }
                };
                if matches!(result["action"].as_str(), Some("planned" | "deleted")) {
                    count += 1;
                }
                outcomes.insert(kind.to_owned(), result);
            }
            entry["linked_resources"] = Value::Object(outcomes);
            if errors.len() > before {
                entry["reason"] = json!("linked resource cleanup failed; trail kept for rerun");
                kept.push(entry);
                continue;
            }
        }
        if !call.dry_run
            && let Err(error) = client
                .delete_trail()
                .name(trail.trail_arn().unwrap_or(name))
                .send()
                .await
        {
            errors.push(format!(
                "delete_trail {name}: {}",
                error
                    .as_service_error()
                    .and_then(|service_error| service_error.code())
                    .unwrap_or("request failed")
            ));
            continue;
        }
        anvil_task_contract::log(
            "INFO",
            format_args!(
                "{verb} trail '{name}' in account {} ({}), region={region}",
                call.execution_target_name, call.execution_target_id
            ),
        );
        linked_count += count;
        deleted.push(entry);
    }
    let action = format!(
        "{verb} {} non-organization CloudTrail trail(s) and {linked_count} linked resource(s) in account {} region {region}",
        deleted.len(),
        call.execution_target_id
    );
    let error = (!errors.is_empty())
        .then(|| format!("{} CloudTrail deletions failed in {region}", errors.len()));
    Ok(finish(
        call,
        json!({
            "planned": call.dry_run,
            "trail_count": deleted.len(),
            "trails_deleted": deleted,
            "trails_kept": kept,
            "trails_not_matched": unmatched,
            "errors": errors
        }),
        vec![action],
        error,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn linked_role_must_trust_only_cloudtrail() {
        let mut policy = json!({"Statement":{"Effect":"Allow","Principal":{"Service":"cloudtrail.amazonaws.com"}}});
        assert!(only_cloudtrail(&policy));
        policy["Statement"]["Principal"]["AWS"] = json!("*");
        assert!(!only_cloudtrail(&policy));
        assert!(!only_cloudtrail(&json!({"Statement": []})));
        assert!(!only_cloudtrail(
            &json!({"Statement":[{"Effect":"Allow","Principal":{"Service":["cloudtrail.amazonaws.com","lambda.amazonaws.com"]}}]})
        ));
    }

    #[test]
    fn shared_bucket_warnings_exclude_current_account() {
        assert!(note("AWSLogs/123456789012/", "123456789012").is_none());
        assert!(
            note(
                "AWSLogs/123456789012/ AWSLogs/234567890123/",
                "123456789012"
            )
            .unwrap()
            .contains("234567890123")
        );
        assert!(
            note("/AWSLogs/o-example/", "123456789012")
                .unwrap()
                .contains("organization trail")
        );
    }
}
