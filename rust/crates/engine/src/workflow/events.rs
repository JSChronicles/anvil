//! Opt-in frames preceding the normal engine response. Only the CLI owns files.
use serde_json::{Value, json};
use std::io::{self, Write};

pub(super) struct Events {
    pub index: usize,
    pub generated: String,
}

impl Events {
    pub fn enabled(index: usize) -> Option<Self> {
        (std::env::var_os("ANVIL_RESULT_EVENTS").as_deref() == Some("1".as_ref())).then(|| Self {
            index,
            generated: super::timestamp(),
        })
    }

    fn send(&self, mut message: Value) -> io::Result<()> {
        message["index"] = json!(self.index);
        let mut bytes = vec![0x1e];
        serde_json::to_writer(&mut bytes, &message)?;
        bytes.push(b'\n');
        let mut output = io::stdout().lock();
        output.write_all(&bytes)?;
        output.flush()
    }

    pub fn plan(
        &self,
        name: &str,
        provider: &str,
        engine: &str,
        dry_run: bool,
        entities: Vec<Value>,
    ) -> io::Result<()> {
        self.send(
            json!({"event":"plan","target":name,"provider":provider,"provider_engine":engine,
            "generated_at":self.generated,"dry_run":dry_run,"entities":entities}),
        )
    }

    pub fn start(&self, id: &str) -> io::Result<()> {
        self.send(json!({"event":"started","entity_id":id}))
    }

    pub fn complete(&self, entity: &mut Value) -> io::Result<()> {
        let mut message = json!({"event":"entity","index":self.index});
        let mut stub = json!({});
        for (key, field) in entity
            .as_object()
            .ok_or_else(|| io::Error::other("invalid entity"))?
        {
            if key == "tasks" {
                stub[key]=Value::Array(field.as_array().ok_or_else(||io::Error::other("invalid task list"))?.iter().map(|task|json!({
                    "status":task["status"],"task_engine":task["task_engine"],"task_name":task["task_name"]
                })).collect());
            } else {
                stub[key] = field.clone();
            }
        }
        message["entity"] = std::mem::replace(entity, stub);
        self.send(message)
    }
}
