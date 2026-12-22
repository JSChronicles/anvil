//! Interpreter lookup is lazy. A native plan never probes an interpreter.
use std::{
    collections::HashSet,
    env,
    path::{Path, PathBuf},
    process::{Command, Stdio},
};

pub fn bridge(program: impl AsRef<std::ffi::OsStr>) -> Command {
    let mut command = Command::new(program);
    if let Ok(executable) = env::current_exe() {
        command.env("ANVIL_CLI_FRONTEND", executable);
    }
    command.env("ANVIL_CLI_NATIVE", "1").arg("-P");
    command
}

fn interpreter(root: &Path) -> PathBuf {
    root.join(if cfg!(windows) {
        "Scripts/python.exe"
    } else {
        "bin/python"
    })
}

/// Identify a wheel installation without starting Python for --help or --version.
pub fn installed_environment() -> Option<PathBuf> {
    let executable = env::current_exe().ok()?;
    let root = executable.parent()?.parent()?;
    root.join("pyvenv.cfg").is_file().then(|| root.to_owned())
}

pub fn discover() -> Option<Command> {
    let mut candidates = Vec::new();
    if let Some(root) = env::var_os("VIRTUAL_ENV").filter(|virtual_env| !virtual_env.is_empty()) {
        candidates.push(interpreter(Path::new(&root)));
    }
    if let Ok(cwd) = env::current_dir() {
        for dir in cwd.ancestors() {
            let root = dir.join(".venv");
            if root.join("pyvenv.cfg").is_file() {
                candidates.push(interpreter(&root));
                break;
            }
            if dir.join(".git").exists() {
                break;
            }
        }
    }
    if let Some(root) = installed_environment() {
        candidates.push(interpreter(&root));
    }
    if let Some(path) = env::var_os("PATH") {
        for dir in env::split_paths(&path).filter(|directory| directory.is_absolute()) {
            if cfg!(windows) && dir.ends_with("WindowsApps") {
                continue;
            }
            for name in ["python3", "python", "python3.15", "python3.14"] {
                candidates.push(dir.join(format!("{name}{}", env::consts::EXE_SUFFIX)));
            }
        }
    }
    let mut seen = HashSet::new();
    for path in candidates {
        if !path.is_file() || !seen.insert(path.clone()) {
            continue;
        }
        let probe=Command::new(&path).args(["-P","-c",
            "import sys, importlib.util;sys.exit(0 if (3,14)<=sys.version_info[:2]<(3,16) and importlib.util.find_spec('anvil._catalog_worker') and importlib.util.find_spec('anvil._target_worker') else 1)"])
            .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).status();
        if probe.is_ok_and(|status| status.success()) {
            return Some(bridge(path));
        }
    }
    None
}

pub fn minor() -> Option<u32> {
    if let Ok(minor) = env::var("ANVIL_CLI_PY_MINOR") {
        return minor.parse().ok();
    }
    let cfg = std::fs::read_to_string(installed_environment()?.join("pyvenv.cfg")).ok()?;
    cfg.lines().find_map(|line| {
        let (key, value) = line.split_once('=')?;
        if !matches!(key.trim(), "version" | "version_info") {
            return None;
        }
        value.trim().split('.').nth(1)?.parse().ok()
    })
}
