//! Credentials are resolved only after a provider has selected its source.
use std::{cell::RefCell, collections::HashMap, env, sync::Arc, time::Duration};

use anvil_task_contract::{ProtocolResult, write_message};
use onepassword_sdk::{Error, OnePassword, Secret, SecretConfig, Secrets};
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::sync::OnceCell;
use zeroize::Zeroizing;

fn configured() -> ProtocolResult<OnePassword> {
    let required = |key| env::var(key).map_err(|_| Error::Environment(key));
    let builder = OnePassword::builder();
    let builder = match env::var("ANVIL_OP_BACKEND").as_deref() {
        Ok("connect") => builder.connect(
            &required("OP_CONNECT_HOST")?,
            &required("OP_CONNECT_TOKEN")?,
        ),
        Ok("service-account") => builder.service_account(&required("OP_SERVICE_ACCOUNT_TOKEN")?),
        Err(env::VarError::NotPresent) => builder.from_env()?,
        _ => return Err("ANVIL_OP_BACKEND must be connect or service-account".into()),
    };
    let sdk = builder
        .timeout(Duration::from_secs(30))
        .max_retries(3)
        .build()?;
    sdk.secrets()?;
    Ok(sdk)
}

// The engine runs one command on a current-thread runtime. Drop the client and
// zeroizing values with that thread, including when a Python worker closes stdin.
#[derive(Default)]
struct State {
    client: Option<Arc<OnePassword>>,
    fields: HashMap<String, Arc<OnceCell<Credential>>>,
}
thread_local! {
    static STATE: RefCell<State> = RefCell::default();
}

fn client() -> ProtocolResult<Arc<OnePassword>> {
    STATE.with_borrow_mut(|state| {
        if let Some(client) = &state.client {
            return Ok(client.clone());
        }
        let sdk = Arc::new(configured()?);
        state.client = Some(sdk.clone());
        Ok(sdk)
    })
}

enum Credential {
    Field(Secret),
    Named(Arc<SecretConfig>, &'static str),
    Attachment(Zeroizing<Vec<u8>>),
}

impl Credential {
    fn expose(&self) -> Result<&str, Error> {
        let text = match self {
            Self::Field(value) => value.expose(),
            Self::Named(config, key) => config.get(key)?.expose(),
            Self::Attachment(bytes) => std::str::from_utf8(bytes).map_err(|_| Error::Decode)?,
        };
        if text.trim().is_empty() || text.contains('\0') {
            return Err(Error::MissingValue);
        }
        Ok(text)
    }
}

fn slot(reference: &str) -> Arc<OnceCell<Credential>> {
    STATE.with_borrow_mut(|state| {
        state
            .fields
            .entry(reference.to_owned())
            .or_default()
            .clone()
    })
}

fn attachment(reference: &str) -> bool {
    reference.ends_with("?attr=content") || reference.ends_with("?attribute=content")
}

// A credential attachment (e.g. a GitHub App PEM) must be nonempty UTF-8.
async fn read_attachment(sdk: &OnePassword, reference: &str) -> ProtocolResult<Credential> {
    let mut stream = sdk.connect()?.resolve_attachment(reference).await?;
    let mut bytes = Zeroizing::new(Vec::new());
    while let Some(chunk) = stream.chunk().await? {
        if bytes.len() + chunk.len() > 1024 * 1024 {
            return Err("1Password credential attachment exceeds 1 MiB".into());
        }
        bytes.extend_from_slice(&chunk);
    }
    Ok(Credential::Attachment(bytes))
}

pub async fn resolve(value: String) -> ProtocolResult<String> {
    let reference = value.trim();
    if !reference.starts_with("op://") {
        return Ok(value);
    }
    let sdk = client()?;
    let cell = slot(reference);
    let secret = cell
        .get_or_try_init(|| async {
            if attachment(reference) {
                read_attachment(&sdk, reference).await
            } else {
                Ok(Credential::Field(sdk.secrets()?.resolve(reference).await?))
            }
        })
        .await?;
    Ok(secret.expose()?.to_owned())
}

pub async fn variable(name: &str) -> ProtocolResult<Option<String>> {
    match env::var(name) {
        Ok(value) if !value.trim().is_empty() => Ok(Some(resolve(value).await?)),
        _ => Ok(None),
    }
}

// Cloudflare uses an ordered pair. Datadog uses named configuration entries.
pub async fn pair(
    keys: [&str; 2],
    names: Option<[&'static str; 2]>,
) -> ProtocolResult<[String; 2]> {
    resolve_pair(keys.map(|key| env::var(key).unwrap_or_default()), names).await
}

async fn resolve_pair(
    [first, second]: [String; 2],
    names: Option<[&'static str; 2]>,
) -> ProtocolResult<[String; 2]> {
    let refs = [first.trim(), second.trim()];
    if refs[0] != refs[1]
        && refs
            .iter()
            .all(|s| s.starts_with("op://") && !attachment(s))
    {
        let cells = refs.map(slot);
        if cells.iter().all(|cell| !cell.initialized()) {
            let sdk = client()?;
            let values = pair_from(sdk.secrets()?, refs, names).await?;
            for (cell, value) in cells.iter().zip(values) {
                // A concurrent single lookup may already have populated this slot.
                cell.get_or_init(|| async { value }).await;
            }
        }
    }
    Ok([resolve(first).await?, resolve(second).await?])
}

async fn pair_from(
    secrets: Secrets<'_>,
    refs: [&str; 2],
    names: Option<[&'static str; 2]>,
) -> ProtocolResult<[Credential; 2]> {
    if let Some([a, b]) = names {
        let config = Arc::new(secrets.resolve_config([(a, refs[0]), (b, refs[1])]).await?);
        return Ok([
            Credential::Named(config.clone(), a),
            Credential::Named(config, b),
        ]);
    }
    let mut values = secrets.resolve_many(refs).await.into_iter();
    let mut next = || -> ProtocolResult<Credential> {
        Ok(Credential::Field(
            values.next().ok_or(Error::MissingValue)??,
        ))
    };
    Ok([next()?, next()?])
}

pub async fn validate(keys: &[String]) -> ProtocolResult<()> {
    if keys.is_empty() {
        return Err("supply credential environment variable names".into());
    }
    let refs = keys
        .iter()
        .map(|key| {
            env::var(key)
                .ok()
                .filter(|s| s.trim().starts_with("op://"))
                .ok_or("expected an environment variable containing a 1Password reference")
        })
        .collect::<Result<Vec<_>, _>>()?;
    let sdk = client()?;
    let mut fields = Vec::new();
    for (index, reference) in refs.iter().enumerate() {
        if attachment(reference.trim()) {
            read_attachment(&sdk, reference.trim()).await?.expose()?;
        } else {
            fields.push((index, reference.trim()));
        }
    }
    if let Err(errors) = sdk
        .secrets()?
        .validate(fields.iter().map(|(_, s)| *s))
        .await
    {
        for (index, error) in errors.failures() {
            eprintln!("credential {}: {error}", fields[*index].0 + 1);
        }
        return Err(errors.into());
    }
    Ok(())
}

// Private newline-delimited pipe to the synchronous Python provider adapter.
// Never send a value to an interactive console or the workflow result stream.
pub async fn serve() -> ProtocolResult<()> {
    use std::io::IsTerminal;
    if std::io::stdout().is_terminal() {
        return Err("credential adapter requires a private pipe".into());
    }
    #[derive(serde::Deserialize)]
    enum Request {
        Field(String),
        Pair([String; 2]),
        Config([String; 2]),
    }
    let mut lines = BufReader::new(tokio::io::stdin()).lines();
    while let Some(line) = lines.next_line().await? {
        let request: Request =
            serde_json::from_str(&line).map_err(|_| "invalid credential request")?;
        let response = match request {
            Request::Field(reference) => resolve(reference).await.map(|value| vec![value]),
            Request::Pair(refs) => resolve_pair(refs, None).await.map(Vec::from),
            Request::Config(refs) => resolve_pair(refs, Some(["first", "second"]))
                .await
                .map(Vec::from),
        }
        .map_err(|error| error.to_string());
        write_message(&response, &mut std::io::stdout().lock())?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::providers::native_cloud::tests::fixture;

    #[tokio::test]
    async fn batches_share_item_lookups_and_preserve_order() {
        for names in [None, Some(["api_key", "app_key"])] {
            let (host, server) = fixture(vec![
                ("200 OK", r#"[{"id":"v","name":"Dev"}]"#.into()),
                ("200 OK", r#"[{"id":"i","title":"Login","category":"LOGIN"}]"#.into()),
                ("200 OK", r#"{"id":"i","title":"Login","category":"LOGIN","fields":[{"id":"a","type":"STRING","value":"one"},{"id":"b","type":"CONCEALED","value":"two"}]}"#.into()),
            ]);
            let sdk = OnePassword::builder()
                .connect(host.as_str(), "synthetic")
                .build()
                .unwrap();
            let values = pair_from(sdk.secrets().unwrap(), ["op://v/i/b", "op://v/i/a"], names)
                .await
                .unwrap();
            assert_eq!(
                values.each_ref().map(|v| v.expose().unwrap()),
                ["two", "one"]
            );
            let requests = server.join().unwrap();
            assert_eq!(requests.len(), 3);
            assert!(requests.iter().all(|request| {
                request
                    .to_ascii_lowercase()
                    .contains("authorization: bearer synthetic")
            }));
        }
    }

    #[tokio::test]
    async fn service_account_reports_unavailable_cli() {
        let sdk = OnePassword::builder()
            .service_account("fake")
            .op_path(
                std::env::temp_dir()
                    .join("anvil-absent-op-fixture")
                    .join("op.exe"),
            )
            .build()
            .unwrap();
        let error = sdk
            .secrets()
            .unwrap()
            .resolve("op://v/i/a")
            .await
            .unwrap_err();
        assert!(matches!(error, Error::CliUnavailable));
    }
}
