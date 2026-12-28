// GitLab project and group tasks through the v4 API.
use super::{Cloud, ScopedTarget};
use anvil_task_contract::{Invocation, ProtocolResult, TaskResult, TaskStatus};
use reqwest::{
    Client as HttpClient, Url,
    header::{HeaderMap, HeaderValue},
};
use serde_json::{Map, Value, json};
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    time::Duration,
};

pub(super) const OPTIONS: &[&str] = &["url", "auth_type", "token_env", "ca_cert_path"];
const MAX_READ_RETRIES: u32 = 4;
const MAX_RETRY_DELAY: Duration = Duration::from_secs(60);
const READ_TIMEOUT: Duration = Duration::from_secs(120);
const PAGINATION_TIMEOUT: Duration = Duration::from_secs(600);
const MAX_PAGES: usize = 10_000;

fn retry_delay(headers: &HeaderMap, attempt: u32) -> Duration {
    let retry_after = headers
        .get("retry-after")
        .and_then(|header| header.to_str().ok());
    if let Some(delay) = retry_after {
        if let Ok(seconds) = delay.parse::<u64>() {
            return Duration::from_secs(seconds);
        }
        if let Ok(date) = chrono::DateTime::parse_from_rfc2822(delay) {
            return (date.with_timezone(&chrono::Utc) - chrono::Utc::now())
                .to_std()
                .unwrap_or_default();
        }
    }
    Duration::from_millis(100 * (1 << attempt))
}

fn retryable_status(status: u16) -> bool {
    matches!(status, 429 | 500 | 502..=504 | 520..=530)
}

fn option<'a>(options: &'a Value, key: &str) -> Option<&'a str> {
    options[key]
        .as_str()
        .map(str::trim)
        .filter(|text| !text.is_empty())
}

fn endpoint(options: &Value) -> ProtocolResult<Url> {
    let url = Url::parse(option(options, "url").unwrap_or("https://gitlab.com"))
        .map_err(|_| "invalid GitLab instance URL")?;
    if !matches!(url.scheme(), "http" | "https")
        || url.host().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err(
            "GitLab URL must be an HTTP(S) instance URL without credentials, query or fragment"
                .into(),
        );
    }
    Ok(url)
}

pub(super) fn validate(plan: &Cloud) -> ProtocolResult<()> {
    let options = &plan.provider.options;
    endpoint(options)?;
    if option(options, "token_env").is_none() {
        return Err("GitLab provider.options.token_env is required".into());
    }
    if !matches!(
        option(options, "auth_type").unwrap_or("private"),
        "private" | "oauth"
    ) {
        return Err("GitLab auth_type must be private or oauth".into());
    }
    if !plan.regions.is_empty() && plan.regions != ["global"] {
        return Err("GitLab targets support only region 'global'".into());
    }
    for selector in plan.include.iter().chain(plan.exclude.iter()).flatten() {
        if selector.trim().is_empty()
            || matches!(selector.as_str(), "." | "..")
            || selector.bytes().all(|byte| byte.is_ascii_digit()) && positive_id(selector).is_none()
        {
            return Err(format!("invalid GitLab resource selector {selector:?}").into());
        }
    }
    Ok(())
}

fn positive_id(value: &str) -> Option<u64> {
    value
        .parse::<u64>()
        .ok()
        .filter(|&id| id > 0 && value.bytes().all(|byte| byte.is_ascii_digit()))
}

fn resource_id(row: &Value) -> Option<u64> {
    row["id"]
        .as_u64()
        .filter(|&id| id > 0)
        .or_else(|| positive_id(row["id"].as_str()?))
}

pub struct Client {
    http: HttpClient,
    base: Url,
    instance: String,
}

impl Client {
    pub(super) async fn new(options: &Value) -> ProtocolResult<Self> {
        let token_env = option(options, "token_env").ok_or("GitLab token_env is required")?;
        let token = crate::credentials::variable(token_env)
            .await?
            .ok_or_else(|| {
                format!("GitLab authentication requires environment variable '{token_env}'")
            })?;
        let (header, token) = if option(options, "auth_type") == Some("oauth") {
            ("authorization", format!("Bearer {}", token.trim()))
        } else {
            ("private-token", token.trim().to_owned())
        };
        let mut value = HeaderValue::from_str(&token).map_err(|_| "invalid GitLab token")?;
        value.set_sensitive(true);
        let mut headers = HeaderMap::new();
        headers.insert(header, value);
        let mut builder = HttpClient::builder()
            .default_headers(headers)
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(60));
        if let Some(path) = option(options, "ca_cert_path") {
            let path = std::path::PathBuf::from(path);
            let path = if let Ok(suffix) = path.strip_prefix("~") {
                std::env::home_dir()
                    .ok_or("unable to locate home directory")?
                    .join(suffix)
            } else {
                path
            };
            let bytes = std::fs::read(path)?;
            let certificates = reqwest::Certificate::from_pem_bundle(&bytes)?;
            if certificates.is_empty() {
                return Err("GitLab CA bundle contains no certificates".into());
            }
            builder = builder.tls_certs_only(certificates);
        }
        let instance = endpoint(options)?.as_str().trim_end_matches('/').to_owned();
        Ok(Self {
            http: builder.build()?,
            base: Url::parse(&format!("{instance}/api/v4/"))?,
            instance,
        })
    }

    /// Retry read-only requests. An uncertain write outcome must not be replayed here.
    async fn read(&self, url: Url) -> ProtocolResult<reqwest::Response> {
        tokio::time::timeout(READ_TIMEOUT, async {
            for attempt in 0..=MAX_READ_RETRIES {
                let delay = match self.http.get(url.clone()).send().await {
                    Ok(response) => {
                        let status = response.status().as_u16();
                        if !retryable_status(status) || attempt == MAX_READ_RETRIES {
                            return Ok(response);
                        }
                        let delay = retry_delay(response.headers(), attempt);
                        if delay > MAX_RETRY_DELAY {
                            return Err(format!(
                                "GitLab retry delay exceeds the retry budget (HTTP {status})"
                            )
                            .into());
                        }
                        delay
                    }
                    Err(error)
                        if attempt < MAX_READ_RETRIES
                            && (error.is_connect() || error.is_timeout()) =>
                    {
                        retry_delay(&HeaderMap::new(), attempt)
                    }
                    Err(error) => {
                        let reason = if error.is_timeout() {
                            "timed out"
                        } else if error.is_connect() {
                            "could not connect"
                        } else {
                            "failed"
                        };
                        return Err(format!("GitLab read request {reason}").into());
                    }
                };
                tokio::time::sleep(delay).await;
            }
            Err("GitLab read retry budget exhausted".into())
        })
        .await
        .map_err(|_| "GitLab read request exceeded its time limit")?
    }

    async fn get(&self, url: Url) -> ProtocolResult<Option<Value>> {
        let response = self.read(url).await?;
        if response.status().as_u16() == 404 {
            return Ok(None);
        }
        if !response.status().is_success() {
            return Err(format!(
                "GitLab request failed (HTTP {})",
                response.status().as_u16()
            )
            .into());
        }
        Ok(Some(
            response
                .json()
                .await
                .map_err(|_| "invalid GitLab response")?,
        ))
    }

    pub(super) async fn authenticate(&self) -> ProtocolResult<()> {
        let user = self
            .get(self.base.join("user")?)
            .await?
            .ok_or("GitLab user not found")?;
        if !user.is_object() {
            return Err("invalid GitLab user response".into());
        }
        Ok(())
    }

    async fn list(
        &self,
        path: &str,
        query: &[(&str, &str)],
        limit: usize,
        matches: impl Fn(&Value) -> bool,
    ) -> ProtocolResult<Vec<Value>> {
        let mut url = self.base.join(path)?;
        url.query_pairs_mut()
            .extend_pairs(query)
            .append_pair("per_page", "100");
        tokio::time::timeout(
            PAGINATION_TIMEOUT,
            self.list_pages(url, limit, matches, MAX_PAGES),
        )
        .await
        .map_err(|_| "GitLab pagination exceeded its time limit")?
    }

    async fn list_pages(
        &self,
        mut url: Url,
        limit: usize,
        matches: impl Fn(&Value) -> bool,
        max_pages: usize,
    ) -> ProtocolResult<Vec<Value>> {
        let mut rows = Vec::new();
        let mut visited = HashSet::new();
        let resource_path = url.path().to_owned();
        for _ in 0..max_pages {
            if !visited.insert(url.clone()) {
                return Err("GitLab pagination loop".into());
            }
            let response = self.read(url.clone()).await?;
            if !response.status().is_success() {
                return Err(format!(
                    "GitLab list request failed (HTTP {})",
                    response.status().as_u16()
                )
                .into());
            }
            let next_link = response
                .headers()
                .get_all("link")
                .iter()
                .filter_map(|header| header.to_str().ok())
                .flat_map(|header| header.split('<').skip(1))
                .filter_map(|link| link.split_once('>'))
                .find(|(_, parameters)| {
                    parameters.split(';').any(|parameter| {
                        matches!(
                            parameter.trim().trim_end_matches(',').trim(),
                            "rel=\"next\"" | "rel=next"
                        )
                    })
                })
                .map(|(link, _)| link.to_owned());
            let next_page = response
                .headers()
                .get("x-next-page")
                .and_then(|header| header.to_str().ok())
                .filter(|value| !value.is_empty())
                .map(str::to_owned);
            let items: Vec<Value> = response
                .json()
                .await
                .map_err(|_| "invalid GitLab list response")?;
            rows.extend(items.into_iter().filter(&matches).take(limit - rows.len()));
            if rows.len() == limit {
                return Ok(rows);
            }
            if let Some(link) = next_link {
                let next = url.join(&link)?;
                if next.origin() != self.base.origin()
                    || next.path() != resource_path
                    || !next.username().is_empty()
                    || next.password().is_some()
                    || next.fragment().is_some()
                {
                    return Err("invalid GitLab pagination URL".into());
                }
                url = next;
            } else if let Some(page) = next_page {
                if positive_id(&page).is_none() {
                    return Err("invalid GitLab page number".into());
                }
                let pairs: Vec<_> = url
                    .query_pairs()
                    .filter(|(key, _)| key != "page")
                    .map(|(key, val)| (key.into_owned(), val.into_owned()))
                    .collect();
                url.query_pairs_mut()
                    .clear()
                    .extend_pairs(pairs)
                    .append_pair("page", &page);
            } else {
                return Ok(rows);
            }
        }
        Err(format!("GitLab pagination exceeded its {max_pages}-page limit").into())
    }

    pub(super) async fn resolve(&self, plan: &Cloud) -> ProtocolResult<Vec<ScopedTarget>> {
        let groups = plan.provider.mode == "groups";
        let kind = if groups { "group" } else { "project" };
        let collection = &plan.provider.mode;
        let rows = if let Some(selectors) = &plan.include {
            let mut rows = Vec::new();
            for selector in selectors {
                let mut url = self.base.join(&format!("{collection}/"))?;
                let canonical = positive_id(selector).map(|id| id.to_string());
                url.path_segments_mut()
                    .map_err(|_| "invalid GitLab URL")?
                    .pop_if_empty()
                    .push(canonical.as_deref().unwrap_or(selector));
                rows.push(
                    self.get(url)
                        .await?
                        .ok_or_else(|| format!("unknown GitLab {kind} selector {selector}"))?,
                );
            }
            rows
        } else {
            let mut query = vec![("order_by", "id"), ("sort", "asc")];
            if groups {
                query.push(("all_available", "false"));
            } else {
                query.extend([("membership", "true"), ("pagination", "keyset")]);
            }
            self.list(collection, &query, usize::MAX, |_| true).await?
        };
        let mut targets = BTreeMap::new();
        for row in rows {
            let id = resource_id(&row).ok_or("GitLab resource is missing a numeric ID")?;
            let path = row[if groups {
                "full_path"
            } else {
                "path_with_namespace"
            }]
            .as_str()
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .ok_or("GitLab resource is missing its path")?;
            let mut metadata = Map::from_iter([
                ("gitlab_instance_url".into(), json!(self.instance)),
                ("gitlab_id".into(), json!(id)),
                ("gitlab_path".into(), json!(path)),
            ]);
            if groups {
                if row["parent_id"].is_i64() {
                    metadata.insert("parent_id".into(), row["parent_id"].clone());
                }
            } else {
                if row["namespace"]["id"].is_i64() {
                    metadata.insert("namespace_id".into(), row["namespace"]["id"].clone());
                }
                if let Some(namespace) = row["namespace"]["full_path"]
                    .as_str()
                    .map(str::trim)
                    .filter(|text| !text.is_empty())
                {
                    metadata.insert("namespace_path".into(), json!(namespace));
                }
            }
            if targets
                .insert(
                    id,
                    ScopedTarget {
                        id: id.to_string(),
                        name: path.into(),
                        kind: kind.into(),
                        regions: plan.regions.clone(),
                        metadata,
                    },
                )
                .is_some()
            {
                return Err(format!("duplicate GitLab canonical ID {id}").into());
            }
        }
        if plan.include.is_none() {
            plan.diagnostics().candidates(targets.len());
        }
        if let Some(exclude) = &plan.exclude {
            for selector in exclude {
                if !targets
                    .values()
                    .any(|target| &target.id == selector || &target.name == selector)
                {
                    return Err(
                        format!("unknown GitLab excluded {kind} selector {selector}").into(),
                    );
                }
            }
            targets.retain(|_, target| {
                !exclude.contains(&target.id) && !exclude.contains(&target.name)
            });
        }
        Ok(targets.into_values().collect())
    }

    async fn alerts(
        &self,
        call: &Invocation,
        report: &str,
        label: &str,
    ) -> ProtocolResult<TaskResult> {
        let root = task_path(call, false)?;
        let limit = max_results(call)?;
        let target = format!("{} region {}", call.execution_target_id, call.region);
        let (data, action) = {
            let state = metadata_string(call, "state", false)?;
            let severity = metadata_string(call, "severity", false)?;
            // The REST listing does not document server-side filter support.
            let rows = self
                .list(&format!("{root}/vulnerabilities"), &[], limit, |row| {
                    row["report_type"] == report
                        && state.is_none_or(|value| row["state"] == value)
                        && severity.is_none_or(|value| row["severity"] == value)
                })
                .await?;
            (
                json!({"alert_count":rows.len(),"alerts":rows,"report_type":report}),
                format!("Listed {} GitLab {label} alert(s) for {target}", rows.len()),
            )
        };
        anvil_task_contract::log(
            "INFO",
            format_args!(
                "Listed {} GitLab {label} alert(s) for {}",
                data["alert_count"], call.execution_target_name
            ),
        );
        let mut result = TaskResult::success(call, data);

        result.actions.push(action);
        Ok(result)
    }

    async fn remove(&self, call: &Invocation, root: &str) -> ProtocolResult<TaskResult> {
        let selectors = members(call, true)?.ok_or("missing members")?;
        let ids = selectors
            .iter()
            .map(|member| {
                positive_id(member)
                    .ok_or("remove_member metadata.members must contain numeric GitLab user IDs")
            })
            .collect::<Result<Vec<_>, _>>()?;
        let mut rows = Vec::new();
        let mut actions = Vec::new();
        let mut failed = 0;
        for (member, id) in selectors.iter().zip(ids) {
            let (status, verb) = if call.dry_run {
                ("planned", "(dry-run) Would remove")
            } else {
                let error = match self
                    .http
                    .delete(self.base.join(&format!("{root}/members/{id}"))?)
                    .send()
                    .await
                {
                    Ok(response) if response.status().is_success() => None,
                    Ok(response) if response.status().as_u16() == 401 => {
                        Some("GitlabAuthenticationError")
                    }
                    Ok(_) => Some("GitlabDeleteError"),
                    Err(_) => Some("GitlabConnectionError"),
                };
                if let Some(error) = error {
                    rows.push(json!({"id":member,"status":"failed","error":error}));
                    failed += 1;
                    continue;
                }
                ("removed", "Removed")
            };
            let message = format!(
                "{verb} GitLab member {member} from {}",
                call.execution_target_id
            );
            anvil_task_contract::log("INFO", &message);
            actions.push(message);
            rows.push(json!({"id":member,"status":status}));
        }
        let planned = if call.dry_run { selectors.len() } else { 0 };
        let mut result = TaskResult::success(
            call,
            json!({"requested_count":selectors.len(),"planned_count":planned,"removed_count":selectors.len()-planned-failed,"failed_count":failed,"members":rows}),
        );
        result.actions = actions;
        if failed > 0 {
            result.status = TaskStatus::Error;
            result.error = Some("remove_member failed for one or more GitLab members".into());
        }
        Ok(result)
    }
}

fn max_results(call: &Invocation) -> ProtocolResult<usize> {
    match call.metadata.get("max_results") {
        None => Ok(1000),
        Some(value) => value
            .as_u64()
            .and_then(|number| usize::try_from(number).ok())
            .filter(|&limit| limit > 0)
            .ok_or_else(|| {
                format!(
                    "{} metadata.max_results must be an integer greater than or equal to 1",
                    call.task_name
                )
                .into()
            }),
    }
}

fn metadata_string<'a>(
    call: &'a Invocation,
    key: &str,
    required: bool,
) -> ProtocolResult<Option<&'a str>> {
    let value = call.metadata.get(key).filter(|value| !value.is_null());
    if value.is_none() && !required {
        return Ok(None);
    }
    value
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|text| !text.is_empty())
        .map(Some)
        .ok_or_else(|| {
            format!(
                "{} {} metadata.{key} to be a non-empty string",
                call.task_name,
                if required { "requires" } else { "expects" }
            )
            .into()
        })
}

fn members(call: &Invocation, required: bool) -> ProtocolResult<Option<Vec<&str>>> {
    let value = call
        .metadata
        .get("members")
        .filter(|value| !value.is_null());
    if value.is_none() && !required {
        return Ok(None);
    }
    let values = value
        .and_then(Value::as_array)
        .filter(|items| !items.is_empty())
        .ok_or_else(|| {
            format!(
                "{} expects metadata.members to be a non-empty array",
                call.task_name
            )
        })?;
    let mut seen = HashSet::new();
    let mut members = Vec::new();
    for value in values {
        let member = value
            .as_str()
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .ok_or("metadata.members must contain only non-empty strings")?;
        if seen.insert(member) {
            members.push(member);
        }
    }
    Ok(Some(members))
}

fn task_path(call: &Invocation, membership: bool) -> ProtocolResult<String> {
    let task = call.task_name.as_str();
    let id = positive_id(&call.execution_target_id).ok_or("invalid GitLab target ID")?;
    let root = match call.execution_target_type.as_str() {
        "project" => format!("projects/{id}"),
        "group" if membership => format!("groups/{id}"),
        _ => return Err(format!("{task} requires a project target").into()),
    };
    Ok(root)
}
pub(super) type Handle = Client;
impl super::Driver for Handle {
    const MODES: &[&str] = &["groups", "projects"];
    const ALLOW_EMPTY: bool = true;
    fn check_filters(plan: &super::Cloud) -> ProtocolResult<()> {
        validate(plan)
    }
    fn configure(
        plan: &mut super::Cloud,
        _target: &Value,
        _include: Option<&[String]>,
        _exclude: Option<&[String]>,
    ) -> ProtocolResult<super::Policy> {
        plan.discover = plan.include.is_none();
        validate(plan)?;
        Ok((OPTIONS, "global"))
    }
    async fn open(plan: &super::Cloud) -> ProtocolResult<Self> {
        let client = Client::new(&plan.provider.options).await?;
        client.authenticate().await?;
        Ok(client)
    }
    async fn targets(&self, plan: &super::Cloud) -> ProtocolResult<Vec<super::ScopedTarget>> {
        self.resolve(plan).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        io::{BufRead, BufReader, Write},
        net::TcpListener,
        thread::{self, JoinHandle},
    };

    fn fixture(replies: Vec<(&'static str, &'static str)>) -> (Client, JoinHandle<Vec<String>>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let base = Url::parse(&format!("http://{}/", listener.local_addr().unwrap())).unwrap();
        let server = thread::spawn(move || {
            let mut requests = Vec::new();
            for (status, headers) in replies {
                let (mut connection, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(&connection);
                let mut request = String::new();
                reader.read_line(&mut request).unwrap();
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap() == 0 || line == "\r\n" {
                        break;
                    }
                }
                requests.push(request);
                write!(connection, "HTTP/1.1 {status}\r\n{headers}Content-Type: application/json\r\nContent-Length: 2\r\nConnection: close\r\n\r\n[]").unwrap();
            }
            requests
        });
        (
            Client {
                http: HttpClient::new(),
                instance: base.to_string(),
                base,
            },
            server,
        )
    }

    #[tokio::test]
    async fn pagination_stops_at_page_budget() {
        let (client, server) = fixture(vec![
            ("200 OK", "X-Next-Page: 2\r\n"),
            ("200 OK", "X-Next-Page: 3\r\n"),
        ]);
        let error = client
            .list_pages(client.base.join("projects").unwrap(), 10, |_| true, 2)
            .await
            .unwrap_err();
        assert!(error.to_string().contains("2-page limit"));
        let requests = server.join().unwrap();
        assert_eq!(requests.len(), 2);
        assert!(requests[1].contains("page=2"));
    }

    #[tokio::test]
    async fn pagination_rejects_foreign_links() {
        let (client, server) = fixture(vec![(
            "200 OK",
            "Link: <http://example.invalid/projects?page=2>; rel=\"next\"\r\n",
        )]);
        let error = client
            .list("projects", &[], 10, |_| true)
            .await
            .unwrap_err();
        assert!(error.to_string().contains("invalid GitLab pagination URL"));
        assert_eq!(server.join().unwrap().len(), 1);
    }

    #[tokio::test]
    async fn read_stops_after_retry_budget() {
        let (client, server) = fixture(vec![
            ("429 Too Many Requests", "Retry-After: 0\r\n");
            MAX_READ_RETRIES as usize + 1
        ]);
        let error = client
            .get(client.base.join("user").unwrap())
            .await
            .unwrap_err();
        assert!(error.to_string().contains("HTTP 429"));
        assert_eq!(server.join().unwrap().len(), MAX_READ_RETRIES as usize + 1);
    }

    #[tokio::test]
    async fn read_rejects_retry_delay_beyond_budget() {
        let (client, server) = fixture(vec![("429 Too Many Requests", "Retry-After: 3600\r\n")]);
        let error = client
            .get(client.base.join("user").unwrap())
            .await
            .unwrap_err();
        assert!(
            error
                .to_string()
                .contains("retry delay exceeds the retry budget")
        );
        assert_eq!(server.join().unwrap().len(), 1);
    }
}
