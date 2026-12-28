#[path = "../discovery.rs"]
mod discovery;

use discovery::Component;
use std::io;

fn entries(items: &[Component]) -> String {
    items
        .iter()
        .enumerate()
        .map(|(i, t)| format!("(task_{i}, {:?}, {:?}),\n", t.name, t.path))
        .collect()
}

fn main() -> io::Result<()> {
    let discovery::Providers {
        universal,
        scoped: providers,
    } = discovery::providers()?;
    let mut code = format!("universal!({});\n", entries(&universal));
    let mut clouds = String::new();
    for (i, (provider, tasks)) in providers.iter().enumerate() {
        let name = &provider.name;
        let source = &provider.path;
        let tasks = entries(tasks);
        // AWS has a separate account scheduler and regional session type.
        if name == "aws" {
            code.push_str(&format!(
                "pub(crate) mod aws {{ include!({source:?}); scoped_tasks!({tasks}); }}\n"
            ));
        } else {
            clouds.push_str(&format!(
                "(provider_{i}, Provider{i}, {name:?}, {source:?}, [{tasks}]),\n"
            ));
        }
    }
    code.push_str(&format!("clouds!({clouds});"));
    discovery::emit("providers.rs", code)
}
