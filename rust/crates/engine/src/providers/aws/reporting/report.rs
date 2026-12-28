use super::*;

fn merge(counts: &mut BTreeMap<String, usize>, value: &Value) {
    for (key, value) in value.as_object().into_iter().flatten() {
        if let Some(number) = value.as_u64() {
            *counts.entry(key.clone()).or_default() += number as usize;
        }
    }
}
fn aggregate(id: &str, regional: &[Value]) -> Value {
    let mut counts = BTreeMap::new();
    let mut owners = BTreeMap::new();
    let mut owned = Vec::new();
    let mut regions = Vec::new();
    let mut warnings = Vec::new();
    let (mut recognized, mut missing) = (0, 0);
    let mut complete = true;
    let mut found = false;
    for row in regional.iter().filter(|record| record["account_id"] == id) {
        found = true;
        complete &= row["resource_count_complete"] == true;
        if let Some(region) = row["region"].as_str() {
            regions.push(region);
        }
        merge(&mut counts, &row["resource_counts"]);
        let ownership = &row["resource_ownership"];
        merge(&mut owners, &ownership["owner_counts"]);
        recognized += ownership["recognized_owner_resource_count"]
            .as_u64()
            .unwrap_or_default();
        missing += ownership["resources_without_recognized_owner_count"]
            .as_u64()
            .unwrap_or_default();
        owned.extend(
            ownership["owned_resources"]
                .as_array()
                .into_iter()
                .flatten()
                .filter(|record| record.is_object()),
        );
        warnings.extend(row["warnings"].as_array().into_iter().flatten().cloned());
    }
    if !found {
        complete = false;
        warnings.push(json!(format!(
            "No regional resource results were received for account {id}"
        )));
    }
    regions.sort();
    owned.sort_by(|left, right| {
        left["resource_arn"]
            .as_str()
            .cmp(&right["resource_arn"].as_str())
    });
    let total = counts.values().sum::<usize>();
    json!({"regions_scanned":regions,"resource_count":total,"resource_counts":counts,
        "resource_score":resources::score(total,complete),"resource_count_complete":complete,
        "resource_ownership":{"owner_counts":owners,"recognized_owner_resource_count":recognized,
        "resources_without_recognized_owner_count":missing,"owned_resources":owned},"warnings":warnings})
}
fn signal(map: &Value, id: &str, keys: &[&str]) -> Value {
    if map[id].is_object() {
        return map[id].clone();
    }
    let mut value = json!({"warnings":[format!("No signal result was received for account {id}")]});
    for &key in keys {
        value[key] = json!(50);
    }
    value
}
fn assess(
    account: &Value,
    costs: &Value,
    activity: &Value,
    regional: &[Value],
) -> RunResult<Value> {
    let id = account["account_id"].as_str().ok_or("missing account ID")?;
    let mut cost = signal(costs, id, &["cost_score"]);
    let mut activity = signal(activity, id, &["activity_score", "iam_usage_score"]);
    let mut resources = aggregate(id, regional);
    let mut scores = json!({});
    let mut weighted = 0.;
    for (source, key, weight) in [
        (&cost, "cost_score", 25.),
        (&activity, "activity_score", 30.),
        (&activity, "iam_usage_score", 30.),
        (&resources, "resource_score", 15.),
    ] {
        let score = source
            .get(key)
            .unwrap_or(&json!(50))
            .as_i64()
            .ok_or_else(|| format!("inactive_account_report received a non-integer {key}"))?;
        scores[key] = json!(score);
        weighted += score as f64 * weight;
    }
    let final_score = (weighted / 100.).round_ties_even() as i64;
    let (status, message) = match final_score {
        75.. => (
            "LIKELY_INACTIVE",
            "Candidate for review and possible quarantine.",
        ),
        45.. => (
            "POSSIBLY_INACTIVE",
            "Review activity and resource purpose before taking action.",
        ),
        _ => ("ACTIVE", "No action recommended."),
    };
    let mut warnings = Vec::new();
    for source in [account, &cost, &activity, &resources] {
        if let Some(values) = source.get("warnings") {
            warnings.extend(
                values
                    .as_array()
                    .ok_or("inactive_account_report received non-list warnings")?
                    .iter()
                    .cloned(),
            );
        }
    }
    for source in [&mut cost, &mut activity, &mut resources] {
        source.as_object_mut().unwrap().remove("warnings");
    }
    let ownership = resources
        .as_object_mut()
        .unwrap()
        .remove("resource_ownership");
    let contact = &account["operations_contact"];
    let mut recommendation = message.to_owned();
    if status != "ACTIVE" {
        let mut parts = Vec::new();
        if let Some(name) = contact["name"].as_str().filter(|text| !text.is_empty()) {
            parts.push(name.to_owned());
        }
        if let Some(email) = contact["email"].as_str().filter(|text| !text.is_empty()) {
            parts.push(format!("<{email}>"));
        }
        if !parts.is_empty() {
            recommendation += &format!(
                " Confirm with the account Operations contact: {}.",
                parts.join(" ")
            );
        }
    }
    if !warnings.is_empty() {
        recommendation += " Telemetry is incomplete; verify manually.";
    }
    Ok(
        json!({"account_id":id,"account_name":account.get("account_name").unwrap_or(&account["account_id"]),"status":status,"final_score":final_score,"scores":scores,
        "signals":{"cost":cost,"activity":activity,"resources":resources},
        "ownership_context":{"account_ownership_tags":account.get("ownership_tags").unwrap_or(&json!({})),
        "account_tags":account.get("tags").unwrap_or(&json!({})),"operations_contact":contact,"resource_ownership":ownership},
        "recommendation":recommendation,"warnings":warnings}),
    )
}
pub(in crate::providers::aws) fn run(call: &Invocation) -> RunResult<TaskResult> {
    let accounts = accounts(call)?;
    let data = &call.dependency_data;
    let costs = data
        .get("costs")
        .filter(|value| value.is_object())
        .ok_or("inactive_account_report requires dependency_data.costs")?;
    let empty = json!({});
    let activity = data.get("activity").unwrap_or(&empty);
    if !activity.is_object() {
        return Err("inactive_account_report requires dependency_data.activity".into());
    }
    let raw = data.get("regional_resources").unwrap_or(&Value::Null);
    let regional = raw
        .as_array()
        .map_or(std::slice::from_ref(raw), Vec::as_slice);
    if !regional.iter().all(Value::is_object) {
        return Err("inactive_account_report dependency_data.regional_resources must contain regional result mappings".into());
    }
    let rows = accounts
        .iter()
        .map(|account| assess(account, costs, activity, regional))
        .collect::<RunResult<Vec<_>>>()?;
    let mut summary = json!({"account_count":rows.len()});
    for status in ["ACTIVE", "POSSIBLY_INACTIVE", "LIKELY_INACTIVE"] {
        summary[status] = json!(rows.iter().filter(|row| row["status"] == status).count());
    }
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Built inactive-account report for configured target {} for {} accounts",
            call.execution_target_id,
            rows.len()
        ),
    );
    done(
        call,
        json!({"record_type":"inactive_account_report","summary":summary,"accounts":rows}),
        format!(
            "Built inactive-account report for {} AWS account(s)",
            rows.len()
        ),
    )
}
