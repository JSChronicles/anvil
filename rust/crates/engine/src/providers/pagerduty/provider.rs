// One SDK client per PagerDuty account. The SDK retries reads only.
use std::collections::{HashMap, HashSet};
use std::time::Duration;

use anvil_task_contract::{Invocation, ProtocolResult, TaskResult, TaskStatus};
use pagerduty_sdk::{Client, ClientConfig, Endpoint, Error, RestRequest};
use serde_json::{Value, json};

use super::{Cloud, ScopedTarget};

pub(super) const OPTIONS: &[&str] = &[
    "token_env",
    "auth_type",
    "api_url",
    "subdomain",
    "from_email",
];

fn option<'a>(options: &'a Value, key: &str) -> Option<&'a str> {
    options[key].as_str().map(str::trim)
}

fn users(value: Option<&Value>, required: bool) -> ProtocolResult<Vec<&str>> {
    if !required && value.is_none_or(Value::is_null) {
        return Ok(Vec::new());
    }
    let items = value
        .and_then(Value::as_array)
        .filter(|v| !v.is_empty())
        .ok_or("PagerDuty requires nonempty metadata.users")?;
    let mut seen = HashSet::new();
    let mut ids = Vec::new();
    for item in items {
        let id = item
            .as_str()
            .map(str::trim)
            .filter(|id| !id.is_empty())
            .ok_or("PagerDuty metadata.users must contain non-empty strings")?;
        if seen.insert(id) {
            ids.push(id);
        }
    }
    Ok(ids)
}

fn limit(value: Option<&Value>) -> ProtocolResult<usize> {
    match value {
        None => Ok(1000),
        Some(value) => value
            .as_u64()
            .and_then(|n| usize::try_from(n).ok())
            .filter(|n| *n > 0)
            .ok_or_else(|| "PagerDuty metadata.max_results must be a positive integer".into()),
    }
}

fn endpoint(options: &Value) -> ProtocolResult<(Endpoint, &str)> {
    const US: &str = "https://api.pagerduty.com";
    const EU: &str = "https://api.eu.pagerduty.com";
    let Some(value) = options.get("api_url") else {
        return Ok((Endpoint::Us, US));
    };
    let origin = value
        .as_str()
        .ok_or("PagerDuty api_url must be a string")?
        .trim();
    let endpoint = Endpoint::custom(origin)
        .map_err(|_| "PagerDuty api_url must be an HTTPS origin without credentials, path, query or fragment")?;
    let origin = origin.strip_suffix('/').unwrap_or(origin);
    Ok(if origin.eq_ignore_ascii_case(US) {
        (Endpoint::Us, US)
    } else if origin.eq_ignore_ascii_case(EU) {
        (Endpoint::Eu, EU)
    } else {
        (endpoint, origin)
    })
}

pub(super) fn validate(target: &Value) -> ProtocolResult<()> {
    let options = &target["provider"]["options"];
    endpoint(options)?;
    if !matches!(
        option(options, "auth_type"),
        None | Some("token" | "bearer")
    ) {
        return Err("PagerDuty auth_type must be token or bearer".into());
    }
    if let Some(name) = option(options, "subdomain")
        && (name.starts_with('-')
            || name.ends_with('-')
            || !name.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-'))
    {
        return Err("invalid PagerDuty subdomain".into());
    }
    Ok(())
}

fn token_env(options: &Value) -> &str {
    option(options, "token_env").unwrap_or_else(|| {
        ["PAGERDUTY_API_TOKEN", "PAGERDUTY_USER_API_KEY"]
            .into_iter()
            .find(|key| std::env::var(key).is_ok_and(|s| !s.trim().is_empty()))
            .unwrap_or("PAGERDUTY_API_TOKEN")
    })
}

pub(super) async fn auth(plan: &Cloud) -> Value {
    let options = &plan.provider.options;
    let (status,message) = match Session::new(options).await {
        Ok(_) => ("success","PagerDuty token presence and REST client construction validated; no API request was made.".into()),
        Err(error) => ("error",error.to_string()),
    };
    json!({"target":plan.name,"source":format!("environment:{}",token_env(options)),"status":status,"message":message})
}

pub struct Session {
    client: Client,
    origin: String,
    auth_type: String,
    from_email: Option<String>,
    #[cfg(test)]
    offline: bool,
}

impl Session {
    pub(super) async fn new(options: &Value) -> ProtocolResult<Self> {
        let (endpoint, origin) = endpoint(options)?;
        let key = token_env(options);
        let token = crate::credentials::variable(key).await?.ok_or_else(|| {
            format!("PagerDuty authentication requires a non-empty {key} environment variable")
        })?;
        let config = ClientConfig::default()
            .timeout(Duration::from_secs(30))
            .read_retries(3, Duration::from_secs(30));
        let auth_type = option(options, "auth_type").unwrap_or("token");
        let client = match auth_type {
            "token" => config.token(token.trim(), endpoint)?,
            "bearer" => config.bearer(token.trim(), endpoint)?,
            _ => return Err("invalid PagerDuty authentication type".into()),
        };
        Ok(Self {
            client,
            origin: origin.to_owned(),
            auth_type: auth_type.into(),
            #[cfg(test)]
            offline: false,
            from_email: option(options, "from_email").map(str::to_owned),
        })
    }

    pub(super) fn target(&self, plan: &Cloud) -> ScopedTarget {
        let id = option(&plan.provider.options, "subdomain")
            .map(str::to_ascii_lowercase)
            .unwrap_or_else(|| plan.name.clone());
        ScopedTarget {
            metadata: [
                ("pagerduty_account".into(), json!(id)),
                ("pagerduty_api_url".into(), json!(self.origin)),
                ("pagerduty_auth_type".into(), json!(self.auth_type)),
            ]
            .into_iter()
            .collect(),
            name: id.clone(),
            id,
            kind: "account".into(),
            regions: plan.regions.clone(),
        }
    }

    async fn page(&self, request: RestRequest, offset: usize, size: usize) -> Result<Value, Error> {
        #[cfg(test)]
        if self.offline {
            return Ok(
                json!({"offset":offset,"limit":size,"more":false,"services":[],"teams":[],"users":[],"escalation_policies":[]}),
            );
        }
        self.request(request)
            .query(&[("offset", offset), ("limit", size)])
            .send()
            .await
    }
    fn request(&self, request: RestRequest) -> RestRequest {
        match &self.from_email {
            Some(email) => request.from_email(email),
            None => request,
        }
    }
}

// Use the SDK's JSON response to preserve omitted fields, explicit nulls and extra keys.
async fn inventory(
    call: &Invocation,
    (field, count, label): (&str, &str, &str),
    mut page: impl AsyncFnMut(usize, usize) -> Result<Value, Error>,
) -> ProtocolResult<TaskResult> {
    let maximum = limit(call.metadata.get("max_results"))?;
    let mut items = Vec::new();
    let mut offset = 0;
    loop {
        if anvil_cancellation::requested() {
            let mut result = TaskResult::failure(call, "PagerDuty inventory interrupted".into());
            result.status = TaskStatus::Interrupted;
            return Ok(result);
        }
        let size = (maximum - items.len()).min(100);
        let mut body = page(offset, size).await?;
        let rows = body[field]
            .as_array_mut()
            .ok_or("missing PagerDuty collection")?;
        let empty = rows.is_empty();
        items.extend(rows.drain(..).take(maximum - items.len()));
        if items.len() == maximum
            || !body["more"]
                .as_bool()
                .ok_or("missing PagerDuty more flag")?
        {
            break;
        }
        let step = body["limit"]
            .as_u64()
            .filter(|n| *n > 0 && *n <= size as u64)
            .ok_or("invalid PagerDuty page size")?;
        if empty || body["offset"].as_u64() != Some(offset as u64) {
            return Err("invalid PagerDuty page offset".into());
        }
        offset = offset
            .checked_add(step as usize)
            .ok_or("PagerDuty page overflow")?;
    }
    let mut data = json!({});
    if field == "users" {
        let ids = users(call.metadata.get("users"), false)?;
        let mut unmatched = Vec::new();
        if !ids.is_empty() {
            let index: HashMap<_, _> = items
                .iter()
                .filter_map(|row| Some((row["id"].as_str()?, row)))
                .collect();
            items = ids
                .into_iter()
                .filter_map(|id| match index.get(id) {
                    Some(row) => Some((*row).clone()),
                    None => {
                        unmatched.push(id);
                        None
                    }
                })
                .collect();
        }
        data["unmatched_users"] = json!(unmatched);
    }
    let n = items.len();
    data[count] = json!(n);
    data[field] = Value::Array(items);
    let mut result = TaskResult::success(call, data);
    anvil_task_contract::log(
        "INFO",
        format_args!(
            "Listed {n} PagerDuty {label} for {}",
            call.execution_target_name
        ),
    );
    let message = format!(
        "Listed {n} PagerDuty {label} for {} region {}",
        call.execution_target_id, call.region
    );
    result.actions.push(message);
    Ok(result)
}

async fn remove(
    call: &Invocation,
    mut delete: impl AsyncFnMut(&str) -> Result<(), Error>,
    cancelled: impl Fn() -> bool,
) -> ProtocolResult<TaskResult> {
    let ids = users(call.metadata.get("users"), true)?;
    let mut rows = Vec::new();
    let mut actions = Vec::new();
    let mut removed = 0;
    let mut failed = 0;
    let mut interrupted = false;
    let account = &call.execution_target_id;
    for &id in &ids {
        if cancelled() {
            interrupted = true;
            break;
        }
        if call.dry_run {
            rows.push(json!({"id":id,"status":"planned"}));
            let message =
                format!("(dry-run) Would remove PagerDuty user {id} from account {account}");
            anvil_task_contract::log("INFO", &message);
            actions.push(message);
            continue;
        }
        // Once submitted a deletion may have succeeded even if the response was lost.
        // Never retry it, including on a timeout or a rate limit.
        match delete(id).await {
            Ok(()) => {
                removed += 1;
                rows.push(json!({"id":id,"status":"removed"}));
                let message = format!("Removed PagerDuty user {id} from account {account}");
                anvil_task_contract::log("INFO", &message);
                actions.push(message);
            }
            Err(error) => {
                failed += 1;
                let kind = error
                    .api_failure()
                    .map(|failure| format!("{:?}", failure.kind))
                    .unwrap_or_else(|| "UnknownOutcome".into());
                anvil_task_contract::log(
                    "ERROR",
                    format_args!("Failed to remove PagerDuty user {id}: {kind}"),
                );
                rows.push(json!({"id":id,"status":"failed","error":kind}));
            }
        }
    }
    let mut result = TaskResult::success(
        call,
        json!({
            "requested_count":ids.len(),"planned_count":if call.dry_run {rows.len()} else {0},
            "removed_count":removed,"failed_count":failed,"users":rows
        }),
    );
    result.actions = actions;
    if interrupted {
        result.status = TaskStatus::Interrupted;
        result.error = Some("PagerDuty cleanup interrupted".into());
    } else if failed > 0 {
        result.status = TaskStatus::Error;
        result.error = Some("remove_user failed for one or more PagerDuty users".into());
    }
    Ok(result)
}

pub(super) type Handle = Session;
impl super::Driver for Handle {
    #[cfg(test)]
    fn offline(endpoint: &str) -> Option<(&'static str, Self)> {
        let _ = endpoint;
        Some((
            "account",
            Self {
                client: ClientConfig::default()
                    .token(
                        "fixture",
                        Endpoint::custom("https://fixture.invalid").unwrap(),
                    )
                    .unwrap(),
                origin: "fixture".into(),
                auth_type: "token".into(),
                from_email: None,
                offline: true,
            },
        ))
    }

    const MODES: &[&str] = &["account"];
    async fn auth(plan: &super::Cloud) -> Value {
        auth(plan).await
    }
    fn configure(
        plan: &mut super::Cloud,
        target: &Value,
        include: Option<&[String]>,
        exclude: Option<&[String]>,
    ) -> ProtocolResult<super::Policy> {
        if include.is_some()
            || exclude.is_some()
            || plan.include.is_some()
            || plan.exclude.is_some()
            || (!plan.regions.is_empty() && plan.regions != ["global"])
        {
            return Err("PagerDuty requires global and no target filters".into());
        }
        validate(target)?;
        Ok((OPTIONS, "global"))
    }
    async fn open(plan: &super::Cloud) -> ProtocolResult<Self> {
        Session::new(&plan.provider.options).await
    }
    async fn targets(&self, plan: &super::Cloud) -> ProtocolResult<Vec<super::ScopedTarget>> {
        Ok(vec![self.target(plan)])
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;

    fn call(task: &str) -> Invocation {
        serde_json::from_value(json!({
            "task_id":"fixture","task_name":task,"provider":"pagerduty",
            "execution_target_id":"account","execution_target_name":"account",
            "execution_target_type":"account","region":"global","dry_run":false,
            "metadata":{"users":[" B ", "A","A","missing"],"max_results":2},"dependency_data":{}
        }))
        .unwrap()
    }

    #[tokio::test]
    async fn page_limit_precedes_selection() {
        let mut pages = vec![];
        let result = inventory(&call("list_user"),("users","user_count","user(s)"),async |offset,size| {
            pages.push((offset,size));
            Ok(json!({"users":[{"id":if offset==0 {"A"} else {"B"},"email":null}],"offset":offset,"limit":1,"more":true}))
        }).await.unwrap();
        assert_eq!(pages, [(0, 2), (1, 1)]);
        assert_eq!(
            result.result.unwrap(),
            json!({"users":[{"id":"B","email":null},{"id":"A","email":null}],"user_count":2,"unmatched_users":["missing"]})
        );
    }

    #[tokio::test]
    async fn reject_nonadvancing_page() {
        assert!(
            inventory(
                &call("list_team"),
                ("teams", "team_count", "team(s)"),
                async |_, _| Ok(json!({"teams":[{}],"offset":0,"limit":0,"more":true}))
            )
            .await
            .is_err()
        );
    }

    #[tokio::test]
    async fn dry_run_never_deletes() {
        let mut call = call("remove_user");
        call.dry_run = true;
        let result = remove(&call, async |_| panic!("unexpected delete"), || false)
            .await
            .unwrap();
        assert_eq!(result.actions.len(), 3);
        assert_eq!(result.result.unwrap()["planned_count"], 3);
    }

    #[tokio::test]
    async fn failed_delete_is_never_replayed() {
        let mut attempts = Vec::new();
        let result = remove(
            &call("remove_user"),
            async |id| {
                attempts.push(id.to_owned());
                match id {
                    "A" => Err(Error::Api {
                        status: 429,
                        code: None,
                        retry_after: Some(Duration::ZERO),
                    }),
                    "missing" => Err(Error::InvalidResponse("sensitive response")),
                    _ => Ok(()),
                }
            },
            || false,
        )
        .await
        .unwrap();
        assert_eq!(attempts, ["B", "A", "missing"]);
        assert!(result.status == TaskStatus::Error);
        assert_eq!(result.actions.len(), 1);
        let data = result.result.unwrap();
        assert_eq!(data["removed_count"], 1);
        assert_eq!(data["failed_count"], 2);
        assert_eq!(data["users"][1]["error"], "RateLimit");
        assert!(!data.to_string().contains("sensitive"));
    }

    #[tokio::test]
    async fn cancellation_preserves_completed_deletions() {
        let done = Cell::new(false);
        let result = remove(
            &call("remove_user"),
            async |_| {
                assert!(!done.replace(true));
                Ok(())
            },
            || done.get(),
        )
        .await
        .unwrap();
        assert!(result.status == TaskStatus::Interrupted);
        assert_eq!(result.result.unwrap()["removed_count"], 1);
    }
}
