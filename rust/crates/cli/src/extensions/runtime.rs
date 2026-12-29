use crate::artifacts::journal::Journal;
use anvil_cancellation as cancellation;
use std::collections::HashSet;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Instant;
use std::{env, fs};

use super::{BRIDGE, Plan, Programs, Result, discover, find};
use crate::artifacts::{safe_name, write_run};
use crate::progress::{Live, Phase};
use serde_json::{Value, json};

pub(super) fn exchange(
    command: &mut Command,
    request: &Value,
    live: Option<&Live>,
    offset: usize,
    engine: bool,
) -> Result<(bool, Value)> {
    exchange_with_results(command, request, live, offset, engine, None)
}

fn read_frames(output: impl Read, journal: &Journal<'_>, offset: usize) -> io::Result<Vec<u8>> {
    let mut reader = BufReader::with_capacity(65536, output);
    let mut bytes = Vec::new();
    // A record separator cannot start an ordinary JSON response.
    while reader.fill_buf()?.first() == Some(&0x1e) {
        reader.consume(1);
        reader.read_until(b'\n', &mut bytes)?;
        let event = serde_json::from_slice(&bytes)?;
        journal.receive(offset, event)?;
        bytes.clear();
    }
    reader.read_to_end(&mut bytes)?;
    Ok(bytes)
}

fn exchange_with_results(
    command: &mut Command,
    request: &Value,
    live: Option<&Live>,
    offset: usize,
    engine: bool,
    journal: Option<&Journal<'_>>,
) -> Result<(bool, Value)> {
    if let Some(journal) = journal {
        command.env("ANVIL_RESULT_EVENTS", "1");
        command.env(
            "ANVIL_CANCEL_FILE",
            std::path::absolute(journal.directory.join("cancel.request"))?,
        );
    }
    let input = serde_json::to_vec(request)?;
    command.env("ANVIL_LOG_EVENTS", "1").stderr(Stdio::piped());
    let mut child = command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .map_err(|error| format!("could not launch {:?}: {error}", command.get_program()))?;
    // Drain logs and progress concurrently with both pipes, even for large workflows.
    let output = std::thread::scope(|scope| -> std::io::Result<_> {
        if let Some(stderr) = child.stderr.take() {
            scope.spawn(move || {
                for bytes in BufReader::new(stderr)
                    .split(b'\n')
                    .map_while(std::result::Result::ok)
                {
                    let line = String::from_utf8_lossy(&bytes)
                        .trim_end_matches('\r')
                        .to_owned();
                    if let Some(live) = live {
                        live.line(line, offset, engine);
                    } else if let Some(text) = crate::logging::format_line(&line) {
                        eprintln!("{text}");
                    }
                }
            });
        }
        let mut stdin = child.stdin.take().expect("piped stdin");
        let writer = scope.spawn(move || stdin.write_all(&input));
        let response = if let Some(journal) = journal {
            match read_frames(child.stdout.take().expect("piped stdout"), journal, offset) {
                Ok(bytes) => Some(bytes),
                Err(error) => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(error);
                }
            }
        } else {
            None
        };
        let mut output = child.wait_with_output()?;
        if let Some(bytes) = response {
            output.stdout = bytes;
        }
        let written = writer.join().expect("input writer");
        if output.status.success() {
            written?;
        }
        Ok(output)
    })?;
    if let Some(live) = live
        && (output.status.code().is_none()
            || matches!(output.status.code(), Some(130 | -1073741510)))
    {
        live.phase(offset, Phase::Cancelled, None);
    }
    if !output.status.success() && output.stdout.is_empty() {
        return Err(format!("{:?} failed ({})", command.get_program(), output.status).into());
    }
    Ok((
        output.status.success(),
        serde_json::from_slice(&output.stdout)?,
    ))
}

fn invoke(path: &Path, request: &Value, live: Option<&Live>) -> Result<Value> {
    let (ok, result) = exchange(&mut Command::new(path), request, live, 0, false)?;
    if !ok {
        return Err(format!("component {} failed", path.display()).into());
    }
    Ok(result)
}

fn provider_label(target: &Value) -> Result<String> {
    Ok(format!(
        "target={} provider={}",
        target["name"].as_str().ok_or("missing target name")?,
        target["provider"]["name"]
            .as_str()
            .ok_or("missing provider")?
    ))
}

fn external_auth(provider: &Path, target: &Value, live: Option<&Live>) -> Result<Value> {
    let label = provider_label(target)?;
    crate::logging::info(&format!("Running auth check for {label}"));
    let result = invoke(provider, &json!({"operation":"auth","target":target}), live);
    if result
        .as_ref()
        .is_ok_and(|response| response["status"] == "success")
    {
        crate::logging::info(&format!("Auth check passed for {label}"));
    } else {
        crate::logging::event("ERROR", &format!("Auth check failed for {label}"));
    }
    result
}

fn coordinates(
    provider: &Path,
    target: &Value,
    args: &Value,
    live: Option<&Live>,
    index: usize,
) -> Result<Vec<Value>> {
    let mut effective = target.clone();
    if args["dry_run"] == true {
        effective["dry_run"] = json!(true);
    }
    let target = &effective;
    if let Some(live) = live {
        live.phase(index, Phase::Preparing, None);
    }
    let auth = external_auth(provider, target, live)?;
    if auth["status"] != "success" {
        return Err(format!("provider authentication failed: {}", auth["error"]).into());
    }
    if let Some(live) = live {
        live.phase(index, Phase::Resolving, None);
    }
    let label = provider_label(target)?;
    crate::logging::info(&format!("Starting discovery for {label}"));
    let resolved = resolve_external(provider, target, args, live, &label);
    match &resolved {
        Ok(targets) => crate::logging::info(&format!(
            "Discovery complete for {label} selected={}",
            targets.len()
        )),
        Err(_) => crate::logging::event("ERROR", &format!("Discovery failed for {label}")),
    }
    resolved
}

fn resolve_external(
    provider: &Path,
    target: &Value,
    args: &Value,
    live: Option<&Live>,
    label: &str,
) -> Result<Vec<Value>> {
    let mut reply = invoke(
        provider,
        &json!({"operation":"resolve","target":target}),
        live,
    )?;
    let targets = reply["targets"]
        .as_array_mut()
        .ok_or("provider must return a targets array")?;
    let mut ids = HashSet::new();
    for entity in targets.iter_mut() {
        let id = entity["id"]
            .as_str()
            .filter(|text| !text.trim().is_empty())
            .ok_or("missing provider entity ID")?
            .to_owned();
        if !ids.insert(id.clone()) {
            return Err(format!("duplicate entity {id}").into());
        }
        if entity["name"].is_null() {
            entity["name"] = json!(id);
        }
        if entity["type"].is_null() {
            entity["type"] = target["provider"]["mode"].clone();
        }
        if entity["metadata"].is_null() {
            entity["metadata"] = json!({});
        }
        if entity["regions"].is_null() {
            entity["regions"] = target["regions"].clone();
        }
        let regions = entity["regions"]
            .as_array()
            .filter(|region| !region.is_empty())
            .ok_or("provider requires at least one region")?;
        let mut seen = HashSet::new();
        for region in regions {
            let region = region
                .as_str()
                .filter(|region| !region.trim().is_empty())
                .ok_or("empty region")?;
            if !seen.insert(region) {
                return Err("duplicate provider region".into());
            }
        }
    }
    crate::logging::info(&format!(
        "Discovery candidates for {label} count={}",
        targets.len()
    ));
    targets.retain(|entity| {
        [target, args].iter().all(|source| {
            source["include"]
                .as_array()
                .is_none_or(|ids| ids.contains(&entity["id"]))
                && !source["exclude"]
                    .as_array()
                    .is_some_and(|ids| ids.contains(&entity["id"]))
        })
    });
    Ok(std::mem::take(targets))
}

fn adapter_request(operation: &str, target: &Value, args: &Value) -> Value {
    json!({"operation":operation,"target":target,"include":args["include"],"exclude":args["exclude"],
    "dry_run":args["dry_run"],"benchmark":args["benchmark"]==true})
}

fn adapter(
    programs: &Programs,
    request: &Value,
    live: Option<&Live>,
    index: usize,
    journal: Option<&Journal<'_>>,
) -> Result<Value> {
    let mut worker = Command::new(programs.python.as_ref().ok_or(BRIDGE)?);
    if let Some(path) = &programs.python_path {
        worker.env("PYTHONPATH", path);
    }
    if env::var_os("ANVIL_RUST_ENGINE").is_none_or(|engine_path| engine_path.is_empty()) {
        worker.env(
            "ANVIL_RUST_ENGINE",
            env::current_exe()?
                .with_file_name(format!("anvil-rust-engine{}", env::consts::EXE_SUFFIX)),
        );
    }
    worker
        .args(["-P", "-m", "anvil._target_worker"])
        .env("ANVIL_CLI_FRONTEND", env::current_exe()?)
        .env("ANVIL_CLI_NATIVE", "1")
        .env(
            "ANVIL_CLI_COMPONENTS",
            serde_json::to_string(&programs.components)?,
        );
    let (ok, reply) = exchange_with_results(&mut worker, request, live, index, false, journal)?;
    if !ok {
        return Err("Python provider adapter failed".into());
    }
    Ok(reply)
}

// A signal sent only to the front end must also reach engines blocked on SDK
// calls. Keep filesystem work out of the signal handler and the result pipes.
fn with_cancellation<T>(journal: &Journal<'_>, run: impl FnOnce() -> Result<T>) -> Result<T> {
    let marker = journal.directory.join("cancel.request");
    let timeout = cancellation::timeout()?;
    std::thread::scope(|scope| {
        let (done, wait) = std::sync::mpsc::channel::<()>();
        let watcher = scope.spawn(move || {
            while !cancellation::requested() {
                if marker.exists() {
                    cancellation::request();
                    break;
                }
                if wait.recv_timeout(std::time::Duration::from_millis(20))
                    != Err(std::sync::mpsc::RecvTimeoutError::Timeout)
                {
                    return Ok(());
                }
            }
            if let Err(error) = fs::File::create_new(&marker)
                && error.kind() != io::ErrorKind::AlreadyExists
            {
                return Err(error);
            }
            if let Some(limit) = timeout
                && wait.recv_timeout(limit) == Err(std::sync::mpsc::RecvTimeoutError::Timeout)
            {
                cancellation::expired(&marker);
            }
            Ok(())
        });
        let outcome = run();
        drop(done);
        watcher.join().expect("cancellation watcher")?;
        outcome
    })
}

fn run_config(
    journal: &Journal<'_>,
    engine: &Path,
    config: &Value,
    programs: &Programs,
    args: &Value,
    live: Option<&Live>,
) -> Result<(bool, Value)> {
    let run_aws = |config: &Value, offset: usize| -> Result<(bool, Value)> {
        let mut command = Command::new(engine);
        command.args(["run", "--config-file", "-"]);
        if !programs.aws_scopes.is_empty() {
            if let Some(path) = &programs.python_path {
                command.env("PYTHONPATH", path);
            }
            command
                .arg("--python")
                .arg(programs.python.as_ref().ok_or(BRIDGE)?);
            for (name, scope) in &programs.aws_scopes {
                command
                    .arg("--python-task")
                    .arg(name)
                    .arg("--task-scope")
                    .arg(format!("{name}={scope}"));
            }
        }
        for (name, path) in &programs.tasks["aws"] {
            command
                .arg("--task-component")
                .arg(format!("{name}={}", path.display()));
        }
        for key in ["include", "exclude"] {
            if let Some(values) = args[key].as_array() {
                command
                    .arg(format!("--{key}"))
                    .args(values.iter().filter_map(Value::as_str));
            }
        }
        if args["dry_run"] == true {
            command.arg("--dry-run");
        }
        if args["benchmark"] == true {
            command.arg("--benchmark");
        }
        if live.is_some() {
            command.arg("--progress");
        }
        exchange_with_results(&mut command, config, live, offset, true, Some(journal))
    };
    if programs.tasks.keys().all(|provider| provider == "aws") {
        return run_aws(config, 0);
    }
    let targets = config["targets"].as_array().ok_or("missing targets")?;
    let run_one = |index: usize, target: &Value| -> Result<(bool, Value)> {
        let name = target["provider"]["name"]
            .as_str()
            .ok_or("missing provider")?;
        let (ok, payload) = if programs.adapters.contains(&index) {
            let start = Instant::now();
            if let Some(live) = live {
                live.phase(index, Phase::Preparing, None);
            }
            let mut reply = adapter(
                programs,
                &adapter_request("run", target, args),
                live,
                index,
                Some(journal),
            )?;
            let ok = reply["success"] == true;
            if let Some(live) = live {
                live.phase(
                    index,
                    if ok { Phase::Completed } else { Phase::Failed },
                    Some(start.elapsed().as_secs_f64()),
                );
            }
            (ok, reply["payload"].take())
        } else if name == "aws" {
            run_aws(&json!({"schema_version":2,"targets":[target]}), index)?
        } else {
            let started = Instant::now();
            let mut command = Command::new(engine);
            let (targets, cloud) = if let Some(provider) = programs.providers.get(name) {
                (coordinates(provider, target, args, live, index)?, None)
            } else {
                if let Some(live) = live {
                    live.phase(index, Phase::Resolving, None);
                }
                if name == "gcp"
                    && let Some(path) = target["provider"]["options"]["credentials_path"].as_str()
                {
                    command.env("GOOGLE_APPLICATION_CREDENTIALS", path);
                }
                (Vec::new(), Some(target))
            };
            let plan = json!({
                "cloud":cloud,"include":args["include"],"exclude":args["exclude"],
                "progress":live.is_some(),
                "provider":name,"name":target["name"],"targets":targets,"tasks":target["tasks"],"scopes":[],
                "executables":programs.tasks[name],"metadata":target["metadata"].as_object().cloned().unwrap_or_default(),
                "dry_run":args["dry_run"]==true || target["dry_run"]==true,"fail_fast":target["fail_fast"]==true,
                "max_workers":target["max_workers"].as_u64().unwrap_or(10),
                "max_parallel_regions":target["max_parallel_regions"].as_u64().unwrap_or(1)
            });
            let result = exchange_with_results(
                command.arg("run-extensions"),
                &plan,
                live,
                index,
                true,
                Some(journal),
            )?;
            if let Some(live) = live {
                live.phase(
                    index,
                    if result.0 {
                        Phase::Completed
                    } else {
                        Phase::Failed
                    },
                    Some(started.elapsed().as_secs_f64()),
                );
            }
            result
        };
        Ok((ok, payload))
    };
    // Limit simultaneous SDK owners and keep artifact order independent of completion order.
    // SDK adapters cannot share their exclusive resource keys across processes.
    // Serialize targets of one provider while allowing different providers to overlap.
    let mut groups = std::collections::BTreeMap::new();
    for (index, target) in targets.iter().enumerate() {
        let provider = target["provider"]["name"]
            .as_str()
            .ok_or("missing provider")?;
        groups
            .entry(provider)
            .or_insert_with(Vec::new)
            .push((index, target));
    }
    let groups: Vec<_> = groups.into_values().collect();
    let workers = groups
        .len()
        .min(config["max_parallel_targets"].as_u64().unwrap_or(1) as usize);
    if workers == 0 {
        return Err("expected targets and a positive max_parallel_targets".into());
    }
    let next = std::sync::atomic::AtomicUsize::new(0);
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::scope(|scope| {
        for _ in 0..workers {
            scope.spawn(|| {
                loop {
                    let target_index = next.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                    let Some(group) = groups.get(target_index) else {
                        break;
                    };
                    for &(index, target) in group {
                        if cancellation::requested() {
                            return;
                        }
                        let result = run_one(index, target).map_err(|error| error.to_string());
                        if tx.send((index, result)).is_err() {
                            return;
                        }
                    }
                }
            });
        }
    });
    drop(tx);
    let mut completed: Vec<_> = rx.into_iter().collect();
    completed.sort_unstable_by_key(|(target_index, _)| *target_index);
    let mut success = true;
    let mut results = Vec::new();
    for (index, result) in completed {
        let (ok, mut payload) = result?;
        if payload["cancelled"] == true {
            cancellation::request();
            // No target was admitted in this engine process.
            if payload["targets"].as_array().is_some_and(Vec::is_empty) {
                continue;
            }
        }
        // Separate provider groups can leave holes in the original plan.
        if index != results.len() {
            payload["_journal_index"] = json!(index);
        }
        success &= ok;
        results.push(payload);
    }
    Ok((
        success,
        json!({"generated_at":chrono::Utc::now().to_rfc3339(),"targets":results}),
    ))
}

fn check(
    engine: &Path,
    config: &(impl serde::Serialize + ?Sized),
    args: &Value,
    auth: bool,
) -> Result<Value> {
    let mut command = Command::new(engine);
    command.args([
        if auth { "check-auth" } else { "validate" },
        "--config-file",
        "-",
    ]);
    for key in ["include", "exclude"] {
        if let Some(values) = args[key].as_array() {
            command
                .arg(format!("--{key}"))
                .args(values.iter().filter_map(Value::as_str));
        }
    }
    if auth {
        // Drain diagnostics while the engine reads its request and writes the report.
        let (success, report) =
            exchange(&mut command, &serde_json::to_value(config)?, None, 0, true)?;
        if !success {
            return Err("engine authentication check failed".into());
        }
        return Ok(report);
    }
    let mut child = command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| format!("cannot launch Anvil engine {}: {error}", engine.display()))?;
    let input = (|| -> Result<()> {
        let mut writer = io::BufWriter::new(child.stdin.take().expect("piped stdin"));
        serde_json::to_writer(&mut writer, config)?;
        writer.flush()?;
        Ok(())
    })();
    let output = child.wait_with_output()?;
    if !output.status.success() {
        return Err(String::from_utf8_lossy(&output.stderr)
            .trim()
            .to_owned()
            .into());
    }
    input?;
    Ok(serde_json::from_slice(&output.stdout)?)
}

fn python_processor(bridge: Option<&Command>, programs: &Programs, request: &Value) -> Result<()> {
    let bridge = bridge.ok_or_else(|| {
        format!(
            "unknown native processor {}, {BRIDGE}",
            request["processor"]
        )
    })?;
    let mut worker = Command::new(programs.python.as_deref().unwrap_or(bridge.get_program()));
    if let Some(path) = &programs.python_path {
        worker.env("PYTHONPATH", path);
    }
    worker.args([
        "-P",
        "-c",
        "from anvil._native_extensions import processor_worker; processor_worker()",
    ]);
    if !exchange(&mut worker, request, None, 0, false)?.0 {
        return Err(format!("Python processor {} failed", request["processor"]).into());
    }
    Ok(())
}

pub(super) fn engine_path() -> Result<PathBuf> {
    let engine =
        match env::var_os("ANVIL_RUST_ENGINE").filter(|engine_path| !engine_path.is_empty()) {
            Some(path) => PathBuf::from(path),
            None => env::current_exe()?
                .with_file_name(format!("anvil-rust-engine{}", env::consts::EXE_SUFFIX)),
        };
    Ok(engine)
}

fn diagnostics(jobs: &[(PathBuf, Value)], args: &Value, need_python: bool) {
    if args["command"] == "validate" && args["log_level"] == "DEBUG" && args["quiet"] != true {
        eprintln!(
            "Rust CLI ready, {} native providers, Python {}",
            super::inventory::providers().count(),
            if need_python {
                "required"
            } else {
                "optional, no worker needed"
            }
        );
        for (_, config) in jobs {
            for target in config["targets"].as_array().into_iter().flatten() {
                let options = &target["provider"]["options"];
                let source = if options.get("profile").is_some() {
                    "profile"
                } else if options.get("token_env").is_some() {
                    "token environment variable"
                } else if options.get("credentials_path").is_some() {
                    "credentials file"
                } else {
                    "provider defaults or configured options"
                };
                eprintln!(
                    "{} authentication source hint: {source}",
                    target["provider"]["name"].as_str().unwrap_or("unknown")
                );
            }
        }
        let results = Path::new("results");
        let status = if results.is_dir() {
            "directory exists"
        } else if results.exists() {
            "blocked by a non-directory"
        } else {
            "will be created on execution"
        };
        eprintln!("Results: {status}");
    }
}

pub fn run_all(
    mut jobs: Vec<(PathBuf, Value)>,
    args: &Value,
    bridge: Option<&mut Command>,
) -> Result<bool> {
    if jobs.is_empty() {
        return Ok(true);
    }
    crate::profiles::resolve(&mut jobs)?;
    let all = discover()?;
    let plans = jobs
        .iter()
        .map(|(_, config)| {
            Plan::resolve(
                config,
                &all,
                args["command"] != "validate" || args["auth"] == true,
            )
        })
        .collect::<Result<Vec<_>>>()?;
    let need_python = plans.iter().any(|plan| plan.missing.is_some())
        || jobs.iter().any(|(_, config)| {
            config["targets"]
                .as_array()
                .into_iter()
                .flatten()
                .flat_map(|target| target["post_run"].as_array().into_iter().flatten())
                .any(|spec| {
                    spec["processor"].as_str().is_some_and(|processor_name| {
                        !super::has_processor(processor_name)
                            && !all.iter().any(|component| {
                                component.kind == "processor" && component.name == processor_name
                            })
                    })
                })
        });
    let discovered = if bridge.is_none() && need_python {
        crate::python::discover()
    } else {
        None
    };
    let bridge = bridge.as_deref().or(discovered.as_ref());
    diagnostics(&jobs, args, need_python);
    let dependencies = super::dependencies::prepare(&jobs, &plans, args, bridge)?;
    let mut prepared = Vec::new();
    for ((_, config), plan) in jobs.iter().zip(plans) {
        if let Some(reason) = plan.missing.as_ref()
            && bridge.is_none()
        {
            return Err(format!("{reason}, {BRIDGE} for Python components").into());
        }
        let mut programs = Programs::prepare(config, plan.components)?;
        programs.python_path = dependencies.path.clone();
        programs.dependency_seconds = dependencies.seconds;
        programs.adapters = plan.adapters;
        if plan.missing.is_some() {
            programs.python = dependencies
                .python
                .clone()
                .or_else(|| bridge.map(|command| command.get_program().to_owned()));
        }
        if !plan.aws.is_empty() {
            let reply = adapter(
                &programs,
                &json!({"operation":"aws","target":null,"names":plan.aws}),
                None,
                0,
                None,
            )?;
            programs.aws_scopes = serde_json::from_value(reply)?;
        }
        prepared.push(programs);
    }
    let engine = engine_path()?;
    // Reject invalid dependency graphs and provider options across the whole batch
    // before starting authentication, resolution or any task.
    if let [(path, config)] = jobs.as_slice() {
        check(&engine, config, args, false)
            .map_err(|error| format!("{}: {error}", path.display()))?;
    } else {
        check(&engine, jobs.as_slice(), args, false)?;
    }
    for ((_, config), programs) in jobs.iter().zip(&prepared) {
        if !programs.adapters.is_empty() {
            // Only batch offline checks. Execution and authentication keep
            // their own interpreter, environment and cancellation boundary.
            let targets: Vec<_> = config["targets"]
                .as_array()
                .ok_or("missing targets")?
                .iter()
                .enumerate()
                .filter_map(|(index, target)| programs.adapters.contains(&index).then_some(target))
                .collect();
            let request = match targets.as_slice() {
                [target] => adapter_request("validate", target, args),
                _ => json!({"operation":"validate","targets":targets,
                    "include":args["include"],"exclude":args["exclude"]}),
            };
            adapter(programs, &request, None, 0, None)?;
        }
        let mut validated = HashSet::new();
        if args["rerun"] != true {
            for target in config["targets"].as_array().ok_or("missing targets")? {
                for spec in target["post_run"].as_array().into_iter().flatten() {
                    let name = spec["processor"].as_str().ok_or("missing processor")?;
                    if spec["output"]
                        .as_str()
                        .is_some_and(|path| path.split(['/', '\\']).any(|part| part == ".."))
                    {
                        return Err("report path cannot contain '..'".into());
                    }
                    if !super::has_processor(name)
                        && !programs.processors.contains_key(name)
                        && validated.insert(name)
                    {
                        python_processor(bridge, programs, &json!({"processor":name}))?;
                    }
                }
            }
        }
    }
    let mut ok = true;
    for ((path, config), programs) in jobs.into_iter().zip(prepared) {
        if cancellation::requested() {
            return Ok(false);
        }
        if args["command"] == "validate" {
            if args["auth"] == true {
                // Route each check once so a Python adapter never reports a second native outcome.
                let uses_adapter = |index: usize, target: &Value| {
                    programs.adapters.contains(&index)
                        && !matches!(
                            target["provider"]["name"].as_str(),
                            Some("gcp" | "datadog" | "azure" | "cloudflare")
                        )
                };
                let targets = config["targets"].as_array().ok_or("missing targets")?;
                let native: Vec<_> = targets
                    .iter()
                    .enumerate()
                    .filter_map(|(index, target)| (!uses_adapter(index, target)).then_some(target))
                    .collect();
                let mut report = check(&engine, &json!({"targets": native}), args, true)?;
                let checks = report["auth"]
                    .as_array_mut()
                    .ok_or("invalid auth response")?;
                for (target_index, target) in targets.iter().enumerate() {
                    if uses_adapter(target_index, target) {
                        checks.push(adapter(
                            &programs,
                            &adapter_request("auth", target, args),
                            None,
                            target_index,
                            None,
                        )?);
                        continue;
                    }
                    let name = target["provider"]["name"]
                        .as_str()
                        .ok_or("missing provider")?;
                    if let Some(provider) = programs.providers.get(name) {
                        let mut result = external_auth(provider, target, None)?;
                        if !result.is_object() {
                            return Err("invalid provider authentication response".into());
                        }
                        result["target"] = target["name"].clone();
                        checks.push(result);
                    }
                }
                ok &= checks.iter().all(|check| check["status"] == "success");
                if args["quiet"] != true {
                    println!("{}", serde_json::to_string_pretty(&report)?);
                }
            } else if args["quiet"] != true {
                println!("{} passed configuration validation", path.display());
            }
            continue;
        }
        let journal = Journal::create(&path, &programs)?;
        let mut live = Live::start(&config, args);
        let started = Instant::now();
        let (success, payload) = with_cancellation(&journal, || {
            run_config(&journal, &engine, &config, &programs, args, live.as_ref())
        })?;
        if payload["cancelled"] == true || journal.directory.join("cancel.request").exists() {
            cancellation::request();
        }
        let cancelled = cancellation::requested();
        let elapsed = (args["benchmark"] == true).then(|| {
            (
                started.elapsed().as_secs_f64(),
                config["max_parallel_targets"].as_u64().unwrap_or(1),
            )
        });
        if let Some(display) = &mut live {
            display.finish(if cancelled {
                Phase::Cancelled
            } else if success {
                Phase::Completed
            } else {
                Phase::Failed
            });
        }
        let (directory, mut summary) = write_run(&journal, payload, &programs, success, elapsed)?;
        ok &= success && !cancelled;
        if !cancelled
            && args["rerun"] != true
            && config["targets"]
                .as_array()
                .is_some_and(|targets| targets.iter().any(|target| target["post_run"].is_array()))
        {
            let summary_path = directory.join("summary.json");
            let result = run_processors(&mut summary, &config, &directory, &programs, bridge);
            let staged = summary_path.with_extension("tmp");
            crate::artifacts::dump(&staged, &summary)?;
            fs::rename(staged, summary_path)?;
            result?;
        }
        journal.finish()?;
        crate::artifacts::print_failure_followups(&directory, &summary);
    }
    Ok(ok)
}

fn run_processors(
    summary: &mut Value,
    config: &Value,
    directory: &Path,
    programs: &Programs,
    bridge: Option<&Command>,
) -> Result<()> {
    for status in summary["targets"].as_array_mut().ok_or("invalid summary")? {
        let target = config["targets"]
            .as_array()
            .and_then(|ts| ts.iter().find(|target| target["name"] == status["target"]))
            .ok_or("unknown processor target")?;
        let Some(specs) = target["post_run"]
            .as_array()
            .filter(|specs| !specs.is_empty())
        else {
            continue;
        };
        status["processors"] = Value::Array(
            specs
                .iter()
                .map(|spec| {
                    json!({
                        "name":spec["processor"],"processor_engine":null,"status":"skipped"
                    })
                })
                .collect(),
        );
        for (index, spec) in specs.iter().enumerate() {
            if status["has_failures"] == true && spec["run_on_failure"] != true {
                continue;
            }
            let record = &mut status["processors"][index];
            record["status"] = json!("error");
            let name = spec["processor"].as_str().ok_or("missing processor")?;
            let program = programs.processors.get(name);
            if super::has_processor(name) || program.is_some() {
                record["processor_engine"] = if program
                    .is_some_and(|program_path| !programs.compiled.contains(program_path))
                {
                    json!("external")
                } else {
                    json!("rust")
                };
                process(program.map(PathBuf::as_path), directory, spec, Some(target))?;
            } else {
                let dir = directory.canonicalize()?;
                let output = spec["output"]
                    .as_str()
                    .map(|configured_path| {
                        output_path(&dir, configured_path, target["name"].as_str())
                    })
                    .transpose()?;
                record["processor_engine"] = json!("python");
                python_processor(
                    bridge,
                    programs,
                    &json!({
                        "processor":name,"directory":dir,"target":target["name"],"output":output,
                        "metadata":spec["metadata"].as_object().cloned().unwrap_or_default(),
                        "target_metadata":target["metadata"].as_object().cloned().unwrap_or_default()
                    }),
                )?;
            }
            record["status"] = json!("success");
        }
    }
    Ok(())
}

fn output_path(dir: &Path, output: &str, target: Option<&str>) -> Result<PathBuf> {
    let mut path = dir.join("reports");
    let mut parts = output
        .split(['/', '\\'])
        .filter(|component| !component.is_empty() && *component != ".")
        .peekable();
    if parts
        .peek()
        .is_some_and(|extension| extension.eq_ignore_ascii_case("reports"))
    {
        parts.next();
    }
    let mut name = "output".to_owned();
    while let Some(part) = parts.next() {
        if part == ".." {
            return Err("report path cannot contain '..'".into());
        }
        if parts.peek().is_some() {
            path.push(safe_name(part));
        } else {
            name = safe_name(part);
        }
    }
    fs::create_dir_all(&path)?;
    if !path.canonicalize()?.starts_with(dir.canonicalize()?) {
        return Err("report directory escapes run".into());
    }
    if let Some(target) = target {
        name = format!("{}-{name}", safe_name(target));
    }
    let file = Path::new(&name);
    let stem = file
        .file_stem()
        .and_then(|file_name| file_name.to_str())
        .ok_or("invalid output name")?;
    let mut candidate = path.join(&name);
    for suffix in 1.. {
        if !candidate.try_exists()? && !candidate.is_symlink() {
            break;
        }
        candidate = path.join(format!("{stem}-{suffix}{}", &name[stem.len()..]));
    }
    Ok(candidate)
}

fn process(program: Option<&Path>, dir: &Path, spec: &Value, target: Option<&Value>) -> Result<()> {
    let dir = dir.canonicalize()?;
    let summary_path = dir.join("summary.json");
    let summary: Value = serde_json::from_reader(BufReader::new(fs::File::open(&summary_path)?))?;
    let name = target.and_then(|target| target["name"].as_str());
    let mut paths = fs::read_dir(dir.join("targets"))?
        .map(|entry_result| entry_result.map(|entry| entry.path()))
        .collect::<std::io::Result<Vec<_>>>()?;
    paths.sort();
    let mut results = Vec::new();
    let mut target_result_paths = std::collections::BTreeMap::new();
    for path in paths {
        if path
            .extension()
            .is_some_and(|extension| extension == "json")
        {
            let value: Value = serde_json::from_reader(BufReader::new(fs::File::open(&path)?))?;
            if !value.is_object() {
                return Err(format!("expected target result object in {}", path.display()).into());
            }
            if program.is_some() {
                let target_name = value["target"]
                    .as_str()
                    .filter(|name| !name.is_empty())
                    .ok_or_else(|| format!("missing target name in {}", path.display()))?;
                target_result_paths.insert(target_name.to_owned(), path);
            }
            if name.is_none_or(|target_name| value["target"] == target_name) {
                results.push(value);
            }
        }
    }
    let output = spec["output"]
        .as_str()
        .map(|configured_path| output_path(&dir, configured_path, name))
        .transpose()?;
    let Some(program) = program else {
        let processor = spec["processor"].as_str().ok_or("missing processor")?;
        let (_, default, render) = super::PROCESSORS
            .iter()
            .find(|(key, _, _)| *key == processor)
            .ok_or("unknown built-in processor")?;
        let path = match output {
            Some(path) => path,
            None => output_path(&dir, default, None)?,
        };
        let metadata = &spec["metadata"];
        let mut output = io::BufWriter::with_capacity(65536, fs::File::create_new(&path)?);
        let result = (|| -> Result<()> {
            render(&mut output, results, &summary, metadata, &path)?;
            output.flush()?;
            Ok(())
        })();
        drop(output);
        if let Err(error) = result {
            let _ = fs::remove_file(&path);
            return Err(error);
        }
        crate::logging::info(&format!("Report: {}", path.display()));
        return Ok(());
    };
    if let Some(selected) = name
        && results.len() != 1
    {
        return Err(format!("expected one result for processor target {selected}").into());
    }
    let reply = invoke(
        program,
        &json!({
            "summary":summary,"summary_path":summary_path,"run_dir":dir,
            "target_name":name,"target_results":results,"target_result_paths":target_result_paths,
            "target_metadata":target.and_then(|target|target["metadata"].as_object()).cloned().unwrap_or_default(),
            "metadata":spec["metadata"].as_object().cloned().unwrap_or_default(),"output":output
        }),
        None,
    )?;
    if let Some(path) = output {
        let mut file = fs::File::create_new(&path)?;
        if let Some(text) = reply.as_str() {
            file.write_all(text.as_bytes())?;
        } else {
            let mut writer = io::BufWriter::new(file);
            serde_json::to_writer_pretty(&mut writer, &reply)?;
            writer.flush()?;
        }
        crate::logging::info(&format!("Report: {}", path.display()));
    } else {
        println!("{reply}");
    }
    Ok(())
}

pub fn process_existing(args: &Value) -> Result<()> {
    let name = args["processor"].as_str().ok_or("missing processor")?;
    let all = discover()?;
    let program = match (name, find(&all, "processor", "", name)?) {
        (name, None) if super::has_processor(name) => None,
        (name, Some(_)) if super::has_processor(name) => {
            return Err(format!("cannot replace standard {name} processor").into());
        }
        (_, Some(component)) => Some(component.executable()?),
        _ => return Err(format!("unknown native processor {name}, {BRIDGE}").into()),
    };
    process(
        program.as_deref(),
        Path::new(
            args["results_dir"]
                .as_str()
                .ok_or("missing results directory")?,
        ),
        args,
        None,
    )
}
