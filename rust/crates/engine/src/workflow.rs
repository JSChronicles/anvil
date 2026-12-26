mod dependencies;
mod events;
mod prepared;
mod scoped;
mod workers;

pub use prepared::run as run_prepared;
pub use prepared::run_extensions;

use std::cell::{Cell, RefCell};
use std::collections::BTreeMap;
use std::collections::HashSet;
use std::fs;
use std::io::{self, Read, Write};
use std::sync::Arc;
use std::time::Instant;

use anvil_task_contract::{Invocation, ProtocolResult, TaskResult, TaskStatus};
use chrono::{SecondsFormat, Utc};
use futures_util::{StreamExt, stream};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use tokio::sync::{Mutex as AsyncMutex, Semaphore};

use crate::providers::aws::{
    Account, AwsIdentity, AwsMode, AwsOptions, AwsPlan, AwsRuntime, OrganizationDiscoveryCache,
    RegionalSession, default_regions, is_account_id, is_management_alias, run_native_task,
};
use crate::providers::{Cloud, regions::is_region_selector};
use crate::task_plugins::registered_executable;
use dependencies::{DataReference, TaskGraph};
use scoped::Scope;
use workers::WorkerPool;

const USAGE: &str = "run --config-file PATH [--include ACCOUNT ... | --exclude ACCOUNT ...] [--dry-run] [--python EXECUTABLE] [--task-executable TASK_ID=PATH]...";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    schema_version: u32,
    targets: Vec<Target>,
    #[serde(default = "default_serial_limit")]
    max_parallel_targets: usize,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Target {
    name: String,
    provider: Provider,
    include: Option<Vec<String>>,
    exclude: Option<Vec<String>>,
    #[serde(default = "default_regions")]
    regions: Vec<String>,
    #[serde(default = "default_tasks")]
    tasks: Vec<Task>,
    // The CLI applies configured processors to the standard artifacts after execution.
    #[serde(default, rename = "post_run")]
    _post_run: Vec<Value>,
    #[serde(default)]
    dry_run: bool,
    #[serde(default)]
    metadata: Map<String, Value>,
    #[serde(default = "default_max_workers")]
    max_workers: usize,
    #[serde(default = "default_serial_limit")]
    max_parallel_regions: usize,
    #[serde(default)]
    fail_fast: bool,
}

fn default_max_workers() -> usize {
    10
}

fn default_serial_limit() -> usize {
    1
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Provider {
    name: String,
    mode: AwsMode,
    #[serde(default)]
    options: AwsOptions,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Task {
    name: String,
    id: Option<String>,
    #[serde(default)]
    metadata: Map<String, Value>,
    #[serde(default)]
    depends_on: Vec<String>,
    #[serde(default)]
    always_run: bool,
    #[serde(default)]
    dependency_data: BTreeMap<String, DataReference>,
}

fn default_tasks() -> Vec<Task> {
    vec![Task {
        name: "noop".to_owned(),
        id: None,
        metadata: Map::new(),
        depends_on: Vec::new(),
        always_run: false,
        dependency_data: BTreeMap::new(),
    }]
}

struct Options<'a> {
    config_file: &'a str,
    include: Option<&'a [String]>,
    exclude: Option<&'a [String]>,
    python: Option<&'a str>,
    python_tasks: HashSet<&'a str>,
    task_scopes: BTreeMap<&'a str, Scope>,
    executables: BTreeMap<&'a str, &'a str>,
    components: BTreeMap<&'a str, &'a str>,
    dry_run: bool,
    progress: bool,
    benchmark: bool,
}

impl<'a> Options<'a> {
    fn parse(mut args: &'a [String]) -> ProtocolResult<Self> {
        let mut config_file = None;
        let mut include = None;
        let mut exclude = None;
        let mut python = None;
        let mut python_tasks = HashSet::new();
        let mut task_scopes = BTreeMap::new();
        let mut executables = BTreeMap::new();
        let mut components = BTreeMap::new();
        let mut dry_run = false;
        let mut progress = false;
        let mut benchmark = false;
        while let Some((flag, remaining)) = args.split_first() {
            if flag == "--benchmark" && !benchmark {
                benchmark = true;
                args = remaining;
                continue;
            }
            if flag == "--progress" && !progress {
                progress = true;
                args = remaining;
                continue;
            }
            if flag == "--dry-run" && !dry_run {
                dry_run = true;
                args = remaining;
                continue;
            }
            if flag == "--include" || flag == "--exclude" {
                let count = remaining
                    .iter()
                    .take_while(|value| !value.starts_with("--"))
                    .count();
                if count == 0 || include.is_some() || exclude.is_some() {
                    return Err(
                        "provide account values for only one --include or --exclude option".into(),
                    );
                }
                if flag == "--include" {
                    include = Some(&remaining[..count]);
                } else {
                    exclude = Some(&remaining[..count]);
                }
                args = &remaining[count..];
                continue;
            }
            let [value, rest @ ..] = remaining else {
                return Err(format!("expected a value for {flag}; usage: {USAGE}").into());
            };
            if flag == "--task-executable" || flag == "--task-component" {
                let (task_id, executable) = value
                    .split_once('=')
                    .filter(|(task, path)| {
                        !task.is_empty() && !path.is_empty() && !task.starts_with("--")
                    })
                    .ok_or("expected --task-executable TASK_ID=PATH")?;
                let mappings = if flag == "--task-component" {
                    &mut components
                } else {
                    &mut executables
                };
                if mappings.insert(task_id, executable).is_some() {
                    return Err(
                        format!("task {task_id:?} has more than one executable mapping").into(),
                    );
                }
                args = rest;
                continue;
            }
            if flag == "--python-task" {
                if value.starts_with("--") || !python_tasks.insert(value.as_str()) {
                    return Err("provide one distinct task name per --python-task".into());
                }
                args = rest;
                continue;
            }
            if flag == "--task-scope" {
                let (name, scope) = value.split_once('=').ok_or("expected NAME=SCOPE")?;
                if task_scopes.insert(name, scope.parse()?).is_some() {
                    return Err(format!("duplicate scope for task {name:?}").into());
                }
                args = rest;
                continue;
            }
            let location = match flag.as_str() {
                "--config-file" => &mut config_file,
                "--python" => &mut python,
                _ => return Err(format!("unknown option {flag}; usage: {USAGE}").into()),
            };
            if value.starts_with("--") || location.replace(value.as_str()).is_some() {
                return Err(format!("expected one value for {flag}; usage: {USAGE}").into());
            }
            args = rest;
        }
        Ok(Self {
            config_file: config_file.ok_or(USAGE)?,
            include,
            exclude,
            python,
            python_tasks,
            task_scopes,
            executables,
            components,
            dry_run,
            benchmark,
            progress,
        })
    }
}

enum Backend {
    Rust,
    Universal,
    Python,
    Executable(String),
}

fn standard_backend(name: &str) -> Option<Backend> {
    match name {
        name if anvil_task_contract::aws_tasks().any(|task_name| task_name == name) => {
            Some(Backend::Rust)
        }
        "noop" => Some(Backend::Python),
        _ => None,
    }
}

pub fn is_standard_task(name: &str) -> bool {
    standard_backend(name).is_some()
}

impl Task {
    fn id(&self) -> &str {
        self.id.as_deref().unwrap_or(&self.name)
    }

    fn backend(&self, options: &Options<'_>) -> ProtocolResult<Backend> {
        if matches!(self.name.as_str(), "noop" | "noop_fail")
            && (options.python.is_none() || !options.python_tasks.is_empty())
            && !options.python_tasks.contains(self.name.as_str())
            && !options.executables.contains_key(self.id())
        {
            return Ok(Backend::Universal);
        }
        if let Some(&path) = options.executables.get(self.id()) {
            return Ok(Backend::Executable(path.to_owned()));
        }
        if let Some(backend) = standard_backend(&self.name) {
            return Ok(backend);
        }
        if let Some(&path) = options.components.get(self.name.as_str()) {
            return Ok(Backend::Executable(path.to_owned()));
        }
        if let Some(executable) = registered_executable(&self.name)? {
            return Ok(Backend::Executable(executable));
        }
        if options.python_tasks.contains(self.name.as_str()) {
            return Ok(Backend::Python);
        }
        Err(format!(
            "unregistered task {:?}; use register-task-plugin to install it",
            self.name
        )
        .into())
    }
}

impl Config {
    fn read(path: &str) -> ProtocolResult<Self> {
        let from_stdin = path == "-";
        let input = if from_stdin {
            let mut input = String::new();
            io::stdin().read_to_string(&mut input)?;
            input
        } else {
            fs::read_to_string(path)?
        };
        let config: Self = serde_saphyr::from_str(&input)?;
        if config.schema_version != 2 {
            return Err("the Rust AWS runner requires schema_version 2".into());
        }
        if config.max_parallel_targets == 0 {
            return Err("max_parallel_targets must be at least 1".into());
        }
        let mut names = HashSet::new();
        if config.targets.is_empty()
            || !config.targets.iter().all(|target| {
                !target.name.trim().is_empty() && (from_stdin || names.insert(&target.name))
            })
        {
            return Err(
                "provide at least one configured target with a unique, nonempty name".into(),
            );
        }
        for target in &config.targets {
            target.validate()?;
        }
        Ok(config)
    }
}

impl Target {
    fn validate(&self) -> ProtocolResult<()> {
        let target = self;
        if target.provider.name != "aws" {
            return Err("the Rust runner currently supports the AWS provider".into());
        }
        target.provider.options.validate()?;
        if target.max_workers == 0 {
            return Err("max_workers must be at least 1".into());
        }
        if !(1..=8).contains(&target.max_parallel_regions) {
            return Err("max_parallel_regions must be between 1 and 8".into());
        }
        if target.regions.is_empty()
            || target.regions.iter().any(|region| {
                if is_region_selector(region) {
                    target.provider.mode != AwsMode::Organization
                } else {
                    !region.contains('-')
                        || !region.bytes().all(|byte| {
                            byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-'
                        })
                }
            })
            || target.regions.iter().collect::<HashSet<_>>().len() != target.regions.len()
        {
            return Err(
                "provide valid AWS regions; region selectors require organization mode".into(),
            );
        }
        if target.regions.len() > 1 && target.regions.iter().any(|region| region == "all") {
            return Err("the AWS region selector 'all' must be the only region".into());
        }
        if target.tasks.is_empty()
            || target.tasks.iter().any(|task| task.id().is_empty())
            || target
                .tasks
                .iter()
                .map(Task::id)
                .collect::<HashSet<_>>()
                .len()
                != target.tasks.len()
        {
            return Err("provide at least one task with a unique, nonempty ID".into());
        }
        Ok(())
    }
}

#[derive(Default)]
struct AccountFilters {
    include: Option<Vec<String>>,
    exclude: Option<Vec<String>>,
}

impl AccountFilters {
    fn resolve(target: &Target, options: &Options<'_>) -> ProtocolResult<Self> {
        let configured = Self {
            include: target.include.clone(),
            exclude: target.exclude.clone(),
        };
        configured.validate(target)?;
        let filters = match target.provider.mode {
            AwsMode::Organization => Self {
                include: options
                    .include
                    .map(<[String]>::to_vec)
                    .or(configured.include),
                exclude: options
                    .exclude
                    .map(<[String]>::to_vec)
                    .or(configured.exclude),
            },
            AwsMode::Accounts => {
                if options.exclude.is_some() {
                    return Err("AWS accounts mode does not allow --exclude".into());
                }
                let include = configured
                    .include
                    .expect("accounts mode requires an include list");
                Self {
                    include: Some(match options.include {
                        None => include,
                        Some(override_ids) => override_ids
                            .iter()
                            .filter(|id| include.contains(id))
                            .cloned()
                            .collect(),
                    }),
                    exclude: None,
                }
            }
        };
        filters.validate(target)?;
        Ok(filters)
    }

    fn validate(&self, target: &Target) -> ProtocolResult<()> {
        if self.include.is_some() && self.exclude.is_some() {
            return Err("AWS include and exclude filters are mutually exclusive".into());
        }
        let organization = target.provider.mode == AwsMode::Organization;
        for id in self.include.iter().chain(self.exclude.iter()).flatten() {
            if !(is_account_id(id) || organization && is_management_alias(id)) {
                return Err(format!("invalid AWS account filter {id:?}").into());
            }
        }
        if !organization {
            let count = self.include.as_ref().map_or(0, Vec::len);
            if count == 0 || self.exclude.is_some() {
                return Err("AWS accounts mode requires include and disallows exclude".into());
            }
            if target.provider.options.role_name.is_none() && count != 1 {
                return Err(
                    "AWS accounts mode without role_name requires one included account".into(),
                );
            }
        }
        Ok(())
    }
}

fn timestamp() -> String {
    Utc::now().to_rfc3339_opts(SecondsFormat::Micros, false)
}

fn merge_metadata(target: &Map<String, Value>, task: &Map<String, Value>) -> Map<String, Value> {
    let mut merged = target.clone();
    for (key, value) in task {
        if let (Some(Value::Object(inherited)), Value::Object(override_values)) =
            (merged.get(key), value)
        {
            merged.insert(
                key.clone(),
                Value::Object(merge_metadata(inherited, override_values)),
            );
        } else {
            merged.insert(key.clone(), value.clone());
        }
    }
    merged
}

#[derive(Serialize)]
struct TimedTask {
    task_id: String,
    task_name: String,
    task_engine: Option<&'static str>,
    region: String,
    status: TaskStatus,
    started_at: String,
    ended_at: String,
    duration_seconds: f64,
    result: Option<Value>,
    error: Option<String>,
    skip_reason: Option<String>,
    actions: Vec<String>,
}

struct SettledTask {
    timed: TimedTask,
    activated: bool,
}

fn unsuccessful(status: TaskStatus) -> bool {
    matches!(status, TaskStatus::Error | TaskStatus::Interrupted)
}

impl TimedTask {
    fn finish(
        result: TaskResult,
        task_engine: Option<&'static str>,
        started_at: String,
        started: Instant,
    ) -> Self {
        let (ended_at, duration_seconds) = if result.status == TaskStatus::Skipped {
            (started_at.clone(), 0.0)
        } else {
            (timestamp(), started.elapsed().as_secs_f64())
        };
        Self {
            task_id: result.task_id,
            task_name: result.task_name,
            task_engine,
            region: result.region,
            status: result.status,
            started_at,
            ended_at,
            duration_seconds,
            result: result.result,
            actions: result.actions,
            error: result.error,
            skip_reason: result.skip_reason,
        }
    }
}

async fn ordered_parallel<F: Future>(
    jobs: impl IntoIterator<Item = F>,
    limit: usize,
) -> Vec<F::Output> {
    let mut results: Vec<_> = stream::iter(
        jobs.into_iter()
            .enumerate()
            .map(|(index, job)| async move { (index, job.await) }),
    )
    .buffer_unordered(limit)
    .collect()
    .await;
    results.sort_unstable_by_key(|(index, _)| *index);
    results.into_iter().map(|(_, result)| result).collect()
}

struct Execution<'a> {
    target: &'a Target,
    graph: TaskGraph<'a>,
    metadata: Vec<Map<String, Value>>,
    dispatch: TaskDispatch,
    scopes: Vec<Scope>,
    dry_run: bool,
    stopped: Cell<bool>,
}

enum Dispatch {
    Native,
    Universal,
    Python(Arc<WorkerPool>),
    Executable(Arc<WorkerPool>),
}

struct TaskDispatch {
    backends: Vec<Dispatch>,
    python_slots: Semaphore,
}

impl TaskDispatch {
    fn new(backends: Vec<Dispatch>) -> ProtocolResult<Self> {
        // One interpreter per concurrent call. Avoid multiplying interpreter
        // startup and SDK caches by the account and region limits.
        let mut limit = 16;
        if backends
            .iter()
            .any(|backend| matches!(backend, Dispatch::Python(_)))
            && let Some(value) = std::env::var_os("ANVIL_MAX_PYTHON_WORKERS")
        {
            limit = value
                .to_str()
                .and_then(|raw| raw.parse::<usize>().ok())
                .filter(|n| (1..=Semaphore::MAX_PERMITS).contains(n))
                .ok_or(
                    "ANVIL_MAX_PYTHON_WORKERS must be a positive integer within semaphore capacity",
                )?;
        }
        Ok(Self {
            backends,
            python_slots: Semaphore::new(limit),
        })
    }

    fn slots(&self, index: usize) -> Option<&Semaphore> {
        matches!(self.backends[index], Dispatch::Python(_)).then_some(&self.python_slots)
    }
}

fn universal_task(invocation: &Invocation) -> TaskResult {
    if invocation.task_name == "noop_fail" {
        return TaskResult::failure(invocation, "Intentional noop failure for testing".into());
    }
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "No-op task executed for {} {} {} ({}), region={}, dry_run={}",
            invocation.provider,
            invocation.execution_target_type,
            invocation.execution_target_name,
            invocation.execution_target_id,
            invocation.region,
            if invocation.dry_run { "True" } else { "False" }
        ),
    );
    TaskResult::success(
        invocation,
        json!({
            "message":"noop", "execution_target_id": invocation.execution_target_id, "dry_run": invocation.dry_run
        }),
    )
}

impl Execution<'_> {
    fn invocation(&self, index: usize, account: &Account, region: &str) -> Invocation {
        let task = &self.target.tasks[index];
        Invocation {
            task_id: task.id().to_owned(),
            task_name: task.name.clone(),
            provider: "aws".to_owned(),
            execution_target_id: account.id.clone(),
            execution_target_name: account.name.clone(),
            execution_target_type: if self.scopes[index] == Scope::ConfiguredTarget {
                "configured_target"
            } else {
                "account"
            }
            .to_owned(),
            region: region.to_owned(),
            dry_run: self.dry_run,
            metadata: self.metadata[index].clone(),
            dependency_data: Default::default(),
            dependency_task_results: Vec::new(),
            aws_session: None,
        }
    }

    async fn invoke(
        &self,
        index: usize,
        mut invocation: Invocation,
        plan: &AwsPlan,
        account: &Account,
        session: Option<&RegionalSession>,
    ) -> (TaskResult, Option<&'static str>) {
        let engine = match self.dispatch.backends[index] {
            Dispatch::Native | Dispatch::Universal => "rust",
            Dispatch::Python(_) => "python",
            Dispatch::Executable(_) => "external",
        };
        let result = match &self.dispatch.backends[index] {
            Dispatch::Universal => universal_task(&invocation),
            Dispatch::Python(worker) | Dispatch::Executable(worker) => {
                if invocation.task_name != "noop" {
                    invocation.aws_session =
                        Some(plan.worker_session(account, &self.target.provider.options));
                }
                worker.run(&invocation).await
            }
            Dispatch::Native => {
                run_native_task(&invocation, session.expect("native tasks have a session"))
                    .await
                    .unwrap_or_else(|error| TaskResult::failure(&invocation, error.to_string()))
            }
        };
        (result, Some(engine))
    }

    async fn run_region(
        &self,
        plan: &AwsPlan,
        runtime: &AwsRuntime,
        account: &Account,
        region: &str,
        account_stopped: &Cell<bool>,
    ) -> Vec<TimedTask> {
        let _coordinate = crate::benchmark::enter();
        let mut session = None;
        let mut settled: Vec<Option<SettledTask>> =
            (0..self.target.tasks.len()).map(|_| None).collect();
        for &index in self.graph.order() {
            let task = &self.target.tasks[index];
            // Check cancellation, fail-fast and cleanup eligibility after waiting.
            let _slot = match self.dispatch.slots(index) {
                Some(slots) => Some(slots.acquire().await.expect("worker semaphore stays open")),
                None => None,
            };
            let mut invocation = self.invocation(index, account, region);
            let task_started_at = timestamp();
            let task_started = Instant::now();
            let stopped = self.stopped.get() || account_stopped.get();
            let (skip_reason, activated) = self.graph.eligibility(task, &settled, stopped);
            let (result, engine) = if let Some(reason) = skip_reason {
                (TaskResult::skipped(&invocation, reason), None)
            } else if let Err(error) = self.graph.inputs(task, &settled, &mut invocation) {
                (TaskResult::failure(&invocation, error.to_string()), None)
            } else {
                let native_session = matches!(self.dispatch.backends[index], Dispatch::Native)
                    .then(|| &*session.get_or_insert_with(|| runtime.open_region(region)));
                self.invoke(index, invocation, plan, account, native_session)
                    .await
            };
            if self.target.fail_fast && unsuccessful(result.status) {
                account_stopped.set(true);
            }
            settled[index] = Some(SettledTask {
                timed: TimedTask::finish(result, engine, task_started_at, task_started),
                activated,
            });
        }
        self.graph
            .order()
            .iter()
            .map(|&index| settled[index].take().expect("task has settled").timed)
            .collect()
    }

    async fn run_account(&self, plan: &AwsPlan, account: &Account) -> Option<(bool, Value)> {
        if self.stopped.get() {
            return None;
        }
        let entity_started = Instant::now();
        let started_at = timestamp();
        let account_stopped = Cell::new(false);
        let runtime = plan
            .open_account(account, &self.target.provider.options)
            .await;
        let mut region_metrics = None;
        let (tasks, error) = match runtime {
            Ok(runtime) => {
                // The iterator is lazy. All regions become ready together, before
                // buffer_unordered polls the first batch of regional futures.
                let queued_at = crate::benchmark::CURRENT.try_with(|_| Instant::now()).ok();
                let regions = ordered_parallel(
                    plan.regions.iter().map(|region| async {
                        let wait = queued_at.map(|start| start.elapsed().as_secs_f64());
                        let tasks = self
                            .run_region(plan, &runtime, account, region, &account_stopped)
                            .await;
                        (tasks, wait)
                    }),
                    self.target.max_parallel_regions,
                )
                .await;
                if queued_at.is_some() {
                    region_metrics = Some(
                        plan.regions
                            .iter()
                            .zip(&regions)
                            .map(|(region, (_, wait))| {
                                (region.clone(), json!({"queue_wait_seconds":wait}))
                            })
                            .collect::<Map<_, _>>(),
                    );
                }
                (
                    regions
                        .into_iter()
                        .flat_map(|(tasks, _)| tasks)
                        .collect::<Vec<_>>(),
                    None,
                )
            }
            Err(error) => (Vec::new(), Some(error.to_string())),
        };
        let succeeded = error.is_none() && tasks.iter().all(|task| !unsuccessful(task.status));
        if self.target.fail_fast && !succeeded {
            self.stopped.set(true);
        }
        let status = if !succeeded {
            "error"
        } else if tasks
            .iter()
            .any(|task| task.skip_reason.as_deref() == Some("cancelled_before_start"))
        {
            "interrupted"
        } else {
            "success"
        };
        let mut entity = entity_result(
            account,
            status,
            &started_at,
            entity_started.elapsed().as_secs_f64(),
            tasks,
            error,
        );
        if let Some(regions) = region_metrics {
            entity["benchmark"] = json!({"regions":regions});
        }
        Some((succeeded, entity))
    }
}

fn entity_result(
    account: &Account,
    status: &str,
    started_at: &str,
    duration: f64,
    tasks: Vec<TimedTask>,
    error: Option<String>,
) -> Value {
    json!({
                "id": account.id,
                "name": account.name,
                "type": "account",
                "provider": "aws",
                "metadata": {
                    "account_id": account.id,
                    "account_alias": account.name,
                    "is_management": account.is_management,
                    "access_strategy": account.access.as_str(),
                },
                "status": status,
                "started_at": started_at,
                "ended_at": timestamp(),
                "duration_seconds": duration,
                "tasks": tasks,
                "error": error,
    })
}

struct PreparedTarget<'a> {
    phases: crate::benchmark::Phases,
    execution: Execution<'a>,
    filters: AccountFilters,
    pools: Vec<Arc<WorkerPool>>,
}

fn prepare_target<'a>(
    target: &'a Target,
    options: &Options<'_>,
) -> ProtocolResult<PreparedTarget<'a>> {
    let preparation = Instant::now();
    let filters = AccountFilters::resolve(target, options)?;
    let resolution = Instant::now();
    let backends = target
        .tasks
        .iter()
        .map(|task| task.backend(options))
        .collect::<ProtocolResult<Vec<_>>>()?;
    let resolve_tasks = resolution.elapsed().as_secs_f64();
    let mut pools = BTreeMap::new();
    let python_tasks: Vec<_> = backends
        .iter()
        .zip(&target.tasks)
        .filter_map(|(backend, task)| {
            matches!(backend, Backend::Python).then_some(task.name.as_str())
        })
        .filter(|name| *name != "noop")
        .collect::<std::collections::BTreeSet<_>>()
        .into_iter()
        .collect();
    let mut python_args = vec!["-m", "anvil._rust_task_worker"];
    python_args.extend(python_tasks);
    let mut dispatch = Vec::with_capacity(backends.len());
    for backend in &backends {
        let (program, args): (&str, &[&str]) = match backend {
            Backend::Universal => {
                dispatch.push(Dispatch::Universal);
                continue;
            }
            Backend::Rust => {
                dispatch.push(Dispatch::Native);
                continue;
            }
            Backend::Python => (
                options
                    .python
                    .ok_or("configured Python tasks require --python with the Anvil interpreter")?,
                &python_args,
            ),
            Backend::Executable(program) => (program, &[]),
        };
        let pool = pools
            .entry((program, args))
            .or_insert_with(|| Arc::new(WorkerPool::new(program, args)));
        let pool = Arc::clone(pool);
        dispatch.push(if matches!(backend, Backend::Python) {
            Dispatch::Python(pool)
        } else {
            Dispatch::Executable(pool)
        });
    }
    let scopes: Vec<_> = target
        .tasks
        .iter()
        .map(|task| {
            if anvil_task_contract::AWS_CONFIGURED_TASKS.contains(&task.name.as_str()) {
                return Scope::ConfiguredTarget;
            }
            if anvil_task_contract::AWS_ACCOUNT_TASKS.contains(&task.name.as_str()) {
                return Scope::Target;
            }
            options
                .task_scopes
                .get(task.name.as_str())
                .copied()
                .unwrap_or_default()
        })
        .collect();
    if matches!(target.provider.mode, AwsMode::Accounts)
        && scopes.contains(&Scope::ConfiguredTarget)
        && filters.include.as_ref().map_or(0, Vec::len) != 1
    {
        return Err(
            "configured-target tasks in accounts mode require exactly one explicit account".into(),
        );
    }
    let execution = Execution {
        target,
        graph: TaskGraph::plan(&target.tasks)?,
        metadata: target
            .tasks
            .iter()
            .map(|task| merge_metadata(&target.metadata, &task.metadata))
            .collect(),
        dispatch: TaskDispatch::new(dispatch)?,
        scopes,
        dry_run: options.dry_run || target.dry_run,
        stopped: Cell::new(false),
    };
    Ok(PreparedTarget {
        phases: crate::benchmark::Phases {
            prepare: preparation.elapsed().as_secs_f64(),
            resolve_tasks,
            ..Default::default()
        },
        execution,
        filters,
        pools: pools.into_values().collect(),
    })
}

type OrganizationLocks = RefCell<BTreeMap<String, Arc<AsyncMutex<()>>>>;

struct Progress {
    index: usize,
    enabled: bool,
    completed: Cell<usize>,
    total: Cell<Option<usize>>,
}

impl Progress {
    fn emit(&self, phase: &str, duration: Option<f64>) {
        if self.enabled {
            eprintln!(
                "anvil-progress {}",
                json!({
                    "index": self.index,
                    "phase": phase,
                    "completed": self.completed.get(),
                    "total": self.total.get(),
                    "duration_seconds": duration,
                })
            );
        }
    }

    fn complete_account(&self) {
        self.completed.set(self.completed.get() + 1);
        self.emit("executing", None);
    }
}

/// Check a resolved configuration without constructing workers or executing tasks.
pub async fn validate(args: &[String], auth: bool) -> ProtocolResult<()> {
    let options = Options::parse(args)?;
    let config: Value = serde_json::from_reader(io::stdin().lock())?;
    let checks = if !auth && config.is_array() {
        let jobs: Vec<(String, Value)> = serde_json::from_value(config)?;
        for (path, config) in jobs {
            validate_config(&config, &options, false)
                .await
                .map_err(|error| format!("{path}: {error}"))?;
        }
        Vec::new()
    } else {
        validate_config(&config, &options, auth).await?
    };
    println!("{}", json!({"generated_at": timestamp(), "auth": checks}));
    Ok(())
}

async fn validate_config(
    config: &Value,
    options: &Options<'_>,
    auth: bool,
) -> ProtocolResult<Vec<Value>> {
    let mut checks = Vec::new();
    for target in config["targets"].as_array().ok_or("missing targets")? {
        if target["provider"]["name"] == "aws" {
            let target: Target = serde_json::from_value(target.clone())?;
            target.validate()?;
            let filters = AccountFilters::resolve(&target, options)?;
            if matches!(target.provider.mode, AwsMode::Accounts)
                && target.tasks.iter().any(|task| {
                    anvil_task_contract::AWS_CONFIGURED_TASKS.contains(&task.name.as_str())
                })
                && filters.include.as_ref().map_or(0, Vec::len) != 1
            {
                return Err(
                    "configured-target tasks in accounts mode require exactly one explicit account"
                        .into(),
                );
            }
            TaskGraph::plan(&target.tasks)?;
            if auth {
                checks.push(authenticate(&target).await.1);
            }
        } else {
            let tasks: Vec<Task> = serde_json::from_value(target["tasks"].clone())?;
            TaskGraph::plan(&tasks)?;
            if target["include"].is_array() && target["exclude"].is_array() {
                return Err("include and exclude filters are mutually exclusive".into());
            }
            if matches!(
                target["provider"]["name"].as_str(),
                Some(
                    "gcp"
                        | "datadog"
                        | "azure"
                        | "cloudflare"
                        | "github"
                        | "gitlab"
                        | "jfrogartifactory"
                )
            ) || (target["provider"]["name"] == "pagerduty"
                && anvil_task_contract::pagerduty_origin(
                    target["provider"]["options"]["api_url"].as_str(),
                )
                .is_some())
            {
                let cloud = Cloud::parse(target, options.include, options.exclude)?;
                if auth {
                    checks.push(cloud.auth().await);
                }
            }
        }
    }
    Ok(checks)
}

async fn authenticate(target: &Target) -> (ProtocolResult<AwsIdentity>, Value) {
    let auth_started_at = timestamp();
    let auth_started = Instant::now();
    let identity = AwsIdentity::authenticate(&target.provider.options, &target.regions).await;
    let service_error = identity
        .as_ref()
        .err()
        .and_then(|error| error.downcast_ref::<crate::providers::aws::CallerIdentityError>());
    let auth = json!({
        "target": target.name,
        "status": if identity.is_ok() { "success" } else { "error" },
        "source": if target.provider.options.profile.is_some() { "profile" } else { "default_chain" },
        "profile": target.provider.options.profile,
        "service_code": service_error.and_then(|error| error.code.as_deref()),
        "service_message": service_error.and_then(|error| error.service_message.as_deref()),
        "started_at": auth_started_at,
        "ended_at": timestamp(),
        "duration_seconds": auth_started.elapsed().as_secs_f64(),
        "message": identity.as_ref().err().map_or_else(
            || "Authenticated successfully.".to_owned(),
            |error| error.to_string(),
        ),
        "remediation": null,
    });
    (identity, auth)
}

async fn execute(
    phases: &mut crate::benchmark::Phases,
    prepared: PreparedTarget<'_>,
    organizations: &OrganizationLocks,
    discovery: &OrganizationDiscoveryCache,
    progress: &Progress,
) -> ProtocolResult<(bool, Value, usize)> {
    let PreparedTarget {
        execution,
        filters,
        pools,
        ..
    } = prepared;
    let target = execution.target;
    progress.emit("preparing", None);
    let authentication = Instant::now();
    let (identity, auth) = authenticate(target).await;
    phases.auth = authentication.elapsed().as_secs_f64();
    let identity = match identity {
        Ok(identity) => identity,
        Err(error) => {
            return Ok((
                false,
                target_result(
                    target,
                    execution.dry_run,
                    Vec::new(),
                    Vec::new(),
                    Some(error.to_string()),
                    auth,
                ),
                0,
            ));
        }
    };
    progress.emit("resolving", None);
    let resolution = Instant::now();
    let plan = identity
        .plan(
            target.provider.mode,
            &target.provider.options,
            filters.include.as_deref(),
            filters.exclude.as_deref(),
            &target.regions,
            discovery,
        )
        .await;
    phases.discovery = resolution.elapsed().as_secs_f64();
    let plan = match plan {
        Ok(plan) => plan,
        Err(error) => {
            return Ok((
                false,
                target_result(
                    target,
                    execution.dry_run,
                    Vec::new(),
                    Vec::new(),
                    Some(error.to_string()),
                    auth,
                ),
                0,
            ));
        }
    };
    let organization_lock = plan
        .organization_key
        .as_ref()
        .map(|key| Arc::clone(organizations.borrow_mut().entry(key.clone()).or_default()));
    let _organization_guard = match &organization_lock {
        Some(lock) => Some(lock.lock().await),
        None => None,
    };
    let has_ordinary_tasks = execution
        .scopes
        .iter()
        .any(|scope| *scope != Scope::ConfiguredTarget);
    phases.submitted = if has_ordinary_tasks {
        plan.accounts.len()
    } else {
        0
    };
    progress.total.set(Some(phases.submitted));
    phases.resolved = plan.accounts.len();
    progress.emit("executing", None);
    let execution_started = Instant::now();
    let events = events::Events::enabled(progress.index);
    if let Some(events) = &events {
        let entities = if has_ordinary_tasks {
            plan.accounts
                .iter()
                .map(|account| json!({"id":account.id,"name":account.name,"type":"account"}))
                .collect()
        } else {
            Vec::new()
        };
        events.plan(&target.name, "aws", "rust", execution.dry_run, entities)?;
    }
    let (succeeded, entities, tasks, execution_error) =
        if execution.scopes.iter().all(|scope| *scope == Scope::Region) {
            let accounts = ordered_parallel(
                plan.accounts.iter().map(|account| {
                    let execution = &execution;
                    let plan = &plan;
                    let events = events.as_ref();
                    async move {
                        if execution.stopped.get() || anvil_cancellation::requested() {
                            return Ok(None);
                        }
                        if let Some(events) = events {
                            events.start(&account.id)?;
                        }
                        let Some(mut result) = execution.run_account(plan, account).await else {
                            return Ok(None);
                        };
                        if let Some(events) = events {
                            events.complete(&mut result.1)?;
                        }
                        progress.complete_account();
                        Ok(Some(result))
                    }
                }),
                target.max_workers,
            )
            .await
            .into_iter()
            .collect::<io::Result<Vec<_>>>()?
            .into_iter()
            .flatten()
            .collect::<Vec<_>>();
            (
                accounts.iter().all(|(succeeded, _)| *succeeded),
                accounts.into_iter().map(|(_, entity)| entity).collect(),
                Vec::new(),
                None,
            )
        } else {
            match execution.run_scoped(&plan, progress, events.as_ref()).await {
                Ok((succeeded, entities, tasks)) => (succeeded, entities, tasks, None),
                Err(error) => (false, Vec::new(), Vec::new(), Some(error.to_string())),
            }
        };
    phases.execution = execution_started.elapsed().as_secs_f64();
    let mut worker_requests = 0;
    let mut shutdown_errors = Vec::new();
    for pool in pools {
        let (requests, errors) = pool.finish();
        worker_requests += requests;
        shutdown_errors.extend(errors);
    }
    shutdown_errors.extend(execution_error);
    let error = (!shutdown_errors.is_empty()).then(|| shutdown_errors.join("; "));
    let success = succeeded && error.is_none();
    let mut result = target_result(target, execution.dry_run, entities, tasks, error, auth);
    if let Some(events) = events {
        result["generated_at"] = json!(events.generated);
    }
    Ok((success, result, worker_requests))
}

fn target_result(
    target: &Target,
    dry_run: bool,
    entities: Vec<Value>,
    tasks: Vec<TimedTask>,
    error: Option<String>,
    auth: Value,
) -> Value {
    json!({
        "target": target.name,
        "provider": "aws",
        "provider_engine": "rust",
        "generated_at": timestamp(),
        "dry_run": dry_run,
        "total_entities": entities.len(),
        "tasks": tasks,
        "entities": entities,
        "error": error,
        "auth": auth,
    })
}

pub async fn run(args: &[String], measured: bool) -> ProtocolResult<()> {
    if args == ["--help"] {
        println!("{USAGE}");
        return Ok(());
    }
    let started = Instant::now();
    let options = Options::parse(args)?;
    let config = Config::read(options.config_file)?;
    for task_id in options.executables.keys() {
        if !config
            .targets
            .iter()
            .any(|target| target.tasks.iter().any(|task| task.id() == *task_id))
        {
            return Err(
                format!("executable mapping references unknown task ID {task_id:?}").into(),
            );
        }
    }
    let targets = config
        .targets
        .iter()
        .map(|target| prepare_target(target, &options))
        .collect::<ProtocolResult<Vec<_>>>()?;
    let organizations = OrganizationLocks::default();
    let discovery = OrganizationDiscoveryCache::default();
    let progress: Vec<_> = (0..targets.len())
        .map(|index| Progress {
            index,
            enabled: options.progress,
            completed: Cell::new(0),
            total: Cell::new(None),
        })
        .collect();
    for reporter in &progress {
        reporter.emit("queued", None);
    }
    let runs = ordered_parallel(
        targets
            .into_iter()
            .zip(&progress)
            .map(|(target, progress)| {
                let organizations = &organizations;
                let discovery = &discovery;
                async move {
                    if anvil_cancellation::requested() {
                        progress.emit("cancelled", None);
                        return Ok(None);
                    }
                    let started = Instant::now();
                    let mut target = target;
                    let mut phases = std::mem::take(&mut target.phases);
                    let settings = target.execution.target;
                    let future = execute(&mut phases, target, organizations, discovery, progress);
                    let result = if options.benchmark {
                        let counters = Arc::new(crate::benchmark::Counters::default());
                        let mut result = crate::benchmark::CURRENT
                            .scope(counters.clone(), future)
                            .await?;
                        phases.finish(
                            &mut result.1,
                            settings.max_workers,
                            settings.max_parallel_regions,
                            result.2,
                            &counters,
                        );
                        result
                    } else {
                        future.await?
                    };
                    progress.emit(
                        if anvil_cancellation::requested() {
                            "cancelled"
                        } else if result.0 {
                            "completed"
                        } else {
                            "failed"
                        },
                        Some(started.elapsed().as_secs_f64()),
                    );
                    Ok(Some(result))
                }
            }),
        config.max_parallel_targets,
    )
    .await
    .into_iter()
    .collect::<ProtocolResult<Vec<_>>>()?
    .into_iter()
    .flatten()
    .collect::<Vec<_>>();
    let success = runs.iter().all(|(success, _, _)| *success);
    let mut output = if measured {
        let mut tasks = Vec::new();
        let mut worker_requests = 0;
        for (_, mut target, requests) in runs {
            worker_requests += requests;
            if let Some(entities) = target["entities"].as_array_mut() {
                for entity in entities {
                    let account_id = entity["id"].clone();
                    let mut rows = entity["tasks"].take();
                    if let Some(rows) = rows.as_array_mut() {
                        for row in rows.iter_mut() {
                            row["target_id"] = account_id.clone();
                        }
                        tasks.append(rows);
                    }
                }
            }
        }
        json!({
            "execution_seconds": started.elapsed().as_secs_f64(),
            "worker_requests": worker_requests,
            "tasks": tasks,
        })
    } else {
        let mut targets: Vec<_> = runs.into_iter().map(|(_, target, _)| target).collect();
        if targets.len() == 1 {
            targets.pop().expect("one configured target")
        } else {
            json!({"generated_at": timestamp(), "targets": targets})
        }
    };
    if options.benchmark && !measured {
        output["benchmark"]["max_parallel_targets"] = json!(config.max_parallel_targets);
    }
    let cancelled = anvil_cancellation::requested();
    if cancelled {
        output["cancelled"] = json!(true);
    }
    let mut stdout = io::stdout().lock();
    serde_json::to_writer_pretty(&mut stdout, &output)?;
    writeln!(stdout)?;
    if cancelled {
        stdout.flush()?;
        std::process::exit(130);
    }
    if !success {
        // The public CLI consumes stdout and writes the result files itself.
        if std::env::var_os("ANVIL_LOG_EVENTS").is_some() {
            return Err("one or more workflow operations failed".into());
        }
        return Err("one or more workflow operations failed; see target JSON on stdout".into());
    }
    Ok(())
}
