//! Configuration and transport shared by the additional native providers.

use std::io;
use std::time::Duration;

use anvil_task_contract::{ProtocolResult, read_message, write_message};
use reqwest::Client;
use serde::Deserialize;
use serde_json::{Value, json};

use super::Runtime;

pub(super) fn client() -> ProtocolResult<Client> {
    Ok(Client::builder()
        .timeout(Duration::from_secs(60))
        .redirect(reqwest::redirect::Policy::none())
        .build()?)
}

#[derive(Deserialize)]
struct Operation {
    provider: String,
    settings: Value,
    operation: String,
    project_id: Option<String>,
}

impl Operation {
    async fn run(&self) -> ProtocolResult<Value> {
        Runtime::prepared(&self.provider, &self.settings)
            .await?
            .operation(&self.operation, self.project_id.as_deref())
            .await
    }
}

pub(crate) async fn operation() -> ProtocolResult<()> {
    let operation = read_message::<Operation>(&mut io::stdin().lock())?;
    let envelope = match operation.run().await {
        Ok(value) => json!({"data": value}),
        Err(error) => json!({"error": error.to_string()}),
    };
    write_message(&envelope, &mut io::stdout().lock())
}

#[cfg(test)]
pub(crate) mod tests {
    use reqwest::Url;
    use std::io::{BufRead, BufReader, Write};
    use std::net::TcpListener;
    use std::thread::{self, JoinHandle};

    pub(crate) fn fixture(replies: Vec<(&'static str, String)>) -> (Url, JoinHandle<Vec<String>>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let endpoint = Url::parse(&format!("http://{}/", listener.local_addr().unwrap())).unwrap();
        let server = thread::spawn(move || {
            let mut requests = Vec::new();
            for (status, body) in replies {
                let (mut connection, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(&connection);
                let mut request = String::new();
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap() == 0 || line == "\r\n" {
                        break;
                    }
                    request.push_str(&line);
                }
                requests.push(request);
                write!(connection, "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).unwrap();
            }
            requests
        });
        (endpoint, server)
    }

    pub(crate) fn invocation(
        provider: &str,
        task: &str,
        kind: &str,
    ) -> anvil_task_contract::Invocation {
        anvil_task_contract::Invocation {
            provider: provider.into(),
            task_id: task.into(),
            task_name: task.into(),
            execution_target_id: "fixture".into(),
            execution_target_name: "Fixture".into(),
            execution_target_type: kind.into(),
            region: "global".into(),
            dry_run: false,
            metadata: Default::default(),
            dependency_data: Default::default(),
            dependency_task_results: Vec::new(),
            aws_session: None,
        }
    }
}
