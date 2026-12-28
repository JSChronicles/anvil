//! Discover by convention. No source or executable is run during inventory.
use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::{env, io};

use serde::Serialize;
use serde_json::Value;

use crate::standalone::{BRIDGE, Result};

mod audit;
mod aws_reports;
mod build;
mod dependencies;
mod html;
mod runtime;
mod sarif;
type Render =
    fn(&mut std::io::BufWriter<fs::File>, Vec<Value>, &Value, &Value, &Path) -> Result<()>;
include!(concat!(env!("OUT_DIR"), "/processors.rs"));

pub fn has_processor(name: &str) -> bool {
    PROCESSORS.iter().any(|(key, _, _)| *key == name)
}
pub use runtime::{process_existing, run_all};

#[derive(Clone, Debug, Serialize)]
pub struct Component {
    pub kind: &'static str,
    pub provider: String,
    pub name: String,
    pub path: PathBuf,
    pub source: bool,
    #[serde(skip)]
    root: PathBuf,
}

impl Component {
    pub fn executable(&self) -> Result<PathBuf> {
        if self.source {
            build::compile(&self.path, &self.root, self.kind, &self.name)
        } else {
            Ok(self.path.clone())
        }
    }
}

fn entries(dir: &Path) -> Result<Vec<fs::DirEntry>> {
    if !dir.try_exists()? || dir.symlink_metadata()?.is_symlink() {
        return Ok(vec![]);
    }
    Ok(fs::read_dir(dir)?.collect::<io::Result<_>>()?)
}

fn valid(name: &str) -> bool {
    !name.is_empty()
        && !name.starts_with(['_', '-'])
        && name
            .bytes()
            .all(|character| character.is_ascii_alphanumeric() || matches!(character, b'_' | b'-'))
}

fn scan(root: &Path, dev: bool, components: &mut Vec<Component>) -> Result<()> {
    let mut folder = |dir: &Path, kind, provider: &str| -> Result<()> {
        for entry in entries(dir)? {
            if !entry.file_type()?.is_file() {
                continue;
            }
            let path = entry.path();
            let extension = path
                .extension()
                .and_then(|extension| extension.to_str())
                .unwrap_or("");
            let source = extension == "rs";
            if source {
                if !dev {
                    continue;
                }
            } else if extension != env::consts::EXE_EXTENSION {
                continue;
            }
            #[cfg(unix)]
            if !source {
                use std::os::unix::fs::PermissionsExt;
                if entry.metadata()?.permissions().mode() & 0o111 == 0 {
                    continue;
                }
            }
            let Some(stem) = path
                .file_stem()
                .and_then(|file_name| file_name.to_str())
                .filter(|name| valid(name))
            else {
                continue;
            };
            let name = if kind == "provider" {
                if stem != "provider" {
                    continue;
                }
                provider
            } else {
                stem
            };
            components.push(Component {
                kind,
                provider: provider.into(),
                name: name.into(),
                path,
                source,
                root: root.into(),
            });
        }
        Ok(())
    };
    folder(&root.join("processors"), "processor", "")?;
    let providers = root.join("providers");
    for entry in entries(&providers)? {
        if !entry.file_type()?.is_dir() {
            continue;
        }
        let Some(provider) = entry
            .file_name()
            .to_str()
            .filter(|name| valid(name))
            .map(str::to_owned)
        else {
            continue;
        };
        if provider == "tasks" {
            folder(&entry.path(), "task", "")?;
        } else {
            folder(&entry.path(), "provider", &provider)?;
            folder(&entry.path().join("tasks"), "task", &provider)?;
        }
    }
    Ok(())
}

pub fn discover() -> Result<Vec<Component>> {
    let mut found = Vec::new();
    let exe = env::current_exe()?.canonicalize()?;
    // Only a binary in its own Cargo checkout implicitly trusts its source tree.
    let checkout = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..");
    let local = exe.parent().is_some_and(|dir| {
        ["release", "debug"].iter().any(|profile| {
            checkout
                .join("rust/target")
                .join(profile)
                .canonicalize()
                .is_ok_and(|path| path == dir)
        })
    });
    let dev = match env::var_os("ANVIL_DEV_ROOT") {
        Some(dir) if dir.is_empty() => None,
        Some(dir) => Some(PathBuf::from(dir)),
        None if local && env::var_os("ANVIL_COMPONENT_ROOT").is_none() => {
            Some(checkout.join("src/anvil"))
        }
        None => None,
    };
    if let Some(dir) = dev {
        scan(&std::path::absolute(dir)?, true, &mut found)?;
    }
    if let Some(dir) = env::var_os("ANVIL_COMPONENT_ROOT").filter(|dir| !dir.is_empty()) {
        scan(&std::path::absolute(dir)?, false, &mut found)?;
    }
    found.sort_by(|left, right| {
        (&left.kind, &left.provider, &left.name, &left.path).cmp(&(
            &right.kind,
            &right.provider,
            &right.name,
            &right.path,
        ))
    });
    found.dedup_by(|left, right| left.path == right.path);
    Ok(found)
}

pub fn find<'a>(
    components: &'a [Component],
    kind: &str,
    provider: &str,
    name: &str,
) -> Result<Option<&'a Component>> {
    let mut matches = components.iter().filter(|component| {
        component.kind == kind
            && component.name == name
            && (component.provider == provider || component.provider.is_empty())
    });
    let first = matches.next();
    if matches.next().is_some() {
        return Err(format!("ambiguous {kind} {name:?} for {provider}").into());
    }
    Ok(first)
}

/// Export the same folder layout with only executables, without overwriting an installation.
pub fn export(directory: &Path) -> Result<()> {
    let entries = discover()?;
    if entries.is_empty() {
        return Err("no folder components found".into());
    }
    if directory.try_exists()? {
        return Err(format!("output directory {} already exists", directory.display()).into());
    }
    let mut outputs = BTreeMap::new();
    for entry in entries {
        let dest = directory
            .join(entry.path.strip_prefix(&entry.root)?)
            .with_extension(env::consts::EXE_EXTENSION);
        if outputs.contains_key(&dest) {
            return Err(format!("duplicate output {}", dest.display()).into());
        }
        outputs.insert(dest, entry.executable()?);
    }
    if let Some(parent) = directory.parent() {
        fs::create_dir_all(parent)?;
    }
    fs::create_dir(directory)?;
    for (dest, source) in outputs {
        fs::create_dir_all(dest.parent().ok_or("missing output directory")?)?;
        fs::copy(source, &dest)?;
        println!("{}", dest.display());
    }
    Ok(())
}

pub fn diagnostics() -> Result<()> {
    let engine = runtime::engine_path()?;
    println!("[OK] Rust CLI {}", env!("ANVIL_PROJECT_VERSION"));
    println!(
        "[{}] Native engine {}",
        if engine.is_file() { "OK" } else { "WARN" },
        engine.display()
    );
    println!(
        "[OK] Native providers {}",
        inventory::providers().collect::<Vec<_>>().join(", ")
    );
    println!("[WARN] Optional Python runtime with Anvil unavailable");
    let results = Path::new("results");
    if results.is_dir() {
        println!("[OK] Results directory");
    } else if results.exists() {
        println!("[WARN] Results path is not a directory");
    } else {
        println!("[WARN] Results directory not created yet");
    }
    Ok(())
}

mod inventory;
pub(crate) use inventory::catalog;

#[derive(Default)]
pub struct Programs {
    // Classify only executables we compiled from trusted Rust sources.
    pub(crate) compiled: HashSet<PathBuf>,
    pub(crate) components: Vec<Component>,
    pub python: Option<std::ffi::OsString>,
    pub python_path: Option<std::ffi::OsString>,
    pub dependency_seconds: f64,
    pub adapters: HashSet<usize>,
    pub aws_scopes: BTreeMap<String, String>,
    pub providers: BTreeMap<String, PathBuf>,
    pub tasks: BTreeMap<String, BTreeMap<String, PathBuf>>,
    pub processors: BTreeMap<String, PathBuf>,
}

/// Resolve a complete config against one inventory before compiling or starting workers.
pub struct Plan<'a> {
    components: Vec<(&'a str, &'a Component)>,
    adapters: HashSet<usize>,
    aws: std::collections::BTreeSet<&'a str>,
    missing: Option<String>,
}

impl<'a> Plan<'a> {
    pub fn resolve(config: &'a Value, all: &'a [Component], needs_auth: bool) -> Result<Self> {
        let mut components = Vec::new();
        let mut missing = None;
        let mut aws = std::collections::BTreeSet::new();
        let mut adapters = HashSet::new();
        for (index, target) in config["targets"]
            .as_array()
            .ok_or("missing targets")?
            .iter()
            .enumerate()
        {
            let provider = target["provider"]["name"]
                .as_str()
                .ok_or("missing provider")?;
            if needs_auth
                && let Some((_, profile)) = crate::profiles::profile(provider)
                && let Some(reason) = (profile.python_auth)(&target["provider"]["options"])
            {
                adapters.insert(index);
                missing.get_or_insert_with(|| reason.to_owned());
            }
            if provider == "aws" {
                if !matches!(
                    target["provider"]["mode"].as_str(),
                    Some("accounts" | "organization")
                ) {
                    return Err("unsupported AWS mode".into());
                }
                if find(all, "provider", "aws", "aws")?.is_some() {
                    return Err("cannot replace built-in aws provider".into());
                }
            } else if inventory::providers().any(|name| name == provider) {
                if find(all, "provider", provider, provider)?.is_some() {
                    return Err(format!("cannot replace built-in {provider} provider").into());
                }
            } else if let Some(component) = find(all, "provider", provider, provider)? {
                components.push((provider, component));
            } else {
                adapters.insert(index);
                missing.get_or_insert_with(|| format!("unknown native provider {provider:?}"));
            }
            let tasks = target["tasks"]
                .as_array()
                .map(Vec::as_slice)
                .unwrap_or_default();
            for task in tasks {
                let name = task["name"].as_str().ok_or("missing task name")?;
                let component = find(all, "task", provider, name)?;
                if inventory::tasks()
                    .any(|(owner, task)| (owner.is_empty() || owner == provider) && task == name)
                {
                    if component.is_some() {
                        return Err(format!("cannot replace standard task {name}").into());
                    }
                } else if let Some(component) = component {
                    components.push((provider, component));
                } else {
                    if provider == "aws" {
                        aws.insert(name);
                    } else {
                        adapters.insert(index);
                    }
                    missing.get_or_insert_with(|| {
                        format!("unknown native task {name:?} for {provider}")
                    });
                }
            }
            for spec in target["post_run"].as_array().into_iter().flatten() {
                let name = spec["processor"].as_str().ok_or("missing processor")?;
                if let Some(component) = find(all, "processor", "", name)? {
                    if has_processor(name) {
                        return Err(format!("cannot replace standard {name} processor").into());
                    }
                    components.push(("", component));
                }
            }
        }
        Ok(Self {
            components,
            adapters,
            aws,
            missing,
        })
    }
}

impl Programs {
    pub fn prepare(config: &Value, components: Vec<(&str, &Component)>) -> Result<Self> {
        let mut programs = Self::default();
        for target in config["targets"].as_array().ok_or("missing targets")? {
            let provider = target["provider"]["name"]
                .as_str()
                .ok_or("missing provider")?;
            programs.tasks.entry(provider.to_owned()).or_default();
        }
        for (provider, component) in components {
            let map = match component.kind {
                "provider" => &mut programs.providers,
                "processor" => &mut programs.processors,
                "task" => programs.tasks.entry(provider.to_owned()).or_default(),
                _ => return Err("unknown component kind".into()),
            };
            if !map.contains_key(&component.name) {
                let program = component.executable()?;
                if component.source {
                    programs.compiled.insert(program.clone());
                }
                // A universal component can be selected by several providers.
                if !programs.components.iter().any(|c| c.path == program) {
                    programs.components.push(Component {
                        path: program.clone(),
                        ..component.clone()
                    });
                }
                map.insert(component.name.clone(), program);
            }
        }
        Ok(programs)
    }
}

/// Pass selected executables to the Python scheduler in the existing command
/// handoff. Never compile unrelated files or ask Python to rescan a trusted root.
pub fn prepare_python(command: &mut std::process::Command, args: &Value) -> Result<()> {
    command.env_remove("ANVIL_CLI_COMPONENTS");
    command.env("ANVIL_CLI_TASKS", serde_json::to_string(inventory::TASKS)?);
    let Some(paths) = args["config_file"].as_array() else {
        return Ok(());
    };
    let all = discover()?;
    if all.is_empty() {
        return Ok(());
    }
    let mut selected = BTreeMap::new();
    for path in paths {
        let config =
            crate::standalone::load(Path::new(path.as_str().ok_or("invalid config path")?))?;
        for (_, component) in Plan::resolve(&config, &all, false)?.components {
            selected.insert(component.path.clone(), component.clone());
        }
    }
    let prepared = selected
        .into_values()
        .map(|component| {
            Ok(Component {
                path: component.executable()?,
                ..component.clone()
            })
        })
        .collect::<Result<Vec<_>>>()?;
    command.env("ANVIL_CLI_COMPONENTS", serde_json::to_string(&prepared)?);
    Ok(())
}
