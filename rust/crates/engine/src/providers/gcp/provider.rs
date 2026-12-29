// GCP metadata and discovery using Google ADC and the published REST APIs.

use anvil_task_contract::{Invocation, ProtocolResult, TaskResult};
use google_cloud_auth::credentials::{Builder, CacheableResource, Credentials};
use reqwest::{Client, Url};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize)]
pub(crate) struct Settings {
    quota_project_id: Option<String>,
}

pub(crate) struct Session {
    client: Client,
    credentials: Credentials,
    resource_manager: Url,
    compute: Url,
    quota_project_id: Option<String>,
}

impl Settings {
    pub(crate) fn open(&self, client: Client) -> ProtocolResult<Session> {
        // The launcher sets GOOGLE_APPLICATION_CREDENTIALS in this child only
        // when the target supplies credentials_path explicitly.
        let builder =
            Builder::default().with_scopes(["https://www.googleapis.com/auth/cloud-platform"]);
        let builder = match &self.quota_project_id {
            Some(quota) => builder.with_quota_project_id(quota),
            None => builder,
        };
        let credentials = builder.build().map_err(
            |_| "GCP provider could not build a runtime session from configured credentials",
        )?;
        Ok(Session {
            client,
            credentials,
            resource_manager: Url::parse("https://cloudresourcemanager.googleapis.com/")?,
            compute: Url::parse("https://compute.googleapis.com/")?,
            quota_project_id: self.quota_project_id.clone(),
        })
    }
}

impl Session {
    async fn get(&self, url: Url) -> ProtocolResult<Value> {
        let resource = self.credentials.headers(Default::default()).await.map_err(
            |_| "GCP provider could not acquire an access token from configured credentials",
        )?;
        let CacheableResource::New { mut data, .. } = resource else {
            return Err("GCP credentials did not return request headers".into());
        };
        if let Some(quota) = &self.quota_project_id {
            data.insert("x-goog-user-project", quota.parse()?);
        }
        let response = self
            .client
            .get(url)
            .headers(data)
            .send()
            .await
            .map_err(|error| error.without_url())?;
        let status = response.status();
        if !status.is_success() {
            return Err(format!("GCP API returned HTTP {status}").into());
        }
        Ok(response.json().await.map_err(|error| error.without_url())?)
    }

    async fn pages(&self, base: Url, field: &str) -> ProtocolResult<Vec<Value>> {
        let mut rows = Vec::new();
        let mut seen = std::collections::HashSet::new();
        let mut url = base.clone();
        loop {
            let mut response = self.get(url).await?;
            match response.get_mut(field).map(Value::take) {
                None => {}
                Some(Value::Array(items)) => rows.extend(items),
                _ => return Err(format!("GCP API returned an invalid {field} collection").into()),
            }
            let Some(next) = response["nextPageToken"]
                .as_str()
                .filter(|token| !token.is_empty())
            else {
                return Ok(rows);
            };
            if !seen.insert(next.to_owned()) {
                return Err("GCP API repeated a pagination token".into());
            }
            url = base.clone();
            url.query_pairs_mut().append_pair("pageToken", next);
        }
    }

    pub(crate) async fn projects(&self) -> ProtocolResult<Vec<Value>> {
        self.pages(
            self.resource_manager.join("v3/projects:search")?,
            "projects",
        )
        .await
    }

    pub(crate) async fn regions(&self, project: &str) -> ProtocolResult<Vec<Value>> {
        let mut url = self.compute.join("compute/v1/projects/")?;
        url.path_segments_mut()
            .expect("Compute base URL")
            .pop_if_empty()
            .extend([project, "regions"]);
        self.pages(url, "items").await
    }
}

pub(super) type Handle = Session;
impl super::Driver for Handle {
    #[cfg(test)]
    fn offline(endpoint: &str) -> Option<(&'static str, Self)> {
        let url = Url::parse(endpoint).unwrap();
        Some((
            "project",
            Self {
                client: Client::builder().no_proxy().build().unwrap(),
                credentials: google_cloud_auth::credentials::anonymous::Builder::new().build(),
                compute: url.clone(),
                resource_manager: url,
                quota_project_id: None,
            },
        ))
    }

    const MODES: &[&str] = &["projects"];
    const DEFERRED_AUTH: bool = true;
    async fn auth(plan: &super::Cloud) -> Value {
        json!({"target":plan.name,"source":"deferred","status":"success","message":"GCP authentication is validated at runtime."})
    }
    fn configure(
        plan: &mut super::Cloud,
        _target: &Value,
        _include: Option<&[String]>,
        _exclude: Option<&[String]>,
    ) -> ProtocolResult<super::Policy> {
        plan.discover = plan.include.is_none();
        Ok((&["quota_project_id", "credentials_path"], "us-central1"))
    }
    async fn open(plan: &super::Cloud) -> ProtocolResult<Self> {
        Settings {
            quota_project_id: plan.provider.options["quota_project_id"]
                .as_str()
                .map(str::to_owned),
        }
        .open(super::native_cloud::client()?)
    }
    async fn prepared(settings: &Value) -> ProtocolResult<Self> {
        serde_json::from_value::<Settings>(settings.clone())?.open(super::native_cloud::client()?)
    }
    async fn operation(&self, operation: &str, project_id: Option<&str>) -> ProtocolResult<Value> {
        match operation {
            "projects" => Ok(json!(self.projects().await?)),
            "regions" => Ok(json!(
                self.regions(project_id.ok_or("GCP regions require a project ID")?)
                    .await?
            )),
            _ => Err("unsupported native cloud provider operation".into()),
        }
    }
    async fn targets(&self, plan: &super::Cloud) -> ProtocolResult<Vec<super::ScopedTarget>> {
        plan.locations(
            false,
            async || self.projects().await,
            async |id: &str| self.regions(id).await,
        )
        .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::providers::native_cloud::tests::{fixture, invocation};
    use google_cloud_auth::credentials::anonymous;

    #[tokio::test]
    async fn native_gcp_discovers_pages_and_reads_project_metadata() {
        let (endpoint, server) = fixture(vec![
            ("200 OK", json!({"projects":[{"projectId":"first"}],"nextPageToken":"more"}).to_string()),
            ("200 OK", json!({"projects":[{"projectId":"fixture"}]}).to_string()),
            ("200 OK", json!({"items":[{"name":"us-central1","status":"UP"}],"nextPageToken":"next"}).to_string()),
            ("200 OK", json!({"items":[{"name":"europe-west1","status":"DOWN"}]}).to_string()),
            ("200 OK", json!({"projectId":"fixture","name":"projects/42","displayName":"Sample","state":"ACTIVE"}).to_string()),
        ]);
        let session = Session {
            client: Client::builder().no_proxy().build().unwrap(),
            credentials: anonymous::Builder::new().build(),
            compute: endpoint.clone(),
            resource_manager: endpoint,
            quota_project_id: Some("quota-fixture".into()),
        };
        assert_eq!(session.projects().await.unwrap().len(), 2);
        assert_eq!(
            session.regions("fixture").await.unwrap()[1]["status"],
            "DOWN"
        );
        let mut task = invocation("gcp", "get_project_info", "project");
        task.region = "us-central1".into();
        task.dry_run = true;
        let result = dispatch(&task, &session).await.unwrap();
        assert_eq!(
            result.result.unwrap(),
            json!({
                "project_id": "fixture", "project_name": "projects/42", "display_name": "Sample",
                "state": "ACTIVE", "parent": "", "region": "us-central1",
            })
        );
        assert_eq!(
            result.actions,
            ["Read GCP project metadata for project fixture region us-central1"]
        );
        let requests = server.join().unwrap();
        assert!(requests[0].starts_with("GET /v3/projects:search "));
        assert!(requests[1].starts_with("GET /v3/projects:search?pageToken=more "));
        assert!(requests[2].starts_with("GET /compute/v1/projects/fixture/regions "));
        assert!(
            requests[3].starts_with("GET /compute/v1/projects/fixture/regions?pageToken=next ")
        );
        assert!(requests[4].starts_with("GET /v3/projects/fixture "));
        assert!(
            requests
                .iter()
                .all(|request| request.contains("x-goog-user-project: quota-fixture"))
        );
    }
}
