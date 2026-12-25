use sha2::{Digest, Sha256};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::{env, fs};

use super::Result;

const CONTRACT: &str = include_str!("../../../task-contract/src/lib.rs");
const WORKER: &str = include_str!("../../../task-contract/src/worker.rs");
const TASK: &str = r#"
use anvil_task_contract::*;
fn main() -> ProtocolResult<()> {
    let mut input=std::io::stdin().lock();
    let mut output=std::io::stdout().lock();
    write_message(&WorkerHello{protocol_version:PROTOCOL_VERSION,task_names:vec![NAME.into()]},&mut output)?;
    while let Request::Run {invocations}=read_message::<Request<Vec<Invocation>>>(&mut input)? {
        let results=invocations.iter().map(component::run).collect();
        write_message(&BatchResponse{results},&mut output)?;
    }
    Ok(())
}
"#;
const JSON: &str = r#"
fn main() -> anvil_task_contract::ProtocolResult<()> {
    // Infer ProcessorRunContext or the original JSON value from the entry point.
    let request=serde_json::from_reader(std::io::stdin().lock())?;
    let response:serde_json::Value=component::run(&request)?;
    serde_json::to_writer(std::io::stdout().lock(),&response)?;
    Ok(())
}
"#;

fn cache() -> Result<PathBuf> {
    let home = env::var_os("ANVIL_COMPONENT_CACHE")
        .filter(|cache_dir| !cache_dir.is_empty())
        .map(PathBuf::from)
        .or_else(|| env::home_dir().map(|home| home.join(".cache/anvil/components")))
        .ok_or("set ANVIL_COMPONENT_CACHE")?;
    fs::create_dir_all(&home)?;
    Ok(std::path::absolute(home)?)
}

fn update(path: &Path, text: &str) -> Result<()> {
    if fs::read_to_string(path).as_deref().ok() != Some(text) {
        fs::write(path, text)?;
    }
    Ok(())
}

pub fn compile(source: &Path, root: &Path, kind: &str, name: &str) -> Result<PathBuf> {
    let cache = cache()?;
    let source_text = fs::read(source)?;
    let wrapper = if kind == "task" {
        format!("const NAME: &str = {name:?};\n{TASK}")
    } else {
        JSON.into()
    };
    let main = format!(
        "#[path = {:?}]\nmod component;\n{wrapper}",
        source.to_str().ok_or("non-UTF8 component path")?
    );
    // Optional shared dependency declarations live in the trusted root, never beside individual tasks.
    let deps = root.join("Cargo.toml");
    let shared = if deps.try_exists()? {
        fs::read_to_string(&deps)?
    } else {
        String::new()
    };
    let component_id = Sha256::digest(main.as_bytes())
        .iter()
        .take(8)
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>();
    let manifest = format!(
        r#"[package]
name = "anvil-component-{component_id}"
version = "0.0.0"
edition = "2024"
publish = false
autobins = false
[workspace]
[lib]
name = "anvil_task_contract"
path = "lib.rs"
[[bin]]
name = "component-{component_id}"
path = "main.rs"
[dependencies.serde]
version = "1"
features = ["derive"]
[dependencies.serde_json]
version = "1"
features = ["preserve_order"]
{shared}
"#
    );
    // Serialize the shared Cargo project and publish immutable executables atomically.
    let lock = fs::File::options()
        .create(true)
        .truncate(false)
        .write(true)
        .open(cache.join("build.lock"))?;
    lock.lock()?;
    let project = cache.join("projects").join(&component_id);
    fs::create_dir_all(&project)?;
    update(&project.join("Cargo.toml"), &manifest)?;
    update(&project.join("lib.rs"), CONTRACT)?;
    update(&project.join("worker.rs"), WORKER)?;
    // Force recompilation even for edits preserving the source mtime. Cargo tracks
    // transitive modules, include_str!, dependency changes and toolchain updates.
    let key = hex(&Sha256::digest(&source_text));
    update(&project.join("main.rs"), &format!("// {key}\n{main}"))?;
    let target = cache.join("target");
    let built = Command::new("cargo")
        .current_dir(&project)
        .args([
            "build",
            "--quiet",
            "--message-format=json-render-diagnostics",
            "--target-dir",
        ])
        .arg(&target)
        .stderr(std::process::Stdio::inherit())
        .output()
        .map_err(|error| {
            format!(
                "cannot build {}. Install Rust and Cargo or use a compiled component ({error})",
                source.display()
            )
        })?;
    if !built.status.success() {
        return Err(format!("build failed for {}", source.display()).into());
    }
    if fs::read(source)? != source_text {
        return Err("source changed during build, retry".into());
    }
    let binary = format!("component-{component_id}");
    for line in std::str::from_utf8(&built.stdout)?.lines() {
        let artifact: serde_json::Value = serde_json::from_str(line)?;
        if artifact["reason"] != "compiler-artifact" || artifact["target"]["name"] != binary {
            continue;
        }
        let path = Path::new(
            artifact["executable"]
                .as_str()
                .ok_or("Cargo did not return an executable")?,
        );
        if artifact["fresh"] != true {
            crate::logging::info(&format!("Building {}", source.display()));
        }
        // Give running workers an immutable image, even when another command
        // rebuilds the component while this workflow is executing.
        let digest = hex(&Sha256::digest(fs::read(path)?));
        let output = cache.join(format!("{digest}{}", env::consts::EXE_SUFFIX));
        if !output.is_file() {
            let staged = cache.join(format!("{digest}.tmp"));
            fs::copy(path, &staged)?;
            fs::rename(staged, &output)?;
        }
        return Ok(output);
    }
    Err(format!("Cargo produced no executable for {}", source.display()).into())
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}
