//! Provider policy for the standalone scheduler. Credentials stay in the engine.
mod artifactory;
pub(crate) mod aws;
mod azure;
mod cloudflare;
mod datadog;
mod gcp;
mod github;
mod gitlab;
pub(crate) mod native_cloud;
mod pagerduty;
pub(crate) mod regions;
use std::collections::BTreeMap;

use anvil_task_contract::{Invocation, ProtocolResult, TaskResult};
use serde::Deserialize;
use serde_json::{Value, json};

use native_cloud::{Session, Settings};
use regions::{is_region_selector, select_regions};

#[derive(Deserialize)]
pub(crate) struct ScopedTarget {
    pub id: String,
    pub name: String,
    #[serde(rename = "type")]
    pub kind: String,
    pub regions: Vec<String>,
    pub metadata: serde_json::Map<String, Value>,
}

#[derive(Deserialize)]
pub struct Cloud {
    name: String,
    provider: Provider,
    include: Option<Vec<String>>,
    exclude: Option<Vec<String>>,
    #[serde(default)]
    regions: Vec<String>,
    #[serde(skip)]
    discover: bool,
    #[serde(skip)]
    organization_tasks: bool,
}
#[derive(Deserialize)]
struct Provider {
    name: String,
    mode: String,
    #[serde(default)]
    options: Value,
}

pub enum Runtime {
    Cloud(Session),
    Github(Box<github::Client>),
    Gitlab(gitlab::Client),
    Cloudflare(cloudflare::Client),
    Azure(azure::Session),
    Artifactory(artifactory::Session),
    PagerDuty(pagerduty::Session),
}
impl Runtime {
    pub async fn task(&self, call: &Invocation) -> TaskResult {
        match self {
            Self::Artifactory(session) => session
                .run(call)
                .await
                .unwrap_or_else(|error| TaskResult::failure(call, error.to_string())),
            Self::PagerDuty(session) => session
                .run(call)
                .await
                .unwrap_or_else(|error| TaskResult::failure(call, error.to_string())),
            Self::Gitlab(client) => client
                .run(call)
                .await
                .unwrap_or_else(|err| TaskResult::failure(call, err.to_string())),
            Self::Github(client) => client
                .run(call)
                .await
                .unwrap_or_else(|err| TaskResult::failure(call, err.to_string())),
            Self::Cloudflare(client) => client
                .run(call)
                .await
                .unwrap_or_else(|error| TaskResult::failure(call, error.to_string())),
            Self::Cloud(session) => session.run(call).await,
            Self::Azure(session) => session
                .run(call)
                .await
                .unwrap_or_else(|err| TaskResult::failure(call, err.to_string())),
        }
    }
}

impl Cloud {
    pub fn parse(
        target: &Value,
        include: Option<&[String]>,
        exclude: Option<&[String]>,
    ) -> ProtocolResult<Self> {
        let mut plan: Self = serde_json::from_value(target.clone())?;
        let options = &plan.provider.options;
        let (allowed, default): (&[&str], &str) =
            match (plan.provider.name.as_str(), plan.provider.mode.as_str()) {
                ("github", "organizations" | "repositories") => {
                    plan.organization_tasks = github::validate(&plan, target)?;
                    (github::OPTIONS, "global")
                }
                ("gitlab", "groups" | "projects") => {
                    plan.discover = plan.include.is_none();
                    gitlab::validate(&plan)?;
                    (gitlab::OPTIONS, "global")
                }
                ("cloudflare", "accounts" | "zones") => {
                    plan.discover = plan.include.is_none();
                    cloudflare::validate(&plan, target)?;
                    (cloudflare::OPTIONS, "global")
                }
                ("jfrogartifactory", "instance") => {
                    artifactory::validate(&plan, target)?;
                    plan.discover = plan.include.is_none();
                    (&["url", "token_env"], "global")
                }
                ("pagerduty", "account") => {
                    if include.is_some()
                        || exclude.is_some()
                        || plan.include.is_some()
                        || plan.exclude.is_some()
                        || (!plan.regions.is_empty() && plan.regions != ["global"])
                    {
                        return Err("PagerDuty requires global and no target filters".into());
                    }
                    pagerduty::validate(target)?;
                    (pagerduty::OPTIONS, "global")
                }
                ("datadog", "organization") => {
                    if plan.include.is_some()
                        || plan.exclude.is_some()
                        || include.is_some()
                        || exclude.is_some()
                        || (!plan.regions.is_empty() && plan.regions != ["global"])
                    {
                        return Err("Datadog requires global and no target filters".into());
                    }
                    if let Settings::Datadog(settings) = plan.settings()? {
                        settings.validate_settings()?;
                    }
                    for task in target["tasks"].as_array().into_iter().flatten() {
                        let name = task["name"].as_str().unwrap_or_default();
                        let field = |key: &str| {
                            task["metadata"]
                                .get(key)
                                .or_else(|| target["metadata"].get(key))
                        };
                        if name == "disable_user"
                            || (name == "list_user" && field("users").is_some())
                        {
                            let users = field("users").and_then(Value::as_array);
                            if users.is_none_or(|items| {
                                items.is_empty()
                                    || items.iter().any(|item| {
                                        item.as_str().is_none_or(|text| text.trim().is_empty())
                                    })
                            }) {
                                return Err(
                                    format!("{name} requires nonempty metadata.users").into()
                                );
                            }
                        }
                        if matches!(name, "list_user" | "list_monitor" | "list_dashboard")
                            && field("max_results")
                                .is_some_and(|count| count.as_u64().unwrap_or_default() == 0)
                        {
                            return Err(
                                format!("{name} requires a positive metadata.max_results").into()
                            );
                        }
                    }
                    (&["site", "api_key_env", "app_key_env"], "global")
                }
                ("gcp", "projects") => {
                    plan.discover = plan.include.is_none();
                    (&["quota_project_id", "credentials_path"], "us-central1")
                }
                ("azure", mode @ ("subscriptions" | "tenant")) => {
                    plan.discover = mode == "tenant";
                    if !plan.discover && plan.include.as_ref().is_none_or(Vec::is_empty) {
                        return Err("Azure subscriptions requires include".into());
                    }
                    if options.get("client_secret").is_some() != options.get("tenant_id").is_some()
                        || options.get("client_secret").is_some()
                            && options.get("client_id").is_none()
                    {
                        return Err("Azure client_secret requires tenant_id and client_id".into());
                    }
                    (&["tenant_id", "client_id", "client_secret"], "eastus")
                }
                _ => return Err("unsupported native cloud provider mode".into()),
            };
        if let Some(map) = options.as_object() {
            for (key, value) in map {
                if !allowed.contains(&key.as_str())
                    || value.as_str().is_none_or(|text| text.trim().is_empty())
                {
                    return Err(
                        format!("invalid {} provider option {key}", plan.provider.name).into(),
                    );
                }
            }
        }
        if plan.regions.is_empty() {
            plan.regions.push(default.into());
        }
        if plan.regions.len() > 1 && plan.regions.iter().any(|region| region == "all") {
            return Err("all must be the only region selector".into());
        }
        if plan.discover {
            if let Some(ids) = include {
                plan.include = Some(ids.to_vec());
            }
            if let Some(ids) = exclude {
                plan.exclude = Some(ids.to_vec());
            }
        } else if let Some(ids) = plan.include.as_mut() {
            if exclude.is_some() {
                return Err("explicit targets do not support --exclude".into());
            }
            if let Some(filter) = include {
                ids.retain(|id| filter.contains(id));
                if ids.is_empty()
                    && !matches!(plan.provider.name.as_str(), "gitlab" | "jfrogartifactory")
                {
                    return Err("no configured target matches --include".into());
                }
            }
        }
        if plan.include.is_some() && plan.exclude.is_some() {
            return Err("include and exclude are mutually exclusive".into());
        }
        if plan.provider.name == "cloudflare" {
            cloudflare::validate_ids(&plan)?;
        }
        if plan.provider.name == "gitlab" {
            gitlab::validate(&plan)?;
        }
        Ok(plan)
    }

    fn settings(&self) -> ProtocolResult<Settings> {
        let options = &self.provider.options;
        let site = options["site"]
            .as_str()
            .map(str::to_owned)
            .or_else(|| std::env::var("DD_SITE").ok())
            .unwrap_or_else(|| "datadoghq.com".into());
        Ok(serde_json::from_value(if self.provider.name == "gcp" {
            json!({"provider":"gcp","quota_project_id":options["quota_project_id"]})
        } else {
            json!({"provider":"datadog","site":site.trim().to_ascii_lowercase(),
                "api_key_env":options["api_key_env"].as_str().unwrap_or("DD_API_KEY"),
                "app_key_env":options["app_key_env"].as_str().unwrap_or("DD_APP_KEY")})
        })?)
    }

    async fn open(&self) -> ProtocolResult<Runtime> {
        if self.provider.name == "jfrogartifactory" {
            return Ok(Runtime::Artifactory(
                artifactory::Session::open(self).await?,
            ));
        }
        if self.provider.name == "pagerduty" {
            return Ok(Runtime::PagerDuty(
                pagerduty::Session::new(&self.provider.options).await?,
            ));
        }
        if self.provider.name == "gitlab" {
            let client = gitlab::Client::new(&self.provider.options).await?;
            client.authenticate().await?;
            return Ok(Runtime::Gitlab(client));
        }
        if self.provider.name == "github" {
            return Ok(Runtime::Github(Box::new(
                github::Client::new(&self.provider.options).await?,
            )));
        }
        if self.provider.name == "cloudflare" {
            return Ok(Runtime::Cloudflare(
                cloudflare::Client::new(&self.provider.options).await?,
            ));
        }
        if self.provider.name == "azure" {
            return Ok(Runtime::Azure(
                azure::Session::login(&self.provider.options).await?,
            ));
        }
        let session = self.settings()?.open(&self.provider.name).await?;
        if let Session::Datadog(client) = &session {
            client.validate().await?;
        }
        Ok(Runtime::Cloud(session))
    }

    pub async fn auth(&self) -> Value {
        if self.provider.name == "pagerduty" {
            return pagerduty::auth(self).await;
        }
        if self.provider.name == "jfrogartifactory" {
            return artifactory::auth(self).await;
        }
        let source = if self.provider.name == "gcp" {
            "deferred"
        } else {
            "native"
        };
        let error = if source == "deferred" {
            None
        } else {
            self.open().await.err().map(|error| error.to_string())
        };
        let success_message = match self.provider.name.as_str() {
            "gcp" => "GCP authentication is validated at runtime.",
            "github" => "GitHub token configured. Access is verified on the first request.",
            _ => "Authenticated successfully.",
        };
        json!({"target":self.name,"source":source,"status":if error.is_some() {"error"} else {"success"},
            "message":error.unwrap_or_else(||success_message.into())})
    }

    pub async fn resolve(&self) -> ProtocolResult<(Runtime, Vec<ScopedTarget>)> {
        let session = self.open().await?;
        if let Runtime::Artifactory(_) = &session {
            let target = ScopedTarget {
                id: self.name.clone(),
                name: self.name.clone(),
                kind: "instance".into(),
                regions: self.regions.clone(),
                metadata: Default::default(),
            };
            return Ok((session, vec![target]));
        }
        if let Runtime::PagerDuty(client) = &session {
            let target = client.target(self);
            return Ok((session, vec![target]));
        }
        if let Runtime::Github(client) = &session {
            let targets = client.resolve(self).await?;
            return Ok((session, targets));
        }
        if let Runtime::Gitlab(client) = &session {
            let targets = client.resolve(self).await?;
            return Ok((session, targets));
        }
        if let Runtime::Cloudflare(client) = &session {
            let targets = client.resolve(self).await?;
            return Ok((session, targets));
        }
        if self.provider.name == "datadog" {
            let settings = self.settings()?;
            let Settings::Datadog(dd) = settings else {
                unreachable!()
            };
            let target = ScopedTarget {
                id: self.name.clone(),
                name: self.name.clone(),
                kind: "organization".into(),
                regions: self.regions.clone(),
                metadata: serde_json::from_value(
                    json!({"datadog_organization":self.name,"datadog_site":dd.site}),
                )?,
            };
            return Ok((session, vec![target]));
        }
        let azure = self.provider.name == "azure";
        let mut ids = BTreeMap::new();
        if self.discover {
            let rows = match &session {
                Runtime::Cloud(Session::Gcp(client)) => client.projects().await?,
                Runtime::Azure(client) => client.subscriptions().await?,
                _ => unreachable!(),
            };
            for row in rows {
                if let Some(id) = row[if azure { "subscriptionId" } else { "projectId" }]
                    .as_str()
                    .filter(|id| !id.is_empty())
                {
                    let name = if azure {
                        row["displayName"].as_str().unwrap_or(id)
                    } else {
                        id
                    };
                    ids.insert(id.to_owned(), name.to_owned());
                }
            }
            for id in self.include.iter().chain(self.exclude.iter()).flatten() {
                if !ids.contains_key(id) {
                    return Err(format!("unknown {} target {id}", self.provider.name).into());
                }
            }
        }
        let selected = self
            .include
            .clone()
            .unwrap_or_else(|| ids.keys().cloned().collect());
        let mut targets = Vec::new();
        for id in selected {
            if self.exclude.as_ref().is_some_and(|list| list.contains(&id)) {
                continue;
            }
            let regions = if self.regions.iter().any(|region| is_region_selector(region)) {
                let rows = match &session {
                    Runtime::Cloud(Session::Gcp(client)) => client.regions(&id).await?,
                    Runtime::Azure(client) => client.locations(&id).await?,
                    _ => unreachable!(),
                };
                let available = rows
                    .iter()
                    .filter_map(|row| {
                        Some((
                            row["name"].as_str()?.to_owned(),
                            azure || row["status"] == "UP",
                        ))
                    })
                    .collect();
                select_regions(&self.provider.name, &self.regions, &available)?
            } else {
                self.regions.clone()
            };
            targets.push(ScopedTarget {
                name: ids.remove(&id).unwrap_or_else(|| id.clone()),
                kind: if azure { "subscription" } else { "project" }.into(),
                metadata: serde_json::Map::from_iter([(
                    if azure {
                        "subscription_id"
                    } else {
                        "project_id"
                    }
                    .into(),
                    json!(id),
                )]),
                id,
                regions,
            });
        }
        Ok((session, targets))
    }
}
