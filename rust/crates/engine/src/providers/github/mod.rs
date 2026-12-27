//! Token-authenticated GitHub workflows. Never forward a token to pagination URLs.
use super::{Cloud, ScopedTarget};
use anvil_task_contract::{Invocation, ProtocolResult, TaskResult, TaskStatus};
use octocrab::{FromResponse, Octocrab};
use reqwest::Url;
use serde_json::{Map, Value, json};
use std::{
    collections::{HashMap, HashSet},
    time::Duration,
};

pub(super) const OPTIONS: &[&str] = &[
    "api_url",
    "api_version",
    "token_env",
    "app_id",
    "private_key_env",
    "private_key_path",
];
const ORGANIZATION: &[&str] = &[
    "list_member",
    "list_team",
    "list_team_member",
    "remove_member",
    "remove_team",
    "remove_team_member",
];

fn endpoint(options: &Value) -> ProtocolResult<Url> {
    let url = Url::parse(
        options["api_url"]
            .as_str()
            .unwrap_or("https://api.github.com"),
    )
    .map_err(|_| "invalid GitHub api_url")?;
    let local = url.scheme() == "http"
        && matches!(url.host_str(), Some("127.0.0.1" | "[::1]" | "localhost"));
    if !(url.scheme() == "https" || local)
        || url.query().is_some()
        || url.fragment().is_some()
        || url.host().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return Err("GitHub api_url requires HTTPS or a local test server".into());
    }
    Ok(url)
}

fn valid_target(id: &str, repository: bool) -> bool {
    let (owner, repo) = id.split_once('/').unwrap_or((id, ""));
    !owner.is_empty()
        && owner.len() <= 39
        && !owner.starts_with('-')
        && !owner.ends_with('-')
        && owner
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-')
        && if repository {
            !matches!(repo, "" | "." | "..")
                && repo
                    .bytes()
                    .all(|byte| byte.is_ascii_alphanumeric() || b"-_.".contains(&byte))
        } else {
            !id.contains('/')
        }
}

pub(super) fn validate(plan: &Cloud, target: &Value) -> ProtocolResult<bool> {
    if plan
        .regions
        .iter()
        .any(|region| super::is_region_selector(region))
    {
        return Err("GitHub requires explicit region names".into());
    }
    let repositories = plan.provider.mode == "repositories";
    let Some(ids) = plan.include.as_ref().filter(|ids| !ids.is_empty()) else {
        return Err("GitHub requires include with owner or repository targets".into());
    };
    if plan.exclude.is_some() || ids.iter().any(|id| !valid_target(id, repositories)) {
        return Err("GitHub requires valid owners or owner/repository IDs without exclude".into());
    }
    let opts = &plan.provider.options;
    endpoint(opts)?;
    if let Some(version) = opts["api_version"].as_str() {
        reqwest::header::HeaderValue::from_str(version)
            .map_err(|_| "invalid GitHub api_version")?;
    }
    let app = opts.get("app_id").is_some();
    let keys = ["private_key_env", "private_key_path"]
        .iter()
        .filter(|key| opts.get(**key).is_some())
        .count();
    if keys != usize::from(app)
        || app
            && (opts.get("token_env").is_some()
                || opts["app_id"]
                    .as_str()
                    .and_then(|text| text.parse::<u64>().ok())
                    .is_none())
    {
        return Err(
            "GitHub App auth requires app_id and one private key source, without token_env".into(),
        );
    }
    let tasks: HashSet<_> = target["tasks"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|team| team["name"].as_str())
        .collect();
    let org = tasks.iter().any(|name| ORGANIZATION.contains(name));
    if org && (repositories || !tasks.iter().all(|name| ORGANIZATION.contains(name))) {
        return Err("GitHub organization tasks require a dedicated organizations target".into());
    }
    if tasks.contains("search_code") && tasks.len() > 1 {
        return Err("GitHub search_code requires a dedicated target".into());
    }
    Ok(org || tasks.contains("search_code"))
}

pub struct Client(Octocrab);

fn variable(key: &str) -> Option<String> {
    std::env::var(key)
        .ok()
        .map(|text| text.trim().to_owned())
        .filter(|trimmed| !trimmed.is_empty())
}

impl Client {
    pub(super) async fn new(options: &Value) -> ProtocolResult<Self> {
        if options.get("app_id").is_some() {
            return Err("GitHub App authentication requires the Python adapter".into());
        }
        let token = match options["token_env"].as_str() {
            Some(key) => variable(key),
            None => variable("GITHUB_TOKEN").or_else(|| variable("GH_TOKEN")),
        }
        .ok_or("missing GitHub token")?;
        let token = crate::credentials::resolve(token).await?;
        if !token.bytes().all(|byte| byte.is_ascii_graphic()) {
            return Err("invalid GitHub token".into());
        }
        let version = options["api_version"].as_str().unwrap_or("2022-11-28");
        let client = Octocrab::builder()
            .base_uri(endpoint(options)?.as_str())?
            .personal_token(token)
            .add_header("x-github-api-version".parse()?, version.to_owned())
            .set_connect_timeout(Some(Duration::from_secs(15)))
            .set_read_timeout(Some(Duration::from_secs(60)))
            .build()
            .map_err(|_| "could not build GitHub client")?;
        Ok(Self(client))
    }

    async fn get(&self, path: &str) -> ProtocolResult<Option<Value>> {
        let response = self
            .0
            ._get(path)
            .await
            .map_err(|_| "GitHub request failed")?;
        let status = response.status();
        if status.as_u16() == 404 {
            return Ok(None);
        }
        if !status.is_success() {
            return Err(format!("GitHub request failed (HTTP {})", status.as_u16()).into());
        }
        Ok(Some(
            Value::from_response(response)
                .await
                .map_err(|_| "invalid GitHub response")?,
        ))
    }

    async fn list(&self, path: &str, filters: &Value, limit: usize) -> ProtocolResult<Vec<Value>> {
        self.list_matching(path, filters, limit, limit.min(100), |_| true)
            .await
    }

    async fn list_matching(
        &self,
        path: &str,
        filters: &Value,
        limit: usize,
        size: usize,
        matches: impl Fn(&Value) -> bool,
    ) -> ProtocolResult<Vec<Value>> {
        let mut rows = Vec::new();
        for page in 1..=100_000 {
            let mut url = Url::parse("https://api.github.com")?.join(path)?;
            for (key, val) in filters.as_object().into_iter().flatten() {
                let value = scalar(val);
                url.query_pairs_mut().append_pair(key, &value);
            }
            url.query_pairs_mut()
                .append_pair("per_page", &size.to_string())
                .append_pair("page", &page.to_string());
            let route = format!("{}?{}", url.path(), url.query().unwrap_or_default());
            let data = self
                .get(&route)
                .await?
                .ok_or("GitHub resource not found (HTTP 404)")?;
            let Value::Array(items) = data else {
                return Err("expected GitHub array".into());
            };
            let count = items.len();
            rows.extend(items.into_iter().filter(&matches).take(limit - rows.len()));
            if count < size || rows.len() == limit {
                return Ok(rows);
            }
        }
        Err("GitHub pagination did not finish".into())
    }

    pub(super) async fn resolve(&self, plan: &Cloud) -> ProtocolResult<Vec<ScopedTarget>> {
        let mut ids = plan.include.clone().ok_or("missing GitHub include")?;
        if plan.provider.mode == "organizations" && !plan.organization_tasks {
            let mut discovered = Vec::new();
            for owner in ids {
                let root = if self.get(&format!("/orgs/{owner}")).await?.is_some() {
                    "orgs"
                } else {
                    "users"
                };
                for item in self
                    .list(&format!("/{root}/{owner}/repos"), &Value::Null, usize::MAX)
                    .await?
                {
                    let name = item["full_name"]
                        .as_str()
                        .ok_or("missing GitHub repository name")?;
                    if !valid_target(name, true)
                        || !name.split('/').next().is_some_and(|repository_owner| {
                            repository_owner.eq_ignore_ascii_case(&owner)
                        })
                    {
                        return Err("unexpected GitHub repository owner or name".into());
                    }
                    discovered.push(name.to_owned());
                }
            }
            discovered.sort_by_key(|name| name.to_ascii_lowercase());
            discovered.dedup_by(|left, right| left.eq_ignore_ascii_case(right));
            ids = discovered;
        }
        let kind = if plan.organization_tasks && plan.provider.mode == "organizations" {
            "organization"
        } else {
            "repository"
        };
        Ok(ids
            .into_iter()
            .map(|id| ScopedTarget {
                metadata: Map::from_iter([
                    ("github_target".into(), json!(id)),
                    ("github_target_type".into(), json!(kind)),
                ]),
                name: id.clone(),
                id,
                kind: kind.into(),
                regions: plan.regions.clone(),
            })
            .collect())
    }

    pub(super) async fn run(&self, call: &Invocation) -> ProtocolResult<TaskResult> {
        let name = call.task_name.as_str();
        let target = &call.execution_target_id;
        let path = format!("/repos/{target}");
        let meta = &call.metadata;
        let (data, message) = match name {
            "remove_member" | "remove_team" | "remove_team_member" => {
                return self.remove(call).await;
            }
            "search_code" => return self.search(call).await,
            "list_team" | "list_member" | "list_team_member" => self.organization(call).await?,
            "audit_repo_security_settings" => {
                let repo = self
                    .get(&path)
                    .await?
                    .ok_or("GitHub repository not found")?;
                let settings = project(
                    &repo,
                    &[
                        "full_name",
                        "private",
                        "visibility",
                        "archived",
                        "disabled",
                        "default_branch",
                        "has_issues",
                        "has_projects",
                        "has_wiki",
                        "allow_forking",
                        "allow_squash_merge",
                        "allow_merge_commit",
                        "allow_rebase_merge",
                        "allow_auto_merge",
                        "delete_branch_on_merge",
                        "web_commit_signoff_required",
                        "security_and_analysis",
                    ],
                )?;
                (
                    json!({"settings":settings}),
                    format!("Audited GitHub repository security settings for {target}"),
                )
            }
            "audit_branch_protection" => {
                let branch = match meta.get("branch") {
                    Some(value) => value.clone(),
                    None => self
                        .get(&path)
                        .await?
                        .ok_or("GitHub repository not found")?["default_branch"]
                        .clone(),
                };
                let branch = branch
                    .as_str()
                    .map(str::trim)
                    .filter(|segment| !matches!(*segment, "" | "." | ".."))
                    .ok_or("missing GitHub branch")?;
                let mut url = Url::parse("https://api.github.com")?;
                url.path_segments_mut()
                    .map_err(|_| "invalid GitHub URL")?
                    .push(branch);
                let protection = self
                    .get(&format!("{path}/branches{}/protection", url.path()))
                    .await?;
                (
                    json!({"branch":branch,"protected":protection.is_some(),"protection":protection}),
                    format!(
                        "Audited GitHub branch protection for repository {target} branch {branch}"
                    ),
                )
            }
            "audit_rulesets" => {
                let parents = meta
                    .get("includes_parents")
                    .unwrap_or(&Value::Bool(true))
                    .as_bool()
                    .ok_or("includes_parents must be boolean")?;
                let rows = self
                    .list(
                        &format!("{path}/rulesets"),
                        &json!({"includes_parents":parents}),
                        maximum(meta, 100)?,
                    )
                    .await?;
                (
                    json!({"ruleset_count":rows.len(),"rulesets":rows,"includes_parents":parents}),
                    format!(
                        "Audited {} GitHub ruleset(s) for repository {target}",
                        rows.len()
                    ),
                )
            }
            _ => {
                let (suffix, label, keys): (&str, &str, &[&str]) = match name {
                    "list_code_scanning_alert" => (
                        "code-scanning",
                        "code scanning",
                        &[
                            "tool_name",
                            "tool_guid",
                            "ref",
                            "state",
                            "severity",
                            "sort",
                            "direction",
                        ],
                    ),
                    "list_dependabot_alert" => (
                        "dependabot",
                        "Dependabot",
                        &[
                            "state",
                            "severity",
                            "ecosystem",
                            "package",
                            "manifest",
                            "scope",
                            "sort",
                            "direction",
                            "epss_percentage",
                            "has",
                        ],
                    ),
                    "list_secret_scanning_alert" => (
                        "secret-scanning",
                        "secret scanning",
                        &[
                            "state",
                            "secret_type",
                            "resolution",
                            "validity",
                            "before",
                            "after",
                            "sort",
                            "direction",
                            "is_publicly_leaked",
                            "is_multi_repo",
                        ],
                    ),
                    _ => return Err("unknown GitHub task".into()),
                };
                let mut filters = json!({});
                for &key in keys {
                    if let Some(value) = meta.get(key).filter(|value| !value.is_null()) {
                        filters[key] = match value {
                            Value::String(text) if !text.trim().is_empty() => json!(text.trim()),
                            Value::Bool(_) | Value::Number(_) => value.clone(),
                            _ => return Err(format!("invalid GitHub metadata.{key}").into()),
                        };
                    }
                }
                let alerts = self
                    .list(
                        &format!("{path}/{suffix}/alerts"),
                        &filters,
                        maximum(meta, 100)?,
                    )
                    .await?;
                (
                    json!({"alerts":alerts,"alert_count":alerts.len(),"filters":filters}),
                    format!(
                        "Listed {} GitHub {label} alert(s) for repository {target}",
                        alerts.len()
                    ),
                )
            }
        };
        let mut result = TaskResult::success(call, data);
        result
            .actions
            .push(format!("{message} region {}", call.region));
        Ok(result)
    }

    async fn organization(&self, call: &Invocation) -> ProtocolResult<(Value, String)> {
        let org = &call.execution_target_id;
        let limit = maximum(&call.metadata, 1000)?;
        let membership = call.task_name == "list_team_member";
        let team = call.task_name != "list_member";
        let resource = if team { "teams" } else { "members" };
        let selected = selectors(call.metadata.get(resource))?;
        if membership && selected.is_empty() {
            return Err("list_team_member requires metadata.teams".into());
        }
        let available = self
            .list(
                &format!("/orgs/{org}/{resource}"),
                &Value::Null,
                if membership { usize::MAX } else { limit },
            )
            .await?;
        let mut missing = Vec::new();
        let mut matched = Vec::new();
        if selected.is_empty() {
            matched.extend(available.iter());
        }
        for key in selected {
            if let Some(row) = available.iter().find(|item| {
                if team {
                    scalar(&item["id"]) == key || scalar(&item["slug"]).eq_ignore_ascii_case(key)
                } else {
                    scalar(&item["login"]).eq_ignore_ascii_case(key)
                }
            }) {
                matched.push(row)
            } else {
                missing.push(key)
            }
        }
        let rows = matched
            .into_iter()
            .map(identity)
            .collect::<ProtocolResult<Vec<_>>>()?;
        if !team {
            return Ok((
                json!({"member_count":rows.len(),"members":rows,"unmatched_members":missing}),
                format!("Listed {} GitHub member(s) for {org}", rows.len()),
            ));
        }
        if !membership {
            return Ok((
                json!({"team_count":rows.len(),"teams":rows,"unmatched_teams":missing}),
                format!("Listed {} GitHub team(s) for {org}", rows.len()),
            ));
        }
        let members = selectors(call.metadata.get("members"))?;
        let mut found = HashSet::new();
        let mut memberships = Vec::new();
        for row in rows {
            let slug = row["slug"]
                .as_str()
                .filter(|name| {
                    !name.is_empty()
                        && name
                            .bytes()
                            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_'))
                })
                .ok_or("invalid GitHub team slug")?;
            let remaining = limit - memberships.len();
            let size = if members.is_empty() {
                remaining.min(100)
            } else {
                100
            };
            let matching = self
                .list_matching(
                    &format!("/orgs/{org}/teams/{slug}/members"),
                    &Value::Null,
                    remaining,
                    size,
                    |member| {
                        members.is_empty()
                            || member["login"].as_str().is_some_and(|login| {
                                members.iter().any(|requested_login| {
                                    requested_login.eq_ignore_ascii_case(login)
                                })
                            })
                    },
                )
                .await?;
            for member in matching {
                if let Some(login) = member["login"].as_str() {
                    found.insert(login.to_lowercase());
                }
                memberships.push(json!({"team":row,"member":identity(&member)?}));
            }
            if memberships.len() == limit {
                break;
            }
        }
        let unmatched: Vec<_> = members
            .into_iter()
            .filter(|member| !found.contains(&member.to_lowercase()))
            .collect();
        Ok((
            json!({"membership_count":memberships.len(),"memberships":memberships,"unmatched_members":unmatched,"unmatched_teams":missing}),
            format!(
                "Listed {} GitHub team membership(s) for {org}",
                memberships.len()
            ),
        ))
    }

    async fn delete(&self, path: &str) -> Option<&'static str> {
        match self.0._delete(path, None::<&()>).await {
            Ok(response) if response.status().is_success() => None,
            Ok(response) if response.status().as_u16() == 404 => Some("UnknownObjectException"),
            Ok(response) if response.status().as_u16() == 401 => Some("BadCredentialsException"),
            _ => Some("GithubException"),
        }
    }

    async fn remove(&self, call: &Invocation) -> ProtocolResult<TaskResult> {
        let org = &call.execution_target_id;
        if call.execution_target_type != "organization" {
            return Err("GitHub removal requires an organization".into());
        }
        let task = call.task_name.as_str();
        let team_task = task != "remove_member";
        let membership = task == "remove_team_member";
        let resource = if team_task { "teams" } else { "members" };
        let selected = selectors(call.metadata.get(resource))?;
        if selected.is_empty() {
            return Err(format!("{task} requires metadata.{resource}").into());
        }
        let members = if membership {
            let members = selectors(call.metadata.get("members"))?;
            if members.is_empty() {
                return Err("remove_team_member requires metadata.members".into());
            }
            members
        } else {
            vec![]
        };
        let available = self
            .list(&format!("/orgs/{org}/{resource}"), &Value::Null, usize::MAX)
            .await?;
        let mut by_id = HashMap::new();
        for row in &available {
            for key in if team_task {
                &["id", "slug"][..]
            } else {
                &["login"][..]
            } {
                if !row[*key].is_null() {
                    by_id.insert(scalar(&row[*key]).to_ascii_lowercase(), row);
                }
            }
        }
        let mut rows = Vec::new();
        let mut actions = Vec::new();
        for selector in &selected {
            let found = by_id.get(&selector.to_ascii_lowercase());
            if membership {
                let Some(team) = found else {
                    rows.extend(members.iter().map(
                        |login| json!({"team":selector,"member":login,"status":"team_not_found"}),
                    ));
                    continue;
                };
                let slug = segment(&team["slug"])?;
                let team_path = format!("/orgs/{org}/teams/{slug}");
                let available = self
                    .list(&format!("{team_path}/members"), &Value::Null, usize::MAX)
                    .await?;
                let by_login: HashMap<_, _> = available
                    .iter()
                    .filter_map(|row| {
                        row["login"]
                            .as_str()
                            .map(|login| (login.to_ascii_lowercase(), row))
                    })
                    .collect();
                for login in &members {
                    let Some(member) = by_login.get(&login.to_ascii_lowercase()) else {
                        rows.push(
                            json!({"team":selector,"member":login,"status":"member_not_found"}),
                        );
                        continue;
                    };
                    let member_login = segment(&member["login"])?;
                    let mut row = json!({"team":selector,"member":login});
                    self.record_removal(
                        call,
                        &format!("{team_path}/memberships/{member_login}"),
                        &format!("GitHub member {login} from team {selector} in {org}"),
                        &mut row,
                        &mut actions,
                    )
                    .await;
                    rows.push(row);
                }
            } else {
                let Some(row) = found else {
                    rows.push(json!({"id":selector,"status":"not_found"}));
                    continue;
                };
                let identifier = segment(&row[if team_task { "slug" } else { "login" }])?;
                let noun = if team_task { "team" } else { "member" };
                let mut row = json!({"id":selector});
                self.record_removal(
                    call,
                    &format!("/orgs/{org}/{resource}/{identifier}"),
                    &format!("GitHub {noun} {selector} from {org}"),
                    &mut row,
                    &mut actions,
                )
                .await;
                rows.push(row);
            }
        }
        let count = |status: &str| rows.iter().filter(|row| row["status"] == status).count();
        let failed = count("failed");
        let mut payload = json!({"requested_count": if membership { selected.len()*members.len() } else {selected.len()},"planned_count":count("planned"),"removed_count":count("removed"),"failed_count":failed});
        let field = if membership { "memberships" } else { resource };
        payload[field] = json!(rows);
        let mut result = TaskResult::success(call, payload);
        result.actions = actions;
        if failed > 0 {
            result.status = TaskStatus::Error;
            result.error = Some(format!("{task} failed for one or more GitHub {field}"));
        }
        Ok(result)
    }

    async fn record_removal(
        &self,
        call: &Invocation,
        path: &str,
        description: &str,
        row: &mut Value,
        actions: &mut Vec<String>,
    ) {
        if call.dry_run {
            row["status"] = json!("planned");
            actions.push(format!("(dry-run) Would remove {description}"));
        } else if let Some(error) = self.delete(path).await {
            row["status"] = json!("failed");
            row["error"] = json!(error);
        } else {
            row["status"] = json!("removed");
            actions.push(format!("Removed {description}"));
        }
    }

    async fn search(&self, call: &Invocation) -> ProtocolResult<TaskResult> {
        let meta = &call.metadata;
        let text = |key: &str| -> ProtocolResult<Option<&str>> {
            match meta.get(key).filter(|value| !value.is_null()) {
                None => Ok(None),
                Some(value) => value
                    .as_str()
                    .map(str::trim)
                    .filter(|text| !text.is_empty())
                    .map(Some)
                    .ok_or_else(|| {
                        format!("search_code expects metadata.{key} to be a non-empty string")
                            .into()
                    }),
            }
        };
        let qualifier = match call.execution_target_type.as_str() {
            "organization" => "org",
            "repository" => "repo",
            _ => return Err("invalid GitHub search target".into()),
        };
        let mut query = format!(
            "{} {qualifier}:{}",
            text("query")?.ok_or("search_code requires metadata.query")?,
            call.execution_target_id
        );
        for key in ["language", "path", "extension", "filename"] {
            if let Some(value) = text(key)? {
                let value = if value.chars().any(char::is_whitespace) {
                    format!("\"{value}\"")
                } else {
                    value.to_owned()
                };
                query.push_str(&format!(" {key}:{value}"));
            }
        }
        let limit = maximum(meta, 100)?;
        let highlight = meta
            .get("highlight")
            .unwrap_or(&Value::Bool(false))
            .as_bool()
            .ok_or("highlight must be boolean")?;
        let mut items = Vec::new();
        let mut total = Value::Null;
        let mut incomplete = Value::Null;
        let size = limit.min(100);
        for page in 1..=10 {
            let mut url = Url::parse("https://api.github.com/search/code")?;
            url.query_pairs_mut()
                .append_pair("q", &query)
                .append_pair("per_page", &size.to_string())
                .append_pair("page", &page.to_string());
            let mut headers = reqwest::header::HeaderMap::new();
            if highlight {
                headers.insert(
                    "accept",
                    reqwest::header::HeaderValue::from_static(
                        "application/vnd.github.text-match+json",
                    ),
                );
            }
            let response = self
                .0
                ._get_with_headers(
                    format!("{}?{}", url.path(), url.query().unwrap_or_default()),
                    Some(headers),
                )
                .await
                .map_err(|_| "GitHub search_code request failed")?;
            if !response.status().is_success() {
                return Err(format!(
                    "GitHub search_code API request failed (HTTP {})",
                    response.status().as_u16()
                )
                .into());
            }
            let data = Value::from_response(response)
                .await
                .map_err(|_| "invalid GitHub search response")?;
            if page == 1 {
                total = data["total_count"].clone();
                incomplete = data["incomplete_results"].clone();
            }
            let rows = data["items"]
                .as_array()
                .ok_or("missing GitHub search items")?;
            for item in rows.iter().take(limit - items.len()) {
                let mut row = json!({"repository":item["repository"]["full_name"].as_str().or_else(|| item["repository"]["name"].as_str()),"path":item["path"],"name":item["name"],"sha":item["sha"],"url":item["url"],"html_url":item["html_url"]});
                if item["score"].is_number() {
                    row["score"] = item["score"].clone();
                }
                if highlight {
                    row["text_matches"] = json!(
                        item["text_matches"]
                            .as_array()
                            .map(Vec::as_slice)
                            .unwrap_or_default()
                            .iter()
                            .map(|matched| project(
                                matched,
                                &["object_url", "fragment", "matches", "property"]
                            ))
                            .collect::<ProtocolResult<Vec<_>>>()?
                    );
                }
                items.push(row);
            }
            if rows.len() < size
                || items.len() == limit
                || total
                    .as_u64()
                    .is_some_and(|count| items.len() as u64 >= count)
            {
                break;
            }
        }
        let mut result = TaskResult::success(
            call,
            json!({"query":query,"total_count":total,"incomplete_results":incomplete,"returned_count":items.len(),"items":items}),
        );
        result.actions.push(format!(
            "Searched GitHub code for {} {} region {}; returned {} result(s)",
            call.execution_target_type,
            call.execution_target_id,
            call.region,
            items.len()
        ));
        Ok(result)
    }
}

fn segment(value: &Value) -> ProtocolResult<&str> {
    value
        .as_str()
        .filter(|name| {
            !name.is_empty()
                && name
                    .bytes()
                    .all(|byte| byte.is_ascii_alphanumeric() || b"-_".contains(&byte))
        })
        .ok_or_else(|| "invalid GitHub resource identifier".into())
}

fn maximum(meta: &Map<String, Value>, default: usize) -> ProtocolResult<usize> {
    match meta.get("max_results") {
        None => Ok(default),
        Some(value) => value
            .as_u64()
            .and_then(|number| usize::try_from(number).ok())
            .filter(|limit| *limit > 0)
            .ok_or_else(|| "GitHub requires positive metadata.max_results".into()),
    }
}
fn scalar(val: &Value) -> String {
    val.as_str()
        .map(str::to_owned)
        .unwrap_or_else(|| val.to_string())
}

fn selectors(value: Option<&Value>) -> ProtocolResult<Vec<&str>> {
    let Some(values) = value else {
        return Ok(vec![]);
    };
    let mut selected = Vec::new();
    for item in values.as_array().into_iter().flatten() {
        let key = item
            .as_str()
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .ok_or("invalid GitHub selector")?;
        if !selected.contains(&key) {
            selected.push(key)
        }
    }
    if selected.is_empty() {
        return Err("expected a nonempty GitHub selector array".into());
    }
    Ok(selected)
}

fn project(row: &Value, fields: &[&str]) -> ProtocolResult<Value> {
    let obj = row.as_object().ok_or("expected GitHub object")?;
    let projected = fields
        .iter()
        .filter_map(|&key| obj.get(key).map(|value| (key.to_owned(), value.clone())))
        .collect();
    Ok(Value::Object(projected))
}
fn identity(row: &Value) -> ProtocolResult<Value> {
    let mut value = project(
        row,
        &[
            "id",
            "login",
            "slug",
            "name",
            "email",
            "description",
            "privacy",
        ],
    )?;
    if let Some(obj) = value.as_object_mut() {
        obj.retain(|_, value| !value.is_null())
    }
    Ok(value)
}
