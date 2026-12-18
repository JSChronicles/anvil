use std::{fs, io};

fn main() -> io::Result<()> {
    let project = "../../../pyproject.toml";
    println!("cargo:rerun-if-changed={project}");
    let metadata = fs::read_to_string(project)?;
    let version = metadata
        .lines()
        .skip_while(|line| line.trim() != "[project]")
        .skip(1)
        .take_while(|line| !line.trim().starts_with('['))
        .find_map(|line| line.trim().strip_prefix("version = \"")?.strip_suffix('"'))
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "missing [project] version"))?;
    println!("cargo:rustc-env=ANVIL_PROJECT_VERSION={version}");
    Ok(())
}
