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
use super::scoped::{Scope, ScopedExecution, ScopedTarget};
use super::{Task, timestamp};
use crate::native_cloud;

#[derive(Deserialize)]
struct Plan {
    name: String,
    provider: String,
    targets: Vec<ScopedTarget>,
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
    if !matches!(plan.provider.as_str(), "azure" | "gcp" | "datadog")
        || plan.tasks.len() != plan.scopes.len()
        || plan.max_workers == 0
        || !(1..=4).contains(&plan.max_parallel_regions)
        || plan.targets.iter().any(|target| target.regions.is_empty())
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
    let (_, entities, tasks) = execution
        .run(
            &plan.targets,
            None,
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
                            "region": plan.targets[target].regions[region],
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
                            return checked;
                        }
                    }
                    let session = native_session
                        .get_or_init(|| async {
                            settings
                                .open(&plan.provider)
                                .map_err(|error| error.to_string())
                        })
                        .await;
                    return match session {
                        Ok(_) if invocation.task_name == "noop" => TaskResult::success(
                            &invocation,
                            json!({
                                "message": "noop",
                                "execution_target_id": invocation.execution_target_id,
                                "dry_run": invocation.dry_run,
                            }),
                        ),
                        Ok(session) => session.run(&invocation).await,
                        Err(error) => TaskResult::failure(&invocation, error.clone()),
                    };
                }
                adapter
                    .invoke(target, &invocation, dependencies, false)
                    .await
            },
        )
        .await?;
    write_message(
        &json!({
            "type": "result",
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
