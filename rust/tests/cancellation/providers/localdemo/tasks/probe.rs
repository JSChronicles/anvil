use anvil_task_contract::{Invocation, TaskResult};
use std::time::{Duration, Instant};

pub fn run(call: &Invocation) -> TaskResult {
    if call.task_id == "active" {
        let marker = std::path::PathBuf::from(std::env::var_os("ANVIL_CANCEL_FILE").unwrap());
        std::fs::write(marker.with_extension("ready"), b"ready").unwrap();
        let start = Instant::now();
        while !marker.exists() {
            assert!(
                start.elapsed() < Duration::from_secs(1800),
                "no cancellation received"
            );
            std::thread::sleep(Duration::from_millis(40));
        }
    }
    TaskResult::success(call, serde_json::json!({"observed":call.task_id}))
}
