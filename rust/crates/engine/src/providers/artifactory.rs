//! Artifactory service paths and Access permissions share one authenticated SDK client.
use super::Cloud;
use anvil_task_contract::{Invocation, ProtocolResult, TaskResult, TaskStatus};
use artifactory_sdk::{
    BuildList, Client, ClientConfig, Method, Permission, Repository, SearchResults,
};
use futures_util::TryStreamExt;
use percent_encoding::percent_decode_str;
use serde_json::{Map, Value, json};
use std::{collections::BTreeSet, time::Duration};

fn endpoint(options: &Value) -> ProtocolResult<&str> {
    let text = options["url"]
        .as_str()
        .ok_or("JFrog Artifactory requires provider.options.url")?
        .trim();
    let invalid =
        "expected an HTTPS Artifactory service URL without credentials, query or fragment";
    let url = reqwest::Url::parse(text).map_err(|_| invalid)?;
    if url.scheme() != "https"
        || url.host().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || text.contains(['?', '#', '\\'])
        || text.chars().any(char::is_whitespace)
        || text.split_once("://").is_none_or(|(_, rest)| {
            rest.split('/')
                .next()
                .is_none_or(|authority| authority.is_empty() || authority.contains('@'))
        })
    {
        return Err(invalid.into());
    }
    Ok(text.trim_end_matches('/'))
}

fn key(options: &Value) -> &str {
    options["token_env"]
        .as_str()
        .unwrap_or("JFROG_ACCESS_TOKEN")
        .trim()
}

fn names<'a>(value: Option<&'a Value>, field: &str) -> ProtocolResult<Vec<&'a str>> {
    let Some(value) = value.filter(|v| !v.is_null()) else {
        return Ok(Vec::new());
    };
    let invalid = || format!("metadata.{field} must be a nonempty array of strings");
    let mut result = Vec::new();
    let mut seen = BTreeSet::new();
    for item in value
        .as_array()
        .filter(|items| !items.is_empty())
        .ok_or_else(invalid)?
    {
        let name = item
            .as_str()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .ok_or_else(invalid)?;
        if seen.insert(name) {
            result.push(name);
        }
    }
    Ok(result)
}

fn prefix(value: Option<&Value>) -> ProtocolResult<Option<&str>> {
    let Some(value) = value.filter(|v| !v.is_null()) else {
        return Ok(None);
    };
    let path = value
        .as_str()
        .unwrap_or_default()
        .trim()
        .trim_end_matches('/');
    if path.split('/').any(|s| matches!(s, "" | "." | "..")) || path.contains(['*', '?', '\\']) {
        return Err(
            "list_artifact metadata.path_prefix must be a repository-relative folder path".into(),
        );
    }
    Ok(Some(path))
}

fn limit(value: Option<&Value>) -> ProtocolResult<usize> {
    match value {
        None => Ok(1000),
        Some(v) => v
            .as_u64()
            .and_then(|n| usize::try_from(n).ok())
            .filter(|n| *n > 0)
            .ok_or_else(|| "metadata.max_results must be a positive integer".into()),
    }
}

pub(super) fn validate(plan: &Cloud, target: &Value) -> ProtocolResult<()> {
    if !plan.regions.is_empty() && plan.regions != ["global"] {
        return Err("Artifactory requires global".into());
    }
    endpoint(&plan.provider.options)?;
    if key(&plan.provider.options).contains(['=', '\0']) {
        return Err("invalid Artifactory token_env".into());
    }
    for task in target["tasks"].as_array().into_iter().flatten() {
        let field = |k: &str| {
            task["metadata"]
                .get(k)
                .or_else(|| target["metadata"].get(k))
        };
        match task["name"].as_str() {
            Some("list_artifact") => {
                names(field("repositories"), "repositories")?;
                prefix(field("path_prefix"))?;
            }
            Some("list_permission") => {
                names(field("repositories"), "repositories")?;
                names(field("permissions"), "permissions")?;
            }
            Some("list_build") => {
                names(field("builds"), "builds")?;
            }
            _ => continue,
        }
        limit(field("max_results"))?;
    }
    Ok(())
}

pub(super) fn auth(plan: &Cloud) -> Value {
    match Session::open(plan) {
        Ok(_) => {
            json!({"target":plan.name,"status":"success","source":format!("env:{}",key(&plan.provider.options)),"message":"Artifactory token is configured and the SDK client initialized. Artifactory verifies token permissions when tasks make API requests."})
        }
        Err(error) => {
            json!({"target":plan.name,"status":"error","source":"jfrogartifactory","message":error.to_string()})
        }
    }
}

pub struct Session {
    client: Client,
    standard: bool,
    include: Option<Vec<String>>,
    exclude: Vec<String>,
}

impl Session {
    pub(super) fn open(plan: &Cloud) -> ProtocolResult<Self> {
        let options = &plan.provider.options;
        let url = endpoint(options)?;
        let env = key(options);
        let token = std::env::var(env)
            .ok()
            .filter(|v| !v.trim().is_empty())
            .ok_or_else(|| format!("Set {env} to a JFrog Artifactory token"))?;
        Self::connect(plan, url, token.trim())
    }

    fn connect(plan: &Cloud, url: &str, token: &str) -> ProtocolResult<Self> {
        let client = ClientConfig::default()
            .timeout(Duration::from_secs(30))
            .bearer(url, token)?;
        Ok(Self {
            client,
            standard: url.ends_with("/artifactory"),
            include: plan.include.clone(),
            exclude: plan.exclude.clone().unwrap_or_default(),
        })
    }

    async fn repositories(&self, requested: Vec<&str>) -> ProtocolResult<Vec<Repository>> {
        // The SDK convenience methods append /artifactory. Python accepts a
        // service URL mounted at any context, including the server root.
        let mut repos: Vec<Repository> = if self.include.as_ref().is_some_and(Vec::is_empty) {
            vec![]
        } else if self.standard {
            self.client.repositories().list().await?
        } else {
            self.client
                .request(Method::GET, &["api", "repositories"])
                .decode()
                .await?
        };
        let visible: BTreeSet<_> = repos.iter().map(|r| r.key.as_str()).collect();
        let mut selected: BTreeSet<_> = self
            .include
            .as_ref()
            .map(|keys| keys.iter().map(String::as_str).collect())
            .unwrap_or_else(|| visible.clone());
        let excluded: BTreeSet<_> = self.exclude.iter().map(String::as_str).collect();
        let unknown: Vec<_> = selected
            .union(&excluded)
            .filter(|name| !visible.contains(**name))
            .copied()
            .collect();
        if !unknown.is_empty() {
            return Err(format!(
                "Unknown or inaccessible Artifactory repository keys: {}",
                unknown.join(", ")
            )
            .into());
        }
        selected.retain(|name| !excluded.contains(name));
        let requested: BTreeSet<_> = requested.into_iter().collect();
        let outside: Vec<_> = requested.difference(&selected).copied().collect();
        if !outside.is_empty() {
            return Err(format!(
                "metadata.repositories contains keys outside the repository selection: {}",
                outside.join(", ")
            )
            .into());
        }
        let keep: BTreeSet<String> = if requested.is_empty() {
            selected
        } else {
            requested
        }
        .into_iter()
        .map(str::to_owned)
        .collect();
        repos.retain(|r| keep.contains(&r.key));
        Ok(repos)
    }

    async fn builds(&self, selected: Vec<&str>, max: usize) -> ProtocolResult<Vec<Value>> {
        let request = if self.standard {
            self.client.builds()
        } else {
            self.client.request(Method::GET, &["api", "build"])
        };
        let list: BuildList = request.decode().await?;
        Ok(list
            .builds
            .unwrap_or_default()
            .into_iter()
            .filter_map(|build| {
                let name = percent_decode_str(build.uri.strip_prefix('/').unwrap_or(&build.uri))
                    .decode_utf8_lossy();
                (selected.is_empty() || selected.contains(&name.as_ref()))
                    .then(|| json!({"name":name,"last_started":build.last_started}))
            })
            .take(max)
            .collect())
    }

    async fn artifacts(
        &self,
        repos: &[Repository],
        path: Option<&str>,
        max: usize,
    ) -> ProtocolResult<Vec<Value>> {
        const FIELDS: [&str; 5] = ["repo", "path", "name", "size", "modified"];
        let keys: BTreeSet<_> = repos.iter().map(|r| &r.key).collect();
        let mut conditions = vec![
            json!({"type":"file"}),
            json!({"$or":keys.iter().map(|key|json!({"repo":key})).collect::<Vec<_>>()}),
        ];
        if let Some(path) = path {
            conditions.push(json!({"$or":[{"path":path},{"path":{"$match":format!("{path}/*")}}]}));
        }
        let query = format!(
            r#"items.find({}).include("repo","path","name","size","modified").sort({{"$asc":["repo","path","name"]}}).limit({max})"#,
            json!({"$and":conditions})
        );
        let request = if self.standard {
            self.client.aql(&query)
        } else {
            self.client
                .request(Method::POST, &["api", "search", "aql"])
                .body("text/plain", query)
        };
        let data: SearchResults = request.decode().await?;
        Ok(data
            .results
            .into_iter()
            .take(max)
            .map(|row| {
                Value::Object(
                    FIELDS
                        .into_iter()
                        .map(|field| (field.to_owned(), row[field].clone()))
                        .collect(),
                )
            })
            .collect())
    }

    async fn permissions(
        &self,
        repos: &[Repository],
        requested: Vec<&str>,
        max: usize,
    ) -> ProtocolResult<Vec<Value>> {
        let mut selected = BTreeSet::new();
        for repo in repos {
            selected.insert(repo.key.clone());
            let kind = repo
                .kind
                .as_deref()
                .unwrap_or_default()
                .to_ascii_uppercase();
            if matches!(kind.as_str(), "LOCAL" | "REMOTE" | "DISTRIBUTION") {
                selected.insert("ANY".into());
                selected.insert(format!("ANY {kind}"));
            }
        }
        let api = self.client.permissions();
        let mut pages = std::pin::pin!(api.pages());
        let mut results = Vec::new();
        let specified = !requested.is_empty();
        loop {
            if anvil_cancellation::requested() {
                break;
            }
            let names = if specified {
                requested.iter().map(|s| s.to_string()).collect::<Vec<_>>()
            } else if let Some(page) = pages.try_next().await? {
                page.into_iter()
                    .map(|row| {
                        row["name"]
                            .as_str()
                            .map(str::to_owned)
                            .ok_or("invalid Artifactory permission summary")
                    })
                    .collect::<Result<Vec<_>, _>>()?
            } else {
                break;
            };
            for name in names {
                if anvil_cancellation::requested() {
                    return Ok(results);
                }
                let permission: Permission = api.get(&name).decode().await?;
                let Some(resource) = permission
                    .resources
                    .and_then(|mut resources| resources.remove("artifact"))
                else {
                    continue;
                };
                let mut targets = Map::new();
                for (key, value) in resource.targets.unwrap_or_default() {
                    if !selected.contains(&key) {
                        continue;
                    }
                    let mut target = json!({"include_patterns":["**"],"exclude_patterns":[],"include_attributes":{},"exclude_attributes":{}});
                    for (field, item) in target.as_object_mut().expect("object literal") {
                        if let Some(raw) = value.get(field) {
                            *item = raw.clone();
                        }
                    }
                    targets.insert(key, target);
                }
                if targets.is_empty() {
                    continue;
                }
                let actions = resource.actions;
                results.push(json!({"name":permission.name,"targets":targets,"actions":{"users":actions.as_ref().and_then(|a|a.users.as_ref()).cloned().unwrap_or_default(),"groups":actions.and_then(|a|a.groups).unwrap_or_default()}}));
                if results.len() == max {
                    return Ok(results);
                }
            }
            if specified {
                break;
            }
        }
        Ok(results)
    }

    pub(super) async fn run(&self, call: &Invocation) -> ProtocolResult<TaskResult> {
        let metadata = &call.metadata;
        let select = |field: &str| names(metadata.get(field), field);
        let max = if call.task_name == "list_repository" {
            usize::MAX
        } else {
            limit(metadata.get("max_results"))?
        };
        let (kind, label, rows) = match call.task_name.as_str() {
            "list_build" => (
                "build",
                "builds",
                self.builds(select("builds")?, max).await?,
            ),
            "list_repository" => {
                let rows=self.repositories(Vec::new()).await?.into_iter().map(|repo|json!({"key":repo.key,"type":repo.kind,"package_type":repo.package_type})).collect();
                ("repository", "repositories", rows)
            }
            "list_permission" | "list_artifact" => {
                let repos = self.repositories(select("repositories")?).await?;
                let skip = repos.is_empty() || anvil_cancellation::requested();
                if call.task_name == "list_permission" {
                    (
                        "permission",
                        "repository permissions",
                        if skip {
                            vec![]
                        } else {
                            self.permissions(&repos, select("permissions")?, max)
                                .await?
                        },
                    )
                } else {
                    (
                        "artifact",
                        "artifacts",
                        if skip {
                            vec![]
                        } else {
                            self.artifacts(&repos, prefix(metadata.get("path_prefix"))?, max)
                                .await?
                        },
                    )
                }
            }
            _ => return Err("unknown Artifactory task".into()),
        };
        let field = if kind == "repository" {
            "repositories".into()
        } else {
            format!("{kind}s")
        };
        let mut result = TaskResult::success(
            call,
            json!({(format!("{kind}_count")):rows.len(),(field):rows}),
        );
        if anvil_cancellation::requested() {
            result.status = TaskStatus::Interrupted;
            result.error = Some("Artifactory inventory interrupted".into());
        } else {
            result
                .actions
                .push(format!("Listed {} Artifactory {label}", rows.len()));
        }
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        io::{BufRead, BufReader, Read, Write},
        net::TcpListener,
        thread,
    };

    fn fixture(
        path: &str,
        responses: Vec<(u16, Value)>,
    ) -> (Session, thread::JoinHandle<Vec<String>>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}{path}", listener.local_addr().unwrap());
        let plan:Cloud=serde_json::from_value(json!({"name":"demo","provider":{"name":"jfrogartifactory","mode":"instance"},"exclude":["private"]})).unwrap();
        let session = Session::connect(&plan, &url, "fixture-token").unwrap();
        let server = thread::spawn(move || {
            let mut requests = Vec::new();
            for (status, data) in responses {
                let (mut stream, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(&stream);
                let mut request = String::new();
                reader.read_line(&mut request).unwrap();
                let mut length = 0;
                let mut authenticated = false;
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap() == 0 || line == "\r\n" {
                        break;
                    }
                    if let Some((field, value)) = line.split_once(':') {
                        if field.eq_ignore_ascii_case("authorization") {
                            authenticated = value.trim() == "Bearer fixture-token";
                        }
                        if field.eq_ignore_ascii_case("content-length") {
                            length = value.trim().parse().unwrap();
                        }
                    }
                }
                assert!(authenticated);
                let mut body = vec![0; length];
                reader.read_exact(&mut body).unwrap();
                request.push_str(&String::from_utf8(body).unwrap());
                requests.push(request);
                let response = data.to_string();
                write!(stream,"HTTP/1.1 {status} fixture\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{response}",response.len()).unwrap();
            }
            requests
        });
        (session, server)
    }

    fn call(name: &str) -> Invocation {
        serde_json::from_value(json!({"task_id":"fixture","task_name":name,"provider":"jfrogartifactory","execution_target_id":"demo","execution_target_name":"demo","execution_target_type":"instance","region":"global","dry_run":true,"metadata":{"max_results":1,"path_prefix":"release/"},"dependency_data":{}})).unwrap()
    }

    #[tokio::test]
    async fn inventory_through_sdk() {
        let repositories = json!([{"key":"public","type":"LOCAL","packageType":"Maven"},{"key":"private","type":"REMOTE"}]);
        let (session, server) = fixture(
            "/ctx/artifactory",
            vec![
                (200, repositories.clone()),
                (200, repositories.clone()),
                (
                    200,
                    json!({"results":[{"repo":"public","name":"a","extra":"omit"},{"name":"b"}]}),
                ),
                (
                    200,
                    json!({"builds":[{"uri":"/release%20build","lastStarted":"today"}]}),
                ),
                (200, repositories),
                (
                    200,
                    json!({"permissions":[{"name":"other"}],"cursor":"next"}),
                ),
                (
                    200,
                    json!({"name":"other","resources":{"artifact":{"targets":{"ANY REMOTE":{}}}}}),
                ),
                (200, json!({"permissions":[{"name":"read"}]})),
                (
                    200,
                    json!({"name":"read","resources":{"artifact":{"actions":{"groups":{"dev":["READ"]}},"targets":{"ANY LOCAL":{},"private":{}}}}}),
                ),
            ],
        );
        let list = session
            .run(&call("list_repository"))
            .await
            .unwrap()
            .result
            .unwrap();
        assert_eq!(
            list,
            json!({"repository_count":1,"repositories":[{"key":"public","type":"LOCAL","package_type":"Maven"}]})
        );
        let files = session
            .run(&call("list_artifact"))
            .await
            .unwrap()
            .result
            .unwrap();
        assert_eq!(
            files,
            json!({"artifact_count":1,"artifacts":[{"repo":"public","name":"a","path":null,"size":null,"modified":null}]})
        );
        let builds = session
            .run(&call("list_build"))
            .await
            .unwrap()
            .result
            .unwrap();
        assert_eq!(
            builds["builds"][0],
            json!({"name":"release build","last_started":"today"})
        );
        let permissions = session
            .run(&call("list_permission"))
            .await
            .unwrap()
            .result
            .unwrap();
        let grant = &permissions["permissions"][0];
        assert_eq!(grant["actions"]["groups"]["dev"], json!(["READ"]));
        assert_eq!(
            grant["targets"]["ANY LOCAL"]["include_patterns"],
            json!(["**"])
        );
        assert!(grant["targets"].get("private").is_none());
        let requests = server.join().unwrap();
        assert!(requests[0].starts_with("GET /ctx/artifactory/api/repositories "));
        assert!(requests[2].starts_with("POST /ctx/artifactory/api/search/aql "));
        assert!(
            requests[2].contains("release/*")
                && requests[2].ends_with(".limit(1)")
                && !requests[2].contains("private")
        );
        assert!(
            requests[7].contains("/ctx/access/api/v2/permissions?")
                && requests[7].contains("cursor=next")
        );
    }

    #[tokio::test]
    async fn custom_mount_and_authentication_failure() {
        let (session, server) = fixture(
            "/custom",
            vec![(401, json!({"errors":[{"message":"sensitive detail"}]}))],
        );
        let error = session.repositories(vec![]).await.unwrap_err().to_string();
        assert!(
            error.contains("401")
                && !error.contains("sensitive")
                && !error.contains("fixture-token")
        );
        assert!(server.join().unwrap()[0].starts_with("GET /custom/api/repositories "));
    }
}
