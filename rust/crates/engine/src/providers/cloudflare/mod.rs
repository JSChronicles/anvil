//! Cloudflare accounts and zones use one global coordinate.
use super::{Cloud, ScopedTarget};
use anvil_task_contract::{Invocation, ProtocolResult, TaskResult, TaskStatus};
use reqwest::{
    Url,
    header::{HeaderMap, HeaderValue},
};
use serde_json::{Value, json};
use std::{collections::HashSet, time::Duration};

pub(super) const OPTIONS: &[&str] = &[
    "api_token_env",
    "api_key_env",
    "api_email_env",
    "base_url",
    "account_id",
];

fn id(value: &str) -> ProtocolResult<()> {
    if value.len() != 32 || !value.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return Err("Cloudflare IDs must contain 32 hexadecimal digits".into());
    }
    Ok(())
}

pub(super) fn validate_ids(plan: &Cloud) -> ProtocolResult<()> {
    for group in plan.include.iter().chain(plan.exclude.iter()) {
        let mut seen = HashSet::new();
        for value in group {
            id(value)?;
            if !seen.insert(value) {
                return Err("duplicate Cloudflare filter ID".into());
            }
        }
    }
    Ok(())
}

fn endpoint(options: &Value) -> ProtocolResult<Url> {
    let base = options["base_url"]
        .as_str()
        .map(str::to_owned)
        .or_else(|| variable("CLOUDFLARE_BASE_URL"))
        .unwrap_or_else(|| "https://api.cloudflare.com/client/v4".into());
    let url = Url::parse(&format!("{}/", base.trim_end_matches('/')))?;
    let local = url.scheme() == "http"
        && matches!(url.host_str(), Some("127.0.0.1" | "[::1]" | "localhost"));
    if !(url.scheme() == "https" || local)
        || url.query().is_some()
        || url.fragment().is_some()
        || url.host().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return Err("invalid Cloudflare base_url, expected HTTPS or local test server".into());
    }
    Ok(url)
}

pub(super) fn validate(plan: &Cloud, target: &Value) -> ProtocolResult<()> {
    validate_ids(plan)?;
    let opts = &plan.provider.options;
    let accounts = plan.provider.mode == "accounts";
    if !plan.regions.is_empty() && plan.regions != ["global"] {
        return Err("Cloudflare requires global".into());
    }
    if let Some(account) = opts["account_id"].as_str() {
        if accounts {
            return Err("Cloudflare account_id is supported only in zones mode".into());
        }
        id(account)?;
    }
    let key = opts.get("api_key_env").is_some();
    if key != opts.get("api_email_env").is_some() || key && opts.get("api_token_env").is_some() {
        return Err(
            "Cloudflare expects api_token_env or paired api_key_env and api_email_env".into(),
        );
    }
    endpoint(opts)?;
    for task in target["tasks"].as_array().into_iter().flatten() {
        let name = task["name"].as_str().unwrap_or_default();
        match name {
            "list_zone"
            | "list_account_member"
            | "remove_account_member"
            | "list_account_waf_ruleset"
                if !accounts =>
            {
                return Err(format!("{name} requires accounts mode").into());
            }
            "list_dns_record" | "list_zone_waf_ruleset" if accounts => {
                return Err(format!("{name} requires zones mode").into());
            }
            "list_zone" | "list_account_member" | "list_dns_record" | "remove_account_member" => (),
            _ => continue,
        }
        let field = |key: &str| {
            task["metadata"]
                .get(key)
                .or_else(|| target["metadata"].get(key))
        };
        if name != "remove_account_member"
            && field("max_results").is_some_and(|count| count.as_u64().unwrap_or(0) == 0)
        {
            return Err("Cloudflare metadata.max_results must be a positive integer".into());
        }
        if name == "remove_account_member"
            || name == "list_account_member" && field("members").is_some()
        {
            members(field("members"))?;
        }
    }
    Ok(())
}

fn members(values: Option<&Value>) -> ProtocolResult<Vec<&str>> {
    let mut seen = HashSet::new();
    let mut result = Vec::new();
    for value in values.and_then(Value::as_array).into_iter().flatten() {
        let item = value.as_str().unwrap_or_default().trim();
        if item.is_empty()
            || item == "."
            || item == ".."
            || item.contains(['/', '\\', '%', '?', '#'])
        {
            return Err("invalid Cloudflare member ID".into());
        }
        if seen.insert(item) {
            result.push(item)
        }
    }
    if result.is_empty() {
        return Err("expected a nonempty metadata.members array".into());
    }
    Ok(result)
}

fn variable(key: &str) -> Option<String> {
    std::env::var(key)
        .ok()
        .map(|text| text.trim().to_owned())
        .filter(|trimmed| !trimmed.is_empty())
}

pub struct Client {
    http: reqwest::Client,
    base: Url,
}
impl Client {
    pub(super) async fn new(opts: &Value) -> ProtocolResult<Self> {
        let mut headers = HeaderMap::new();
        let mut add = |name: &'static str, value: String| -> ProtocolResult<()> {
            let mut value = HeaderValue::from_str(&value)?;
            value.set_sensitive(true);
            headers.insert(name, value);
            Ok(())
        };
        let token = opts["api_token_env"]
            .as_str()
            .unwrap_or("CLOUDFLARE_API_TOKEN");
        if opts.get("api_key_env").is_none()
            && let Some(value) = crate::credentials::variable(token).await?
        {
            add("authorization", format!("Bearer {}", value.trim()))?;
        } else if opts.get("api_token_env").is_some() {
            return Err("missing configured Cloudflare API token".into());
        } else {
            let values = crate::credentials::pair(
                [
                    opts["api_key_env"].as_str().unwrap_or("CLOUDFLARE_API_KEY"),
                    opts["api_email_env"].as_str().unwrap_or("CLOUDFLARE_EMAIL"),
                ],
                None,
            )
            .await?;
            for (header, value) in ["x-auth-key", "x-auth-email"].into_iter().zip(values) {
                if value.trim().is_empty() {
                    return Err(
                        "set CLOUDFLARE_API_TOKEN or both CLOUDFLARE_API_KEY and CLOUDFLARE_EMAIL"
                            .into(),
                    );
                }
                add(header, value.trim().to_owned())?;
            }
        }
        Ok(Self {
            base: endpoint(opts)?,
            http: reqwest::Client::builder()
                .default_headers(headers)
                .redirect(reqwest::redirect::Policy::none())
                .timeout(Duration::from_secs(60))
                .build()?,
        })
    }

    async fn list(
        &self,
        path: &str,
        account: Option<&str>,
        limit: usize,
    ) -> ProtocolResult<Vec<Value>> {
        let size = if path.ends_with("dns_records") {
            100
        } else {
            50
        };
        let mut rows = Vec::new();
        for page in 1..=100_000u64 {
            let mut url = self.base.join(path)?;
            url.query_pairs_mut()
                .append_pair("page", &page.to_string())
                .append_pair("per_page", &size.to_string());
            if let Some(account) = account {
                url.query_pairs_mut().append_pair("account.id", account);
            }
            let response = self.http.get(url).send().await?.error_for_status()?;
            let mut data = response.json::<Value>().await?;
            if data["success"] == false {
                return Err("Cloudflare list request failed".into());
            }
            let items = data["result"]
                .as_array_mut()
                .ok_or("invalid Cloudflare list response")?;
            let count = items.len();
            rows.extend(items.drain(..).take(limit - rows.len()));
            if rows.len() == limit
                || count == 0
                || data["result_info"]["total_pages"]
                    .as_u64()
                    .map_or(count < size, |total| page >= total)
            {
                return Ok(rows);
            }
        }
        Err("Cloudflare pagination did not finish".into())
    }

    pub(super) async fn resolve(&self, plan: &Cloud) -> ProtocolResult<Vec<ScopedTarget>> {
        let zones = plan.provider.mode == "zones";
        let account = plan.provider.options["account_id"].as_str();
        let rows = if let Some(ids) = &plan.include {
            ids.iter().map(|value| json!({"id":value})).collect()
        } else {
            self.list(&plan.provider.mode, account, usize::MAX).await?
        };
        let mut targets = Vec::new();
        let mut seen = HashSet::new();
        for row in &rows {
            let value = row["id"].as_str().ok_or("missing Cloudflare target ID")?;
            id(value)?;
            if !seen.insert(value) {
                return Err("duplicate Cloudflare discovery ID".into());
            }
            let mut metadata = serde_json::Map::new();
            if zones {
                metadata.insert("zone_id".into(), json!(value));
                if let Some(parent) = row["account"]["id"].as_str().or(account) {
                    id(parent)?;
                    if account.is_some_and(|expected| parent != expected) {
                        return Err("Cloudflare zone belongs to a different account".into());
                    }
                    metadata.insert("account_id".into(), json!(parent));
                }
                for (key, field) in [
                    ("account_name", &row["account"]["name"]),
                    ("zone_status", &row["status"]),
                ] {
                    if field.is_string() {
                        metadata.insert(key.into(), field.clone());
                    }
                }
            } else {
                metadata.insert("account_id".into(), json!(value));
            }
            targets.push(ScopedTarget {
                id: value.into(),
                name: row["name"]
                    .as_str()
                    .filter(|text| !text.is_empty())
                    .unwrap_or(value)
                    .into(),
                kind: if zones { "zone" } else { "account" }.into(),
                regions: plan.regions.clone(),
                metadata,
            });
        }
        if plan.include.is_none() {
            targets.sort_by(|left, right| left.id.cmp(&right.id));
        }
        if let Some(exclude) = &plan.exclude {
            if exclude
                .iter()
                .any(|identifier| !seen.contains(identifier.as_str()))
            {
                return Err("unknown excluded Cloudflare ID".into());
            }
            targets.retain(|target| !exclude.contains(&target.id));
        }
        Ok(targets)
    }

    pub(super) async fn run(&self, call: &Invocation) -> ProtocolResult<TaskResult> {
        let target = &call.execution_target_id;
        let limit = call
            .metadata
            .get("max_results")
            .and_then(Value::as_u64)
            .unwrap_or(1000) as usize;
        let (data, action) = match call.task_name.as_str() {
            "list_account_waf_ruleset" | "list_zone_waf_ruleset" => {
                let scope = if call.task_name == "list_account_waf_ruleset" {
                    "account"
                } else {
                    "zone"
                };
                if call.execution_target_type != scope {
                    return Err(format!("{} requires a {scope} target", call.task_name).into());
                }
                let rulesets = self.waf_rulesets(scope, target).await?;
                (
                    json!({"ruleset_count":rulesets.len(),"rulesets":rulesets}),
                    format!(
                        "Found {} WAF ruleset(s) on Cloudflare {scope} {}",
                        rulesets.len(),
                        call.execution_target_name
                    ),
                )
            }
            "list_zone" => {
                let rows = self.list("zones", Some(target), limit).await?;
                (
                    json!({"zone_count":rows.len(),"zones":rows}),
                    format!(
                        "Listed {} Cloudflare zone(s) for account {target} region global",
                        rows.len()
                    ),
                )
            }
            "list_dns_record" => {
                let rows = self
                    .list(&format!("zones/{target}/dns_records"), None, limit)
                    .await?;
                (
                    json!({"record_count":rows.len(),"records":rows}),
                    format!(
                        "Listed {} Cloudflare DNS record(s) for zone {target} region global",
                        rows.len()
                    ),
                )
            }
            "list_account_member" => {
                let mut rows = self
                    .list(&format!("accounts/{target}/members"), None, limit)
                    .await?;
                let mut unmatched = Vec::new();
                if let Some(values) = call.metadata.get("members") {
                    let mut matched = Vec::new();
                    for member in members(Some(values))? {
                        if let Some(row) = rows.iter().find(|record| record["id"] == member) {
                            matched.push(row.clone())
                        } else {
                            unmatched.push(member)
                        }
                    }
                    rows = matched;
                }
                (
                    json!({"member_count":rows.len(),"members":rows,"unmatched_members":unmatched}),
                    format!(
                        "Listed {} Cloudflare account member(s) for {target} region global",
                        rows.len()
                    ),
                )
            }
            "remove_account_member" => return self.remove(call).await,
            _ => return Err("unknown Cloudflare task".into()),
        };
        let mut result = TaskResult::success(call, data);
        result.actions.push(action);
        Ok(result)
    }

    async fn waf_rulesets(&self, scope: &str, target: &str) -> ProtocolResult<Vec<Value>> {
        let mut rulesets = Vec::new();
        for phase in [
            "http_request_firewall_managed",
            "http_request_firewall_custom",
            "http_ratelimit",
        ] {
            let url = self.base.join(&format!(
                "{scope}s/{target}/rulesets/phases/{phase}/entrypoint"
            ))?;
            let response = self.http.get(url).send().await?;
            if response.status().as_u16() == 404 {
                continue;
            }
            let data: Value = response.error_for_status()?.json().await?;
            let ruleset = data
                .get("result")
                .filter(|value| value.is_object())
                .ok_or("invalid Cloudflare WAF ruleset response")?;
            if data["success"] == false {
                return Err("Cloudflare WAF ruleset request failed".into());
            }
            let rules = ruleset["rules"]
                .as_array()
                .map(Vec::as_slice)
                .unwrap_or_default();
            rulesets.push(json!({"id":ruleset["id"],"name":ruleset["name"],"phase":phase,"kind":ruleset["kind"],"rule_count":rules.len(),"enabled_rule_count":rules.iter().filter(|rule| rule["enabled"] != false).count()}));
        }
        Ok(rulesets)
    }

    async fn remove(&self, call: &Invocation) -> ProtocolResult<TaskResult> {
        let target = &call.execution_target_id;
        let selected = members(call.metadata.get("members"))?;
        let mut rows = Vec::new();
        let mut actions = Vec::new();
        let mut failed = 0;
        for &member in &selected {
            let (status, verb) = if call.dry_run {
                ("planned", "(dry-run) Would remove")
            } else {
                let mut url = self.base.join(&format!("accounts/{target}/members"))?;
                url.path_segments_mut()
                    .map_err(|_| "invalid Cloudflare endpoint")?
                    .push(member);
                let success = match self.http.delete(url).send().await {
                    Ok(response) if response.status().is_success() => response
                        .json::<Value>()
                        .await
                        .is_ok_and(|response| response["success"] == true),
                    _ => false,
                };
                if !success {
                    rows.push(json!({"id":member,"status":"failed","error":"APIError"}));
                    failed += 1;
                    continue;
                }
                ("removed", "Removed")
            };
            actions.push(format!(
                "{verb} Cloudflare account member {member} from account {target}"
            ));
            rows.push(json!({"id":member,"status":status}));
        }
        let planned = if call.dry_run { selected.len() } else { 0 };
        let mut result = TaskResult::success(
            call,
            json!({"requested_count":selected.len(),"planned_count":planned,"failed_count":failed,"removed_count":selected.len()-failed-planned,"members":rows}),
        );
        result.actions = actions;
        if failed > 0 {
            result.status = TaskStatus::Error;
            result.error =
                Some("remove_account_member failed for one or more Cloudflare members".into());
        }
        Ok(result)
    }
}
