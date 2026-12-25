use anvil_task_contract::{Invocation, TaskStatus, worker::TaskWorker};
use serde_json::json;

const PLUGIN: &str = env!("CARGO_BIN_EXE_anvil-noop-plugin");

#[test]
fn worker_preserves_batch_order_and_recovers_from_task_errors() {
    let mut worker = TaskWorker::start(PLUGIN, &[], "noop").unwrap();
    let noop: Invocation = serde_json::from_value(json!({
        "provider": "fixture", "execution_target_type": "account",
        "execution_target_id": "one", "execution_target_name": "One",
        "region": "east", "task_id": "first", "task_name": "noop",
        "dry_run": true, "metadata": {}, "dependency_data": {}
    }))
    .unwrap();
    let mut report = Invocation {
        task_id: "second".into(),
        task_name: "report_vpc_count".into(),
        ..noop.clone()
    };
    let batch = [noop, report.clone()];
    let results = worker.run(&batch).unwrap();
    assert!(results[0].matches(&batch[0]));
    assert_eq!(results[0].result.as_ref().unwrap()["dry_run"], true);
    assert!(results[1].matches(&report));
    assert!(results[1].status == TaskStatus::Error);
    report.dependency_data.insert("vpc_count".into(), json!(3));
    let results = worker.run(&[report]).unwrap();
    assert_eq!(results[0].result.as_ref().unwrap()["vpc_count"], 3);
    assert_eq!(worker.requests(), 2);
    worker.finish().unwrap();
}

#[test]
fn rejects_unadvertised_task() {
    assert!(TaskWorker::start(PLUGIN, &[], "unknown").is_err());
}
