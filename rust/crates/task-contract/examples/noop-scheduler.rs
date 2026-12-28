use std::env;
use std::io::{self, BufRead, Write};
use std::num::NonZeroUsize;
use std::ops::Range;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::thread;
use std::time::Instant;

use anvil_task_contract::{Invocation, ProtocolResult, TaskResult, worker::TaskWorker};
use serde::Serialize;
use serde_json::json;

#[derive(Serialize)]
struct Run {
    execution_seconds: f64,
    worker_requests: usize,
    tasks: Vec<TaskResult>,
}

fn wait_for(reader: &mut impl BufRead, expected: &str) -> ProtocolResult<()> {
    let mut line = String::new();
    reader.read_line(&mut line)?;
    if line.trim_end() != expected {
        return Err(format!("expected {expected:?}, received {line:?}").into());
    }
    Ok(())
}

fn run_builtin_noop(invocation: &Invocation) -> TaskResult {
    TaskResult::success(
        invocation,
        json!({
            "message": "noop",
            "execution_target_id": invocation.execution_target_id,
            "dry_run": invocation.dry_run,
        }),
    )
}

fn run_assignment(
    worker: Option<&mut TaskWorker>,
    targets: Range<usize>,
    regions: &[String],
    dry_run: bool,
    batch_size: usize,
) -> ProtocolResult<Vec<TaskResult>> {
    let invocations: Vec<_> = targets
        .flat_map(|index| {
            let target_id = format!("target-{index:08}");
            regions.iter().map(move |region| Invocation {
                task_id: "noop".to_owned(),
                task_name: "noop".to_owned(),
                provider: "fixture".to_owned(),
                execution_target_id: target_id.clone(),
                execution_target_name: target_id.clone(),
                execution_target_type: "resource".to_owned(),
                region: region.clone(),
                dry_run,
                metadata: Default::default(),
                dependency_data: Default::default(),
                dependency_task_results: Vec::new(),
                aws_session: None,
            })
        })
        .collect();
    let Some(worker) = worker else {
        return Ok(invocations.iter().map(run_builtin_noop).collect());
    };
    let mut tasks = Vec::with_capacity(invocations.len());
    for batch in invocations.chunks(batch_size) {
        tasks.extend(worker.run(batch)?);
    }
    Ok(tasks)
}

fn main() -> ProtocolResult<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    let [targets, regions, workers, dry_run, backend @ ..] = args.as_slice() else {
        return Err(
            "expected TARGETS REGIONS WORKERS DRY_RUN [--worker BATCH_SIZE EXECUTABLE [ARGS ...]]"
                .into(),
        );
    };
    let targets = targets.parse::<NonZeroUsize>()?.get();
    let regions: Vec<_> = (0..regions.parse::<NonZeroUsize>()?.get())
        .map(|index| format!("region-{index:08}"))
        .collect();
    let worker_count = workers.parse::<NonZeroUsize>()?.get().min(targets);
    let dry_run = dry_run.parse()?;
    let (external, batch_size) = match backend {
        [] => (None, 1),
        [flag, batch_size, executable, worker_args @ ..] if flag == "--worker" => (
            Some((executable, worker_args)),
            batch_size.parse::<NonZeroUsize>()?.get(),
        ),
        _ => {
            return Err("expected --worker BATCH_SIZE EXECUTABLE [ARGS ...]".into());
        }
    };
    let targets_per_assignment = (batch_size / regions.len()).clamp(1, targets);
    let assignment_count = targets.div_ceil(targets_per_assignment);

    let stdin = &mut io::stdin().lock();
    wait_for(stdin, "prepare")?;
    let mut workers = Vec::with_capacity(worker_count);
    for _ in 0..worker_count {
        workers.push(
            external
                .map(|(executable, args)| TaskWorker::start(executable, args, "noop"))
                .transpose()?,
        );
    }
    println!("ready");
    io::stdout().flush()?;
    wait_for(stdin, "run")?;

    let started = Instant::now();
    let next_assignment = AtomicUsize::new(0);
    let mut results = thread::scope(|scope| -> ProtocolResult<Vec<_>> {
        let handles: Vec<_> = workers
            .iter_mut()
            .map(|worker| {
                let next_assignment = &next_assignment;
                let regions = &regions;
                scope.spawn(move || -> ProtocolResult<_> {
                    let mut finished = Vec::new();
                    loop {
                        let assignment = next_assignment.fetch_add(1, Ordering::Relaxed);
                        if assignment >= assignment_count {
                            return Ok(finished);
                        }
                        let first = assignment * targets_per_assignment;
                        let end = first + targets_per_assignment.min(targets - first);
                        let tasks = run_assignment(
                            worker.as_mut(),
                            first..end,
                            regions,
                            dry_run,
                            batch_size,
                        )?;
                        finished.push((first, tasks));
                    }
                })
            })
            .collect();
        let mut finished = Vec::with_capacity(assignment_count);
        for handle in handles {
            finished.extend(handle.join().map_err(|_| "runner thread panicked")??);
        }
        Ok(finished)
    })?;
    results.sort_unstable_by_key(|(index, _)| *index);
    let tasks = results.into_iter().flat_map(|(_, tasks)| tasks).collect();
    let execution_seconds = started.elapsed().as_secs_f64();
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Completed {targets} targets across {} regions",
            regions.len()
        ),
    );

    let mut worker_requests = 0;
    for worker in workers.into_iter().flatten() {
        worker_requests += worker.requests();
        worker.finish()?;
    }
    let mut stdout = io::stdout().lock();
    serde_json::to_writer(
        &mut stdout,
        &Run {
            execution_seconds,
            worker_requests,
            tasks,
        },
    )?;
    writeln!(stdout)?;
    Ok(())
}
