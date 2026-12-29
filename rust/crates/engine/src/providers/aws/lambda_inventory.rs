use super::{Invocation, RegionalSession, RunResult, TaskResult};
use serde_json::{Map, Value, json};

enum Matcher {
    Pattern(globset::GlobMatcher),
    Compare(String, String, Vec<u64>),
}

fn version(runtime: &str) -> Option<(&str, Vec<u64>)> {
    let split = runtime.bytes().take_while(u8::is_ascii_lowercase).count();
    let mut numbers = Vec::new();
    for part in runtime[split..].split('.') {
        let digits = part.bytes().take_while(u8::is_ascii_digit).count();
        if digits == 0 {
            break;
        }
        numbers.push(part[..digits].parse().ok()?);
        if digits != part.len() {
            break;
        }
    }
    if split == 0 || numbers.is_empty() {
        return None;
    }
    while numbers.last() == Some(&0) {
        numbers.pop();
    }
    Some((&runtime[..split], numbers))
}

impl Matcher {
    fn matches(&self, runtime: &str) -> bool {
        match self {
            Self::Pattern(pattern) => pattern.is_match(runtime),
            Self::Compare(family, op, wanted) => version(runtime).is_some_and(|(name, found)| {
                name == family
                    && match op.as_str() {
                        "<" => &found < wanted,
                        "<=" => &found <= wanted,
                        ">" => &found > wanted,
                        ">=" => &found >= wanted,
                        _ => &found == wanted,
                    }
            }),
        }
    }
}

fn rules(call: &Invocation, key: &str, required: bool) -> RunResult<Vec<(String, Matcher)>> {
    let task = &call.task_name;
    let raw = call.metadata.get(key).unwrap_or(&Value::Null);
    if raw.is_null() && !required {
        return Ok(Vec::new());
    }
    let values = raw.as_array().filter(|value| !value.is_empty()).ok_or_else(|| {
        if required {
            format!("{task} requires metadata.runtimes to be a non-empty list of deprecated AWS runtime rules (e.g. ['python3.8', '<python3.9', 'nodejs14.x'])")
        } else {
            format!("{task} metadata.{key} must be a non-empty list of runtime rules or omitted")
        }
    })?;
    values
        .iter()
        .map(|value| compile(task, key, value))
        .collect()
}

fn compile(task: &str, key: &str, value: &Value) -> RunResult<(String, Matcher)> {
    let raw = value
        .as_str()
        .filter(|text| !text.trim().is_empty())
        .ok_or_else(|| {
            format!("{task} requires every entry in metadata.{key} to be a non-empty string")
        })?;
    let text = raw.split_whitespace().collect::<String>();
    let context = format!("{task} metadata.{key}");
    let operator = ["<=", ">=", "==", "<", ">"]
        .into_iter()
        .find(|op| text.starts_with(op));
    let matcher = if let Some(op) = operator {
        let operand = &text[op.len()..];
        let (family, numbers) = version(operand)
            .filter(|_| !operand.contains(['<','>','=','*','?','[']))
            .ok_or_else(|| format!("{context} comparison rule '{raw}' needs a runtime with a numeric version after the operator, such as '<python3.9' or '>=nodejs18.x'"))?;
        if !matches!(
            family,
            "dotnet" | "dotnetcore" | "go" | "java" | "nodejs" | "python" | "ruby"
        ) {
            return Err(
                format!("{context} rule '{raw}' uses unknown runtime family '{family}'").into(),
            );
        }
        Matcher::Compare(family.to_owned(), op.to_owned(), numbers)
    } else {
        if text.contains(['<', '>', '=']) {
            return Err(format!("{context} rule '{raw}' puts the operator after the runtime; write the operator first, such as '<python3.9' (operators: <, <=, >, >=, ==)").into());
        }
        let glob = globset::GlobBuilder::new(&text)
            .backslash_escape(false)
            .build()?;
        Matcher::Pattern(glob.compile_matcher())
    };
    Ok((text, matcher))
}

fn finding(call: &Invocation, name: &str, arn: &str, runtime: &str, rule: &str) -> Value {
    let account = &call.execution_target_id;
    let region = &call.region;
    json!({
    "rule":{"id":"aws.lambda.deprecated_runtime","name":"Lambda function uses a deprecated runtime",
    "short_description":"A Lambda function is configured with a deprecated runtime.",
    "full_description":"Deprecated Lambda runtimes may stop receiving runtime updates and can increase operational or security risk.",
    "help_markdown":"Upgrade the Lambda function to a supported runtime and validate the deployment before retiring the deprecated runtime.",
    "level":"warning","security_severity":"6.0","precision":"high","tags":["security","aws","lambda"]},
    "message":format!("Lambda function {name} uses deprecated runtime {runtime}."),
    "locations":[{"uri":format!("anvil/aws/{account}/{region}/lambda/functions/{name}.json"),"message":format!("Lambda function {name}"),
    "properties":{"aws_account_id":account,"aws_region":region,"aws_arn":arn,"aws_service":"lambda","aws_resource_type":"function","function_name":name}}],
    "fingerprint":format!("aws.lambda.deprecated_runtime:{account}:{region}:{arn}:{runtime}"),
    "properties":{"function_name":name,"function_arn":arn,"runtime":runtime,"matched_rule":rule}
    })
}

pub(super) async fn run(
    call: &Invocation,
    session: &RegionalSession,
    detect: bool,
) -> RunResult<TaskResult> {
    let include = rules(call, "runtimes", detect)?;
    let exclude = rules(call, "exclude_runtimes", false)?;
    let runtimes: Vec<_> = include.iter().map(|(name, _)| name).collect();
    if detect {
        anvil_task_contract::log(
            "INFO",
            format_args!(
                "Detecting Lambda functions using deprecated runtimes {runtimes:?} in account {} region {}",
                call.execution_target_id, call.region
            ),
        );
    } else {
        anvil_task_contract::log(
            "INFO",
            format_args!(
                "Scanning Lambda functions for runtimes {runtimes:?} excluding {:?} in account {} region {}",
                exclude.iter().map(|(name, _)| name).collect::<Vec<_>>(),
                call.execution_target_id,
                call.region
            ),
        );
    }
    let mut pages = session
        .client(aws_sdk_lambda::Client::new)
        .list_functions()
        .into_paginator()
        .send();
    let mut rows = vec![];
    let mut groups = Map::new();
    let (mut scanned, mut excluded) = (0, 0);
    while let Some(page) = pages.next().await {
        for function in page
            .map_err(|error| super::service_error("ListFunctions", error))?
            .functions()
        {
            scanned += 1;
            let Some(runtime) = function.runtime().map(|runtime_kind| runtime_kind.as_str()) else {
                continue;
            };
            let rule = match include.iter().find(|(_, matcher)| matcher.matches(runtime)) {
                Some((text, _)) => text.as_str(),
                None if include.is_empty() => "*",
                None => continue,
            };
            if exclude.iter().any(|(_, matcher)| matcher.matches(runtime)) {
                excluded += 1;
                continue;
            }
            if detect {
                if let (Some(name), Some(arn)) = (function.function_name(), function.function_arn())
                {
                    rows.push(finding(call, name, arn, runtime, rule));
                }
            } else {
                let row = json!({
                    "function_name": function.function_name().unwrap_or_default(),
                    "function_arn": function.function_arn().unwrap_or_default(),
                    "runtime": runtime,
                    "matched_rule": rule,
                    "description": function.description().unwrap_or_default(),
                    "last_modified": function.last_modified().unwrap_or_default(),
                    "code_size": function.code_size()
                });
                groups
                    .entry(runtime)
                    .or_insert(json!([]))
                    .as_array_mut()
                    .unwrap()
                    .push(row.clone());
                rows.push(row);
            }
        }
    }
    let count = rows.len();
    let (account, region) = (&call.execution_target_id, &call.region);
    let (value, action) = if detect {
        (
            json!({"checked_count": scanned, "finding_count": count, "sarif_findings": rows}),
            format!(
                "Detected {count} Lambda deprecated runtime finding(s) out of {scanned} function(s) checked in account {account} region {region}"
            ),
        )
    } else {
        anvil_task_contract::log(
            "INFO",
            format_args!(
                "Found {count} matching Lambda function(s) out of {scanned} in account {account} region {region}"
            ),
        );
        let counts: Map<_, _> = groups
            .iter()
            .map(|(runtime, functions)| {
                (runtime.clone(), json!(functions.as_array().unwrap().len()))
            })
            .collect();
        let display = counts
            .iter()
            .map(|(runtime, count)| format!("'{runtime}': {count}"))
            .collect::<Vec<_>>()
            .join(", ");
        let sorted = |rules: Vec<(String, Matcher)>| {
            let mut names: Vec<_> = rules.into_iter().map(|(runtime, _)| runtime).collect();
            names.sort();
            names
        };
        (
            json!({"functions":rows,"by_runtime":groups,"summary":{"total_scanned":scanned,"total_matched":count,"total_excluded":excluded,
    "matched_by_runtime":counts,"target_runtimes":sorted(include),"exclude_runtimes":sorted(exclude)}}),
            format!(
                "Listed Lambda functions by runtime in account {account} region {region}: {count} matched out of {scanned} scanned ({excluded} excluded) ({{{display}}})"
            ),
        )
    };
    let mut result = TaskResult::success(call, value);
    result.actions.push(action);
    Ok(result)
}
