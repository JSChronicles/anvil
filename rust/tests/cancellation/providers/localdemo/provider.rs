use anvil_task_contract::ProtocolResult;
use serde_json::{Value, json};

pub fn run(request: &Value) -> ProtocolResult<Value> {
    if request["operation"] == "auth" {
        return Ok(json!({"status":"success"}));
    }
    Ok(json!({"targets":[{"id":"test-a"}]}))
}
