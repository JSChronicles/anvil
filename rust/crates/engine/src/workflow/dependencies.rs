use std::collections::{HashMap, HashSet, VecDeque};

use anvil_task_contract::{ProtocolResult, TaskStatus};
use serde::Deserialize;
use serde_json::Value;

use super::{SettledTask, Task, TimedTask};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct DataReference {
    task_id: String,
    path: Option<String>,
}

pub(super) struct TaskGraph<'a> {
    by_id: HashMap<&'a str, usize>,
    order: Vec<usize>,
}

impl<'a> TaskGraph<'a> {
    pub(super) fn plan(tasks: &'a [Task]) -> ProtocolResult<Self> {
        let by_id: HashMap<_, _> = tasks
            .iter()
            .enumerate()
            .map(|(index, task)| (task.id(), index))
            .collect();
        if tasks.is_empty()
            || by_id.len() != tasks.len()
            || by_id.keys().any(|id| id.trim().is_empty())
        {
            return Err("provide at least one task with a unique, nonempty ID".into());
        }
        let mut children = vec![Vec::new(); tasks.len()];
        let mut indegree = Vec::with_capacity(tasks.len());
        for (index, task) in tasks.iter().enumerate() {
            let direct: HashSet<_> = task.depends_on.iter().map(String::as_str).collect();
            if direct.len() != task.depends_on.len() {
                return Err(format!("task {:?} has duplicate dependencies", task.id()).into());
            }
            if task.always_run && direct.is_empty() {
                return Err(
                    format!("task {:?} sets always_run without dependencies", task.id()).into(),
                );
            }
            for dependency in &task.depends_on {
                let Some(&parent) = by_id.get(dependency.as_str()) else {
                    return Err(format!(
                        "task {:?} depends on unknown task ID {dependency:?}",
                        task.id()
                    )
                    .into());
                };
                if parent == index {
                    return Err(format!("task {:?} cannot depend on itself", task.id()).into());
                }
                children[parent].push(index);
            }
            for (name, reference) in &task.dependency_data {
                if name.is_empty() || !direct.contains(reference.task_id.as_str()) {
                    return Err(format!("task {:?} dependency_data.{name} requires a named input and a direct dependency", task.id()).into());
                }
                if let Some(path) = &reference.path
                    && !valid_path(path)
                {
                    return Err(format!(
                        "task {:?} dependency_data.{name} has invalid path {path:?}",
                        task.id()
                    )
                    .into());
                }
            }
            indegree.push(direct.len());
        }

        let mut ready: VecDeque<_> = (0..tasks.len())
            .filter(|&index| indegree[index] == 0)
            .collect();
        let mut order = Vec::with_capacity(tasks.len());
        while let Some(index) = ready.pop_front() {
            order.push(index);
            for &child in &children[index] {
                indegree[child] -= 1;
                if indegree[child] == 0 {
                    ready.push_back(child);
                }
            }
        }
        if order.len() != tasks.len() {
            return Err("cycle detected in task dependencies".into());
        }
        Ok(Self { by_id, order })
    }

    pub(super) fn order(&self) -> &[usize] {
        &self.order
    }

    pub(super) fn index(&self, id: &str) -> usize {
        self.by_id[id]
    }

    fn settled<'b>(&self, id: &str, results: &'b [Option<SettledTask>]) -> &'b SettledTask {
        results[self.by_id[id]]
            .as_ref()
            .expect("dependency already settled")
    }

    pub(super) fn eligibility(
        &self,
        task: &Task,
        results: &[Option<SettledTask>],
        stopped: bool,
    ) -> (Option<&'static str>, bool) {
        eligibility(
            task,
            task.depends_on.iter().map(|id| self.settled(id, results)),
            stopped,
        )
    }

    pub(super) fn inputs(
        &self,
        task: &Task,
        results: &[Option<SettledTask>],
        invocation: &mut anvil_task_contract::Invocation,
    ) -> ProtocolResult<()> {
        inputs(task, invocation, |id| {
            vec![&self.settled(id, results).timed]
        })
    }
}

pub(super) fn eligibility<'a>(
    task: &Task,
    results: impl Iterator<Item = &'a SettledTask>,
    stopped: bool,
) -> (Option<&'static str>, bool) {
    let mut chain_started = false;
    let mut dependency_failed = false;
    for result in results {
        chain_started |= result.activated;
        dependency_failed |= result.timed.status != TaskStatus::Success;
    }
    if task.always_run && chain_started {
        return (None, true);
    }
    if stopped {
        return (Some("fail_fast"), chain_started);
    }
    if task.always_run || anvil_cancellation::requested() {
        // A skipped intermediate task still connects an activated parent to cleanup.
        return (Some("cancelled_before_start"), chain_started);
    }
    if dependency_failed {
        return (Some("dependency_unsuccessful"), chain_started);
    }
    (None, true)
}

pub(super) fn inputs<'a>(
    task: &Task,
    invocation: &mut anvil_task_contract::Invocation,
    producers: impl Fn(&str) -> Vec<&'a TimedTask>,
) -> ProtocolResult<()> {
    for (name, reference) in &task.dependency_data {
        let path = reference.path.as_deref();
        let mut values = producers(&reference.task_id)
            .into_iter()
            .map(|producer| match path {
                None => Ok(serde_json::to_value(producer)?),
                Some(path) => select(name, path, producer),
            })
            .collect::<ProtocolResult<Vec<_>>>()?;
        if path.is_none() {
            invocation.dependency_task_results.push(name.clone());
        }
        let value = if values.len() == 1 {
            values.remove(0)
        } else {
            Value::Array(values)
        };
        invocation.dependency_data.insert(name.clone(), value);
    }
    Ok(())
}

fn valid_path(path: &str) -> bool {
    if matches!(path, "result" | "status" | "error" | "actions") {
        return true;
    }
    path.strip_prefix("result.").is_some_and(|fields| {
        fields.split('.').all(|field| {
            let mut chars = field.bytes();
            chars
                .next()
                .is_some_and(|first| first.is_ascii_alphabetic() || first == b'_')
                && chars.all(|character| character.is_ascii_alphanumeric() || character == b'_')
        })
    })
}

fn select(name: &str, path: &str, producer: &TimedTask) -> ProtocolResult<Value> {
    match path {
        "result" => Ok(producer.result.clone().unwrap_or(Value::Null)),
        "status" => Ok(serde_json::to_value(producer.status)?),
        "error" => Ok(serde_json::to_value(&producer.error)?),
        "actions" => Ok(serde_json::to_value(&producer.actions)?),
        nested => nested
            .strip_prefix("result.")
            .expect("validated dependency path")
            .split('.')
            .try_fold(
                producer.result.as_ref().unwrap_or(&Value::Null),
                |value, key| {
                    value.get(key).ok_or_else(|| {
                        format!("dependency_data.{name} path '{path}' does not exist")
                    })
                },
            )
            .cloned()
            .map_err(Into::into),
    }
}
