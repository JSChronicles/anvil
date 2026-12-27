mod benchmark;
mod credentials;
mod providers;
mod task_plugins;
mod workflow;

use std::collections::HashSet;
use std::env;
use std::io::{self, BufRead, Write};
use std::time::Instant;

use anvil_task_contract::{Invocation, ProtocolResult as RunResult, TaskResult};
use providers::aws::{
    AwsIdentity, AwsMode, AwsOptions, OrganizationDiscoveryCache, is_account_id, run_native_task,
};
use serde::Serialize;

#[derive(Serialize)]
struct Run {
    execution_seconds: f64,
    tasks: Vec<TaskResult>,
}

fn expect_command(input: &mut impl BufRead, expected: &str) -> RunResult<()> {
    let mut command = String::new();
    input.read_line(&mut command)?;
    if command.trim_end() != expected {
        return Err(format!("expected {expected} from the benchmark controller").into());
    }
    Ok(())
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> RunResult<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    if let [command, options @ ..] = args.as_slice() {
        if matches!(command.as_str(), "run" | "run-prepared" | "run-extensions") {
            anvil_cancellation::install()?;
        }
        match command.as_str() {
            "credential-adapter" if options.is_empty() => return credentials::serve().await,
            "validate-secrets" => {
                return credentials::validate(options)
                    .await
                    .map_err(|error| error.to_string().into());
            }
            "aws-task-names" if options.is_empty() => {
                let names: Vec<_> = anvil_task_contract::aws_tasks()
                    .chain(["noop", "noop_fail"])
                    .collect();
                serde_json::to_writer(io::stdout().lock(), &names)?;
                return Ok(());
            }
            "run" => return workflow::run(options, false).await,
            "validate" => return workflow::validate(options, false).await,
            "check-auth" => return workflow::validate(options, true).await,
            "run-prepared" if options.is_empty() => return workflow::run_prepared().await,
            "run-extensions" if options.is_empty() => return workflow::run_extensions().await,
            "provider-operation" if options.is_empty() => {
                return providers::native_cloud::operation().await;
            }
            "register-task-plugin" => return task_plugins::register(options),
            "benchmark-workflow" => {
                wait_for_benchmark_controller()?;
                return workflow::run(options, true).await;
            }
            _ => {}
        }
    }
    let (task_name, scope) = match args.as_slice() {
        [flag, task, scope @ ..] if flag == "--task" => (task.as_str(), scope),
        scope => ("noop", scope),
    };
    if !matches!(task_name, "noop" | "count_vpc") {
        return Err("expected --task noop or --task count_vpc".into());
    }
    let [profile, account, regions @ ..] = scope else {
        return Err("expected [--task TASK] AWS_PROFILE ACCOUNT_ID REGION [REGION ...]".into());
    };
    if regions.is_empty() || regions.iter().collect::<HashSet<_>>().len() != regions.len() {
        return Err("provide at least one region and no duplicates".into());
    }
    if !is_account_id(account) {
        return Err("provide exactly one 12-digit account ID".into());
    }

    wait_for_benchmark_controller()?;

    let started = Instant::now();
    let options = AwsOptions {
        profile: Some(profile.clone()),
        ..AwsOptions::default()
    };
    let plan = AwsIdentity::authenticate(&options, regions)
        .await?
        .plan(
            AwsMode::Organization,
            &options,
            Some(std::slice::from_ref(account)),
            None,
            regions,
            &OrganizationDiscoveryCache::default(),
        )
        .await?;
    let [selected] = plan.accounts.as_slice() else {
        return Err("benchmark requires one active organization account".into());
    };
    if plan.regions != regions {
        return Err("benchmark requires all requested regions to be enabled".into());
    }
    let runtime = plan.open_account(selected, &options).await?;
    let mut tasks = Vec::with_capacity(regions.len());
    for region in regions {
        let session = runtime.open_region(region);
        let invocation = Invocation {
            task_id: task_name.to_owned(),
            task_name: task_name.to_owned(),
            provider: "aws".to_owned(),
            execution_target_id: account.clone(),
            execution_target_name: selected.name.clone(),
            execution_target_type: "account".to_owned(),
            region: region.clone(),
            dry_run: true,
            metadata: Default::default(),
            dependency_data: Default::default(),
            dependency_task_results: Vec::new(),
            aws_session: None,
        };
        tasks.push(run_native_task(&invocation, &session).await?);
    }
    let execution_seconds = started.elapsed().as_secs_f64();
    let mut output = io::stdout().lock();
    serde_json::to_writer(
        &mut output,
        &Run {
            execution_seconds,
            tasks,
        },
    )?;
    writeln!(output)?;
    Ok(())
}

fn wait_for_benchmark_controller() -> RunResult<()> {
    let mut input = io::stdin().lock();
    expect_command(&mut input, "prepare")?;
    println!("ready");
    io::stdout().flush()?;
    expect_command(&mut input, "run")
}
