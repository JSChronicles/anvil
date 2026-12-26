//! Merge stock and extension descriptors before selecting any component.
macro_rules! output {
    ($($arg:tt)*) => { print!("{}",crate::console_text(&format!("{}\n",format_args!($($arg)*)))) };
}
use super::{Component, REPORTS, Result, discover};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashSet};
use std::process::Command;

const CLOUD: &[(&str, &[&str])] = &[
    (
        "cloudflare",
        &[
            "list_zone",
            "list_account_member",
            "list_dns_record",
            "remove_account_member",
            "list_account_waf_ruleset",
            "list_zone_waf_ruleset",
        ],
    ),
    (
        "github",
        &[
            "list_member",
            "list_team",
            "list_team_member",
            "audit_repo_security_settings",
            "audit_branch_protection",
            "audit_rulesets",
            "list_code_scanning_alert",
            "list_dependabot_alert",
            "list_secret_scanning_alert",
            "remove_member",
            "remove_team",
            "remove_team_member",
            "search_code",
        ],
    ),
    (
        "pagerduty",
        &[
            "list_user",
            "list_team",
            "list_service",
            "list_escalation_policy",
            "remove_user",
        ],
    ),
    (
        "jfrogartifactory",
        &[
            "list_artifact",
            "list_build",
            "list_permission",
            "list_repository",
        ],
    ),
    ("gcp", &["get_project_info"]),
    (
        "gitlab",
        &[
            "audit_branch_protection",
            "audit_repo_security_settings",
            "audit_rulesets",
            "list_code_scanning_alert",
            "list_dependabot_alert",
            "list_member",
            "list_secret_scanning_alert",
            "remove_member",
            "search_code",
        ],
    ),
    (
        "datadog",
        &[
            "list_user",
            "list_monitor",
            "list_dashboard",
            "disable_user",
        ],
    ),
    (
        "azure",
        &[
            "count_resource_groups",
            "list_waf_policy",
            "list_waf_frontdoor_resource",
            "list_waf_application_gateway_resource",
            "list_waf_web_resource",
            "list_waf_container_resource",
            "list_waf_network_resource",
        ],
    ),
];

pub(super) fn providers() -> impl Iterator<Item = &'static str> {
    std::iter::once("aws").chain(CLOUD.iter().map(|&(provider, _)| provider))
}

pub(super) fn tasks() -> impl Iterator<Item = (&'static str, &'static str)> {
    [("", "noop"), ("", "noop_fail")]
        .into_iter()
        .chain(anvil_task_contract::aws_tasks().map(|name| ("aws", name)))
        .chain(
            CLOUD
                .iter()
                .flat_map(|&(provider, names)| names.iter().map(move |&name| (provider, name))),
        )
}

#[derive(Deserialize)]
struct Descriptor {
    name: String,
    provider: String,
    source: String,
    stock: bool,
    doc: Option<String>,
    #[serde(skip)]
    native: bool,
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
            native: true,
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
            for (provider, name) in tasks() {
                add(provider, name);
            }
        }
        "processor" => {
            for name in REPORTS {
                add("", name)
            }
        }
        _ => {
            for name in providers() {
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

fn python_catalog(bridge: Option<&Command>, request: &Value) -> Result<BTreeMap<String, Snapshot>> {
    if let Some(bridge) = bridge {
        let mut command = Command::new(bridge.get_program());
        command
            .args(["-P", "-m", "anvil._catalog_worker"])
            .env_remove("ANVIL_CLI_NATIVE");
        return read_catalog(&mut command, request);
    }
    // A full inventory must include installed plugins even for a stock name.
    // Probe and serve the request in the same interpreter when available.
    for path in crate::python::candidates() {
        let mut command = Command::new(&path);
        command
            .args(["-P", "-c", crate::python::CATALOG])
            .env_remove("ANVIL_CLI_NATIVE");
        match read_catalog(&mut command, request) {
            Ok(rows) if rows.is_empty() => continue,
            // Older interpreters may reject -P before running the probe.
            Err(_) if !crate::python::available(&path) => continue,
            result => return result,
        }
    }
    Ok(BTreeMap::new())
}

fn read_catalog(command: &mut Command, request: &Value) -> Result<BTreeMap<String, Snapshot>> {
    let (ok, reply) = super::runtime::exchange(command, request, None, 0, false)?;
    if !ok {
        return Err("Python component discovery failed".into());
    }
    Ok(serde_json::from_value(reply)?)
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
    let request = json!({
        "selectors": selectors, "validate": validate, "detail": detail,
        "native_providers": providers().collect::<Vec<_>>(),
    });
    let mut python = python_catalog(bridge, &request)?;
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
            if let Some(row) = rows.iter_mut().find(|definition| {
                definition.stock
                    && definition.provider == builtin.provider
                    && definition.name == builtin.name
            }) {
                row.native = true;
            } else {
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
                native: true,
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
            output!("{} ({})", row.name, row.source);
            if args["log_level"] == "DEBUG" {
                output!(
                    "Native execution: {}",
                    if row.native { "yes" } else { "no" }
                );
            }
            output!(
                "\n{}",
                row.doc.as_deref().unwrap_or(if row.native {
                    "Built-in Rust component."
                } else {
                    "Python component."
                })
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
