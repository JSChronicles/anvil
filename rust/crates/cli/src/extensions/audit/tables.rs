use super::{Inventory, Result, Sidecars, document, rows, text};
use chrono::{DateTime, NaiveDate, NaiveDateTime, SecondsFormat, Utc};
use serde_json::{Value, json};
use std::collections::HashSet;

const TEMPLATE: &str = include_str!("../../../../../../src/anvil/processors/_report_common.html");

fn activity(inactive: &Value, unknown: &'static str) -> &'static str {
    match inactive.as_bool() {
        Some(true) => "Inactive",
        Some(false) => "Below threshold",
        None => unknown,
    }
}
fn date(value: &Value) -> String {
    text(value).chars().take(10).collect()
}

fn user_row(user: &Value, threshold: Option<i64>, days: u64) -> Result<Value> {
    let keys = &user["access_keys"];
    let active: Vec<_> = rows(keys).filter(|key| key["status"] == "Active").collect();
    let unused = |value: &Value| {
        value
            .as_i64()
            .zip(threshold)
            .is_some_and(|(age, limit)| age >= limit)
    };
    let unused_ids: Vec<_> = active
        .iter()
        .filter(|key| unused(&key["inactive_days"]))
        .map(|key| &key["access_key_id"])
        .collect();
    let known = threshold.is_some()
        && active
            .iter()
            .all(|key| key["inactive_days"].as_i64().is_some());
    let unused_password = user["console_access"] == true && unused(&user["password_inactive_days"]);
    let oldest = active
        .iter()
        .map(|key| key["age_days"].as_u64().unwrap_or(0))
        .max();
    let old = oldest.is_some_and(|age| age >= days);
    let no_access = user["no_console_or_active_keys"]
        .as_bool()
        .unwrap_or_else(|| user["console_access"] == false && keys.is_array() && active.is_empty());
    let descriptions = rows(keys)
        .map(|key| {
            let last = date(&key["last_used"]);
            let used = if last.is_empty() { "never used" } else { &last };
            let finding = if unused_ids.contains(&&key["access_key_id"]) {
                format!(", unused for {}d", key["inactive_days"])
            } else {
                String::new()
            };
            let age = if key["age_days"].is_null() {
                "None".to_owned()
            } else {
                key["age_days"].to_string()
            };
            format!(
                "{} {}, {age}d old, last used {used}{finding}",
                text(&key["access_key_id"]),
                text(&key["status"]).to_lowercase()
            )
        })
        .collect::<Vec<_>>()
        .join("; ");
    let tags = rows(&user["tags"])
        .map(|tag| format!("{}={}", text(&tag["key"]), text(&tag["value"])))
        .collect::<Vec<_>>()
        .join(", ");
    Ok(json!({
        "user": text(&user["user_name"]),
        "activity": activity(&user["inactive"],"Not evaluated"),
        "last_used": date(&user["last_used_at"]),
        "inactive_days": user.get("inactive_days").cloned().unwrap_or(json!("")),
        "console": if user["console_access"] == true { "Yes" } else { "No" },
        "last_sign_in": date(&user["password_last_used"]),
        "password_inactive_days": user["password_inactive_days"],
        "active_keys": active.len(),
        "unused_active_keys": (known || !unused_ids.is_empty()).then_some(unused_ids.len()),
        "unused_active_key_ids": unused_ids,
        "oldest_active_days": oldest.map_or(json!(""),Value::from),
        "keys": if descriptions.is_empty() { "None" } else { &descriptions },
        "tags": if tags.is_empty() { "No tags" } else { &tags },
        "f_console": user["console_access"] == true,
        "f_active": !active.is_empty(),
        "f_unused_active_key": !unused_ids.is_empty(),
        "f_unused_console_password": unused_password,
        "f_old": old,
        "f_inactive": user["inactive"] == true,
        "f_no_console_or_active_keys": no_access,
        "flagged": old || user["inactive"] == true || !unused_ids.is_empty() || unused_password,
    }))
}

fn role_row(role: Value, threshold: &Value) -> Result<Value> {
    let inactive = role
        .get("inactive")
        .cloned()
        .ok_or("missing role inactivity finding")?;
    if threshold.is_null() || role.get("role_name").is_none() {
        return Err("missing role name or inactivity threshold".into());
    }
    let mut row = role;
    row["activity"] = json!(activity(&inactive, "No recorded use"));
    row["threshold_days"] = threshold.clone();
    row["f_inactive"] = json!(inactive == true);
    row["flagged"] = json!(inactive == true);
    row["f_no_recorded_use"] = json!(inactive.is_null());
    Ok(row)
}

fn expiry(value: &str) -> Option<DateTime<Utc>> {
    if let Ok(when) = DateTime::parse_from_rfc3339(value) {
        return Some(when.to_utc());
    }
    let naive = NaiveDateTime::parse_from_str(&value.replace(' ', "T"), "%Y-%m-%dT%H:%M:%S%.f")
        .or_else(|_| NaiveDate::parse_from_str(value, "%Y-%m-%d").map(|date| date.into()))
        .ok()?;
    Some(naive.and_utc())
}

fn amount(value: &Value) -> Result<f64> {
    if value.is_null() || value == "" {
        return Ok(0.0);
    }
    let number = match value.as_f64() {
        Some(number) => number,
        None => text(value).parse()?,
    };
    if !number.is_finite() {
        return Err("invalid numeric report value".into());
    }
    Ok(number)
}

fn domain_row(domain: &Value, days: u64, now: DateTime<Utc>) -> Result<Value> {
    let remaining = expiry(text(&domain["expiry"]))
        .map(|when| (when.timestamp_micros() - now.timestamp_micros()).div_euclid(86_400_000_000));
    let expiring =
        remaining.is_some_and(|remaining| remaining <= 0 || remaining.unsigned_abs() <= days);
    let renew = domain["auto_renew"] == true;
    let cost = amount(&domain["cost"])?;
    Ok(json!({
        "domain": text(&domain["domain_name"]),
        "auto_renew": if renew{"Yes" } else { "No" },
        "expiry": date(&domain["expiry"]),
        "days_to_expiry": remaining,
        "last_bill_date": date(&domain["last_bill_date"]),
        "cost": format!("{cost:.2}").parse::<f64>()?,
        "f_no_renew": !renew,
        "f_expiring": expiring,
        "flagged": expiring && !renew,
    }))
}

fn storage(inventory: &[Inventory], records: &mut Vec<Value>) -> Result<Value> {
    let mut totals = json!({});
    for org in inventory
        .iter()
        .flat_map(|item| rows(&item.payload["orgs"]))
    {
        let name = text(&org["org"]);
        totals[name] = json!(amount(&org["total_tb"])?);
        let accounts = &org["accounts"];
        let mut total = 0.0;
        for account in rows(accounts) {
            total += amount(&account["storage_bytes"])?;
        }
        for account in rows(accounts) {
            let share = if total == 0.0 {
                0.0
            } else {
                100.0 * amount(&account["storage_bytes"])? / total
            };
            records.push(json!({
                "org": name,
                "account_id": text(&account["account_id"]),
                "storage_tb": amount(&account["storage_tb"])?,
                "share_pct": format!("{share:.1}").parse::<f64>()?,
                "export_date": text(&org["export_date"]),
            }));
        }
    }
    records.sort_by(|left, right| {
        right["storage_tb"]
            .as_f64()
            .partial_cmp(&left["storage_tb"].as_f64())
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| text(&left["org"]).cmp(text(&right["org"])))
            .then_with(|| text(&left["account_id"]).cmp(text(&right["account_id"])))
    });
    Ok(totals)
}

fn summarize(kind: &str, records: &[Value]) -> Result<Value> {
    let count = |key: &str| records.iter().filter(|row| row[key] == true).count();
    let sum = |key: &str| {
        records
            .iter()
            .filter_map(|row| row[key].as_u64())
            .sum::<u64>()
    };
    let accounts = || {
        records
            .iter()
            .map(|row| (text(&row["org"]), text(&row["account_id"])))
            .collect::<HashSet<_>>()
            .len()
    };
    Ok(match kind {
        "roles" => {
            json!({
                "roles": records.len(),
                "inactive_roles": count("f_inactive"),
                "roles_without_recorded_use": count("f_no_recorded_use"),
            })
        }
        "users" => {
            json!({
                "users": records.len(),
                "accounts": accounts(),
                "console": count("f_console"),
                "active_keys": sum("active_keys"),
                "unused_active_keys": sum("unused_active_keys"),
                "unused_console_passwords": count("f_unused_console_password"),
                "old_active_keys": count("f_old"),
                "inactive_users": count("f_inactive"),
                "users_without_console_or_active_keys": count("f_no_console_or_active_keys"),
            })
        }
        _ => {
            let total = records
                .iter()
                .filter_map(|row| row["cost"].as_f64())
                .sum::<f64>();
            json!({
                "domains": records.len(),
                "accounts": accounts(),
                "total_cost": format!("{total:.2}").parse::<f64>()?,
                "no_auto_renew": count("f_no_renew"),
                "expiring": count("f_expiring"),
            })
        }
    })
}

pub(super) fn render(
    writer: &mut impl std::io::Write,
    processor: &str,
    inventory: Vec<Inventory>,
    errors: Vec<Value>,
    metadata: &Value,
    now: DateTime<Utc>,
) -> Result<Sidecars> {
    let (kind, default_title, layout, option) = match processor {
        "iam_users_report" => (
            "users",
            "IAM Users Audit",
            include_str!("iam_users.json"),
            Some(("old_key_days", 75)),
        ),
        "iam_roles_report" => (
            "roles",
            "IAM Roles Audit",
            include_str!("iam_roles.json"),
            None,
        ),
        "r53_domain_billing_report" => (
            "domains",
            "Route 53 Domain Billing Audit",
            include_str!("r53_domain_billing.json"),
            Some(("expiring_days", 90)),
        ),
        "s3_storage_report" => (
            "storage",
            "S3 Storage Audit",
            include_str!("s3_storage.json"),
            None,
        ),
        _ => return Err("unknown table report".into()),
    };
    let generated = now.to_rfc3339_opts(SecondsFormat::Micros, false);
    let title = text(&metadata["title"]).trim();
    let mut data = json!({
        "title": if title.is_empty() { default_title } else { title},
        "generated_at": generated,
    });
    let mut days = 0;
    if let Some((key, default)) = option {
        days = match metadata.get(key) {
            None => default,
            Some(value) => value
                .as_u64()
                .filter(|value| *value > 0)
                .ok_or_else(|| format!("processor metadata.{key} must be a positive integer"))?,
        };
        data[key] = json!(days);
    }
    let mut records = Vec::new();
    if kind == "storage" {
        data["org_totals_tb"] = storage(&inventory, &mut records)?;
    } else {
        for mut item in inventory {
            let threshold = item.payload["inactive_days"].clone();
            let Some(resources) = item.payload.get_mut(kind) else {
                continue;
            };
            for resource in super::owned_objects(resources.take()) {
                let mut row = match kind {
                    "users" => user_row(&resource, threshold.as_i64(), days)?,
                    "roles" => role_row(resource, &threshold)?,
                    _ => domain_row(&resource, days, now)?,
                };
                row["org"] = json!(item.org);
                row["account"] = json!(item.account);
                row["account_id"] = json!(item.id);
                records.push(row);
            }
        }
        if kind == "domains" {
            records.sort_by(|left, right| {
                left["days_to_expiry"]
                    .as_i64()
                    .unwrap_or(i64::MAX)
                    .cmp(&right["days_to_expiry"].as_i64().unwrap_or(i64::MAX))
                    .then_with(|| text(&left["domain"]).cmp(text(&right["domain"])))
            });
        } else {
            let key = if kind == "users" { "user" } else { "role_name" };
            records.sort_by_cached_key(|row| {
                (
                    text(&row["org"]).to_owned(),
                    text(&row["account"]).to_lowercase(),
                    text(&row[key]).to_lowercase(),
                )
            });
        }
        data["summary"] = summarize(kind, &records)?;
    }

    let mut viewer: Value = serde_json::from_str(&layout.replace("__DAYS__", &days.to_string()))?;
    let subtitle = viewer
        .as_object_mut()
        .ok_or("invalid report layout")?
        .remove("subtitle")
        .ok_or("missing report subtitle")?;
    viewer["rows"] = Value::Array(records);
    viewer["errors"] = Value::Array(errors);
    viewer["generated_at"] = json!(generated);
    document(
        writer,
        &TEMPLATE.replace("__SUBTITLE__", text(&subtitle)),
        default_title,
        metadata,
        &viewer,
    )?;
    data["rows"] = viewer["rows"].take();
    data["collection_errors"] = viewer["errors"].take();
    Ok(Sidecars { data, csv: None })
}
