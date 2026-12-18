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
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(toml::Table::new()),
        Err(e) => {
            return Err(format!("could not read Anvil config {}: {e}", path.display()).into());
        }
    };
    // TOML parse errors can contain the input line, including unrelated secrets.
    let mut table = source
        .parse::<toml::Table>()
        .map_err(|_| format!("invalid TOML in Anvil config {}", path.display()))?;
    if path.file_name().is_some_and(|v| v == "pyproject.toml") {
        return Ok(table
            .remove("tool")
            .and_then(|mut tool| tool.as_table_mut()?.remove("anvil"))
            .and_then(|v| match v {
                toml::Value::Table(t) => Some(t),
                _ => None,
            })
            .unwrap_or_default());
    }
    Ok(table)
}

fn source() -> Result<(PathBuf, toml::Table)> {
    let home = || env::home_dir().ok_or("unable to locate home directory");
    let path = if let Some(path) = env::var_os("ANVIL_CONFIG").filter(|p| !p.is_empty()) {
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
    fn load() -> Result<Self> {
        let (path, document) = source()?;
        let mut entries = Map::new();
        if let Some(providers) = document.get("providers") {
            let providers = providers
                .as_table()
                .ok_or("Anvil config providers must be a table")?;
            if let Some(dd) = providers.get("datadog") {
                for (name, profile) in dd.as_table().ok_or("Datadog profiles must be a table")? {
                    let mut settings = Map::new();
                    for (key, value) in profile
                        .as_table()
                        .ok_or_else(|| format!("Datadog profile {name:?} must be a table"))?
                    {
                        if !OPTIONS.contains(&key.as_str()) {
                            return Err(format!(
                                "Datadog profile {name:?} has unsupported option {key:?}"
                            )
                            .into());
                        }
                        let value=value.as_str().map(str::trim).filter(|s|!s.is_empty()).ok_or_else(||format!("Datadog profile {name:?} option {key:?} must be a non-empty string"))?;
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
    let mut profiles = None;
    for (_, config) in jobs {
        for target in config["targets"].as_array_mut().ok_or("missing targets")? {
            if target["provider"]["name"] != "datadog" {
                continue;
            }
            let options = &mut target["provider"]["options"];
            if options.is_null() {
                *options = Value::Object(Map::new());
            }
            let options = options
                .as_object_mut()
                .ok_or("expected Datadog options mapping")?;
            let profile = options.remove("profile");
            let requested = profile
                .as_ref()
                .map(|v| {
                    v.as_str()
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                        .ok_or("provider.options.profile must be a non-empty string")
                })
                .transpose()?;
            if OPTIONS.iter().any(|key| options.contains_key(*key)) {
                if requested.is_some() {
                    return Err("datadog provider.options.profile cannot be combined with inline profile options".into());
                }
                continue;
            }
            if profiles.is_none() {
                profiles = Some(Profiles::load()?);
            }
            let catalog = profiles.as_ref().expect("loaded profiles");
            let name = requested.unwrap_or("default");
            if let Some(settings) = catalog.entries.get(name).and_then(Value::as_object) {
                options.extend(settings.clone());
            } else if requested.is_some() {
                return Err(format!(
                    "datadog profile {name:?} was not found in {}",
                    catalog.path.display()
                )
                .into());
            }
        }
    }
    Ok(())
}
