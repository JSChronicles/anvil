#[path = "../discovery.rs"]
mod discovery;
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
    let discovery::Providers { universal, scoped } = discovery::providers()?;
    let names: Vec<_> = scoped.iter().map(|(p, _)| &p.name).collect();
    let mut tasks: Vec<_> = universal.iter().map(|t| ("", &t.name)).collect();
    for (provider, items) in &scoped {
        tasks.extend(items.iter().map(|t| (provider.name.as_str(), &t.name)));
    }
    discovery::emit(
        "components.rs",
        format!(
            "pub const PROVIDERS:&[&str]=&{names:?};\npub const TASKS:&[(&str,&str)]=&{tasks:?};"
        ),
    )?;
    let mut policies = String::new();
    let mut profiles = String::new();
    for (index, (provider, _)) in scoped.iter().enumerate() {
        let path = provider.path.with_file_name("profile.rs");
        if path.is_file() {
            policies.push_str(&format!("#[path={path:?}] mod policy_{index};\n"));
            profiles.push_str(&format!(
                "{0:?} => Some(({0:?},policy_{index}::PROFILE)),\n",
                provider.name
            ));
        }
    }
    discovery::emit(
        "profiles.rs",
        format!(
            "{policies}pub(super) fn profile(name:&str)->Option<(&'static str,Profile)>{{match name{{{profiles}_=>None}}}}"
        ),
    )?;
    let mut modules = String::new();
    let mut rows = String::new();
    for (index, item) in discovery::children(std::path::Path::new("src/processors"), false)?
        .iter()
        .enumerate()
    {
        modules.push_str(&format!("#[path={:?}] mod processor_{index};\n", item.path));
        rows.push_str(&format!(
            "({:?},processor_{index}::DEFAULT_OUTPUT, processor_{index}::run),\n",
            item.name
        ));
    }
    discovery::emit(
        "processors.rs",
        format!("{modules}const PROCESSORS: &[(&str,&str,Render)] = &[{rows}];"),
    )
}
