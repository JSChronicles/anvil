//! Discover by convention. No source or executable is run during inventory.
use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::{env, io};

use serde::Serialize;
use serde_json::Value;

use crate::standalone::{BRIDGE, Result};

mod aws_reports;
mod build;
mod html;
mod runtime;
mod sarif;
pub const REPORTS: &[&str] = &[
    "html_report",
    "inactive_account_html_report",
    "non_org_cloudtrail_html_report",
    "sarif_report",
];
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
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-'))
}

fn scan(root: &Path, dev: bool, components: &mut Vec<Component>) -> Result<()> {
    let mut folder = |dir: &Path, kind, provider: &str| -> Result<()> {
        for entry in entries(dir)? {
            if !entry.file_type()?.is_file() {
                continue;
            }
            let path = entry.path();
            let extension = path.extension().and_then(|v| v.to_str()).unwrap_or("");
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
                .and_then(|v| v.to_str())
                .filter(|v| valid(v))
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
            .filter(|v| valid(v))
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
    found.sort_by(|a, b| {
        (&a.kind, &a.provider, &a.name, &a.path).cmp(&(&b.kind, &b.provider, &b.name, &b.path))
    });
    found.dedup_by(|a, b| a.path == b.path);
    Ok(found)
}

pub fn find<'a>(
    components: &'a [Component],
    kind: &str,
    provider: &str,
    name: &str,
) -> Result<Option<&'a Component>> {
    let mut matches = components.iter().filter(|c| {
        c.kind == kind && c.name == name && (c.provider == provider || c.provider.is_empty())
    });
    let first = matches.next();
    if matches.next().is_some() {
        return Err(format!("ambiguous {kind} {name:?} for {provider}").into());
    }
    Ok(first)
}

pub fn operation(prepare: bool) -> Result<()> {
    let entries = discover()?;
    if prepare {
        let request: Value = serde_json::from_reader(io::stdin().lock())?;
        let item = entries
            .iter()
            .find(|c| {
                request["path"]
                    .as_str()
                    .is_some_and(|v| c.path == Path::new(v))
            })
            .ok_or("component is no longer installed")?;
        serde_json::to_writer(io::stdout().lock(), &item.executable()?)?;
    } else {
        serde_json::to_writer(io::stdout().lock(), &entries)?;
    }
    Ok(())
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

const CLOUD: &[(&str, &[&str])] = &[
    ("gcp", &["get_project_info"]),
    (
        "datadog",
        &[
            "list_user",
            "list_monitor",
            "list_dashboard",
            "disable_user",
        ],
    ),
    ("azure", &["count_resource_groups"]),
];

pub fn catalog(args: &Value, validate: bool) -> Result<()> {
    let all = discover()?;
    for kind in ["task", "processor", "provider"] {
        let selector = &args[format!("{kind}s")];
        if selector.is_null() || selector == false {
            continue;
        }
        let names: Vec<String> = if selector.is_array() {
            serde_json::from_value(selector.clone())?
        } else {
            vec![]
        };
        let mut selected = HashSet::new();
        if !validate {
            println!("Available {kind}s:");
        }
        let mut list = Vec::new();
        if kind == "processor" {
            list.extend(REPORTS.iter().map(|&name| ("", name, None)));
        }
        if kind == "provider" {
            list.push(("aws", "aws", None));
            for &(name, _) in CLOUD {
                list.push((name, name, None));
            }
        }
        if kind == "task" {
            list.push(("", "noop", None));
            list.push(("", "noop_fail", None));
            list.extend(anvil_task_contract::aws_tasks().map(|name| ("aws", name, None)));
            for &(provider, tasks) in CLOUD {
                for &task in tasks {
                    list.push((provider, task, None));
                }
            }
        }
        list.extend(
            all.iter()
                .filter(|c| c.kind == kind)
                .map(|c| (c.provider.as_str(), c.name.as_str(), Some(c))),
        );
        let mut previous = None;
        for (provider, name, component) in list {
            if !names.is_empty() && !names.iter().any(|n| n == name) {
                continue;
            }
            if !selected.insert((provider, name)) {
                return Err(format!("duplicate {kind} {name:?} for {provider}").into());
            }
            if validate {
                if let Some(c) = component {
                    let exe = c.executable()?;
                    if kind == "task" {
                        let worker = anvil_task_contract::worker::TaskWorker::start(
                            exe.to_str().ok_or("invalid worker path")?,
                            &[],
                            name,
                        )
                        .map_err(|e| e.to_string())?;
                        worker.finish().map_err(|e| e.to_string())?;
                    }
                }
            } else {
                let label = if kind == "task" {
                    if provider.is_empty() {
                        "universal"
                    } else {
                        provider
                    }
                } else {
                    "native"
                };
                if previous != Some(label) {
                    println!("{label}:");
                    previous = Some(label);
                }
                println!("  - {name}");
                if args["detail"] == true
                    && let Some(c) = component
                {
                    println!("    {}", c.path.display());
                }
            }
        }
        for name in &names {
            if !selected.iter().any(|(_, n)| n == name) {
                return Err(format!(
                    "unknown native {kind} {name:?}, {BRIDGE} for Python components"
                )
                .into());
            }
        }
        if validate && args["quiet"] != true {
            println!("Validated {} native {kind}(s)", selected.len());
        }
    }
    Ok(())
}

#[derive(Default)]
pub struct Programs {
    pub python: Option<std::ffi::OsString>,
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
    pub fn resolve(config: &'a Value, all: &'a [Component]) -> Result<Self> {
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
            } else if CLOUD.iter().any(|(name, _)| *name == provider) {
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
                if matches!(name, "noop" | "noop_fail")
                    || (provider == "aws" && anvil_task_contract::aws_tasks().any(|n| n == name))
                    || CLOUD
                        .iter()
                        .any(|(p, tasks)| *p == provider && tasks.contains(&name))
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
                    if REPORTS.contains(&name) {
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
                map.insert(component.name.clone(), component.executable()?);
            }
        }
        Ok(programs)
    }
}
