//! Convert explicit task findings to the same SARIF 2.1.0 document as the Python processor.
use super::Result;
use indexmap::IndexMap;
use serde_json::{Map, Value, json};

fn text(value: &Value) -> Option<&str> {
    value
        .as_str()
        .map(str::trim)
        .filter(|text| !text.is_empty())
}

fn level(value: &Value) -> Result<&str> {
    value
        .as_str()
        .filter(|level| matches!(*level, "none" | "note" | "warning" | "error"))
        .ok_or_else(|| "invalid SARIF level".into())
}

fn descriptor(rule: &Value, id: &str) -> Result<Value> {
    let default = rule
        .get("level")
        .map(level)
        .transpose()?
        .unwrap_or("warning");
    let mut output = json!({"id":id,"defaultConfiguration":{"level":default},"properties":{}});
    if let Some(name) = text(&rule["name"]) {
        output["name"] = json!(name);
    }
    for (key, dest) in [
        ("short_description", "shortDescription"),
        ("full_description", "fullDescription"),
    ] {
        if let Some(value) = text(&rule[key]) {
            output[dest] = json!({"text":value});
        }
    }
    if let Some(help) = text(&rule["help_markdown"]) {
        output["help"] = json!({"markdown":help});
    }
    if let Some(tags) = rule["tags"].as_array() {
        output["properties"]["tags"] =
            json!(tags.iter().filter_map(Value::as_str).collect::<Vec<_>>());
    }
    for (key, dest) in [
        ("precision", "precision"),
        ("security_severity", "security-severity"),
    ] {
        if let Some(value) = text(&rule[key]) {
            output["properties"][dest] = json!(value);
        }
    }
    Ok(output)
}

fn location(entry: &Value) -> Result<Value> {
    let uri = text(&entry["uri"]).ok_or("SARIF location requires a URI")?;
    let mut result = json!({"physicalLocation":{"artifactLocation":{"uri":uri}}});
    let mut region = Map::new();
    for key in ["startLine", "startColumn", "endLine", "endColumn"] {
        if entry[key].is_i64() || entry[key].is_u64() {
            region.insert(key.into(), entry[key].clone());
        }
    }
    if !region.is_empty() {
        result["physicalLocation"]["region"] = Value::Object(region);
    }
    if let Some(msg) = text(&entry["message"]) {
        result["message"] = json!({"text":msg});
    }
    if entry["properties"]
        .as_object()
        .is_some_and(|value| !value.is_empty())
    {
        result["properties"] = entry["properties"].clone();
    }
    Ok(result)
}

fn finding(
    finding: &Value,
    target: &Value,
    entity: &Value,
    task: &Value,
    rules: &mut IndexMap<String, Value>,
) -> Result<Value> {
    let id = text(&finding["rule"]["id"]).ok_or("SARIF finding requires a rule ID")?;
    let rule = descriptor(&finding["rule"], id)?;
    if rules.get(id).is_some_and(|existing| existing != &rule) {
        return Err(format!("conflicting metadata for rule {id:?}").into());
    }
    let severity = if finding["level"].is_null() || finding["level"] == "" {
        level(&rule["defaultConfiguration"]["level"])?
    } else {
        level(&finding["level"])?
    };
    let message = text(&finding["message"]).ok_or("SARIF finding requires a message")?;
    let locations = finding["locations"]
        .as_array()
        .filter(|value| !value.is_empty())
        .ok_or("SARIF finding requires locations")?
        .iter()
        .map(location)
        .collect::<Result<Vec<_>>>()?;
    let mut properties = finding["properties"]
        .as_object()
        .cloned()
        .unwrap_or_default();
    properties.insert("target_type".into(), json!("target"));
    for (key, value) in [
        ("target", &target["target"]),
        ("entity_id", &entity["id"]),
        ("entity_name", &entity["name"]),
        ("entity_type", &entity["type"]),
        ("region", &task["region"]),
        ("task_id", &task["task_id"]),
        ("task_name", &task["task_name"]),
    ] {
        properties.insert(key.into(), value.clone());
    }
    properties.retain(|_, property| !property.is_null());
    let mut result = json!({"ruleId":id,"message":{"text":message},"locations":locations,"level":severity,"properties":properties});
    if let Some(value) = text(&finding["fingerprint"]) {
        result["partialFingerprints"] = json!({"anvilResourceFinding":value});
    }
    rules.insert(id.into(), rule);
    Ok(result)
}

pub(super) fn render(targets: &[Value], metadata: &Value) -> Result<Value> {
    let mut rules = IndexMap::new();
    let mut results = Vec::new();
    let configured = json!({"type":"configured_target"});
    for target in targets {
        let entities = target["entities"]
            .as_array()
            .into_iter()
            .flatten()
            .map(|entity| (entity, &entity["tasks"]));
        for (entity, tasks) in std::iter::once((&configured, &target["tasks"])).chain(entities) {
            for task in tasks.as_array().into_iter().flatten() {
                if let Some(items) = task["result"].get("sarif_findings") {
                    for item in items.as_array().ok_or("sarif_findings must be a list")? {
                        results.push(finding(item, target, entity, task, &mut rules)?);
                    }
                }
            }
        }
    }
    let mut run = json!({"tool":{"driver":{"name":text(&metadata["tool_name"]).unwrap_or("Anvil"),
        "rules":rules.into_values().collect::<Vec<_>>()}},"results":null});
    run["results"] = Value::Array(results);
    if let Some(category) = text(&metadata["automation_category"]) {
        run["automationDetails"] = json!({"id":category});
    }
    let mut output = json!({"version":"2.1.0","$schema":"https://json.schemastore.org/sarif-2.1.0.json","runs":[]});
    output["runs"] = Value::Array(vec![run]);
    Ok(output)
}
