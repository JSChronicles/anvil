//! Specialized AWS reports consume saved results without loading an AWS SDK.
use super::{
    Result,
    html::{document, rows},
};
use serde_json::{Value, json};
use std::collections::HashSet;

fn text(value: &Value) -> &str {
    value.as_str().unwrap_or_default()
}

fn number(value: &Value) -> Value {
    if value.is_number() {
        value.clone()
    } else {
        json!(0)
    }
}

fn warning(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Null => "None".into(),
        _ => value.to_string(),
    }
}

fn account_row(target: &str, account: &Value) -> Value {
    let ownership = &account["ownership_context"];
    let contact = &ownership["operations_contact"];
    let name = text(&contact["name"]);
    let email = text(&contact["email"]);
    let label = match (name, email) {
        (_, "") => name.to_owned(),
        ("", _) => format!("<{email}>"),
        _ => format!("{name} <{email}>"),
    };
    let mut owners: Vec<_> = ownership["resource_ownership"]["owner_counts"]
        .as_object()
        .into_iter()
        .flat_map(|fields| fields.keys())
        .collect();
    owners.sort_unstable();
    let warnings: Vec<_> = account["warnings"]
        .as_array()
        .into_iter()
        .flatten()
        .map(warning)
        .collect();
    let cost = &account["signals"]["cost"];
    let scores = [
        "cost_score",
        "activity_score",
        "iam_usage_score",
        "resource_score",
    ]
    .into_iter()
    .map(|key| (key.to_owned(), number(&account["scores"][key])))
    .collect::<Value>();
    json!({
        "target":target, "id":text(&account["account_id"]), "name":text(&account["account_name"]),
        "status":text(&account["status"]), "score":number(&account["final_score"]), "scores":scores,
        "avg_cost":number(&cost["avg_monthly_cost_3m"]), "trend":text(&cost["cost_trend"]),
        "resources":number(&account["signals"]["resources"]["resource_count"]),
        "env":text(&ownership["account_tags"]["Environment"]), "operations_contact":label,
        "account_owner":text(&ownership["account_ownership_tags"]["Owner"]),
        "resource_owners":owners, "recommendation":text(&account["recommendation"]), "warnings":warnings
    })
}

fn band(rows: &[Value], status: &str) -> String {
    let mut scores = rows
        .iter()
        .filter(|row| row["status"] == status)
        .map(|row| &row["score"]);
    let Some(first) = scores.next() else {
        return String::new();
    };
    let (mut low, mut high) = (first, first);
    for score in scores {
        if score.as_f64() < low.as_f64() {
            low = score;
        }
        if score.as_f64() > high.as_f64() {
            high = score;
        }
    }
    format!("{low}-{high}")
}

fn payload(rows: Vec<Value>, generated_at: &str) -> Value {
    let multi = rows
        .first()
        .is_some_and(|first| rows.iter().any(|row| row["target"] != first["target"]));
    let mut output = json!({"rows":null,"generated_at":generated_at,"multi_target":multi,
        "rendered_at":chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Micros,false)});
    output["rows"] = Value::Array(rows);
    output
}

pub(super) fn inactive(
    writer: &mut impl std::io::Write,
    targets: &[Value],
    metadata: &Value,
) -> Result<()> {
    let mut accounts = Vec::new();
    let mut generated = None;
    for target in targets {
        for task in rows(&target["tasks"]) {
            let report = &task["result"];
            if report["record_type"] != "inactive_account_report" {
                continue;
            }
            if generated.unwrap_or("").is_empty() {
                generated = Some(text(&target["generated_at"]));
            }
            accounts.extend(
                rows(&report["accounts"])
                    .map(|account| account_row(text(&target["target"]), account)),
            );
        }
    }
    let generated = generated.ok_or("inactive_account_html_report requires an 'inactive_account_report' task result in the target results")?;
    let statuses = [
        ("ACTIVE","Enough cost, resource, and usage signal to be considered in use."),
        ("POSSIBLY_INACTIVE","Some signals suggest low use. Review purpose and confirm with owners before taking action."),
        ("LIKELY_INACTIVE","Strong inactivity signals. Candidate for review and possible quarantine."),
    ].into_iter().map(|(status,description)|json!({"status":status,"description":description,"band":band(&accounts,status)})).collect::<Value>();
    let neutral = !accounts.is_empty()
        && accounts.iter().all(|row| {
            ["activity_score", "iam_usage_score"]
                .iter()
                .all(|score_key| row["scores"][score_key].as_f64() == Some(50.0))
        });
    let mut data = payload(accounts, generated);
    data["statuses"] = statuses;
    data["note"] = json!(if neutral {
        "Activity and IAM usage scores are neutral (50) for every account, so no CloudTrail-based signal contributed. Statuses reflect cost and resource signals only."
    } else {
        ""
    });
    document(
        writer,
        include_str!("../../../../../src/anvil/processors/inactive_account_html_report.html"),
        "AWS Inactive Accounts Report",
        metadata,
        &data,
    )
}

fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(flag) => *flag,
        Value::Number(number) => number.as_f64() != Some(0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(object) => !object.is_empty(),
    }
}

fn trail_summary(trails: &[Value], month: &str, failed: usize) -> Value {
    let accounts: HashSet<_> = trails
        .iter()
        .map(|trail| text(&trail["account_id"]))
        .collect();
    // Compensate for rounding during accumulation, as in Python's float sum.
    let (mut sum, mut correction) = (0.0_f64, 0.0);
    let mut missing = 0;
    for trail in trails {
        let Some(cost) = trail["cost"].as_f64() else {
            missing += 1;
            continue;
        };
        let next = sum + cost;
        correction += if sum.abs() >= cost.abs() {
            (sum - next) + cost
        } else {
            (cost - next) + sum
        };
        sum = next;
    }
    let total = format!("{:.2}", sum + correction)
        .parse::<f64>()
        .expect("formatted float");
    json!({"trail_count":trails.len(),"account_count":accounts.len(),"total_monthly_cost_usd":total,
        "trails_without_cost":missing,"cost_month":month,"failed_tasks":failed})
}

pub(super) fn cloudtrail(
    writer: &mut impl std::io::Write,
    targets: &[Value],
    metadata: &Value,
) -> Result<()> {
    let mut trails = Vec::new();
    let mut month = "";
    let mut generated = "";
    let mut failed = 0;
    let mut found = false;
    for target in targets {
        if generated.is_empty() {
            generated = text(&target["generated_at"]);
        }
        for entity in rows(&target["entities"]) {
            for task in
                rows(&entity["tasks"]).filter(|task| task["task_name"] == "list_non_org_cloudtrail")
            {
                found = true;
                let result = &task["result"];
                if task["status"] != "success" || !result.is_object() {
                    failed += 1;
                    continue;
                }
                if month.is_empty() {
                    month = text(&result["cost_month"]);
                }
                for trail in rows(&result["trails"]) {
                    let region = trail["home_region"]
                        .as_str()
                        .filter(|text| !text.is_empty())
                        .unwrap_or_else(|| text(&task["region"]));
                    trails.push(json!({
                        "target":text(&target["target"]),"account_name":text(&entity["name"]),
                        "account_id":text(&entity["id"]),"region":region,
                        "trail_name":text(&trail["trail_name"]),"trail_arn":text(&trail["trail_arn"]),
                        "is_multi_region":truthy(&trail["is_multi_region"]),
                        "cost":trail["estimated_monthly_cost_usd"].as_f64(),"cost_error":text(&result["cost_error"])
                    }));
                }
            }
        }
    }
    if !found {
        return Err("non_org_cloudtrail_html_report requires 'list_non_org_cloudtrail' task results in the target results".into());
    }
    let summary = trail_summary(&trails, month, failed);
    let mut data = payload(trails, generated);
    data["summary"] = summary;
    document(
        writer,
        include_str!("../../../../../src/anvil/processors/non_org_cloudtrail_html_report.html"),
        "AWS Non-Organization CloudTrail Report",
        metadata,
        &data,
    )
}
