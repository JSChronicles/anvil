//! Schedule tasks against coordinates already discovered by a provider adapter.

use std::cell::Cell;
use std::collections::HashMap;
use std::io;
use std::sync::{Arc, Mutex};

use anvil_task_contract::{Invocation, ProtocolResult, TaskResult, read_message, write_message};
use serde::Deserialize;
use serde_json::{Map, Value, json};
use tokio::sync::OnceCell;
use tokio::sync::oneshot;

use super::dependencies::TaskGraph;
use super::scoped::{Scope, ScopedExecution};
use super::{Task, timestamp};
use crate::providers::{Cloud, ScopedTarget, native_cloud};

#[derive(Deserialize)]
struct Plan {
    name: String,
    provider: String,
    targets: Vec<ScopedTarget>,
    configured: Option<ScopedTarget>,
    tasks: Vec<Task>,
    scopes: Vec<String>,
    dry_run: bool,
    fail_fast: bool,
    max_workers: usize,
    max_parallel_regions: usize,
    #[serde(default)]
    native_tasks: HashMap<String, bool>,
    native_settings: Option<native_cloud::Settings>,
    #[serde(default)]
    notify_coordinate_complete: bool,
}

#[derive(Deserialize)]
struct Reply {
    request_id: usize,
    result: TaskResult,
}

type Pending = Arc<Mutex<Option<HashMap<usize, oneshot::Sender<TaskResult>>>>>;

struct Adapter {
    pending: Pending,
    next_id: Cell<usize>,
}

impl Adapter {
    fn start() -> Self {
        let pending: Pending = Arc::new(Mutex::new(Some(HashMap::new())));
        let responses = Arc::clone(&pending);
        std::thread::spawn(move || {
            let mut input = io::stdin().lock();
            while let Ok(reply) = read_message::<Reply>(&mut input) {
                let sender = responses
                    .lock()
                    .expect("response queue lock")
                    .as_mut()
                    .and_then(|queue| queue.remove(&reply.request_id));
                let Some(sender) = sender else { break };
                let _ = sender.send(reply.result);
            }
            responses.lock().expect("response queue lock").take();
        });
        Self {
            pending,
            next_id: Cell::new(0),
        }
    }

    async fn invoke(
        &self,
        target: usize,
        invocation: &Invocation,
        dependencies: Vec<Value>,
        validate_only: bool,
    ) -> TaskResult {
        match self
            .exchange(target, invocation, dependencies, validate_only)
            .await
        {
            Ok(result) if result.matches(invocation) => result,
            Ok(_) => TaskResult::failure(invocation, "adapter returned a mismatched task".into()),
            Err(error) => TaskResult::failure(invocation, error.to_string()),
        }
    }

    async fn exchange(
        &self,
        target: usize,
        invocation: &Invocation,
        dependencies: Vec<Value>,
        validate_only: bool,
    ) -> ProtocolResult<TaskResult> {
        let request_id = self.next_id.get();
        self.next_id.set(request_id + 1);
        let (send, receive) = oneshot::channel();
        self.pending
            .lock()
            .expect("response queue lock")
            .as_mut()
            .ok_or("provider adapter stopped responding")?
            .insert(request_id, send);
        let request = json!({
            "type": "invoke",
            "request_id": request_id,
            "target": target,
            "invocation": invocation,
            "dependencies": dependencies,
            "validate_only": validate_only,
        });
        write_message(&request, &mut io::stdout().lock())?;
        Ok(receive.await?)
    }
}

pub async fn run() -> ProtocolResult<()> {
    let plan = read_message::<Plan>(&mut io::stdin().lock())?;
    if plan.provider.trim().is_empty()
        || plan.tasks.len() != plan.scopes.len()
        || plan.max_workers == 0
        || !(1..=8).contains(&plan.max_parallel_regions)
        || plan
            .targets
            .iter()
            .chain(&plan.configured)
            .any(|target| target.regions.is_empty())
    {
        return Err("invalid prepared provider workflow".into());
    }
    let scopes = plan
        .scopes
        .iter()
        .map(|scope| scope.parse::<Scope>())
        .collect::<ProtocolResult<Vec<_>>>()?;
    let graph = TaskGraph::plan(&plan.tasks)?;
    let metadata: Vec<Map<String, Value>> = plan
        .tasks
        .iter()
        .map(|task| task.metadata.clone())
        .collect();
    let execution = ScopedExecution {
        aws_dispatch: None,
        provider: &plan.provider,
        tasks: &plan.tasks,
        graph: &graph,
        scopes: &scopes,
        metadata: &metadata,
        max_workers: plan.max_workers,
        max_parallel_regions: plan.max_parallel_regions,
        dry_run: plan.dry_run,
        fail_fast: plan.fail_fast,
        stopped: &Cell::new(false),
        adapter_dependencies: true,
    };
    let adapter = Adapter::start();
    let native_session = OnceCell::new();
    let events = super::events::Events::enabled(0);
    let (_, entities, tasks) = execution
        .run(
            &plan.targets,
            plan.configured.as_ref(),
            events.as_ref(),
            |target| {
                let _ = write_message(
                    &json!({"type": "complete", "target": target}),
                    &mut io::stdout().lock(),
                );
            },
            |target, region, _| {
                if plan.notify_coordinate_complete {
                    let _ = write_message(
                        &json!({
                            "type": "coordinate_complete",
                            "target": target,
                            "region": plan.targets.get(target).or(plan.configured.as_ref()).expect("planned target").regions[region],
                        }),
                        &mut io::stdout().lock(),
                    );
                }
            },
            async |_, target, _, invocation, dependencies| {
                if let Some(settings) = &plan.native_settings
                    && let Some(validate_inputs) = plan.native_tasks.get(&invocation.task_id)
                {
                    if *validate_inputs {
                        let checked = adapter
                            .invoke(target, &invocation, dependencies, true)
                            .await;
                        if checked.status != anvil_task_contract::TaskStatus::Success {
                            return (checked, None);
                        }
                    }
                    let session = native_session
                        .get_or_init(|| async {
                            settings
                                .open(&plan.provider).await
                                .map_err(|error| error.to_string())
                        })
                        .await;
                    let result = match session {
                        Ok(_) if invocation.task_name == "noop" => TaskResult::success(
                            &invocation,
                            json!({
                                "message": "noop",
                                "execution_target_id": invocation.execution_target_id,
                                "dry_run": invocation.dry_run,
                            }),
                        ),
                        Ok(session) => session.run(&invocation).await,
                        Err(error) => return (TaskResult::failure(&invocation, error.clone()), None),
                    };
                    return (result, Some("rust"));
                }
                // The adapter restores the actual implementation with its result handle.
                (adapter.invoke(target, &invocation, dependencies, false).await, None)
            },
        )
        .await?;
    write_message(
        &json!({
            "type": "result",
            "cancelled": anvil_cancellation::requested(),
            "target": plan.name,
            "provider": plan.provider,
            "generated_at": timestamp(),
            "dry_run": plan.dry_run,
            "entities": entities,
            "tasks": tasks,
            "error": null,
        }),
        &mut io::stdout().lock(),
    )
}

/// Run coordinates returned by an external provider through the normal DAG scheduler.
pub async fn run_extensions() -> ProtocolResult<()> {
    #[derive(Deserialize)]
    struct ExtensionPlan {
        #[serde(flatten)]
        plan: Plan,
        #[serde(default)]
        progress: bool,
        executables: HashMap<String, String>,
        cloud: Option<Value>,
        include: Option<Vec<String>>,
        exclude: Option<Vec<String>>,
        #[serde(default)]
        metadata: Map<String, Value>,
    }
    let ExtensionPlan {
        mut plan,
        cloud,
        include,
        exclude,
        progress,
        executables,
        metadata,
    } = read_message(&mut io::stdin().lock())?;
    let session = if let Some(target) = cloud {
        let config = Cloud::parse(&target, include.as_deref(), exclude.as_deref())?;
        let (runtime, targets) = match config.resolve().await {
            Ok(resolved) => resolved,
            Err(error) => {
                let message = error.to_string();
                anvil_task_contract::log("ERROR", &message);
                write_message(
                    &json!({
                        "target":plan.name,"provider":plan.provider,"provider_engine":"rust","generated_at":timestamp(),
                        "dry_run":plan.dry_run,"total_entities":0,"tasks":[],"entities":[],"error":message
                    }),
                    &mut io::stdout().lock(),
                )?;
                std::process::exit(1);
            }
        };
        plan.targets = targets;
        Some(runtime)
    } else {
        None
    };
    let mut ids = std::collections::HashSet::new();
    if plan.tasks.is_empty()
        || plan.max_workers == 0
        || !(1..=8).contains(&plan.max_parallel_regions)
        || plan
            .tasks
            .iter()
            .any(|task| task.id().is_empty() || !ids.insert(task.id()))
        || plan.targets.iter().any(|target| target.regions.is_empty())
    {
        return Err("invalid extension workflow or duplicate task ID".into());
    }
    let pools = plan
        .tasks
        .iter()
        .map(|task| {
            if matches!(task.name.as_str(), "noop" | "noop_fail")
                || (session.is_some() && !executables.contains_key(&task.name))
            {
                return Ok(None);
            }
            let program = executables
                .get(&task.name)
                .ok_or("missing task executable")?;
            Ok(Some(Arc::new(super::WorkerPool::new(program, &[]))))
        })
        .collect::<ProtocolResult<Vec<_>>>()?;
    let graph = TaskGraph::plan(&plan.tasks)?;
    let metadata: Vec<_> = plan
        .tasks
        .iter()
        .map(|task| super::merge_metadata(&metadata, &task.metadata))
        .collect();
    let execution = ScopedExecution {
        aws_dispatch: None,
        provider: &plan.provider,
        tasks: &plan.tasks,
        graph: &graph,
        scopes: &plan
            .tasks
            .iter()
            .map(|task| {
                if (plan.provider == "jfrogartifactory"
                    && matches!(
                        task.name.as_str(),
                        "list_repository" | "list_artifact" | "list_build" | "list_permission"
                    ))
                    || plan.provider == "azure"
                        && (task.name == "count_resource_groups"
                            || task.name.starts_with("list_waf_"))
                {
                    Scope::Target
                } else {
                    Scope::Region
                }
            })
            .collect::<Vec<_>>(),
        metadata: &metadata,
        max_workers: plan.max_workers,
        max_parallel_regions: plan.max_parallel_regions,
        dry_run: plan.dry_run,
        fail_fast: plan.fail_fast,
        stopped: &Cell::new(false),
        adapter_dependencies: false,
    };
    let reporter = super::Progress {
        index: 0,
        enabled: progress,
        completed: Cell::new(0),
        total: Cell::new(Some(plan.targets.len())),
    };
    reporter.emit("executing", None);
    let events = super::events::Events::enabled(0);
    let provider_engine = if session.is_some() {
        "rust"
    } else {
        "external"
    };
    if let Some(events) = &events {
        let entities = plan
            .targets
            .iter()
            .map(|target| json!({"id":target.id,"name":target.name,"type":target.kind}))
            .collect();
        events.plan(
            &plan.name,
            &plan.provider,
            provider_engine,
            plan.dry_run,
            entities,
        )?;
    }
    let (success, entities, tasks) = execution
        .run(
            &plan.targets,
            None,
            events.as_ref(),
            |_| reporter.complete_account(),
            |_, _, _| {},
            async |index, _, _, invocation, _| match &pools[index] {
                Some(pool) => (pool.run(&invocation).await, Some("external")),
                None if matches!(invocation.task_name.as_str(), "noop" | "noop_fail") => {
                    (super::universal_task(&invocation), Some("rust"))
                }
                None => (
                    session
                        .as_ref()
                        .expect("native cloud session")
                        .task(&invocation)
                        .await,
                    Some("rust"),
                ),
            },
        )
        .await?;
    let errors: Vec<_> = pools
        .iter()
        .flatten()
        .flat_map(|pool| pool.finish().1)
        .collect();
    write_message(
        &json!({
            "target": plan.name, "provider": plan.provider, "provider_engine": provider_engine, "generated_at": events.map_or_else(timestamp,|events|events.generated),
            "dry_run": plan.dry_run, "total_entities": entities.len(), "tasks": tasks,
            "entities": entities, "error": (!errors.is_empty()).then(|| errors.join(", ")),
        }),
        &mut io::stdout().lock(),
    )?;
    if !success || !errors.is_empty() {
        std::process::exit(1);
    }
    Ok(())
}
