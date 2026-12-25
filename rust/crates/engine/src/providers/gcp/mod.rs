//! GCP metadata and discovery using Google ADC and the published REST APIs.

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

    pub(crate) async fn run(&self, task: &Invocation) -> TaskResult {
        self.project_info(task)
            .await
            .unwrap_or_else(|error| TaskResult::failure(task, error.to_string()))
    }

    async fn project_info(&self, task: &Invocation) -> ProtocolResult<TaskResult> {
        if task.task_name != "get_project_info" {
            return Err("unsupported GCP native task".into());
        }
        let project = task.execution_target_id.trim();
        if project.is_empty() || task.execution_target_type != "project" {
            return Err("get_project_info requires a GCP project execution target".into());
        }
        let mut url = self.resource_manager.join("v3/projects/")?;
        url.path_segments_mut()
            .expect("Resource Manager base URL")
            .pop_if_empty()
            .push(project);
        let remote = self.get(url).await?;
        let mut payload = json!({
            "project_id": remote["projectId"].as_str().filter(|id| !id.is_empty()).unwrap_or(project),
            "region": task.region,
            "project_name": remote["name"].as_str().unwrap_or_default(),
            "display_name": remote["displayName"].as_str().unwrap_or_default(),
            "state": remote["state"].as_str().unwrap_or("STATE_UNSPECIFIED"),
            "parent": remote["parent"].as_str().unwrap_or_default(),
        });
        if let Some(state) = remote["state"].as_i64() {
            payload["state"] = json!(state.to_string());
        }
        let mut result = TaskResult::success(task, payload);
        result.actions.push(format!(
            "Read GCP project metadata for project {project} region {}",
            task.region
        ));
        Ok(result)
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
        let result = session.run(&task).await;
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
