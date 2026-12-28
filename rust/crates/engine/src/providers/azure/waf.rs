//! Read-only Resource Graph discovery followed by ARM child collections.
use super::{Invocation, ProtocolResult, Session, TaskResult, management_url};
use serde_json::{Value, json};
use std::collections::HashSet;

const SPEC: &str = include_str!("../../../../../../src/anvil/providers/azure/waf_inventory.json");
const GRAPH: &str = "https://management.azure.com/providers/Microsoft.ResourceGraph/resources?api-version=2024-04-01";

fn select(value: &mut Value, allowed: &HashSet<String>) {
    match value {
        Value::Array(items) => {
            for item in items {
                select(item, allowed);
            }
        }
        Value::Object(fields) => fields.retain(|key, item| {
            if !allowed.contains(&key.to_ascii_lowercase()) {
                return false;
            }
            select(item, allowed);
            true
        }),
        _ => (),
    }
}

impl Session {
    async fn waf_page(&self, url: &str, body: &Value) -> ProtocolResult<Value> {
        let url = management_url(url)?;
        #[cfg(test)]
        let url=if let Some(origin)=&self.offline{reqwest::Url::parse(&format!("{origin}{}",url.path()))?}else{url};
        let request = if body.is_null() {
            self.client.get(url)
        } else {
            self.client.post(url).json(body)
        };
        let response = request
            .bearer_auth(&self.token)
            .send()
            .await
            .map_err(|error| error.without_url())?;
        if !response.status().is_success() {
            return Err(format!("ARM status {}", response.status()).into());
        }
        Ok(response.json().await.map_err(|error| error.without_url())?)
    }

    pub(super) async fn waf_inventory(&self, task: &Invocation) -> ProtocolResult<TaskResult> {
        let output = collect(
            &task.task_name,
            &task.execution_target_id,
            &task.metadata,
            async |url, body| self.waf_page(url, body).await,
        )
        .await?;
        let count = &output["resource_count"];
        let message = format!("Collected {count} Azure WAF inventory records");
        let mut result = TaskResult::success(task, output);
        result.actions.push(message);
        Ok(result)
    }
}

async fn collect(
    task_name: &str,
    subscription: &str,
    metadata: &serde_json::Map<String, Value>,
    mut fetch: impl AsyncFnMut(&str, &Value) -> ProtocolResult<Value>,
) -> ProtocolResult<Value> {
    let spec: Value = serde_json::from_str(SPEC)?;
    let types = spec["tasks"][task_name]
        .as_object()
        .ok_or("unknown Azure inventory")?;
    let fields = spec["fields"]
        .as_array()
        .ok_or("missing projection")?
        .iter()
        .filter_map(Value::as_str)
        .chain(["id", "name", "type", "properties", "kind", "sku"])
        .map(str::to_ascii_lowercase)
        .collect();
    let names = types
        .keys()
        .map(|name| format!("'{name}'"))
        .collect::<Vec<_>>()
        .join(",");
    let query = format!(
        "Resources | where type in~ ({names}) | project id,name,type,location,kind,sku,properties"
    );
    let body = json!({"subscriptions":[subscription],"query":query,"options":{"resultFormat":"objectArray","$top":1000}});
    let prefix = format!("/subscriptions/{}/", subscription.to_ascii_lowercase());
    let mut pending = vec![(GRAPH.to_owned(), "", body)];
    let mut resources = Vec::new();
    let mut errors = Vec::new();
    while let Some((mut url, child, mut request)) = pending.pop() {
        let mut seen = HashSet::new();
        let result: ProtocolResult<()> = async {
            loop {
                let mut page = fetch(&url, &request).await?;
                let graph = child.is_empty();
                let items = page[if graph { "data" } else { "value" }]
                    .as_array_mut()
                    .ok_or("invalid ARM collection")?;
                for mut raw in items.drain(..) {
                    let id = raw["id"].as_str().ok_or("missing ARM ID")?;
                    if !id.to_ascii_lowercase().starts_with(&prefix)
                        || id.contains(['?', '#', '\\'])
                        || id.contains("/../")
                    {
                        return Err("invalid ARM ID".into());
                    }
                    let kind = raw["type"]
                        .as_str()
                        .unwrap_or_default()
                        .to_ascii_lowercase();
                    let mut service = if graph {
                        let Some(label) = types.get(&kind).and_then(Value::as_str) else {
                            continue;
                        };
                        label
                    } else {
                        child
                    };
                    if service == "Front Door profile"
                        && !raw["sku"]["name"]
                            .as_str()
                            .is_some_and(|sku| sku.ends_with("_AzureFrontDoor"))
                    {
                        continue;
                    }
                    if service == "App Service"
                        && raw["kind"]
                            .as_str()
                            .is_some_and(|kind| kind.to_ascii_lowercase().contains("functionapp"))
                    {
                        service = "Functions";
                    }
                    if service == "DNS record"
                        && !matches!(kind.rsplit('/').next(), Some("a" | "aaaa" | "cname"))
                    {
                        continue;
                    }
                    if let Some(children) = spec["children"][service].as_object() {
                        let version = if service == "DNS zone" {
                            "2018-05-01"
                        } else {
                            "2025-04-15"
                        };
                        for (path, label) in children {
                            pending.push((
                                format!(
                                    "https://management.azure.com{id}/{path}?api-version={version}"
                                ),
                                label.as_str().ok_or("invalid ARM child")?,
                                Value::Null,
                            ));
                        }
                    }
                    let region = raw["location"]
                        .as_str()
                        .filter(|name| !name.is_empty())
                        .unwrap_or("global")
                        .to_owned();
                    select(&mut raw, &fields);
                    raw["region"] = json!(region);
                    raw["service"] = json!(service);
                    resources.push(raw);
                }
                let cursor = &page[if graph { "$skipToken" } else { "nextLink" }];
                if cursor.is_null() || cursor == "" {
                    if page["resultTruncated"] == true
                        || page["resultTruncated"]
                            .as_str()
                            .is_some_and(|flag| flag.eq_ignore_ascii_case("true"))
                    {
                        return Err("truncated Azure inventory".into());
                    }
                    return Ok(());
                }
                let cursor = cursor.as_str().ok_or("invalid ARM pagination")?;
                if !seen.insert(cursor.to_owned()) {
                    return Err("repeated ARM page".into());
                }
                if graph {
                    request["options"]["$skipToken"] = json!(cursor);
                } else {
                    url = cursor.to_owned();
                }
            }
        }
        .await;
        if let Err(error) = result {
            if child.is_empty() {
                return Err(error);
            }
            errors
                .push(json!({"service":child,"error":"ARM collection unavailable or incomplete"}));
        }
    }
    if task_name == "list_waf_container_resource"
        && let Some(bindings) = metadata
            .get("kubernetes_bindings")
            .and_then(Value::as_array)
    {
        for item in bindings {
            if item["controller_id"]
                .as_str()
                .is_some_and(|id| id.to_ascii_lowercase().starts_with(&prefix))
            {
                let mut binding = json!({"service":"Kubernetes binding","region":"global"});
                for key in [
                    "controller_id",
                    "policy_id",
                    "namespace",
                    "kind",
                    "name",
                    "hostname",
                    "section",
                ] {
                    if item[key].is_string() {
                        binding[key] = item[key].clone();
                    }
                }
                resources.push(binding);
            }
        }
    }
    let count = resources.len();
    let mut output = json!({"resource_count":count,"errors":errors});
    output["resources"] = Value::Array(resources);
    Ok(output)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn inventory_expands_children_and_filters_properties() {
        let mut requests = Vec::new();
        let profile =
            "/subscriptions/test/resourceGroups/group/providers/Microsoft.Cdn/profiles/test";
        let output=collect("list_waf_frontdoor_resource","test",&Default::default(),async |url,body|{
            requests.push(url.to_owned());
            if url==GRAPH{
                assert_eq!(body["subscriptions"],json!(["test"]));
                if body["options"]["$skipToken"]=="next"{return Ok(json!({"data":[]}));}
                return Ok(json!({"data":[{"id":profile,"type":"Microsoft.Cdn/profiles","sku":{"name":"Premium_AzureFrontDoor"},"properties":{"secret":"sensitive"}}],"$skipToken":"next"}));
            }
            if url.contains("/securityPolicies?"){return Err("denied".into());}
            if url.contains("/afdEndpoints?"){return Ok(json!({"value":[{"id":format!("{profile}/afdEndpoints/edge"),"properties":{"hostName":"edge.example"}}]}));}
            Ok(json!({"value":[]}))
        }).await.unwrap();
        assert_eq!(output["resource_count"], 2);
        assert_eq!(output["errors"][0]["service"], "Front Door security");
        assert!(requests.iter().any(|url| url.contains("/edge/routes?")));
        assert!(!output.to_string().contains("sensitive"));
        assert_eq!(
            requests.iter().filter(|url| url.as_str() == GRAPH).count(),
            2
        );
    }

    #[tokio::test]
    async fn rejects_incomplete_graph() {
        let result = collect(
            "list_waf_policy",
            "test",
            &Default::default(),
            async |_, _| Ok(json!({"data":[],"resultTruncated":"true"})),
        )
        .await;
        assert!(result.is_err());
    }
}
