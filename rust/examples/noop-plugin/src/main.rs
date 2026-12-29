//! Example of a separately built Anvil task executable.

use std::io::{self, BufWriter};

use anvil_task_contract::{
    BatchResponse, Invocation, PROTOCOL_VERSION, ProtocolResult, Request, TaskResult, WorkerHello,
    read_message, write_message,
};
use serde_json::json;

fn execute(invocation: &Invocation) -> TaskResult {
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Running {} for {} in {}",
            invocation.task_name, invocation.execution_target_name, invocation.region
        ),
    );
    match invocation.task_name.as_str() {
        "noop" => TaskResult::success(
            invocation,
            json!({
                "message": "noop",
                "execution_target_id": invocation.execution_target_id,
                "dry_run": invocation.dry_run,
            }),
        ),
        "report_vpc_count" => {
            if let Some(count) = invocation
                .dependency_data
                .get("vpc_count")
                .and_then(serde_json::Value::as_u64)
            {
                TaskResult::success(
                    invocation,
                    json!({"region": invocation.region, "vpc_count": count}),
                )
            } else {
                TaskResult::failure(
                    invocation,
                    "vpc_count must be a nonnegative integer".to_owned(),
                )
            }
        }
        name => TaskResult::failure(invocation, format!("unsupported task {name:?}")),
    }
}

fn main() -> ProtocolResult<()> {
    let mut input = io::stdin().lock();
    let mut output = BufWriter::new(io::stdout().lock());
    write_message(
        &WorkerHello {
            protocol_version: PROTOCOL_VERSION,
            task_names: vec!["noop".to_owned(), "report_vpc_count".to_owned()],
        },
        &mut output,
    )?;
    while let Request::Run { invocations } = read_message::<Request<Vec<Invocation>>>(&mut input)? {
        let results = invocations.iter().map(execute).collect();
        write_message(&BatchResponse { results }, &mut output)?;
    }
    Ok(())
}
