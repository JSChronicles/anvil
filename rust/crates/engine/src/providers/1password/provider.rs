mod executable;
use super::{
    Cloud, Driver, Invocation, Policy, ProtocolResult, ScopedTarget, TaskResult, TaskSpec, Value,
    json,
};
use crate::workflow::Scope;
use serde::Deserialize;
use std::{process::Stdio, time::Duration};
use tokio::{io::AsyncReadExt, process::Command, time::timeout};
use zeroize::Zeroizing;

pub(crate) struct Handle {
    op: std::path::PathBuf,
    token: Zeroizing<String>,
    selection: Option<Vec<Vault>>,
}
#[derive(Deserialize)]
struct Vault {
    id: String,
    #[serde(default, alias = "name")]
    title: Option<String>,
}
#[derive(Deserialize)]
struct Item {
    id: String,
    title: String,
    category: String,
    vault: Vault,
    #[serde(default, deserialize_with = "tags")]
    tags: Vec<String>,
    created_at: chrono::DateTime<chrono::Utc>,
    updated_at: chrono::DateTime<chrono::Utc>,
    #[serde(default)]
    state: Option<String>,
}
fn tags<'de, D: serde::Deserializer<'de>>(input: D) -> Result<Vec<String>, D::Error> {
    Ok(Option::<Vec<String>>::deserialize(input)?.unwrap_or_default())
}
fn check_id(id: &str) -> ProtocolResult<()> {
    if id.is_empty()
        || id.starts_with('-')
        || !id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
    {
        return Err("1Password requires vault and item IDs".into());
    }
    Ok(())
}
impl Handle {
    // Do not pass credentials in arguments or propagate raw CLI diagnostics.
    async fn request(&self, args: &[&str]) -> ProtocolResult<Zeroizing<Vec<u8>>> {
        let mut cmd = Command::new(&self.op);
        cmd.args(args)
            .stdin(Stdio::null())
            .stderr(Stdio::null())
            .stdout(Stdio::piped())
            .kill_on_drop(true);
        for (name, _) in std::env::vars_os() {
            if name
                .to_string_lossy()
                .to_ascii_uppercase()
                .starts_with("OP_")
            {
                cmd.env_remove(name);
            }
        }
        cmd.env("OP_SERVICE_ACCOUNT_TOKEN", self.token.as_str())
            .env("OP_CACHE", "false")
            .env("OP_BIOMETRIC_UNLOCK_ENABLED", "false");
        timeout(Duration::from_secs(30), async {
            let mut child = cmd.spawn().map_err(|_| "1Password CLI (op) unavailable")?;
            let mut output = Zeroizing::new(Vec::new());
            const LIMIT: u64 = 16 * 1024 * 1024;
            child
                .stdout
                .take()
                .ok_or("missing op stdout")?
                .take(LIMIT + 1)
                .read_to_end(&mut output)
                .await?;
            if output.len() as u64 > LIMIT || !child.wait().await?.success() {
                return Err("1Password CLI request failed".into());
            }
            Ok(output)
        })
        .await
        .map_err(|_| "1Password CLI request timed out")?
    }
    async fn read<T: serde::de::DeserializeOwned>(&self, args: &[&str]) -> ProtocolResult<T> {
        let bytes = self.request(args).await?;
        serde_json::from_slice(&bytes).map_err(|_| "invalid 1Password CLI response".into())
    }
    async fn vaults(&self) -> ProtocolResult<Vec<Vault>> {
        self.read(&["vault", "list", "--format=json"]).await
    }
    fn selected(&self, call: &Invocation) -> ProtocolResult<Vec<String>> {
        let name = &call.task_name;
        if call.execution_target_type == "vault" {
            if call.metadata.contains_key("vaults") {
                return Err(format!(
                    "{name} in vaults mode selects vaults through include or exclude"
                )
                .into());
            }
            return Ok(vec![call.execution_target_id.clone()]);
        }
        let ids = selectors(call, "vaults", self.selection.is_none())?;
        if let Some(selection) = &self.selection {
            if ids.is_empty() {
                return Ok(selection.iter().map(|v| v.id.clone()).collect());
            }
            if ids.iter().any(|id| !selection.iter().any(|v| &v.id == id)) {
                return Err(format!(
                    "{name} metadata.vaults contains IDs outside the target selection"
                )
                .into());
            }
        }
        Ok(ids)
    }
    async fn items(&self, id: &str, archived: bool) -> ProtocolResult<Vec<Item>> {
        check_id(id)?;
        let mut args = vec!["item", "list", "--vault", id, "--format=json"];
        if archived {
            args.push("--include-archive");
        }
        let mut items: Vec<Item> = self.read(&args).await?;
        for item in &items {
            check_id(&item.id)?;
            if item.vault.id != id {
                return Err("1Password returned an item outside the selected vault".into());
            }
        }
        if !archived {
            items.retain(|i| !i.archived());
        }
        Ok(items)
    }
}
impl Driver for Handle {
    const MODES: &[&str] = &["account", "vaults"];
    const AUTH_MESSAGE: &str = "1Password service account SDK authentication succeeded.";
    fn configure(
        plan: &mut Cloud,
        _: &Value,
        _: Option<&[String]>,
        _: Option<&[String]>,
    ) -> ProtocolResult<Policy> {
        if !plan.regions.is_empty() && plan.regions != ["global"] {
            return Err("1Password execution requires the single 'global' region".into());
        }
        if plan.provider.options["token_env"]
            .as_str()
            .is_some_and(|key| key.contains(['=', '\0']))
        {
            return Err("provider.options.token_env must name an environment variable".into());
        }
        plan.discover = plan.include.is_none();
        Ok((&["token_env"], "global"))
    }
    fn check_filters(plan: &Cloud) -> ProtocolResult<()> {
        for id in plan.include.iter().chain(plan.exclude.iter()).flatten() {
            check_id(id)?;
        }
        Ok(())
    }
    async fn open(plan: &Cloud) -> ProtocolResult<Self> {
        let key = plan.provider.options["token_env"]
            .as_str()
            .unwrap_or("OP_SERVICE_ACCOUNT_TOKEN")
            .trim();
        let token = crate::credentials::variable(key)
            .await?
            .filter(|s| !s.trim().is_empty())
            .ok_or_else(|| format!("Set {key} to a 1Password token"))?;
        let handle = Self {
            op: executable::find().ok_or("1Password CLI (op) unavailable")?,
            token: Zeroizing::new(token.trim().to_owned()),
            selection: None,
        };
        handle.request(&["whoami", "--format=json"]).await?;
        Ok(handle)
    }

    async fn select(
        &mut self,
        plan: &Cloud,
        log: Option<&super::ProviderLog<'_>>,
    ) -> ProtocolResult<()> {
        if let Some(ids) = &plan.include {
            self.selection = Some(
                ids.iter()
                    .map(|id| Vault {
                        id: id.clone(),
                        title: None,
                    })
                    .collect(),
            );
        } else if plan.provider.mode == "vaults" || plan.exclude.is_some() {
            let mut vaults = self.vaults().await?;
            if plan.provider.mode == "vaults"
                && let Some(log) = log
            {
                log.candidates(vaults.len());
            }
            if let Some(ids) = &plan.exclude {
                if ids.iter().any(|id| !vaults.iter().any(|v| &v.id == id)) {
                    return Err("Unknown or inaccessible 1Password vault IDs".into());
                }
                vaults.retain(|v| !ids.contains(&v.id));
            }
            self.selection = Some(vaults);
        }
        Ok(())
    }

    async fn targets(&self, plan: &Cloud) -> ProtocolResult<Vec<ScopedTarget>> {
        let target = |id: &str, name: &str, kind: &str| ScopedTarget {
            id: id.into(),
            name: name.into(),
            kind: kind.into(),
            regions: plan.regions.clone(),
            metadata: Default::default(),
        };
        if plan.provider.mode == "account" {
            return Ok(vec![target(&plan.name, &plan.name, "account")]);
        }
        Ok(self
            .selection
            .iter()
            .flatten()
            .map(|v| target(&v.id, v.title.as_deref().unwrap_or(&v.id), "vault"))
            .collect())
    }
}
fn selectors(call: &Invocation, key: &str, required: bool) -> ProtocolResult<Vec<String>> {
    let name = &call.task_name;
    let Some(value) = call.metadata.get(key).filter(|v| !v.is_null()) else {
        if required {
            return Err(format!("{name} requires metadata.{key} to be a non-empty array").into());
        }
        return Ok(vec![]);
    };
    let values = value
        .as_array()
        .filter(|v| !v.is_empty())
        .ok_or_else(|| format!("{name} expects metadata.{key} to be a non-empty array"))?;
    let mut ids = Vec::new();
    for v in values {
        let id = v
            .as_str()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| {
                format!("{name} expects metadata.{key} to contain only non-empty strings")
            })?
            .to_owned();
        if !ids.contains(&id) {
            ids.push(id);
        }
    }
    Ok(ids)
}
impl Item {
    fn archived(&self) -> bool {
        self.state
            .as_deref()
            .is_some_and(|s| s.eq_ignore_ascii_case("archived"))
    }
    fn category(&self) -> String {
        self.category
            .split('_')
            .map(|s| match s {
                "API" => "Api".into(),
                "SSH" => "Ssh".into(),
                "EMAIL" => "Email".into(),
                _ if s.chars().any(char::is_lowercase) => s.to_owned(),
                _ => {
                    let mut chars = s.chars();
                    chars
                        .next()
                        .into_iter()
                        .chain(chars.flat_map(char::to_lowercase))
                        .collect::<String>()
                }
            })
            .collect()
    }
    fn matches(&self, categories: &[String], tags: &[String]) -> bool {
        (categories.is_empty()
            || categories
                .iter()
                .any(|c| c.eq_ignore_ascii_case(&self.category())))
            && tags.iter().all(|t| self.tags.contains(t))
    }
}
fn timestamp(t: chrono::DateTime<chrono::Utc>) -> String {
    t.to_rfc3339_opts(
        if t.timestamp_subsec_micros() == 0 {
            chrono::SecondsFormat::Secs
        } else {
            chrono::SecondsFormat::Micros
        },
        false,
    )
}
fn success(call: &Invocation, value: Value, message: String) -> TaskResult {
    let mut result = TaskResult::success(call, value);
    anvil_task_contract::log(
        "INFO",
        format_args!("{message} for {}", call.execution_target_name),
    );
    result.actions.push(message);
    result
}
