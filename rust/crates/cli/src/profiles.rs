//! Match the profile source selection and precedence in anvil.provider_profiles.
use crate::standalone::Result;
use serde_json::{Map, Value};
use std::{
    env, fs, io,
    path::{Path, PathBuf},
};

const OPTIONS: [&str; 3] = ["site", "api_key_env", "app_key_env"];

fn read(path: &Path) -> Result<toml::Table> {
    let source = match fs::read_to_string(path) {
        Ok(text) => text,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(toml::Table::new()),
        Err(error) => {
            return Err(format!("could not read Anvil config {}: {error}", path.display()).into());
        }
    };
    // TOML parse errors can contain the input line, including unrelated secrets.
    let mut table = source
        .parse::<toml::Table>()
        .map_err(|_| format!("invalid TOML in Anvil config {}", path.display()))?;
    if path
        .file_name()
        .is_some_and(|file_name| file_name == "pyproject.toml")
    {
        return Ok(table
            .remove("tool")
            .and_then(|mut tool| tool.as_table_mut()?.remove("anvil"))
            .and_then(|value| match value {
                toml::Value::Table(table) => Some(table),
                _ => None,
            })
            .unwrap_or_default());
    }
    Ok(table)
}

fn source() -> Result<(PathBuf, toml::Table)> {
    let home = || env::home_dir().ok_or("unable to locate home directory");
    let path = if let Some(path) = env::var_os("ANVIL_CONFIG").filter(|path| !path.is_empty()) {
        let path = PathBuf::from(path);
        if let Ok(suffix) = path.strip_prefix("~") {
            home()?.join(suffix)
        } else {
            path
        }
    } else {
        let project = PathBuf::from("pyproject.toml");
        let document = read(&project)?;
        if document.contains_key("providers") {
            return Ok((project, document));
        }
        let local = PathBuf::from("anvil.toml");
        let hidden = PathBuf::from(".anvil/anvil.toml");
        if local.try_exists()? {
            local
        } else if hidden.try_exists()? {
            hidden
        } else {
            home()?.join(hidden)
        }
    };
    Ok((path.clone(), read(&path)?))
}

struct Profiles {
    path: PathBuf,
    entries: Map<String, Value>,
}

impl Profiles {
    fn load(provider: &str, allowed: &[&str]) -> Result<Self> {
        let (path, document) = source()?;
        let mut entries = Map::new();
        if let Some(providers) = document.get("providers") {
            let providers = providers
                .as_table()
                .ok_or("Anvil config providers must be a table")?;
            if let Some(provider_profiles) = providers.get(provider) {
                for (name, profile) in provider_profiles
                    .as_table()
                    .ok_or("Provider profiles must be a table")?
                {
                    let mut settings = Map::new();
                    for (key, value) in profile
                        .as_table()
                        .ok_or_else(|| format!("{provider} profile {name:?} must be a table"))?
                    {
                        if !allowed.contains(&key.as_str()) {
                            return Err(format!(
                                "{provider} profile {name:?} has unsupported option {key:?}"
                            )
                            .into());
                        }
                        let value=value.as_str().map(str::trim).filter(|text|!text.is_empty()).ok_or_else(||format!("{provider} profile {name:?} option {key:?} must be a non-empty string"))?;
                        settings.insert(key.clone(), Value::from(value));
                    }
                    entries.insert(name.clone(), Value::Object(settings));
                }
            }
        }
        Ok(Self { path, entries })
    }
}

pub fn resolve(jobs: &mut [(PathBuf, Value)]) -> Result<()> {
    let mut profiles = std::collections::HashMap::new();
    for (_, config) in jobs {
        for target in config["targets"].as_array_mut().ok_or("missing targets")? {
            let (provider, allowed): (&str, &[&str]) = match target["provider"]["name"].as_str() {
                Some("github") => (
                    "github",
                    &[
                        "api_url",
                        "api_version",
                        "token_env",
                        "app_id",
                        "private_key_env",
                        "private_key_path",
                    ],
                ),
                Some("pagerduty") => (
                    "pagerduty",
                    &[
                        "api_url",
                        "auth_type",
                        "from_email",
                        "subdomain",
                        "token_env",
                    ],
                ),
                Some("jfrogartifactory") => ("jfrogartifactory", &["url", "token_env"]),
                Some("datadog") => ("datadog", &OPTIONS),
                Some("gitlab") => ("gitlab", &["url", "auth_type", "token_env", "ca_cert_path"]),
                Some("cloudflare") => (
                    "cloudflare",
                    &["api_token_env", "api_key_env", "api_email_env", "base_url"],
                ),
                _ => continue,
            };
            let options = &mut target["provider"]["options"];
            if options.is_null() {
                *options = Value::Object(Map::new());
            }
            let options = options
                .as_object_mut()
                .ok_or("expected provider options mapping")?;
            let profile = options.remove("profile");
            let requested = profile
                .as_ref()
                .map(|value| {
                    value
                        .as_str()
                        .map(str::trim)
                        .filter(|text| !text.is_empty())
                        .ok_or("provider.options.profile must be a non-empty string")
                })
                .transpose()?;
            if allowed.iter().any(|key| options.contains_key(*key)) {
                if requested.is_some() {
                    return Err(format!("{provider} provider.options.profile cannot be combined with inline profile options").into());
                }
                continue;
            }
            let catalog = match profiles.entry(provider) {
                std::collections::hash_map::Entry::Occupied(entry) => entry.into_mut(),
                std::collections::hash_map::Entry::Vacant(entry) => {
                    entry.insert(Profiles::load(provider, allowed)?)
                }
            };
            let name = requested.unwrap_or("default");
            if let Some(settings) = catalog.entries.get(name).and_then(Value::as_object) {
                options.extend(settings.clone());
            } else if requested.is_some() {
                return Err(format!(
                    "{provider} profile {name:?} was not found in {}",
                    catalog.path.display()
                )
                .into());
            }
        }
    }
    Ok(())
}
