//! Merge stock and extension descriptors before selecting any component.
macro_rules! output {
    ($($arg:tt)*) => { print!("{}",crate::console_text(&format!("{}\n",format_args!($($arg)*)))) };
}
use super::{CLOUD, Component, REPORTS, Result, discover};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashSet};
use std::process::Command;

#[derive(Deserialize)]
struct Descriptor {
    name: String,
    provider: String,
    source: String,
    stock: bool,
    doc: Option<String>,
}

#[derive(Deserialize, Default)]
struct Snapshot {
    rows: Vec<Descriptor>,
    errors: Vec<String>,
}

fn builtins(kind: &str) -> Vec<Descriptor> {
    let mut entries = Vec::new();
    let mut add = |provider: &str, name: &str| {
        entries.push(Descriptor {
            name: name.into(),
            provider: provider.into(),
            stock: true,
            doc: None,
            source: if kind != "task" {
                "stock"
            } else if provider.is_empty() {
                "universal"
            } else {
                provider
            }
            .into(),
        })
    };
    match kind {
        "task" => {
            add("", "noop");
            add("", "noop_fail");
            for task in anvil_task_contract::aws_tasks() {
                add("aws", task);
            }
            for &(provider, tasks) in CLOUD {
                for name in tasks {
                    add(provider, name);
                }
            }
        }
        "processor" => {
            for name in REPORTS {
                add("", name)
            }
        }
        _ => {
            add("", "aws");
            for &(name, _) in CLOUD {
                add("", name);
            }
        }
    }
    entries
}

fn validate_component(component: &Component) -> Result<()> {
    let exe = component.executable()?;
    if component.kind == "task" {
        let worker = anvil_task_contract::worker::TaskWorker::start(
            exe.to_str().ok_or("invalid worker path")?,
            &[],
            &component.name,
        )
        .map_err(|error| error.to_string())?;
        worker.finish().map_err(|error| error.to_string())?;
    }
    Ok(())
}

pub(crate) fn catalog(args: &Value, validate: bool, bridge: Option<&Command>) -> Result<bool> {
    let all = discover()?;
    let mut selectors = BTreeMap::new();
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
        selectors.insert(kind, names);
    }
    let detail = args["detail"] == true;
    let mut python: BTreeMap<String, Snapshot> = if let Some(bridge) = bridge {
        let mut command = Command::new(bridge.get_program());
        command
            .args(["-P", "-m", "anvil._catalog_worker"])
            .env_remove("ANVIL_CLI_NATIVE");
        let (ok, reply) = super::runtime::exchange(
            &mut command,
            &json!({"selectors":selectors,"validate":validate,"detail":detail, "native_providers":builtins("provider").into_iter().map(|definition|definition.name).collect::<Vec<_>>()}),
            None,
            0,
            false,
        )?;
        if !ok {
            return Err("Python component discovery failed".into());
        }
        serde_json::from_value(reply)?
    } else {
        BTreeMap::new()
    };
    let mut success = true;
    for (kind, label) in [
        ("task", "Tasks"),
        ("processor", "Processors"),
        ("provider", "Providers"),
    ] {
        let Some(names) = selectors.get(kind) else {
            continue;
        };
        let Snapshot {
            mut rows,
            mut errors,
        } = python.remove(kind).unwrap_or_default();
        for builtin in builtins(kind) {
            if !rows.iter().any(|definition| {
                definition.stock
                    && definition.provider == builtin.provider
                    && definition.name == builtin.name
            }) {
                rows.push(builtin);
            }
        }
        for item in all.iter().filter(|component| component.kind == kind) {
            let provider = if kind == "task" {
                item.provider.as_str()
            } else {
                ""
            };
            let selected = names.is_empty() || names.contains(&item.name);
            if selected
                && rows.iter().any(|definition| {
                    definition.name == item.name
                        && (definition.provider == provider
                            || definition.provider.is_empty()
                            || provider.is_empty())
                })
            {
                errors.push(format!("duplicate {kind} {:?} for {provider}", item.name));
                continue;
            }
            if validate
                && selected
                && let Err(error) = validate_component(item)
            {
                errors.push(format!("{}: {error}", item.name));
            }
            rows.push(Descriptor {
                name: item.name.clone(),
                provider: provider.into(),
                source: format!(
                    "{} (Rust)",
                    if item.provider.is_empty() {
                        "universal"
                    } else {
                        &item.provider
                    }
                ),
                stock: false,
                doc: Some(item.path.display().to_string()),
            });
        }
        rows.sort_by(|left, right| (&left.source, &left.name).cmp(&(&right.source, &right.name)));
        let available: HashSet<_> = rows.iter().map(|definition| &definition.name).collect();
        for name in names {
            if !available.contains(name) {
                errors.push(format!("Unknown {kind}: {name}"));
            }
        }
        let selected: Vec<_> = rows
            .iter()
            .filter(|definition| names.is_empty() || names.contains(&definition.name))
            .collect();
        if validate {
            success &= errors.is_empty();
            if args["quiet"] != true {
                let status = if errors.is_empty() { "[OK]" } else { "[ERROR]" };
                output!("{status:<8} {label}");
                for error in errors {
                    output!("           - {error}");
                }
            }
        } else if !errors.is_empty() {
            return Err(errors.join("\n").into());
        } else if detail {
            let [row] = selected.as_slice() else {
                return Err(format!("Ambiguous {kind} selection").into());
            };
            output!(
                "{} ({})\n\n{}",
                row.name,
                row.source,
                row.doc.as_deref().unwrap_or("Built-in Rust component.")
            );
        } else {
            output!("Available {kind}s:");
            let mut last = None;
            for row in selected {
                if last != Some(&row.source) {
                    if last.is_some() {
                        output!("");
                    }
                    output!("{}:", row.source);
                    last = Some(&row.source);
                }
                output!("  - {}", row.name);
            }
        }
    }
    Ok(success)
}
