use std::sync::{Arc, Mutex};

use anvil_task_contract::{Invocation, TaskResult, worker::TaskWorker};

#[derive(Default)]
struct PoolState {
    idle: Vec<TaskWorker>,
    startup_error: Option<String>,
    requests: usize,
}

pub(super) struct WorkerPool {
    program: String,
    args: Vec<String>,
    state: Mutex<PoolState>,
}

impl WorkerPool {
    pub(super) fn new(program: &str, args: &[&str]) -> Self {
        Self {
            program: program.to_owned(),
            args: args.iter().map(|arg| (*arg).to_owned()).collect(),
            state: Mutex::default(),
        }
    }

    pub(super) async fn run(self: &Arc<Self>, invocation: &Invocation) -> TaskResult {
        let pool = Arc::clone(self);
        let task = invocation.clone();
        match tokio::task::spawn_blocking(move || pool.exchange(&task)).await {
            Ok(result) => result,
            Err(error) => TaskResult::failure(invocation, format!("worker thread: {error}")),
        }
    }

    fn checkout(&self) -> Result<TaskWorker, String> {
        {
            let mut state = self.state.lock().expect("worker pool lock");
            if let Some(worker) = state.idle.pop() {
                return Ok(worker);
            }
            if let Some(error) = &state.startup_error {
                return Err(error.clone());
            }
        }
        TaskWorker::connect(&self.program, &self.args).map_err(|error| {
            let error = error.to_string();
            self.state.lock().expect("worker pool lock").startup_error = Some(error.clone());
            error
        })
    }

    fn exchange(&self, invocation: &Invocation) -> TaskResult {
        let mut worker = match self.checkout() {
            Ok(worker) => worker,
            Err(error) => return TaskResult::failure(invocation, error),
        };
        if !worker.supports(&invocation.task_name) {
            self.state
                .lock()
                .expect("worker pool lock")
                .idle
                .push(worker);
            return TaskResult::failure(
                invocation,
                format!("task worker does not provide {}", invocation.task_name),
            );
        }
        match worker.run(std::slice::from_ref(invocation)) {
            Ok(mut results) => {
                let mut state = self.state.lock().expect("worker pool lock");
                state.requests += 1;
                state.idle.push(worker);
                results.pop().expect("worker checked result count")
            }
            Err(error) => TaskResult::failure(invocation, error.to_string()),
        }
    }

    pub(super) fn finish(&self) -> (usize, Vec<String>) {
        let (requests, workers) = {
            let mut state = self.state.lock().expect("worker pool lock");
            (state.requests, std::mem::take(&mut state.idle))
        };
        let errors = workers
            .into_iter()
            .filter_map(|worker| worker.finish().err())
            .map(|error| format!("{}: {error}", self.program))
            .collect();
        (requests, errors)
    }
}
