use std::env;
use std::fs::{self, OpenOptions};
use std::io::{self, ErrorKind, Write};
use std::path::{Path, PathBuf};

use anvil_task_contract::ProtocolResult;
use serde::{Deserialize, Serialize};

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Registration {
    executable: PathBuf,
}

fn directory() -> ProtocolResult<PathBuf> {
    if let Some(path) = env::var_os("ANVIL_TASK_PLUGIN_DIR").filter(|path| !path.is_empty()) {
        return Ok(path.into());
    }
    let config = if cfg!(windows) {
        env::var_os("APPDATA").map(PathBuf::from)
    } else {
        env::var_os("XDG_CONFIG_HOME")
            .map(PathBuf::from)
            .or_else(|| env::var_os("HOME").map(|home| PathBuf::from(home).join(".config")))
    };
    Ok(config
        .ok_or("cannot locate the Anvil task plugin directory; set ANVIL_TASK_PLUGIN_DIR")?
        .join("anvil")
        .join("task-plugins"))
}

fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'))
}

pub fn registered_executable(name: &str) -> ProtocolResult<Option<String>> {
    if !valid_name(name) {
        return Ok(None);
    }
    let directory = directory()?;
    let path = directory.join(format!("{name}.json"));
    let contents = match fs::read(&path) {
        Ok(contents) => contents,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
        Err(error) => {
            return Err(format!("read task registration {}: {error}", path.display()).into());
        }
    };
    let registration: Registration = serde_json::from_slice(&contents)
        .map_err(|error| format!("invalid task registration {}: {error}", path.display()))?;
    if !registration.executable.is_absolute() {
        return Err(format!(
            "task registration {} requires an absolute executable path",
            path.display()
        )
        .into());
    }
    Ok(Some(
        registration
            .executable
            .into_os_string()
            .into_string()
            .map_err(|_| {
                format!(
                    "task registration {} has a non-Unicode executable path",
                    path.display()
                )
            })?,
    ))
}

pub fn register(args: &[String]) -> ProtocolResult<()> {
    let [name, executable] = args else {
        return Err("usage: register-task-plugin TASK_NAME EXECUTABLE".into());
    };
    if !valid_name(name) {
        return Err("task plugin names must use letters, digits, underscores, or hyphens".into());
    }
    if crate::workflow::is_standard_task(name) {
        return Err(format!("task {name:?} already has a standard backend").into());
    }
    let executable = fs::canonicalize(Path::new(executable))?;
    if !executable.is_file() {
        return Err(format!("expected an executable file at {}", executable.display()).into());
    }
    let registration = serde_json::to_vec_pretty(&Registration { executable })?;
    let directory = directory()?;
    fs::create_dir_all(&directory)?;
    let path = directory.join(format!("{name}.json"));
    let staged = directory.join(format!(".{name}.tmp"));
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&staged)?;
    let installed = (|| -> io::Result<()> {
        if path.try_exists()? {
            return Err(io::Error::new(
                ErrorKind::AlreadyExists,
                "task is already registered",
            ));
        }
        file.write_all(&registration)?;
        drop(file);
        // Exclusive staging prevents two registration commands from writing this name.
        fs::rename(&staged, &path)
    })();
    if let Err(error) = installed {
        fs::remove_file(&staged)?;
        return Err(format!("register task {name:?} at {}: {error}", path.display()).into());
    }
    println!("Registered {name} in {}", path.display());
    Ok(())
}
