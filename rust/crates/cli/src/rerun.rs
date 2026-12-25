use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::error::Error;
use std::io;

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::results::is_unsuccessful;

#[derive(Deserialize)]
pub(crate) struct Request {
    targets: Vec<Target>,
    failures: Vec<Value>,
}

#[derive(Deserialize)]
struct Target {
    name: String,
    regions: Option<Vec<String>>,
    tasks: Vec<Task>,
}

#[derive(Deserialize)]
struct Task {
    id: String,
    depends_on: Vec<String>,
    usable: bool,
}

#[derive(Serialize)]
pub(crate) struct Scope<'a> {
    pub target_index: usize,
    pub entity_id: Option<&'a str>,
    pub regions: Option<Vec<&'a str>>,
    pub task_indices: Option<Vec<usize>>,
    pub dry_run: bool,
}

pub fn plan_stdin() -> Result<(), Box<dyn Error>> {
    let request: Request = serde_json::from_reader(io::stdin().lock())?;
    serde_json::to_writer(io::stdout().lock(), &plan(&request)?)?;
    Ok(())
}

pub(crate) fn plan(request: &Request) -> Result<Vec<Scope<'_>>, &'static str> {
    let mut by_target = HashMap::<&str, Vec<&Value>>::new();
    for record in &request.failures {
        if let Some(name) = nonempty_string(record, "target") {
            by_target.entry(name).or_default().push(record);
        }
    }

    let mut scopes = Vec::new();
    for (target_index, target) in request.targets.iter().enumerate() {
        let Some(records) = by_target.get(target.name.as_str()) else {
            continue;
        };
        if records
            .iter()
            .any(|record| record["entity_type"] == "configured_target")
        {
            scopes.push(scope(target_index, target, None, records)?);
            continue;
        }
        let mut by_entity = BTreeMap::<&str, Vec<&Value>>::new();
        for &record in records {
            if let Some(entity_id) = nonempty_string(record, "entity_id") {
                by_entity.entry(entity_id).or_default().push(record);
            }
        }
        for (entity_id, records) in by_entity {
            scopes.push(scope(target_index, target, Some(entity_id), &records)?);
        }
    }
    Ok(scopes)
}

fn scope<'a>(
    target_index: usize,
    target: &'a Target,
    entity_id: Option<&'a str>,
    records: &[&'a Value],
) -> Result<Scope<'a>, &'static str> {
    let mut scope = Scope {
        target_index,
        entity_id,
        regions: None,
        task_indices: None,
        dry_run: records.iter().any(|record| record["dry_run"] == true),
    };
    let task_records: Vec<_> = records
        .iter()
        .copied()
        .filter(|record| record["record_type"] == "task" && is_unsuccessful(record))
        .collect();
    if let Some(entity_id) = entity_id {
        // An entity failure without a failed task needs the entire original scope.
        if !task_records
            .iter()
            .any(|record| record["entity_id"].as_str() == Some(entity_id))
        {
            return Ok(scope);
        }
        let failed_regions: BTreeSet<_> = task_records
            .iter()
            .filter_map(|record| nonempty_string(record, "region"))
            .collect();
        if !failed_regions.is_empty() {
            let configured: Vec<_> = target
                .regions
                .iter()
                .flatten()
                .map(String::as_str)
                .filter(|region| failed_regions.contains(region))
                .collect();
            scope.regions = Some(if configured.is_empty() {
                failed_regions.into_iter().collect()
            } else {
                configured
            });
        }
    }
    let selected = task_records
        .iter()
        .filter_map(|record| nonempty_string(record, "task_id"));
    let indices = task_indices(&target.tasks, selected)?;
    if !indices.is_empty() {
        scope.task_indices = Some(indices);
    }
    Ok(scope)
}

fn task_indices<'a>(
    tasks: &'a [Task],
    selected: impl Iterator<Item = &'a str>,
) -> Result<Vec<usize>, &'static str> {
    let by_id: HashMap<_, _> = tasks
        .iter()
        .filter(|task| task.usable)
        .map(|task| (task.id.as_str(), task))
        .collect();
    let mut expanded = HashSet::new();
    let mut active = HashSet::new();
    let mut stack: Vec<_> = selected.map(|id| (id, false)).collect();
    while let Some((id, done)) = stack.pop() {
        if done {
            active.remove(id);
            expanded.insert(id);
        } else if let Some(task) = by_id.get(id)
            && !expanded.contains(id)
        {
            if !active.insert(id) {
                return Err("cyclic rerun dependencies require the Python planner");
            }
            stack.push((id, true));
            stack.extend(task.depends_on.iter().map(|dep| (dep.as_str(), false)));
        }
    }
    Ok(tasks
        .iter()
        .enumerate()
        .filter_map(|(index, task)| expanded.contains(task.id.as_str()).then_some(index))
        .collect())
}

fn nonempty_string<'a>(record: &'a Value, key: &str) -> Option<&'a str> {
    record[key].as_str().filter(|value| !value.is_empty())
}
