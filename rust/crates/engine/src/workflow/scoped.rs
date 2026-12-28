use std::cell::{Cell, RefCell};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::rc::Rc;
use std::str::FromStr;
use std::time::Instant;

use crate::providers::ScopedTarget;
use anvil_task_contract::{Invocation, ProtocolResult, TaskResult, TaskStatus};
use futures_util::{StreamExt, stream::FuturesUnordered};
use serde_json::{Map, Value, json};
use tokio::sync::OnceCell;

use super::{
    Dispatch, Execution, Progress, SettledTask, Task, TimedTask, dependencies,
    dependencies::TaskGraph, timestamp, unsuccessful,
};
use crate::providers::aws::{Account, AwsPlan, AwsRuntime, RegionalSession};

#[derive(Clone, Copy, Default, Eq, Ord, PartialEq, PartialOrd)]
pub(crate) enum Scope {
    #[default]
    Region,
    Target,
    ConfiguredTarget,
}

impl FromStr for Scope {
    type Err = Box<dyn std::error::Error + Send + Sync>;

    fn from_str(value: &str) -> Result<Self, Self::Err> {
        match value {
            "region" => Ok(Self::Region),
            "target" => Ok(Self::Target),
            "configured_target" => Ok(Self::ConfiguredTarget),
            _ => Err(format!("unknown task scope {value:?}").into()),
        }
    }
}

pub(super) struct ScopedExecution<'a> {
    pub aws_dispatch: Option<&'a super::TaskDispatch>,
    pub provider: &'a str,
    pub tasks: &'a [Task],
    pub graph: &'a TaskGraph<'a>,
    pub scopes: &'a [Scope],
    pub metadata: &'a [Map<String, Value>],
    pub max_workers: usize,
    pub max_parallel_regions: usize,
    pub dry_run: bool,
    pub fail_fast: bool,
    pub stopped: &'a Cell<bool>,
    pub adapter_dependencies: bool,
}

struct Instance {
    task: usize,
    account: usize,
    region: usize,
    parents: Vec<usize>,
    children: Vec<usize>,
    prerequisites: usize,
}

struct Topology {
    instances: Vec<Instance>,
    stages: Vec<usize>,
    admission: Vec<usize>,
    queue_by_entity: bool,
}

impl Topology {
    fn plan(
        execution: &ScopedExecution<'_>,
        targets: &[ScopedTarget],
        has_configured_target: bool,
    ) -> ProtocolResult<Self> {
        let tasks = execution.tasks;
        let scopes = execution.scopes;
        let accounts = targets.len();
        let region_offsets: Vec<_> = std::iter::once(0)
            .chain(targets.iter().scan(0, |offset, target| {
                *offset += target.regions.len();
                Some(*offset)
            }))
            .collect();
        let mut instances = Vec::<Instance>::new();
        let mut ranges = vec![0..0; tasks.len()];
        let mut stages = vec![0; tasks.len()];
        let mut task_order = vec![0; tasks.len()];
        for (order, &task) in execution.graph.order().iter().enumerate() {
            task_order[task] = order;
            let scope = scopes[task];
            let dependencies: Vec<_> = tasks[task]
                .depends_on
                .iter()
                .map(|id| execution.graph.index(id))
                .collect();
            stages[task] = dependencies
                .iter()
                .map(|&parent| stages[parent] + usize::from(scope > scopes[parent]))
                .max()
                .unwrap_or_default();
            let start = instances.len();
            let account_range = match scope {
                Scope::Region | Scope::Target => 0..accounts,
                Scope::ConfiguredTarget => {
                    if !has_configured_target {
                        return Err(
                            "configured-target tasks require a concrete configured-target identity"
                                .into(),
                        );
                    }
                    accounts..accounts + 1
                }
            };
            for account in account_range {
                let region_count = match scope {
                    Scope::Region => targets[account].regions.len(),
                    _ => 1,
                };
                for region in 0..region_count {
                    let mut parents = Vec::new();
                    for &parent in &dependencies {
                        let range = &ranges[parent];
                        let matches = match (scopes[parent], scope) {
                            (Scope::ConfiguredTarget, _) | (_, Scope::ConfiguredTarget) => {
                                range.clone()
                            }
                            (Scope::Target, _) => range.start + account..range.start + account + 1,
                            (Scope::Region, Scope::Target) => {
                                range.start + region_offsets[account]
                                    ..range.start + region_offsets[account + 1]
                            }
                            (Scope::Region, Scope::Region) => {
                                let index = range.start + region_offsets[account] + region;
                                index..index + 1
                            }
                        };
                        if matches.is_empty() {
                            return Err(format!(
                                "task {:?} has no matching instance of dependency {:?}",
                                tasks[task].id(),
                                tasks[parent].id()
                            )
                            .into());
                        }
                        parents.extend(matches);
                    }
                    let index = instances.len();
                    for &parent in &parents {
                        instances[parent].children.push(index);
                    }
                    instances.push(Instance {
                        task,
                        account,
                        region,
                        prerequisites: parents.len(),
                        parents,
                        children: Vec::new(),
                    });
                }
            }
            ranges[task] = start..instances.len();
        }
        // Python queues whole entities unless the workflow needs a task graph.
        let queue_by_entity =
            !scopes.contains(&Scope::ConfiguredTarget) && stages.iter().all(|&stage| stage == 0);
        if queue_by_entity {
            let mut last_target_task = vec![None; accounts];
            for (index, instance) in instances.iter().enumerate() {
                if scopes[instance.task] == Scope::Target {
                    last_target_task[instance.account] = Some(index);
                }
            }
            for index in 0..instances.len() {
                let instance = &instances[index];
                if scopes[instance.task] == Scope::Region
                    && let Some(prerequisite) = last_target_task[instance.account]
                    && !instance.parents.contains(&prerequisite)
                {
                    instances[prerequisite].children.push(index);
                    instances[index].prerequisites += 1;
                }
            }
        }
        let mut ordinary: Vec<_> = (0..instances.len())
            .filter(|&index| instances[index].account != accounts)
            .collect();
        ordinary.sort_unstable_by_key(|&index| {
            let instance = &instances[index];
            (instance.account, instance.region, task_order[instance.task])
        });
        let mut ordinary = ordinary.into_iter();
        let mut admission = vec![0; instances.len()];
        for (order, instance) in instances.iter().enumerate() {
            let index = if instance.account == accounts {
                order
            } else {
                ordinary.next().expect("one position per ordinary task")
            };
            admission[index] = order;
        }
        Ok(Self {
            instances,
            stages,
            admission,
            queue_by_entity,
        })
    }
}

struct AccountRuntime {
    runtime: OnceCell<Result<AwsRuntime, String>>,
    sessions: Vec<RefCell<Option<Rc<RegionalSession>>>>,
}

impl AccountRuntime {
    fn new(region_count: usize) -> Self {
        Self {
            runtime: OnceCell::new(),
            sessions: (0..region_count).map(|_| RefCell::new(None)).collect(),
        }
    }
}

impl Execution<'_> {
    pub(super) async fn run_scoped(
        &self,
        plan: &AwsPlan,
        progress: &Progress,
        events: Option<&super::events::Events>,
    ) -> ProtocolResult<(bool, Vec<Value>, Vec<TimedTask>)> {
        let coordinate = |account: &Account, kind: &str| ScopedTarget {
            id: account.id.clone(),
            name: account.name.clone(),
            kind: kind.to_owned(),
            regions: plan.regions.clone(),
            metadata: json!({
                "account_id": account.id,
                "account_alias": account.name,
                "is_management": account.is_management,
                "access_strategy": account.access.as_str(),
            })
            .as_object()
            .expect("AWS metadata is an object")
            .clone(),
        };
        let targets: Vec<_> = plan
            .accounts
            .iter()
            .map(|account| coordinate(account, "account"))
            .collect();
        let configured = plan
            .configured_account
            .as_ref()
            .map(|account| coordinate(account, "configured_target"));
        let accounts: Vec<&Account> = plan
            .accounts
            .iter()
            .chain(plan.configured_account.iter())
            .collect();
        let runtimes: Vec<_> = accounts
            .iter()
            .map(|_| RefCell::new(None::<Rc<AccountRuntime>>))
            .collect();
        let execution = ScopedExecution {
            aws_dispatch: Some(&self.dispatch),
            provider: "aws",
            tasks: &self.target.tasks,
            graph: &self.graph,
            scopes: &self.scopes,
            metadata: &self.metadata,
            max_workers: self.target.max_workers,
            max_parallel_regions: self.target.max_parallel_regions,
            dry_run: self.dry_run,
            fail_fast: self.target.fail_fast,
            stopped: &self.stopped,
            adapter_dependencies: false,
        };
        execution
            .run(
                &targets,
                configured.as_ref(),
                events,
                |_| progress.complete_account(),
                |target, region, target_finished| {
                    if target_finished {
                        runtimes[target].take();
                    } else if let Some(cache) = runtimes[target].borrow().as_ref() {
                        cache.sessions[region].take();
                    }
                },
                async |task, target, region, invocation, _| {
                    let account = accounts[target];
                    let cache =
                        Rc::clone(runtimes[target].borrow_mut().get_or_insert_with(|| {
                            Rc::new(AccountRuntime::new(plan.regions.len()))
                        }));
                    let runtime = cache
                        .runtime
                        .get_or_init(|| async {
                            plan.open_account(account, &self.target.provider.options)
                                .await
                                .map_err(|error| error.to_string())
                        })
                        .await;
                    match runtime {
                        Ok(runtime) => {
                            let session =
                                if matches!(self.dispatch.backends[task], Dispatch::Native) {
                                    Some(Rc::clone(
                                        cache.sessions[region].borrow_mut().get_or_insert_with(
                                            || Rc::new(runtime.open_region(&plan.regions[region])),
                                        ),
                                    ))
                                } else {
                                    None
                                };
                            self.invoke(task, invocation, plan, account, session.as_deref())
                                .await
                        }
                        Err(error) => (TaskResult::failure(&invocation, error.clone()), None),
                    }
                },
            )
            .await
    }
}

impl ScopedExecution<'_> {
    pub(super) async fn run(
        &self,
        ordinary: &[ScopedTarget],
        configured: Option<&ScopedTarget>,
        events: Option<&super::events::Events>,
        mut on_target_complete: impl FnMut(usize),
        mut on_coordinate_complete: impl FnMut(usize, usize, bool),
        dispatch: impl AsyncFn(
            usize,
            usize,
            usize,
            Invocation,
            Vec<Value>,
        ) -> (TaskResult, Option<&'static str>),
    ) -> ProtocolResult<(bool, Vec<Value>, Vec<TimedTask>)> {
        let topology = Topology::plan(self, ordinary, configured.is_some())?;
        let targets: Vec<_> = ordinary.iter().chain(configured).collect();
        let mut results: Vec<Option<SettledTask>> =
            (0..topology.instances.len()).map(|_| None).collect();
        let mut remaining: Vec<_> = topology
            .instances
            .iter()
            .map(|instance| instance.prerequisites)
            .collect();
        let mut ready: BTreeSet<_> = remaining
            .iter()
            .enumerate()
            .filter(|&(_, count)| *count == 0)
            .map(|(index, _)| (topology.admission[index], index))
            .collect();
        let mut active = FuturesUnordered::new();
        let mut coordinates = HashSet::new();
        let mut active_accounts = HashMap::<&str, usize>::new();
        let queue_entities = self.fail_fast && topology.queue_by_entity;
        let admitted = vec![Cell::new(!queue_entities); targets.len()];
        let active_entities = Cell::new(0);
        let failed_entities = vec![Cell::new(false); targets.len()];
        let record_failure = |account: usize, status: TaskStatus| {
            if self.fail_fast && unsuccessful(status) {
                if queue_entities {
                    failed_entities[account].set(true);
                } else {
                    self.stopped.set(true);
                }
            }
        };
        let mut account_tasks = vec![0; targets.len()];
        let mut coordinate_tasks: Vec<_> = targets
            .iter()
            .map(|target| vec![0; target.regions.len()])
            .collect();
        let mut members = vec![Vec::new(); targets.len()];
        let mut entities = vec![None; ordinary.len()];
        for (index, instance) in topology.instances.iter().enumerate() {
            members[instance.account].push(index);
            account_tasks[instance.account] += 1;
            coordinate_tasks[instance.account][instance.region] += 1;
        }
        let mut complete = |index: usize,
                            results: &mut [Option<SettledTask>]|
         -> ProtocolResult<()> {
            let Instance {
                account, region, ..
            } = topology.instances[index];
            account_tasks[account] -= 1;
            coordinate_tasks[account][region] -= 1;
            let account_finished = account_tasks[account] == 0;
            if coordinate_tasks[account][region] == 0 {
                on_coordinate_complete(account, region, account_finished);
            }
            if account < ordinary.len() && account_finished && admitted[account].get() {
                if queue_entities {
                    active_entities.set(active_entities.get() - 1);
                    if failed_entities[account].get() {
                        self.stopped.set(true);
                    }
                }
                let indices = &mut members[account];
                indices.sort_unstable_by_key(|&index| {
                    let instance = &topology.instances[index];
                    (
                        topology.stages[instance.task],
                        self.scopes[instance.task] == Scope::Region,
                        instance.region,
                        index,
                    )
                });
                let tasks: Vec<_> = indices
                    .iter()
                    .map(|&index| &results[index].as_ref().expect("settled account").timed)
                    .collect();
                let account_index = account;
                let account = targets[account_index];
                let status = if tasks.iter().any(|task| task.status == TaskStatus::Error) {
                    "error"
                } else if tasks.iter().any(|task| {
                    task.status == TaskStatus::Interrupted
                        || task.skip_reason.as_deref() == Some("cancelled_before_start")
                }) {
                    "interrupted"
                } else {
                    "success"
                };
                let started_at = tasks
                    .iter()
                    .map(|task| task.started_at.as_str())
                    .min()
                    .expect("completed account");
                let ended_at = tasks
                    .iter()
                    .map(|task| task.ended_at.as_str())
                    .max()
                    .expect("completed account");
                let mut entity = json!({
                    "id": account.id,
                    "name": account.name,
                    "type": account.kind,
                    "provider": self.provider,
                    "metadata": account.metadata,
                    "status": status,
                    "started_at": started_at,
                    "ended_at": ended_at,"duration_seconds": crate::benchmark::window(started_at,ended_at),
                    "tasks": tasks,
                    "error": null,
                });

                if let Some(events) = events {
                    events.complete(&mut entity)?;
                    // A configured-target task can still depend on a completed account.
                    for &index in indices.iter() {
                        if topology.instances[index]
                            .children
                            .iter()
                            .all(|&child| results[child].is_some())
                        {
                            let task = &mut results[index].as_mut().expect("settled account").timed;
                            task.result = None;
                            task.actions.clear();
                        }
                    }
                }
                entities[account_index] = Some(entity);
                on_target_complete(account_index);
            }
            Ok(())
        };
        let worker_limit = self.max_workers.saturating_mul(self.max_parallel_regions);

        let mut started = HashSet::new();
        let mut settled = 0;
        while settled < results.len() {
            let mut deferred = Vec::new();
            while active.len() < worker_limit {
                let Some((priority, index)) = ready.pop_first() else {
                    break;
                };
                let instance = &topology.instances[index];
                let account = targets[instance.account];
                let coordinate = (account.id.as_str(), instance.region);
                let needs_admission = !admitted[instance.account].get()
                    && !self.stopped.get()
                    && !anvil_cancellation::requested();
                let account_count = active_accounts
                    .get(coordinate.0)
                    .copied()
                    .unwrap_or_default();
                if coordinates.contains(&coordinate)
                    || account_count >= self.max_parallel_regions
                    || (account_count == 0 && active_accounts.len() >= self.max_workers)
                    || (needs_admission && active_entities.get() >= self.max_workers)
                {
                    deferred.push((priority, index));
                    continue;
                }
                // Keep polling active work and admit ready native tasks while
                // Python is saturated. Awaiting a permit here would deadlock.
                let slot = match self.aws_dispatch.and_then(|d| d.slots(instance.task)) {
                    Some(slots) => {
                        let Ok(permit) = slots.try_acquire() else {
                            deferred.push((priority, index));
                            continue;
                        };
                        Some(permit)
                    }
                    None => None,
                };
                if needs_admission {
                    admitted[instance.account].set(true);
                    active_entities.set(active_entities.get() + 1);
                }
                if let Some(events) = events
                    && admitted[instance.account].get()
                    && instance.account < ordinary.len()
                    && started.insert(instance.account)
                {
                    events.start(&account.id)?;
                }
                let task = &self.tasks[instance.task];
                let mut invocation = Invocation {
                    task_id: task.id().to_owned(),
                    task_name: task.name.clone(),
                    provider: self.provider.to_owned(),
                    execution_target_id: account.id.clone(),
                    execution_target_name: account.name.clone(),
                    execution_target_type: account.kind.clone(),
                    region: account.regions[instance.region].clone(),
                    dry_run: self.dry_run,
                    metadata: self.metadata[instance.task].clone(),
                    dependency_data: Default::default(),
                    dependency_task_results: Vec::new(),
                    aws_session: None,
                };
                let task_started_at = timestamp();
                let task_started = Instant::now();
                let parents = || {
                    instance.parents.iter().map(|&parent| {
                        results[parent]
                            .as_ref()
                            .expect("ready dependencies are settled")
                    })
                };
                let stopped = self.stopped.get() || failed_entities[instance.account].get();
                let (skip_reason, activated) = dependencies::eligibility(task, parents(), stopped);
                let immediate = if let Some(reason) = skip_reason {
                    Some(TaskResult::skipped(&invocation, reason))
                } else if self.adapter_dependencies {
                    None
                } else {
                    dependencies::inputs(task, &mut invocation, |id| {
                        let task = self.graph.index(id);
                        instance
                            .parents
                            .iter()
                            .copied()
                            .zip(parents())
                            .filter(|(parent, _)| topology.instances[*parent].task == task)
                            .map(|(_, parent)| &parent.timed)
                            .collect()
                    })
                    .err()
                    .map(|error| TaskResult::failure(&invocation, error.to_string()))
                };
                if let Some(result) = immediate {
                    record_failure(instance.account, result.status);
                    self.settle_scoped(
                        &topology,
                        &mut results,
                        &mut remaining,
                        &mut ready,
                        index,
                        SettledTask {
                            timed: TimedTask::finish(result, None, task_started_at, task_started),
                            activated,
                        },
                    );
                    settled += 1;
                    complete(index, &mut results)?;
                    continue;
                }
                coordinates.insert(coordinate);
                *active_accounts.entry(coordinate.0).or_default() += 1;
                let dependencies = if self.adapter_dependencies {
                    parents()
                        .map(|parent| serde_json::to_value(&parent.timed))
                        .collect::<Result<_, _>>()?
                } else {
                    Vec::new()
                };
                let call = &dispatch;
                active.push(async move {
                    let _slot = slot;
                    let _coordinate = crate::benchmark::enter();
                    let (result, engine) = call(
                        instance.task,
                        instance.account,
                        instance.region,
                        invocation,
                        dependencies,
                    )
                    .await;
                    (
                        index,
                        coordinate,
                        SettledTask {
                            timed: TimedTask::finish(result, engine, task_started_at, task_started),
                            activated,
                        },
                    )
                });
            }
            ready.extend(deferred);
            if settled == results.len() {
                break;
            }
            let (index, coordinate, result) = active
                .next()
                .await
                .ok_or("task scheduler could not make progress")?;
            coordinates.remove(&coordinate);
            let count = active_accounts
                .get_mut(coordinate.0)
                .expect("active coordinate has an account");
            *count -= 1;
            if *count == 0 {
                active_accounts.remove(coordinate.0);
            }
            record_failure(topology.instances[index].account, result.timed.status);
            self.settle_scoped(
                &topology,
                &mut results,
                &mut remaining,
                &mut ready,
                index,
                result,
            );
            settled += 1;
            complete(index, &mut results)?;
        }
        let mut configured = Vec::new();
        let mut succeeded = true;
        for (index, result) in results.into_iter().enumerate() {
            let task = result.expect("all task instances settled").timed;
            succeeded &= !unsuccessful(task.status);
            if self.scopes[topology.instances[index].task] == Scope::ConfiguredTarget {
                configured.push(task);
            }
        }
        Ok((
            succeeded,
            entities.into_iter().flatten().collect(),
            configured,
        ))
    }

    fn settle_scoped(
        &self,
        topology: &Topology,
        results: &mut [Option<SettledTask>],
        remaining: &mut [usize],
        ready: &mut BTreeSet<(usize, usize)>,
        index: usize,
        result: SettledTask,
    ) {
        results[index] = Some(result);
        for &child in &topology.instances[index].children {
            remaining[child] -= 1;
            if remaining[child] == 0 {
                ready.insert((topology.admission[child], child));
            }
        }
    }
}
