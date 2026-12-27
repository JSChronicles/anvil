//! Configuration and transport shared by the additional native providers.

use std::io;
use std::time::Duration;

use anvil_task_contract::{Invocation, ProtocolResult, TaskResult, read_message, write_message};
use reqwest::Client;
use serde::Deserialize;
use serde_json::{Value, json};

use super::{datadog, gcp};

#[derive(Deserialize)]
#[serde(tag = "provider", rename_all = "snake_case")]
pub(crate) enum Settings {
    Datadog(datadog::Settings),
    Gcp(gcp::Settings),
}

pub(crate) enum Session {
    Datadog(datadog::Session),
    Gcp(gcp::Session),
}

impl Settings {
    pub(crate) async fn open(&self, provider: &str) -> ProtocolResult<Session> {
        let client = Client::builder()
            .timeout(Duration::from_secs(60))
            .redirect(reqwest::redirect::Policy::none())
            .build()?;
        match self {
            Self::Datadog(settings) if provider == "datadog" => {
                Ok(Session::Datadog(settings.open(client).await?))
            }
            Self::Gcp(settings) if provider == "gcp" => Ok(Session::Gcp(settings.open(client)?)),
            _ => Err("native cloud settings do not match the provider".into()),
        }
    }
}

impl Session {
    pub(crate) async fn run(&self, task: &Invocation) -> TaskResult {
        match self {
            Self::Datadog(session) => session.run(task).await,
            Self::Gcp(session) => session.run(task).await,
        }
    }
}

#[derive(Deserialize)]
struct Operation {
    provider: String,
    settings: Settings,
    operation: String,
    project_id: Option<String>,
}

impl Operation {
    async fn run(&self) -> ProtocolResult<Value> {
        match (
            self.settings.open(&self.provider).await?,
            self.operation.as_str(),
        ) {
            (Session::Datadog(session), "auth") => {
                session.validate().await?;
                Ok(Value::Null)
            }
            (Session::Gcp(session), "projects") => Ok(json!(session.projects().await?)),
            (Session::Gcp(session), "regions") => {
                let project_id = self
                    .project_id
                    .as_deref()
                    .ok_or("GCP regions require a project ID")?;
                Ok(json!(session.regions(project_id).await?))
            }
            _ => Err("unsupported native cloud provider operation".into()),
        }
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
