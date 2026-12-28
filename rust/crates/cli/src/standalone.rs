use crate::extensions::{self, run_all};
use std::collections::HashSet;
use std::error::Error;
use std::fs;
use std::path::{Path, PathBuf};

use indexmap::IndexMap;
use serde_json::{Value, json};

use crate::{arguments, render, rerun, results, schema};

pub(crate) type Result<T> = std::result::Result<T, Box<dyn Error>>;
pub(crate) const BRIDGE: &str = "set ANVIL_PYTHON to a Python interpreter with Anvil installed";

/// Commands needing the full Python catalog bypass native workflow planning.
pub fn can_plan(handler: arguments::Command, args: &Value) -> bool {
    match handler {
        arguments::Command::Run => args["auto_engine"] == true || args["engine"] == "rust",
        arguments::Command::Validate => {
            args["config_file"].is_array()
                || ["tasks", "providers", "processors"]
                    .iter()
                    .any(|key| !args[*key].is_null())
        }
        arguments::Command::Results => {
            args["processor"].is_null()
                || args["processor"].as_str().is_some_and(|name| {
                    extensions::has_processor(name)
                        || extensions::discover().is_ok_and(|items| {
                            items
                                .iter()
                                .any(|item| item.kind == "processor" && item.name == name)
                        })
                })
        }
        arguments::Command::Cache => false,
        arguments::Command::List => true,
    }
}

pub(crate) fn execute(
    handler: arguments::Command,
    args: Value,
    bridge: Option<&mut std::process::Command>,
) -> Result<bool> {
    use arguments::Command::*;
    match handler {
        Cache => Err(format!("for the Python provider cache, {BRIDGE}").into()),
        List => extensions::catalog(&args, false, bridge.as_deref()),
        Results => query(&args, bridge),
        Validate | Run => {
            if args["engine"] == "python" && args["auto_engine"] != true {
                return Err(
                    format!("for Python execution or component validation, {BRIDGE}").into(),
                );
            }
            if handler == Validate
                && ["providers", "tasks", "processors"]
                    .iter()
                    .any(|key| !args[*key].is_null())
            {
                if !extensions::catalog(&args, true, bridge.as_deref())? {
                    return Ok(false);
                }
                if args["config_file"].is_null() {
                    return Ok(true);
                }
            }
            if args["config_file"].is_null() {
                if handler == Validate {
                    if args["quiet"] != true {
                        extensions::diagnostics()?;
                    }
                    let mut selection = args.clone();
                    for key in ["tasks", "providers", "processors"] {
                        selection[key] = json!([]);
                    }
                    return extensions::catalog(&selection, true, bridge.as_deref());
                }
                return Err(format!("provide --config-file or {BRIDGE}").into());
            }
            let paths: Vec<PathBuf> = serde_json::from_value(args["config_file"].clone())?;
            let mut jobs = Vec::new();
            for path in paths {
                let config = load(&path)?;
                jobs.push((path, config));
            }
            run_all(jobs, &args, bridge)
        }
    }
}

pub(crate) fn load(path: &Path) -> Result<Value> {
    let input = fs::read_to_string(path).map_err(|error| format!("{}: {error}", path.display()))?;
    let mut config: Value = serde_saphyr::from_str(&input)
        .map_err(|error| format!("{}: invalid YAML: {error}", path.display()))?;
    schema::embedded(&config).map_err(|error| format!("{} {error}", path.display()))?;
    let mut names = HashSet::new();
    for target in config["targets"].as_array_mut().ok_or("missing targets")? {
        if target.get("tasks").is_none() {
            target["tasks"] = json!([{"name":"noop"}]);
        }
        let name = target["name"].as_str().ok_or("missing target name")?;
        if name.trim().is_empty() || !names.insert(name) {
            return Err(format!("expected unique nonempty target name, got {name:?}").into());
        }
    }
    Ok(config)
}

fn discover(directory: &Path, paths: &mut Vec<PathBuf>) -> Result<()> {
    for entry in fs::read_dir(directory)? {
        let entry = entry?;
        let kind = entry.file_type()?;
        if kind.is_dir() {
            discover(&entry.path(), paths)?;
        } else if kind.is_file() && entry.file_name() == "results.jsonl" {
            paths.push(entry.path());
        }
    }
    Ok(())
}

fn query(args: &Value, bridge: Option<&mut std::process::Command>) -> Result<bool> {
    if !args["processor"].is_null() {
        return extensions::process_existing(args).map(|_| true);
    }
    let paths = if args["results_file"].is_null() {
        let mut paths = Vec::new();
        let root = Path::new("results");
        if root.try_exists()? {
            discover(root, &mut paths)?;
        }
        paths.sort();
        paths
    } else {
        serde_json::from_value(args["results_file"].clone())?
    };
    let retry = args["rerun"] == true;
    let request = json!({
        "paths": paths, "record_type": args["type"], "target": args["target"],
        "status": args["status"].as_str().map(|status| status.trim().to_lowercase()),
        "region": args["region"], "entity": args["entity"], "task": args["task"],
        "limit": args["limit"].as_str().and_then(|limit| limit.parse::<usize>().ok()),
        "failures_only": retry,
    });
    let mut output = Vec::new();
    results::scan(serde_json::from_value(request)?, &mut output)?;
    let rows = std::str::from_utf8(&output)?;
    if retry {
        return rerun_failures(rows, args, bridge);
    }
    let rendered = render::standalone(rows, args)?;
    if !rendered.is_empty() || args["jsonl"] != true {
        print!("{}", crate::console_text(&format!("{rendered}\n")));
    }
    Ok(true)
}

fn rerun_failures(
    rows: &str,
    args: &Value,
    bridge: Option<&mut std::process::Command>,
) -> Result<bool> {
    let mut groups: IndexMap<PathBuf, Vec<Value>> = IndexMap::new();
    for line in rows.lines() {
        let record: Value = serde_json::from_str(line)?;
        if record["recovery_state"] == "unconfirmed"
            && record["dry_run"] != true
            && args["dry_run"] != true
        {
            return Err("Interrupted work may have changed resources. Review the affected entities and use --rerun --dry-run to preview them.".into());
        }
        if !record["engine"].is_null()
            && !matches!(record["engine"].as_str(), Some("rust" | "python"))
        {
            return Err("unsupported failure engine".into());
        }
        let path = record["config_file_resolved"]
            .as_str()
            .filter(|value| !value.is_empty())
            .or_else(|| {
                record["config_file"]
                    .as_str()
                    .filter(|value| !value.is_empty())
            })
            .ok_or("failure lacks a configuration path")?;
        groups
            .entry(Path::new(path).canonicalize()?)
            .or_default()
            .push(record);
    }
    let mut jobs = Vec::new();
    for (path, mut failures) in groups {
        let mut config = load(&path)?;
        let targets = config["targets"].as_array().ok_or("missing targets")?;
        let mut engines = std::collections::HashMap::new();
        for failure in &mut failures {
            let name = failure["target"].as_str().ok_or("failure lacks target")?;
            let target = targets
                .iter()
                .find(|target| target["name"] == name)
                .ok_or_else(|| format!("unknown failure target {name}"))?;
            let rust = failure["engine"] == "rust";
            if engines
                .insert(name.to_owned(), rust)
                .is_some_and(|prior| prior != rust)
            {
                return Err(format!(
                    "Conflicting failure engines for {name}. Select one run with --results-file"
                )
                .into());
            }
            if failure["provider"].is_string() && failure["provider"] != target["provider"]["name"]
            {
                return Err(format!("provider changed for {name}").into());
            }
            if failure["entity_type"] != "configured_target"
                && failure["entity_id"].as_str().is_none_or(str::is_empty)
            {
                return Err("failure lacks an entity ID".into());
            }
            if failure["record_type"] == "task" {
                let mut candidates = target["tasks"]
                    .as_array()
                    .ok_or("missing tasks")?
                    .iter()
                    .filter(|task| {
                        let id = task["id"].as_str().or_else(|| task["name"].as_str());
                        if failure["task_id"].is_string() {
                            id == failure["task_id"].as_str()
                        } else {
                            task["name"] == failure["task_name"]
                        }
                    });
                let task = candidates
                    .next()
                    .ok_or("failed task is missing from the current config")?;
                if candidates.next().is_some()
                    || (failure["task_name"].is_string() && task["name"] != failure["task_name"])
                {
                    return Err("failed task changed or is ambiguous".into());
                }
                failure["task_id"] = json!(task["id"].as_str().or_else(|| task["name"].as_str()));
            }
            if !failure["dry_run"].is_boolean() {
                failure["dry_run"] = json!(true);
            }
        }
        let mut descriptors = Vec::new();
        for target in targets {
            let tasks: Vec<_> = target["tasks"].as_array().ok_or("missing tasks")?.iter().map(|task| json!({
                "id": task["id"].as_str().or_else(|| task["name"].as_str()),
                "depends_on": task["depends_on"].as_array().cloned().unwrap_or_default(), "usable": true
            })).collect();
            descriptors
                .push(json!({"name":target["name"], "regions":target["regions"], "tasks":tasks}));
        }
        let request =
            serde_json::from_value(json!({"targets": descriptors, "failures": failures}))?;
        let mut selected = Vec::new();
        for scope in rerun::plan(&request)? {
            let mut target = targets[scope.target_index].clone();
            target
                .as_object_mut()
                .ok_or("invalid target")?
                .remove("post_run");
            if let Some(id) = scope.entity_id
                && !matches!(
                    target["provider"]["name"].as_str(),
                    Some("datadog" | "pagerduty" | "jfrogartifactory")
                )
            {
                target
                    .as_object_mut()
                    .ok_or("invalid target")?
                    .remove("exclude");
                // Organization discovery may have expanded into individual repositories.
                if target["provider"]["name"] == "github" && id.contains('/') {
                    target["provider"]["mode"] = json!("repositories");
                }
                target["include"] = json!([id]);
            }
            if let Some(regions) = scope.regions {
                target["regions"] = json!(regions);
            }
            if let Some(indices) = scope.task_indices {
                target["tasks"] = Value::Array(
                    indices
                        .iter()
                        .map(|task_index| target["tasks"][*task_index].clone())
                        .collect(),
                );
            }
            if scope.dry_run {
                target["dry_run"] = json!(true);
            }
            if target["provider"]["name"] == "pagerduty"
                && args["dry_run"] != true
                && target["dry_run"] != true
                && target["tasks"]
                    .as_array()
                    .is_some_and(|tasks| tasks.iter().any(|task| task["name"] == "remove_user"))
            {
                return Err("PagerDuty removals may have partially succeeded. Preview with --rerun --dry-run and review remaining users before a new run.".into());
            }
            selected.push(target);
        }
        if selected.is_empty() {
            return Err(format!("no matching targets in {}", path.display()).into());
        }
        config["targets"] = Value::Array(selected);
        jobs.push((path, config));
    }
    if jobs.is_empty() {
        println!("No matching failures to rerun.");
    }
    run_all(jobs, args, bridge)
}
