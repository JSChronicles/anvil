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

pub fn candidates() -> impl Iterator<Item = PathBuf> {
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
    candidates
        .into_iter()
        .filter(move |path| seen.insert(path.clone()) && path.is_file())
}

macro_rules! with_probe {
    ($action:literal) => {
        concat!(
            r#"
import sys
import importlib.util
try:
    available = (3,14) <= sys.version_info[:2] < (3,16) and all(
        importlib.util.find_spec("anvil." + module)
        for module in ("_catalog_worker", "_target_worker")
    )
except (ImportError, ValueError):
    available = False
"#,
            $action
        )
    };
}

pub const CATALOG: &str = with_probe!(
    r#"
if available:
    from anvil._catalog_worker import main
    main()
else:
    sys.stdin.buffer.read()
    print("{}")
"#
);

pub fn available(path: &Path) -> bool {
    Command::new(path)
        .args(["-P", "-c", with_probe!("sys.exit(0 if available else 1)")])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .is_ok_and(|status| status.success())
}

pub fn discover() -> Option<Command> {
    candidates().find(|path| available(path)).map(bridge)
}

pub fn quotes_choices() -> bool {
    if let Ok(minor) = env::var("ANVIL_CLI_PY_MINOR") {
        let micro = env::var("ANVIL_CLI_PY_MICRO").unwrap_or_default();
        return quotes_for_version(&minor, &micro);
    }
    installed_environment()
        .and_then(|root| std::fs::read_to_string(root.join("pyvenv.cfg")).ok())
        .is_some_and(|cfg| environment_quotes_choices(&cfg))
}

fn quotes_for_version(minor: &str, micro: &str) -> bool {
    // argparse also backported quoted choices to CPython 3.14.5.
    (
        minor.parse::<u32>().unwrap_or(0),
        micro.parse::<u32>().unwrap_or(0),
    ) >= (14, 5)
}

fn environment_quotes_choices(cfg: &str) -> bool {
    cfg.lines()
        .find_map(|line| {
            let (key, value) = line.split_once('=')?;
            if !matches!(key.trim(), "version" | "version_info") {
                return None;
            }
            let mut parts = value.trim().strip_prefix("3.")?.split('.');
            Some(quotes_for_version(
                parts.next()?,
                parts.next().unwrap_or_default(),
            ))
        })
        .unwrap_or(false)
}

#[test]
fn argparse_choice_format_tracks_python_patch_version() {
    assert!(!environment_quotes_choices("version = 3.14.4"));
    assert!(environment_quotes_choices("version = 3.14.5"));
    assert!(environment_quotes_choices(
        "home = /opt/python\nversion_info = 3.14.11"
    ));
    assert!(environment_quotes_choices("version_info = 3.15.0.final.0"));
    assert!(!environment_quotes_choices("home = /opt/python"));
}
