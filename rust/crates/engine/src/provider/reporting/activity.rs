use super::*;
use aws_sdk_athena::{
    Client,
    types::{QueryExecutionContext, ResultConfiguration},
};
use chrono::{DateTime, SecondsFormat, Utc};
use globset::{GlobBuilder, GlobMatcher};
use std::collections::BTreeSet;
use std::time::Duration;

struct Options<'a> {
    database: &'a str,
    workgroup: &'a str,
    output: &'a str,
    table: String,
    roles: Vec<(String, GlobMatcher)>,
    agents: Vec<(String, GlobMatcher)>,
}
fn patterns(
    call: &Invocation,
    key: &str,
    defaults: &[&str],
) -> RunResult<Vec<(String, GlobMatcher)>> {
    let mut patterns = defaults.to_vec();
    if let Some(value) = call.metadata.get(key).filter(|v| !v.is_null()) {
        let err = format!("metadata.{key} must be a list[str]");
        for pattern in value.as_array().ok_or(&*err)? {
            let pattern = pattern.as_str().ok_or(&*err)?.trim();
            if !pattern.is_empty() && !patterns.contains(&pattern) {
                patterns.push(pattern);
            }
        }
    }
    patterns
        .into_iter()
        .map(|p| {
            let matcher = GlobBuilder::new(&format!("*{}*", p.to_lowercase()))
                .backslash_escape(false)
                .allow_unclosed_class(true)
                .build()?
                .compile_matcher();
            Ok((p.to_owned(), matcher))
        })
        .collect()
}
fn options(call: &Invocation) -> RunResult<Options<'_>> {
    let raw = call
        .metadata
        .get("athena")
        .filter(|v| v.is_object())
        .ok_or("inactive_account_cloudtrail_signal requires metadata.athena")?;
    let required = |key: &str| {
        raw[key]
            .as_str()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| {
                format!("inactive_account_cloudtrail_signal requires metadata.athena.{key}")
            })
    };
    let workgroup = raw
        .get("workgroup")
        .map_or(Some("primary"), Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or("metadata.athena.workgroup must be a non-empty string")?;
    let table = required("table")?;
    if table.split('.').any(str::is_empty) {
        return Err("metadata.athena.table must be a valid identifier".into());
    }
    let table = table
        .split('.')
        .map(|s| format!(r#""{}""#, s.replace('"', "\"\"")))
        .collect::<Vec<_>>()
        .join(".");
    Ok(Options {
        database: required("database")?,
        workgroup,
        output: required("output_location")?,
        table,
        roles: patterns(
            call,
            "ignored_role_patterns",
            &[
                "AWSControlTowerExecution",
                "OrganizationAccountAccessRole",
                "CloudCustodian",
                "cloud-custodian",
                "SecurityAudit",
                "ReadOnly",
            ],
        )?,
        agents: patterns(
            call,
            "ignored_user_agent_patterns",
            &["cloud-custodian", "custodian", "boto3", "botocore"],
        )?,
    })
}
async fn query(client: &Client, options: &Options<'_>, sql: String) -> RunResult<Vec<Value>> {
    let started = client
        .start_query_execution()
        .query_string(sql.trim())
        .query_execution_context(
            QueryExecutionContext::builder()
                .database(options.database)
                .build(),
        )
        .result_configuration(
            ResultConfiguration::builder()
                .output_location(options.output)
                .build(),
        )
        .work_group(options.workgroup)
        .send()
        .await?;
    let id = started
        .query_execution_id()
        .ok_or("missing Athena query ID")?;
    let deadline = tokio::time::Instant::now() + Duration::from_secs(300);
    loop {
        let page = client
            .get_query_execution()
            .query_execution_id(id)
            .send()
            .await?;
        let status = page
            .query_execution()
            .and_then(|q| q.status())
            .ok_or("missing Athena status")?;
        match status.state().map(|s| s.as_str()) {
            Some("SUCCEEDED") => break,
            Some(state @ ("FAILED" | "CANCELLED")) => {
                return Err(format!(
                    "Athena query {id} ended with {state}: {}",
                    status.state_change_reason().unwrap_or("unknown")
                )
                .into());
            }
            _ if tokio::time::Instant::now() >= deadline => {
                return Err(format!("Athena query {id} timed out after 300 seconds").into());
            }
            _ => tokio::time::sleep(Duration::from_secs(2)).await,
        }
    }
    let mut pages = client
        .get_query_results()
        .query_execution_id(id)
        .into_paginator()
        .send();
    let mut headers: Option<Vec<String>> = None;
    let mut rows = Vec::new();
    while let Some(page) = pages.next().await {
        for row in page?.result_set().into_iter().flat_map(|set| set.rows()) {
            let values = row.data().iter().map(|d| d.var_char_value());
            if let Some(keys) = &headers {
                rows.push(keys.iter().cloned().zip(values.map(|v| json!(v))).collect());
            } else {
                headers = Some(values.map(|v| v.unwrap_or_default().to_owned()).collect());
            }
        }
    }
    Ok(rows)
}
fn parse(value: &str) -> Option<DateTime<Utc>> {
    let s = value.trim().replace(' ', "T");
    DateTime::parse_from_rfc3339(&s)
        .or_else(|_| DateTime::parse_from_rfc3339(&format!("{s}Z")))
        .ok()
        .map(|t| t.to_utc())
}
fn timestamp(value: &Value) -> Option<String> {
    value.as_str().map(|v| {
        parse(v).map_or_else(
            || v.to_owned(),
            |dt| dt.to_rfc3339_opts(SecondsFormat::Secs, true),
        )
    })
}
fn recency(value: Option<&str>) -> u32 {
    let Some(value) = value else { return 100 };
    let Some(dt) = parse(value) else { return 50 };
    let days = (Utc::now() - dt).num_days();
    match days {
        90.. => 100,
        75.. => 90,
        60.. => 75,
        45.. => 55,
        30.. => 40,
        14.. => 20,
        7.. => 10,
        _ => 0,
    }
}
fn count(value: &Value) -> u64 {
    value
        .as_str()
        .and_then(|s| s.parse().ok())
        .unwrap_or_default()
}
fn signal(id: &str, rows: &[Vec<Value>; 3], options: &Options<'_>) -> Value {
    let lookup = |index: usize| {
        rows[index]
            .iter()
            .rev()
            .find(|row| row["recipientaccountid"] == id)
            .unwrap_or(&Value::Null)
    };
    let console = lookup(0);
    let api = lookup(1);
    let mut any = None;
    let mut counted = None;
    let (mut total, mut ignored) = (0, 0);
    let mut reasons = BTreeSet::new();
    for row in rows[2].iter().filter(|r| r["recipientaccountid"] == id) {
        let n = count(&row["event_count"]);
        let time = timestamp(&row["last_event_time"]);
        total += n;
        any = any.max(time.clone());
        let mut skip = false;
        for (key, patterns) in [
            ("role_arn", &options.roles),
            ("user_agent", &options.agents),
        ] {
            if let Some(s) = row[key].as_str().filter(|s| !s.is_empty()) {
                let lower = s.to_lowercase();
                if let Some((p, _)) = patterns.iter().find(|(_, m)| m.is_match(&lower)) {
                    skip = true;
                    reasons.insert(p);
                }
            }
        }
        if skip {
            ignored += n;
        } else {
            counted = counted.max(time);
        }
    }
    let login = timestamp(&console["last_console_login"]);
    let last_api = timestamp(&api["last_meaningful_api_call"]);
    json!({"last_console_login":login,"console_login_count_90d":count(&console["console_login_count_90d"]),
    "last_meaningful_api_call":last_api,"meaningful_api_call_count_90d":count(&api["meaningful_api_call_count_90d"]),
    "last_any_assume_role":any,"any_assume_role_count_90d":total,"last_counted_assume_role":counted,
    "counted_assume_role_count_90d":total-ignored,"ignored_assume_role_count_90d":ignored,"ignored_activity_reasons":reasons,
    "activity_score":recency(last_api.as_deref()),"iam_usage_score":recency(login.as_deref().max(counted.as_deref())),"warnings":[]})
}
pub(super) async fn run(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let ids: Vec<_> = accounts(call)?
        .iter()
        .filter_map(|a| a["account_id"].as_str())
        .collect();
    if ids.is_empty() {
        return Ok(TaskResult::success(call, json!({"signals_by_account":{}})));
    }
    let options = options(call)?;
    if ids
        .iter()
        .any(|id| id.is_empty() || !id.bytes().all(|c| c.is_ascii_digit()))
    {
        return Err("AWS account IDs must contain only digits".into());
    }
    let accounts = ids
        .iter()
        .map(|id| format!("'{id}'"))
        .collect::<Vec<_>>()
        .join(", ");
    let client = Client::new(&session.config);
    let queries: RunResult<_> = async {
        let mut rows: [Vec<Value>; 3] = Default::default();
        for (slot, sql) in rows.iter_mut().zip([
            include_str!("console.sql"),
            include_str!("api.sql"),
            include_str!("assume.sql"),
        ]) {
            *slot = query(
                &client,
                &options,
                sql.replace("{accounts}", &accounts)
                    .replace("{source}", &options.table),
            )
            .await?;
        }
        Ok(rows)
    }
    .await;
    let mut signals = json!({});
    for id in &ids {
        signals[*id] = match &queries {
            Ok(rows) => signal(id, rows, &options),
            Err(e) => {
                let mut row = signal(id, &Default::default(), &options);
                row["activity_score"] = json!(50);
                row["iam_usage_score"] = json!(50);
                row["warnings"] =
                    json!([format!("Centralized CloudTrail activity unavailable: {e}")]);
                row
            }
        };
    }
    done(
        call,
        json!({"signals_by_account":signals}),
        format!(
            "Collected centralized CloudTrail signals for {} AWS account(s)",
            ids.len()
        ),
    )
}
