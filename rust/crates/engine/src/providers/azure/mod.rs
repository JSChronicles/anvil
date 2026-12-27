//! Azure public cloud credentials scoped to this run.
mod waf;
use azure_core::credentials::TokenCredential;
use azure_identity::{
    DeveloperToolsCredential, ManagedIdentityCredential, ManagedIdentityCredentialOptions,
    UserAssignedId, WorkloadIdentityCredential,
};
use std::collections::HashSet;

use anvil_task_contract::{Invocation, ProtocolResult, TaskResult};
use reqwest::{Client, Url};
use serde_json::{Value, json};

pub struct Session {
    client: Client,
    token: String,
}

fn management_url(path: &str) -> ProtocolResult<Url> {
    let url = Url::parse(path)?;
    if url.scheme() != "https"
        || url.host_str() != Some("management.azure.com")
        || url.port().is_some()
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return Err("unexpected Azure management pagination URL".into());
    }
    Ok(url)
}

impl Session {
    pub async fn login(options: &Value) -> ProtocolResult<Self> {
        let credential = |key: &str| -> ProtocolResult<String> {
            options[key]
                .as_str()
                .map(str::to_owned)
                .or_else(|| std::env::var(format!("AZURE_{}", key.to_ascii_uppercase())).ok())
                .filter(|text| !text.trim().is_empty())
                .ok_or_else(|| format!("missing Azure {key}").into())
        };
        let client = Client::builder()
            .timeout(std::time::Duration::from_secs(60))
            .redirect(reqwest::redirect::Policy::none())
            .build()?;
        if options.get("client_secret").is_none()
            && std::env::var_os("AZURE_CLIENT_SECRET").is_none()
        {
            let id = credential("client_id").ok();
            let scope = &["https://management.azure.com/.default"];
            let access = if std::env::var_os("AZURE_FEDERATED_TOKEN_FILE").is_some() {
                let settings = azure_identity::WorkloadIdentityCredentialOptions {
                    client_id: id,
                    tenant_id: credential("tenant_id").ok(),
                    ..Default::default()
                };
                WorkloadIdentityCredential::new(Some(settings))?
                    .get_token(scope, None)
                    .await
            } else {
                let settings = ManagedIdentityCredentialOptions {
                    user_assigned_id: id.clone().map(UserAssignedId::ClientId),
                    ..Default::default()
                };
                match ManagedIdentityCredential::new(Some(settings))?
                    .get_token(scope, None)
                    .await
                {
                    Err(_) if id.is_none() && std::env::var_os("IDENTITY_ENDPOINT").is_none() => {
                        DeveloperToolsCredential::new(None)?
                            .get_token(scope, None)
                            .await
                    }
                    result => result,
                }
            }
            .map_err(|_| "Azure default credential authentication failed")?;
            return Ok(Self {
                client,
                token: access.token.secret().to_owned(),
            });
        }
        let tenant = credential("tenant_id")?;
        if !tenant
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'-'))
            || matches!(tenant.as_str(), "." | "..")
        {
            return Err("invalid Azure tenant ID".into());
        }
        let response = client
            .post(format!(
                "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
            ))
            .form(&[
                ("client_id", credential("client_id")?),
                (
                    "client_secret",
                    crate::credentials::resolve(credential("client_secret")?).await?,
                ),
                ("scope", "https://management.azure.com/.default".into()),
                ("grant_type", "client_credentials".into()),
            ])
            .send()
            .await
            .map_err(|error| error.without_url())?;
        if !response.status().is_success() {
            return Err(format!("Azure authentication failed ({})", response.status()).into());
        }
        let body: Value = response.json().await.map_err(|error| error.without_url())?;
        Ok(Self {
            client,
            token: body["access_token"]
                .as_str()
                .filter(|value| !value.is_empty())
                .ok_or("missing Azure token")?
                .into(),
        })
    }

    async fn list(
        &self,
        subscription: Option<&str>,
        resource: &str,
        version: &str,
    ) -> ProtocolResult<Vec<Value>> {
        let mut url = management_url("https://management.azure.com/subscriptions")?;
        if let Some(id) = subscription {
            if id.is_empty() || matches!(id, "." | "..") || id.contains(['/', '\\']) {
                return Err("invalid Azure subscription ID".into());
            }
            url.path_segments_mut()
                .expect("management base URL")
                .extend([id, resource]);
        }
        url.query_pairs_mut().append_pair("api-version", version);
        let mut rows = Vec::new();
        let mut seen = HashSet::new();
        loop {
            if !seen.insert(url.clone()) {
                return Err("repeated Azure pagination URL".into());
            }
            let response = self
                .client
                .get(url)
                .bearer_auth(&self.token)
                .send()
                .await
                .map_err(|error| error.without_url())?;
            if !response.status().is_success() {
                return Err(
                    format!("Azure management request failed ({})", response.status()).into(),
                );
            }
            let mut page: Value = response.json().await.map_err(|error| error.without_url())?;
            rows.append(
                page["value"]
                    .as_array_mut()
                    .ok_or("invalid Azure collection")?,
            );
            let Some(next) = page["nextLink"].as_str() else {
                return Ok(rows);
            };
            url = management_url(next)?;
        }
    }

    pub async fn subscriptions(&self) -> ProtocolResult<Vec<Value>> {
        self.list(None, "", "2022-12-01").await
    }
    pub async fn locations(&self, id: &str) -> ProtocolResult<Vec<Value>> {
        self.list(Some(id), "locations", "2022-12-01").await
    }
    pub async fn run(&self, task: &Invocation) -> ProtocolResult<TaskResult> {
        if task.task_name.starts_with("list_waf_") && task.execution_target_type == "subscription" {
            return self.waf_inventory(task).await;
        }
        if task.task_name != "count_resource_groups" || task.execution_target_type != "subscription"
        {
            return Err("expected Azure resource group count for a subscription".into());
        }
        let groups = self
            .list(
                Some(&task.execution_target_id),
                "resourcegroups",
                "2021-04-01",
            )
            .await?;
        let mut value = json!({"region":task.region,"resource_group_count":groups.len()});
        if groups.len() <= 100 {
            value["resource_groups"] = Value::Array(
                groups
                    .iter()
                    .map(|group| json!({"name":group["name"],"location":group["location"],"id":group["id"]}))
                    .collect(),
            );
        }
        let mut result = TaskResult::success(task, value);
        result.actions.push(format!(
            "Counted {} Azure resource group(s) in subscription {} region {}",
            groups.len(),
            task.execution_target_id,
            task.region
        ));
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn pagination_stays_on_management_host() {
        assert!(management_url("https://management.azure.com/subscriptions?next=1").is_ok());
        for url in [
            "http://management.azure.com/",
            "https://management.azure.com.example.org/",
            "https://management.azure.com@other.example/",
        ] {
            assert!(management_url(url).is_err());
        }
    }
}
