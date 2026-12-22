use std::collections::HashSet;
use std::error::Error;
use std::fs::{self, File};
use std::io::{self, BufWriter, Write};
use std::path::{Path, PathBuf};

use chrono::Utc;
use serde::ser::{SerializeMap, Serializer};
use serde_json::{Value, json};

pub(crate) fn write_run(
    config: &Path,
    mut payload: Value,
    programs: &crate::extensions::Programs,
    succeeded: bool,
    elapsed: Option<(f64, u64)>,
) -> Result<(PathBuf, Value), Box<dyn Error>> {
    let mut files = Vec::new();
    let resolved = path_text(&config.canonicalize()?);
    let parent = Path::new("results").join(config.file_stem().ok_or("config has no filename")?);
    fs::create_dir_all(&parent)?;
    let id = Utc::now().format("%Y-%m-%dT%H%M%SZ").to_string();
    let run = create_run(&parent, &id)?;
    fs::create_dir(run.join("targets"))?;
    let mut rows = BufWriter::new(File::create(run.join("results.jsonl"))?);
    let generated_at = payload["generated_at"].clone();

    let targets = match payload.get_mut("targets").and_then(Value::as_array_mut) {
        Some(items) => std::mem::take(items),
        None => vec![payload],
    };
    let target_count = targets.len();
    let mut auth = Vec::new();
    let mut summaries = Vec::new();
    let mut names = HashSet::new();
    let mut auth_failed = false;
    let mut counts = [0_u64; 5];
    let mut record_count = 0;
    let display_path = path_text(config);
    for mut target in targets {
        if let Some(check) = target
            .as_object_mut()
            .ok_or("invalid engine target")?
            .shift_remove("auth")
        {
            auth_failed |= check["status"] == "error";
            let auth_fields = [
                "target",
                "status",
                "source",
                "started_at",
                "ended_at",
                "duration_seconds",
                "message",
                "remediation",
            ];
            let mut report = project(&check, &auth_fields);
            let source = auth_source(check["profile"].as_str());
            if check.get("profile").is_some() {
                report["source"] = json!(source);
            }
            match check["service_code"].as_str() {
                Some("AccessDenied" | "AccessDeniedException") => {
                    report["message"] = json!("Access denied when calling AWS.");
                    report["remediation"] = json!("Verify IAM permissions.");
                }
                Some("ExpiredToken" | "ExpiredTokenException") => {
                    report["message"] = json!("AWS credentials have expired.");
                    if source == "sso"
                        && let Some(profile) = check["profile"].as_str()
                    {
                        report["remediation"] = json!(format!("aws sso login --profile {profile}"));
                    }
                }
                _ if check["service_message"].is_string() => {
                    report["message"] = check["service_message"].clone()
                }
                _ => {}
            }
            auth.push(report);
            if check["status"] == "error" {
                continue;
            }
        }
        // Prebuilt components may use any language. Only upgrade known source builds.
        let provider = target["provider"]
            .as_str()
            .ok_or("missing provider")?
            .to_owned();
        if target["provider_engine"] == "external"
            && programs
                .providers
                .get(&provider)
                .is_some_and(|component_path| programs.compiled.contains(component_path))
        {
            target["provider_engine"] = json!("rust");
        }
        if let Some(paths) = programs
            .tasks
            .get(&provider)
            .filter(|paths| !paths.is_empty())
        {
            let mark = |items: &mut Value| {
                for item in items.as_array_mut().into_iter().flatten() {
                    if item["task_engine"] == "external"
                        && item["task_name"]
                            .as_str()
                            .and_then(|task_name| paths.get(task_name))
                            .is_some_and(|component_path| {
                                programs.compiled.contains(component_path)
                            })
                    {
                        item["task_engine"] = json!("rust");
                    }
                }
            };
            mark(&mut target["tasks"]);
            for entity in target["entities"].as_array_mut().into_iter().flatten() {
                mark(&mut entity["tasks"]);
            }
        }
        target["engine"] = json!("rust");
        // Match Python's report order without changing scheduling or fail-fast behavior.
        if provider == "aws"
            && let Some(entities) = target["entities"].as_array_mut()
        {
            entities.sort_by_cached_key(|entity| {
                (
                    entity["name"].as_str().unwrap_or_default().to_lowercase(),
                    entity["id"].as_str().unwrap_or_default().to_owned(),
                )
            });
        }
        let name = target["target"]
            .as_str()
            .ok_or("engine result lacks target name")?;
        let base_name = safe_name(name);
        let mut filename = base_name.clone();
        for suffix in 1.. {
            if names.insert(filename.to_lowercase()) {
                break;
            }
            filename = format!("{base_name}-{suffix}");
        }
        let path = run.join("targets").join(format!("{filename}.json"));
        if elapsed.is_some() {
            let start = std::time::Instant::now();
            let encoded = serde_json::to_vec_pretty(&target)?;
            let serialization = start.elapsed().as_secs_f64();
            let write = std::time::Instant::now();
            fs::write(path, &encoded)?;
            files.push(json!({"target":name,"serialization_seconds":serialization,
                "write_seconds":write.elapsed().as_secs_f64(),"bytes":encoded.len()}));
        } else {
            dump(&path, &target)?;
        }

        let entities = target["entities"]
            .as_array()
            .ok_or("engine result lacks entities")?;
        let tasks = target["tasks"]
            .as_array()
            .ok_or("engine result lacks target tasks")?;
        let all_tasks: Vec<_> = tasks
            .iter()
            .chain(
                entities
                    .iter()
                    .flat_map(|entity| entity["tasks"].as_array().into_iter().flatten()),
            )
            .collect();
        record_count += entities.len() + all_tasks.len();
        let current = [
            entities
                .iter()
                .filter(|entity| entity["status"] == "error")
                .count(),
            entities
                .iter()
                .filter(|entity| entity["status"] == "interrupted")
                .count(),
            all_tasks
                .iter()
                .filter(|task| task["status"] == "error")
                .count(),
            all_tasks
                .iter()
                .filter(|task| task["status"] == "interrupted")
                .count(),
            all_tasks
                .iter()
                .filter(|task| task["status"] == "skipped")
                .count(),
        ];
        for (total, count) in counts.iter_mut().zip(current) {
            *total += count as u64;
        }
        let task_engines: Vec<_> = ["rust", "python", "external"]
            .into_iter()
            .filter(|engine| all_tasks.iter().any(|task| task["task_engine"] == *engine))
            .collect();
        summaries.push(json!({
            "target": name, "provider":provider,"provider_engine":target["provider_engine"],"total_entities": entities.len(),
            "failed_entities": current[0], "interrupted_entities": current[1],
            "total_tasks": all_tasks.len(), "task_engines": task_engines,
            "failed_tasks": current[2], "interrupted_tasks": current[3], "skipped_tasks": current[4],
            "has_failures": !target["error"].is_null() || current[0] + current[1] > 0 || all_tasks.iter().any(|task|crate::results::is_unsuccessful(task)),
            "error": target["error"],
        }));
        let base = json!({
            "target_type": "target", "target": name, "generated_at": target["generated_at"],
            "dry_run": target["dry_run"],
            "entity_id": null, "entity_name": null, "entity_type": "configured_target",
            "provider": target["provider"], "provider_engine": target["provider_engine"], "entity_metadata": {},
            "config_file": display_path, "config_file_resolved": resolved,
        });
        for entity in entities {
            let mut row_base = base.clone();
            row_base["provider"] = entity["provider"].clone();
            row_base["entity_id"] = entity["id"].clone();
            row_base["entity_name"] = entity["name"].clone();
            row_base["entity_type"] = entity["type"].clone();
            row_base["entity_metadata"] = entity["metadata"].clone();
            row(&mut rows, &row_base, entity, "entity")?;
            for task in entity["tasks"].as_array().into_iter().flatten() {
                row(&mut rows, &row_base, task, "task")?;
            }
        }
        for task in tasks {
            row(&mut rows, &base, task, "task")?;
        }
    }
    rows.flush()?;
    let state = if auth_failed {
        "auth_failed"
    } else if succeeded {
        "completed_success"
    } else {
        "completed_with_failures"
    };
    let mut summary = json!({
        "state": state, "generated_at": generated_at, "auth": auth, "targets": summaries,
        "total_failed_entities": counts[0], "total_interrupted_entities": counts[1],
        "total_failed_tasks": counts[2], "total_interrupted_tasks": counts[3], "total_skipped_tasks": counts[4],
    });
    if let Some((seconds, max_parallel_targets)) = elapsed {
        summary["benchmark"] = json!({"rust_subprocess_seconds":seconds,"run_multiple_targets_seconds":seconds,"max_parallel_targets":max_parallel_targets,"target_count":target_count,"result_write":{"target_files":files}});
    }
    summary["engine"] = json!("rust");
    dump(&run.join("summary.json"), &summary)?;
    let absolute = std::env::current_dir()?.join(&run);
    crate::logging::info(&format!(
        "Wrote run results to {}: summary={}, target_files={}, jsonl_records={record_count}",
        absolute.display(),
        absolute.join("summary.json").display(),
        summaries.len(),
    ));
    Ok((run, summary))
}

pub(crate) fn print_failure_followups(run: &Path, summary: &Value) {
    if ![
        "total_failed_entities",
        "total_interrupted_entities",
        "total_failed_tasks",
    ]
    .iter()
    .any(|key| summary[*key].as_u64().is_some_and(|count| count > 0))
    {
        return;
    }
    let path = format!("./{}", path_text(&run.join("results.jsonl")));
    let path = if path
        .bytes()
        .all(|byte| byte.is_ascii_alphanumeric() || b"_@%+=:,./-".contains(&byte))
    {
        path
    } else if cfg!(windows) {
        format!("'{}'", path.replace('\'', "''"))
    } else {
        format!("'{}'", path.replace('\'', "'\"'\"'"))
    };
    let command = format!("anvil results --status failed --results-file {path}");
    println!("\nView failures:\n  {command}\n\nRerun failed entities:\n  {command} --rerun");
}

// Mirror the Python report's source labels. The SDK handles credential resolution.
fn auth_source(profile: Option<&str>) -> &'static str {
    let Some(profile) = profile else {
        let present = |key| std::env::var_os(key).is_some_and(|setting| !setting.is_empty());
        return if present("AWS_WEB_IDENTITY_TOKEN_FILE") && present("AWS_ROLE_ARN") {
            "oidc"
        } else if present("AWS_ACCESS_KEY_ID") {
            "environment"
        } else {
            "unknown"
        };
    };
    let Some(config) =
        std::env::home_dir().and_then(|home| fs::read_to_string(home.join(".aws/config")).ok())
    else {
        return "unknown";
    };
    let header = format!("[profile {profile}]");
    let keys: HashSet<_> = config
        .lines()
        .map(str::trim)
        .skip_while(|line| *line != header)
        .skip(1)
        .take_while(|line| !line.starts_with('['))
        .filter_map(|line| {
            line.split_once(['=', ':'])
                .map(|(key, _)| key.trim().to_ascii_lowercase())
        })
        .collect();
    if keys.contains("sso_start_url") || keys.contains("sso_session") {
        "sso"
    } else if keys.contains("role_arn") && keys.contains("source_profile") {
        "profile_assume_role"
    } else if keys.contains("aws_access_key_id") {
        "profile_static"
    } else {
        "unknown"
    }
}

fn project(value: &Value, fields: &[&str]) -> Value {
    Value::Object(
        fields
            .iter()
            .map(|field| ((*field).into(), value[*field].clone()))
            .collect(),
    )
}

fn row(
    output: &mut impl Write,
    base: &Value,
    value: &Value,
    kind: &str,
) -> Result<(), Box<dyn Error>> {
    // Preserve Python JSONL field order while borrowing nested results and actions.
    let mut encoder = serde_json::Serializer::new(&mut *output);
    let mut row = encoder.serialize_map(None)?;
    for (key, field) in base.as_object().ok_or("row base must be an object")? {
        row.serialize_entry(key, field)?;
    }
    row.serialize_entry("record_type", kind)?;
    if kind == "task" {
        for field in ["task_id", "task_name", "task_engine", "region"] {
            row.serialize_entry(field, &value[field])?;
        }
    }
    for field in ["status", "started_at", "ended_at", "duration_seconds"] {
        row.serialize_entry(field, &value[field])?;
    }
    if kind == "task" {
        row.serialize_entry("result", &value["result"])?;
    }
    row.serialize_entry("error", &value["error"])?;
    if kind == "task" {
        for field in ["skip_reason", "actions"] {
            row.serialize_entry(field, &value[field])?;
        }
    }
    row.serialize_entry("engine", "rust")?;
    row.end()?;
    writeln!(output)?;
    Ok(())
}

pub(crate) fn dump(path: &Path, value: &Value) -> Result<(), Box<dyn Error>> {
    let mut file = BufWriter::new(File::create(path)?);
    serde_json::to_writer_pretty(&mut file, value)?;
    file.flush()?;
    Ok(())
}

fn create_run(parent: &Path, id: &str) -> io::Result<PathBuf> {
    for suffix in 0.. {
        let directory = parent.join(if suffix == 0 {
            id.into()
        } else {
            format!("{id}-{suffix}")
        });
        match fs::create_dir(&directory) {
            Ok(()) => return Ok(directory),
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error),
        }
    }
    unreachable!()
}

pub(crate) fn safe_name(name: &str) -> String {
    let sanitized: String = name
        .chars()
        .map(|character| {
            if character.is_alphanumeric() || matches!(character, '.' | '-' | '_') {
                character
            } else {
                '_'
            }
        })
        .collect();
    let sanitized = sanitized.trim_matches(['.', '_']);
    let stem = sanitized
        .split('.')
        .next()
        .unwrap_or_default()
        .to_ascii_uppercase();
    if sanitized.is_empty()
        || matches!(stem.as_str(), "CON" | "PRN" | "AUX" | "NUL")
        || ["COM", "LPT"].iter().any(|prefix| {
            stem.strip_prefix(prefix)
                .is_some_and(|port| port.len() == 1 && port.as_bytes()[0].is_ascii_digit())
        })
    {
        "target".into()
    } else {
        sanitized.into()
    }
}

fn path_text(path: &Path) -> String {
    let path = path.to_string_lossy();
    if cfg!(windows) {
        if let Some(unc) = path.strip_prefix(r"\\?\UNC\") {
            return format!("//{}", unc.replace('\\', "/"));
        }
        return path
            .strip_prefix(r"\\?\")
            .unwrap_or(&path)
            .replace('\\', "/");
    }
    path.into_owned()
}

#[cfg(test)]
mod tests {
    use super::row;
    use serde_json::json;

    #[test]
    fn jsonl_preserves_record_order_nested_values_and_missing_fields() {
        let base = json!({"target":"inventory","entity_metadata":{"alias":"test"}});
        let entity = json!({"status":"error","error":"first\nsecond"});
        let task = json!({
            "task_id":"list","status":"success","result":{"items":[{"id":42}]},
            "actions":[{"name":"inspect"}]
        });
        let mut output = Vec::new();
        row(&mut output, &base, &entity, "entity").unwrap();
        row(&mut output, &base, &task, "task").unwrap();

        let expected_entity = json!({
            "target":"inventory","entity_metadata":{"alias":"test"},"record_type":"entity",
            "status":"error","started_at":null,"ended_at":null,"duration_seconds":null,
            "error":"first\nsecond","engine":"rust"
        });
        let expected_task = json!({
            "target":"inventory","entity_metadata":{"alias":"test"},"record_type":"task",
            "task_id":"list","task_name":null,"task_engine":null,"region":null,
            "status":"success","started_at":null,"ended_at":null,"duration_seconds":null,
            "result":{"items":[{"id":42}]},"error":null,"skip_reason":null,
            "actions":[{"name":"inspect"}],"engine":"rust"
        });
        assert_eq!(
            output,
            format!("{expected_entity}\n{expected_task}\n").as_bytes()
        );
    }
}
