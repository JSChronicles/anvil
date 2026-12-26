use std::error::Error;
use std::io;

use jsonschema::{Registry, Validator};
use serde::Deserialize;
use serde_json::Value;
use std::sync::LazyLock;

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

    Ok(compile(request.targets_schema, request.common_schema)?.is_valid(&request.config))
}

fn compile_embedded() -> Result<Validator, Box<dyn Error>> {
    compile(
        serde_json::from_str(include_str!(
            "../../../../src/anvil/schemas/targets.schema.v2.json"
        ))?,
        serde_json::from_str(include_str!(
            "../../../../src/anvil/schemas/common.schema.v2.json"
        ))?,
    )
}

pub fn embedded(config: &Value) -> Result<(), Box<dyn Error>> {
    static VALIDATOR: LazyLock<Result<Validator, String>> =
        LazyLock::new(|| compile_embedded().map_err(|error| error.to_string()));
    let validator = VALIDATOR.as_ref().map_err(String::as_str)?;
    if let Err(error) = validator.validate(config) {
        // The invalid value can contain secrets. Report only the path and rule.
        return Err(format!(
            "does not match Anvil schema v2 at {} (rule {})",
            error.instance_path(),
            error.schema_path()
        )
        .into());
    }
    Ok(())
}

fn compile(targets: Value, common: Value) -> Result<Validator, Box<dyn Error>> {
    let common_uri = common["$id"]
        .as_str()
        .ok_or("The common schema must have an $id")?
        .to_owned();
    let registry = Registry::new().add(common_uri, common)?.prepare()?;
    let validator = jsonschema::draft202012::options()
        .offline()
        .with_registry(&registry)
        .build(&targets)?;
    Ok(validator)
}

fn has_supported_numbers(value: &Value) -> bool {
    match value {
        Value::Number(number) => number.is_i64(),
        Value::Array(values) => values.iter().all(has_supported_numbers),
        Value::Object(values) => values.values().all(has_supported_numbers),
        _ => true,
    }
}
