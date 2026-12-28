//! Shared Cargo-time discovery. Only paths are inspected. Rust checks the contracts.
use std::{
    fs, io,
    path::{Path, PathBuf},
};

pub struct Component {
    pub name: String,
    pub path: PathBuf,
}

pub fn children(root: &Path, providers: bool) -> io::Result<Vec<Component>> {
    let mut items = Vec::new();
    if !root.try_exists()? {
        return Ok(items);
    }
    println!("cargo:rerun-if-changed={}", root.display());
    for entry in fs::read_dir(root)? {
        let entry = entry?;
        let path = entry.path();
        let ty = entry.file_type()?;
        let (name, file) = if providers {
            if !ty.is_dir() || entry.file_name() == "tasks" {
                continue;
            }
            (path.file_name(), path.join("provider.rs"))
        } else {
            if !ty.is_file() || path.extension().is_none_or(|ext| ext != "rs") {
                continue;
            }
            (path.file_stem(), path.clone())
        };
        let name = name
            .and_then(|n| n.to_str())
            .ok_or_else(|| io::Error::other("invalid component filename"))?;
        if name.starts_with('_') {
            continue;
        }
        if !file.is_file()
            || name.is_empty()
            || name.starts_with('-')
            || !name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        {
            return Err(io::Error::other(format!(
                "invalid component: {}",
                file.display()
            )));
        }
        items.push(Component {
            name: name.into(),
            path: file.canonicalize()?,
        });
    }
    items.sort_by(|a, b| a.name.cmp(&b.name));
    Ok(items)
}

pub struct Providers {
    pub universal: Vec<Component>,
    pub scoped: Vec<(Component, Vec<Component>)>,
}

pub fn providers() -> io::Result<Providers> {
    let root = Path::new("../engine/src/providers");
    let universal = children(&root.join("tasks"), false)?;
    let mut scoped = Vec::new();
    for provider in children(root, true)? {
        let tasks = children(&root.join(&provider.name).join("tasks"), false)?;
        for task in &tasks {
            if universal.iter().any(|u| u.name == task.name) {
                return Err(io::Error::other(format!(
                    "{} duplicates universal task {}",
                    provider.name, task.name
                )));
            }
        }
        scoped.push((provider, tasks));
    }
    Ok(Providers { universal, scoped })
}

pub fn emit(name: &str, contents: String) -> io::Result<()> {
    let out = PathBuf::from(std::env::var_os("OUT_DIR").unwrap()).join(name);
    if fs::read_to_string(&out).ok().as_ref() != Some(&contents) {
        fs::write(out, contents)?;
    }
    Ok(())
}
