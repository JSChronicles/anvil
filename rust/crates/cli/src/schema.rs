use std::error::Error;
use std::io;

use jsonschema::Registry;
use serde::Deserialize;
use serde_json::Value;

#[derive(Deserialize)]
struct SchemaCheck {
    config: Value,
    targets_schema: Value,
    common_schema: Value,
}

pub fn validate_stdin() -> Result<bool, Box<dyn Error>> {
    let request: SchemaCheck = serde_json::from_reader(io::stdin().lock())?;
    if !has_supported_numbers(&request.config) {
        return Ok(false);
    }

    check(
        &request.config,
        request.targets_schema,
        request.common_schema,
    )
}

pub fn embedded(config: &Value) -> Result<bool, Box<dyn Error>> {
    let targets = serde_json::from_str(include_str!(
        "../../../../src/anvil/schemas/targets.schema.v2.json"
    ))?;
    let common = serde_json::from_str(include_str!(
        "../../../../src/anvil/schemas/common.schema.v2.json"
    ))?;
    check(config, targets, common)
}

fn check(config: &Value, targets: Value, common: Value) -> Result<bool, Box<dyn Error>> {
    let common_uri = common["$id"]
        .as_str()
        .ok_or("The common schema must have an $id")?
        .to_owned();
    let registry = Registry::new().add(common_uri, common)?.prepare()?;
    let validator = jsonschema::draft202012::options()
        .offline()
        .with_registry(&registry)
        .build(&targets)?;
    Ok(validator.is_valid(config))
}

fn has_supported_numbers(value: &Value) -> bool {
    match value {
        Value::Number(number) => number.is_i64(),
        Value::Array(values) => values.iter().all(has_supported_numbers),
        Value::Object(values) => values.values().all(has_supported_numbers),
        _ => true,
    }
}
