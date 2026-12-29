// Datadog organization API operations used by Anvil's stock tasks.

use std::collections::HashSet;

use anvil_task_contract::{Invocation, ProtocolResult, TaskResult};
use chrono::{DateTime, Timelike};
use reqwest::header::{HeaderMap, HeaderValue};
use reqwest::{Client, Method, Url};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize)]
pub(crate) struct Settings {
    pub(crate) site: String,
    api_key_env: String,
    app_key_env: String,
}

pub(crate) struct Session {
    client: Client,
    endpoint: Url,
    headers: HeaderMap,
}

#[derive(Debug)]
struct HttpFailure(reqwest::StatusCode);

impl std::fmt::Display for HttpFailure {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(formatter, "HTTP {}", self.0)
    }
}

impl std::error::Error for HttpFailure {}

impl Settings {
    pub(crate) fn validate_settings(&self) -> ProtocolResult<()> {
        if !matches!(
            self.site.as_str(),
            "datadoghq.com"
                | "datadoghq.eu"
                | "ddog-gov.com"
                | "ap1.datadoghq.com"
                | "ap2.datadoghq.com"
                | "uk1.datadoghq.com"
                | "us2.ddog-gov.com"
                | "us3.datadoghq.com"
                | "us5.datadoghq.com"
        ) {
            return Err("unsupported Datadog site".into());
        }
        for key in [&self.api_key_env, &self.app_key_env] {
            if key.is_empty()
                || key.starts_with(|character: char| character.is_ascii_digit())
                || !key
                    .bytes()
                    .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_')
            {
                return Err("invalid Datadog credential environment variable name".into());
            }
        }
        Ok(())
    }

    pub(crate) async fn open(&self, client: Client) -> ProtocolResult<Session> {
        self.validate_settings()?;
        let endpoint = Url::parse(&format!("https://api.{}/", self.site))?;
        let mut headers = HeaderMap::new();
        let mut missing = Vec::new();
        let values = crate::credentials::pair(
            [&self.api_key_env, &self.app_key_env],
            Some(["api_key", "app_key"]),
        )
        .await?;
        for ((header, variable, label), value) in [
            ("dd-api-key", &self.api_key_env, "API key"),
            ("dd-application-key", &self.app_key_env, "application key"),
        ]
        .into_iter()
        .zip(values)
        {
            if value.trim().is_empty() {
                missing.push(format!("{variable} ({label})"));
                continue;
            }
            let mut value = HeaderValue::from_str(value.trim())
                .map_err(|_| format!("Datadog credential {variable} is not a valid header"))?;
            value.set_sensitive(true);
            headers.insert(header, value);
        }
        if !missing.is_empty() {
            return Err(format!(
                "Datadog credential environment variables are missing or empty: {}.",
                missing.join(", ")
            )
            .into());
        }
        Ok(Session {
            client,
            endpoint,
            headers,
        })
    }
}

impl Session {
    async fn request(&self, method: Method, url: Url) -> ProtocolResult<reqwest::Response> {
        let response = self
            .client
            .request(method, url)
            .headers(self.headers.clone())
            .send()
            .await
            .map_err(|error| error.without_url())?;
        let status = response.status();
        if !status.is_success() {
            return Err(Box::new(HttpFailure(status)));
        }
        Ok(response)
    }

    async fn get(&self, path: &str, query: &[(&str, usize)]) -> ProtocolResult<Value> {
        let mut url = self.endpoint.join(path)?;
        if !query.is_empty() {
            url.query_pairs_mut()
                .extend_pairs(query.iter().map(|(key, value)| (*key, value.to_string())));
        }
        Ok(self
            .request(Method::GET, url)
            .await?
            .json()
            .await
            .map_err(|error| error.without_url())?)
    }

    pub(crate) async fn validate(&self) -> ProtocolResult<()> {
        let response = self.get("api/v2/validate_keys", &[]).await?;
        if response["status"] != "ok" {
            return Err("Datadog authentication validation returned an unexpected status.".into());
        }
        Ok(())
    }

    async fn users(&self, maximum: usize) -> ProtocolResult<Vec<Value>> {
        let page_size = maximum.min(100);
        let mut users = Vec::new();
        for page in 0.. {
            let payload = self
                .get(
                    "api/v2/users",
                    &[("page[size]", page_size), ("page[number]", page)],
                )
                .await?;
            let total = payload
                .pointer("/meta/page/total_filtered_count")
                .and_then(Value::as_u64);
            let rows = collection(payload, Some("data"), "list_user")?;
            let finished = rows.len() < page_size;
            users.extend(rows.into_iter().take(maximum - users.len()).map(|mut row| {
                if let Some(attributes) = row.get_mut("attributes") {
                    normalize_dates(
                        attributes,
                        &["created_at", "modified_at", "last_login_time"],
                    );
                }
                row
            }));
            if finished
                || users.len() >= maximum
                || total.is_some_and(|total| users.len() as u64 >= total)
            {
                break;
            }
        }
        Ok(users)
    }

    async fn disable_users(&self, task: &Invocation) -> ProtocolResult<TaskResult> {
        let selected = selectors(task, true)?.expect("required selectors");
        let mut actions = Vec::new();
        let mut users = Vec::new();
        let mut disabled = 0;
        let mut failed = 0;
        for user_id in selected {
            if task.dry_run {
                let message = format!("(dry-run) Would disable Datadog user {user_id}");
                anvil_task_contract::log("INFO", &message);
                actions.push(message);
                users.push(json!({"id": user_id, "status": "planned"}));
                continue;
            }
            if matches!(user_id, "." | "..") {
                failed += 1;
                users.push(json!({"id": user_id, "status": "failed", "error": "ApiException"}));
                continue;
            }
            let mut url = self.endpoint.join("api/v2/users/")?;
            url.path_segments_mut()
                .expect("Datadog base URL")
                .pop_if_empty()
                .push(user_id);
            match self.request(Method::DELETE, url).await {
                Ok(_) => {
                    disabled += 1;
                    users.push(json!({"id": user_id, "status": "disabled"}));
                    let message = format!("Disabled Datadog user {user_id}");
                    anvil_task_contract::log("INFO", &message);
                    actions.push(message);
                }
                Err(error) => {
                    failed += 1;
                    let error_name = match error
                        .downcast_ref::<HttpFailure>()
                        .map(|failure| failure.0.as_u16())
                    {
                        Some(401) => "UnauthorizedException",
                        Some(403) => "ForbiddenException",
                        Some(404) => "NotFoundException",
                        Some(500..=599) => "ServiceException",
                        _ => "ApiException",
                    };
                    users.push(json!({"id": user_id, "status": "failed", "error": error_name}));
                }
            }
        }
        let data = json!({
            "requested_count": users.len(),
            "planned_count": if task.dry_run { users.len() } else { 0 },
            "disabled_count": disabled,
            "failed_count": failed,
            "users": users,
        });
        let mut result = if failed == 0 {
            TaskResult::success(task, data)
        } else {
            let mut result = TaskResult::failure(
                task,
                "disable_user failed for one or more Datadog users".into(),
            );
            result.result = Some(data);
            result
        };
        result.actions = actions;
        Ok(result)
    }
}

fn collection(mut data: Value, field: Option<&str>, task: &str) -> ProtocolResult<Vec<Value>> {
    if let Some(field) = field {
        data = data[field].take();
        if data.is_null() {
            return Ok(Vec::new());
        }
    }
    match data {
        Value::Array(rows) => Ok(rows),
        _ => Err(format!("{task} received an invalid Datadog collection").into()),
    }
}

fn normalize_dates(row: &mut Value, fields: &[&str]) {
    for field in fields {
        if let Some(value) = row.get_mut(*field)
            && let Some(text) = value.as_str()
            && let Ok(timestamp) = DateTime::parse_from_rfc3339(text)
        {
            // Match the Python SDK's datetime values after json_safe calls str().
            let format = if timestamp.nanosecond() / 1_000 == 0 {
                "%Y-%m-%d %H:%M:%S%:z"
            } else {
                "%Y-%m-%d %H:%M:%S%.6f%:z"
            };
            *value = json!(timestamp.format(format).to_string());
        }
    }
}

fn selectors(task: &Invocation, required: bool) -> ProtocolResult<Option<Vec<&str>>> {
    let name = &task.task_name;
    let Some(value) = task.metadata.get("users").filter(|value| !value.is_null()) else {
        return if required {
            Err(format!("{name} requires metadata.users to be a non-empty array").into())
        } else {
            Ok(None)
        };
    };
    let items = value
        .as_array()
        .filter(|items| !items.is_empty())
        .ok_or_else(|| format!("{name} expects metadata.users to be a non-empty array"))?;
    let mut seen = HashSet::new();
    let mut selected = Vec::new();
    for item in items {
        let id = item
            .as_str()
            .map(str::trim)
            .filter(|id| !id.is_empty())
            .ok_or_else(|| {
                format!("{name} expects metadata.users to contain only non-empty strings")
            })?;
        if seen.insert(id) {
            selected.push(id);
        }
    }
    Ok(Some(selected))
}

fn maximum(task: &Invocation) -> ProtocolResult<usize> {
    let maximum = match task.metadata.get("max_results") {
        None => 1_000,
        Some(value) => value
            .as_u64()
            .and_then(|number| usize::try_from(number).ok())
            .filter(|number| *number != 0)
            .ok_or_else(|| {
                format!(
                    "{} metadata.max_results must be an integer greater than or equal to 1",
                    task.task_name
                )
            })?,
    };
    Ok(maximum)
}
fn settings(plan: &super::Cloud) -> Settings {
    let options = &plan.provider.options;
    let site = options["site"]
        .as_str()
        .map(str::to_owned)
        .or_else(|| std::env::var("DD_SITE").ok())
        .unwrap_or_else(|| "datadoghq.com".into());
    Settings {
        site: site.trim().to_ascii_lowercase(),
        api_key_env: options["api_key_env"]
            .as_str()
            .unwrap_or("DD_API_KEY")
            .into(),
        app_key_env: options["app_key_env"]
            .as_str()
            .unwrap_or("DD_APP_KEY")
            .into(),
    }
}
pub(super) type Handle = Session;
impl super::Driver for Handle {
    #[cfg(test)]
    fn offline(endpoint: &str) -> Option<(&'static str, Self)> {
        Some((
            "organization",
            Self {
                client: Client::builder().no_proxy().build().unwrap(),
                endpoint: Url::parse(endpoint).unwrap(),
                headers: Default::default(),
            },
        ))
    }

    const MODES: &[&str] = &["organization"];

    fn configure(
        plan: &mut super::Cloud,
        _target: &Value,
        include: Option<&[String]>,
        exclude: Option<&[String]>,
    ) -> ProtocolResult<super::Policy> {
        if plan.include.is_some()
            || plan.exclude.is_some()
            || include.is_some()
            || exclude.is_some()
            || (!plan.regions.is_empty() && plan.regions != ["global"])
        {
            return Err("Datadog requires global and no target filters".into());
        }
        settings(plan).validate_settings()?;
        Ok((&["site", "api_key_env", "app_key_env"], "global"))
    }
    async fn open(plan: &super::Cloud) -> ProtocolResult<Self> {
        let client = settings(plan).open(super::native_cloud::client()?).await?;
        client.validate().await?;
        Ok(client)
    }
    async fn prepared(settings: &Value) -> ProtocolResult<Self> {
        serde_json::from_value::<Settings>(settings.clone())?
            .open(super::native_cloud::client()?)
            .await
    }
    async fn operation(&self, operation: &str, _project_id: Option<&str>) -> ProtocolResult<Value> {
        if operation != "auth" {
            return Err("unsupported native cloud provider operation".into());
        }
        self.validate().await?;
        Ok(Value::Null)
    }
    async fn targets(&self, plan: &super::Cloud) -> ProtocolResult<Vec<super::ScopedTarget>> {
        let dd = settings(plan);
        Ok(vec![super::ScopedTarget {
            id: plan.name.clone(),
            name: plan.name.clone(),
            kind: "organization".into(),
            regions: plan.regions.clone(),
            metadata: serde_json::from_value(
                json!({"datadog_organization":plan.name,"datadog_site":dd.site}),
            )?,
        }])
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::providers::native_cloud::tests::{fixture, invocation};

    #[tokio::test]
    async fn native_datadog_paginates_and_preserves_partial_disable_results() {
        let first: Vec<_> = (0..100)
            .map(|index| json!({"id": format!("user-{index}")}))
            .collect();
        let (endpoint, server) = fixture(vec![
            ("200 OK", json!({"status":"ok"}).to_string()),
            ("200 OK", json!({"data": first}).to_string()),
            ("200 OK", json!({"data": [{"id":"last","attributes":{"created_at":"2026-01-01T12:00:00.123Z"}}]}).to_string()),
            ("200 OK", json!([{"id": 1}]).to_string()),
            ("200 OK", json!({"dashboards":[{"id":"dash-1"}]}).to_string()),
            ("204 No Content", String::new()),
            ("403 Forbidden", json!({"errors":["fixture-key"]}).to_string()),
        ]);
        let mut headers = HeaderMap::new();
        headers.insert("dd-api-key", HeaderValue::from_static("fixture-key"));
        headers.insert(
            "dd-application-key",
            HeaderValue::from_static("fixture-app-key"),
        );
        let session = Session {
            client: Client::builder().no_proxy().build().unwrap(),
            endpoint,
            headers,
        };
        session.validate().await.unwrap();
        let mut list = invocation("datadog", "list_user", "organization");
        list.metadata.insert("max_results".into(), json!(101));
        list.metadata
            .insert("users".into(), json!(["last", "missing", "user-0"]));
        let list = dispatch(&list, &session).await.unwrap();
        let result = list.result.unwrap();
        assert_eq!(result["user_count"], 2);
        assert_eq!(result["unmatched_users"], json!(["missing"]));
        assert_eq!(
            result["users"][0]["attributes"]["created_at"],
            "2026-01-01 12:00:00.123000+00:00"
        );
        let monitors = dispatch(
            &invocation("datadog", "list_monitor", "organization"),
            &session,
        )
        .await
        .unwrap();
        assert_eq!(monitors.result.unwrap()["monitor_count"], 1);
        let dashboards = dispatch(
            &invocation("datadog", "list_dashboard", "organization"),
            &session,
        )
        .await
        .unwrap();
        assert_eq!(dashboards.result.unwrap()["dashboard_count"], 1);
        let mut disable = invocation("datadog", "disable_user", "organization");
        disable
            .metadata
            .insert("users".into(), json!(["first", "second/part", "first"]));
        disable.dry_run = true;
        let preview = dispatch(&disable, &session).await.unwrap();
        assert_eq!(preview.result.unwrap()["planned_count"], 2);
        assert_eq!(
            preview.actions[0],
            "(dry-run) Would disable Datadog user first"
        );
        disable.dry_run = false;
        let result = dispatch(&disable, &session).await.unwrap();
        assert_eq!(
            result.error.as_deref(),
            Some("disable_user failed for one or more Datadog users")
        );
        assert_eq!(result.actions, ["Disabled Datadog user first"]);
        let payload = result.result.unwrap();
        assert_eq!(payload["disabled_count"], 1);
        assert_eq!(payload["users"][1]["error"], "ForbiddenException");
        let requests = server.join().unwrap();
        assert!(requests[0].starts_with("GET /api/v2/validate_keys "));
        assert!(requests[0].contains("dd-application-key: fixture-app-key"));
        assert!(requests[1].contains("page%5Bsize%5D=100&page%5Bnumber%5D=0"));
        assert!(requests[2].contains("page%5Bsize%5D=100&page%5Bnumber%5D=1"));
        assert!(requests[3].starts_with("GET /api/v1/monitor?page_size=1000 "));
        assert!(requests[4].starts_with("GET /api/v1/dashboard?count=1000 "));
        assert!(requests[5].starts_with("DELETE /api/v2/users/first "));
        assert!(requests[6].starts_with("DELETE /api/v2/users/second%2Fpart "));
    }
}

fn validate_task(target: &Value, task: &Value, users: bool, disable: bool) -> ProtocolResult<()> {
    let field = |key: &str| {
        task["metadata"]
            .get(key)
            .or_else(|| target["metadata"].get(key))
    };
    let name = task["name"].as_str().unwrap_or_default();
    if (disable || users && field("users").is_some())
        && field("users")
            .and_then(Value::as_array)
            .is_none_or(|items| {
                items.is_empty()
                    || items
                        .iter()
                        .any(|item| item.as_str().is_none_or(|text| text.trim().is_empty()))
            })
    {
        return Err(format!("{name} requires nonempty metadata.users").into());
    }
    if !disable && field("max_results").is_some_and(|count| count.as_u64().unwrap_or_default() == 0)
    {
        return Err(format!("{name} requires a positive metadata.max_results").into());
    }
    Ok(())
}
