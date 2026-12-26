//! Resolve provider extras once, before any account or worker starts.
use super::{Plan, Result};
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    env,
    ffi::OsString,
    io::Write,
    path::PathBuf,
    process::{Command, Stdio},
    time::Instant,
};

#[derive(Default)]
pub(super) struct Prepared {
    pub python: Option<OsString>,
    pub path: Option<OsString>,
    pub seconds: f64,
}

#[derive(serde::Deserialize)]
struct Environment {
    python: PathBuf,
    paths: Vec<PathBuf>,
}

pub(super) fn prepare(
    jobs: &[(PathBuf, Value)],
    plans: &[Plan<'_>],
    args: &Value,
    bridge: Option<&Command>,
) -> Result<Prepared> {
    // Offline validation never inherits auto installation from the environment.
    if args["command"] == "validate" && args["auth"] != true && args["dependencies"] != "check" {
        return Ok(Prepared::default());
    }
    let mode = args["dependencies"]
        .as_str()
        .map(str::to_owned)
        .or_else(|| env::var("ANVIL_DEPENDENCIES").ok());
    if mode.as_deref() == Some("off") {
        return Ok(Prepared::default());
    }
    let mut providers = BTreeSet::new();
    for ((_, config), plan) in jobs.iter().zip(plans) {
        if !plan.aws.is_empty() {
            providers.insert("aws");
        }
        for index in &plan.adapters {
            providers.insert(
                config["targets"][*index]["provider"]["name"]
                    .as_str()
                    .ok_or("missing provider")?,
            );
        }
    }
    let progress = args["quiet"] != true && crate::progress::interactive(args);
    if providers.is_empty() {
        if progress {
            eprintln!("Dependencies ready · native providers");
        }
        return Ok(Prepared::default());
    }
    let Some(bridge) = bridge else {
        // The planner reports which component needs a Python installation.
        return Ok(Prepared::default());
    };
    let started = Instant::now();
    let mut worker = Command::new(bridge.get_program());
    worker
        .args(["-P", "-m", "anvil._dependencies"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped());
    if args["quiet"] == true {
        worker.stderr(Stdio::null());
    }
    let mut child = worker.spawn()?;
    let request =
        json!({"providers":providers,"mode":mode,"progress":progress,"owner":std::process::id()});
    let sent = child
        .stdin
        .take()
        .ok_or("missing dependency worker pipe")?
        .write_all(&serde_json::to_vec(&request)?);
    let output = child.wait_with_output()?;
    if !output.status.success() {
        return Err("Python dependency preparation failed before execution".into());
    }
    sent?;
    let mut prepared = Prepared {
        seconds: started.elapsed().as_secs_f64(),
        ..Prepared::default()
    };
    if let Some(environment) = serde_json::from_slice::<Option<Environment>>(&output.stdout)? {
        prepared.python = Some(environment.python.into_os_string());
        prepared.path = Some(env::join_paths(environment.paths)?);
    }
    Ok(prepared)
}
