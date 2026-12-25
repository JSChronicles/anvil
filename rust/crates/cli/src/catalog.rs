use std::collections::{BTreeSet, HashSet};
use std::io;

use serde::{Deserialize, Serialize};

#[derive(Deserialize)]
struct Task {
    name: String,
    source: String,
}

#[derive(Deserialize)]
struct Query {
    tasks: Vec<Task>,
    #[serde(flatten)]
    operation: Operation,
}

#[derive(Deserialize)]
#[serde(tag = "operation", rename_all = "snake_case")]
enum Operation {
    List,
    Detail { name: String },
    Select { names: Vec<String> },
}

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
enum Reply {
    Listing(String),
    Matches(Vec<usize>),
    Error(String),
}

pub fn query_stdin() -> serde_json::Result<()> {
    let query: Query = serde_json::from_reader(io::stdin().lock())?;
    let reply = match query.operation {
        Operation::List => Reply::Listing(listing(&query.tasks)),
        Operation::Detail { name } => detail(&query.tasks, &name),
        Operation::Select { names } => select(&query.tasks, &names),
    };
    serde_json::to_writer(io::stdout().lock(), &reply)
}

fn listing(tasks: &[Task]) -> String {
    let mut output = String::from("Available tasks:\n");
    let mut current_source = None;
    for task in tasks {
        let source = task.source.as_str();
        if current_source != Some(source) {
            if current_source.is_some() {
                output.push('\n');
            }
            output.push_str(source);
            output.push_str(":\n");
            current_source = Some(source);
        }
        output.push_str("  - ");
        output.push_str(&task.name);
        output.push('\n');
    }
    output
}

fn detail(tasks: &[Task], name: &str) -> Reply {
    let matches = matching_indices(tasks, &HashSet::from([name]));
    match matches.as_slice() {
        [] => Reply::Error(format!(
            "Unknown task: {name}. Available tasks: {}",
            available_display(tasks)
        )),
        [_] => Reply::Matches(matches),
        _ => {
            let sources = matches
                .iter()
                .map(|&index| tasks[index].source.as_str())
                .collect::<Vec<_>>()
                .join(", ");
            Reply::Error(format!(
                "Task '{name}' is ambiguous; found in multiple sources: {sources}"
            ))
        }
    }
}

fn select(tasks: &[Task], names: &[String]) -> Reply {
    let available: HashSet<_> = tasks.iter().map(|task| task.name.as_str()).collect();
    let unknown: Vec<_> = names
        .iter()
        .map(String::as_str)
        .filter(|name| !available.contains(name))
        .collect();
    if !unknown.is_empty() {
        return Reply::Error(format!(
            "Unknown task(s): {}. Available tasks: {}",
            unknown.join(", "),
            available_display(tasks)
        ));
    }
    let requested = names.iter().map(String::as_str).collect();
    Reply::Matches(matching_indices(tasks, &requested))
}

fn matching_indices(tasks: &[Task], names: &HashSet<&str>) -> Vec<usize> {
    tasks
        .iter()
        .enumerate()
        .filter_map(|(index, task)| names.contains(task.name.as_str()).then_some(index))
        .collect()
}

fn available_display(tasks: &[Task]) -> String {
    tasks
        .iter()
        .map(|task| task.name.as_str())
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect::<Vec<_>>()
        .join(", ")
}
