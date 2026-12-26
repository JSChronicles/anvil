//! Task and processor messages shared by Anvil and executable workers.

pub mod worker;

use std::collections::BTreeMap;
use std::error::Error;
use std::io::{BufRead, Write};
use std::path::{Path, PathBuf};

use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

pub type ProtocolResult<T> = Result<T, Box<dyn Error + Send + Sync>>;
pub const PROTOCOL_VERSION: u32 = 1;

/// Completed run data supplied to a Rust report processor.
///
/// Anvil owns report writing and processor status. Provider-specific results
/// and user metadata remain JSON objects so new fields survive unchanged.
#[derive(Debug, Deserialize, Serialize)]
pub struct ProcessorRunContext {
    pub run_dir: PathBuf,
    pub summary_path: PathBuf,
    pub summary: Map<String, Value>,
    /// Paths for the whole run, keyed by the original target names.
    pub target_result_paths: BTreeMap<String, PathBuf>,
    /// Set for a configured post-run processor and absent for a whole run.
    pub target_name: Option<String>,
    pub target_metadata: Map<String, Value>,
    pub target_results: Vec<Map<String, Value>>,
    /// Settings from the processor specification.
    pub metadata: Map<String, Value>,
    /// Destination Anvil will use for the returned report, if configured.
    pub output: Option<PathBuf>,
}

impl ProcessorRunContext {
    /// Whole-run reports have no selected target, even for a single-target run.
    pub fn target_result(&self) -> Option<&Map<String, Value>> {
        let name = self.target_name.as_deref()?;
        self.target_results
            .iter()
            .find(|result| result.get("target").and_then(Value::as_str) == Some(name))
    }

    /// Resolve the selected result without guessing its sanitized filename.
    pub fn target_result_path(&self) -> Option<&Path> {
        self.target_result_paths
            .get(self.target_name.as_ref()?)
            .map(PathBuf::as_path)
    }
}

/// Report a diagnostic on stderr without interfering with worker protocol messages.
#[track_caller]
pub fn log(level: &str, message: impl std::fmt::Display) {
    if std::env::var_os("ANVIL_LOG_EVENTS").as_deref() == Some(std::ffi::OsStr::new("1")) {
        let source = std::panic::Location::caller();
        let event = serde_json::json!({
            "level": level, "message": message.to_string(),
            "file": source.file().rsplit(['/', '\\']).next(), "line": source.line()
        });
        eprintln!("anvil-log {event}");
    } else {
        eprintln!("{level} {message}");
    }
}

#[derive(Deserialize, Serialize)]
pub struct WorkerHello {
    pub protocol_version: u32,
    pub task_names: Vec<String>,
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum Request<Invocations> {
    Run { invocations: Invocations },
    Stop,
}

#[derive(Clone, Deserialize, Serialize)]
pub struct Invocation {
    pub task_id: String,
    pub task_name: String,
    pub provider: String,
    pub execution_target_id: String,
    pub execution_target_name: String,
    pub execution_target_type: String,
    pub region: String,
    pub dry_run: bool,
    pub metadata: Map<String, Value>,
    pub dependency_data: Map<String, Value>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub dependency_task_results: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub aws_session: Option<AwsSession>,
}

#[derive(Clone, Deserialize, Serialize)]
pub struct AwsSession {
    pub profile: Option<String>,
    pub access_strategy: String,
    pub role_name: Option<String>,
    pub role_session_name: Option<String>,
    pub external_id: Option<String>,
    #[serde(default)]
    pub bootstrap_region: Option<String>,
    #[serde(default)]
    pub partition: Option<String>,
}

#[derive(Deserialize, Serialize)]
pub struct BatchResponse {
    pub results: Vec<TaskResult>,
}

#[derive(Clone, Copy, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskStatus {
    Success,
    Error,
    Skipped,
    Interrupted,
}

#[derive(Deserialize, Serialize)]
pub struct TaskResult {
    pub target_id: String,
    pub region: String,
    pub task_id: String,
    pub task_name: String,
    pub status: TaskStatus,
    pub result: Option<Value>,
    pub actions: Vec<String>,
    pub error: Option<String>,
    pub skip_reason: Option<String>,
}

impl TaskResult {
    pub fn success(invocation: &Invocation, result: Value) -> Self {
        Self {
            target_id: invocation.execution_target_id.clone(),
            region: invocation.region.clone(),
            task_id: invocation.task_id.clone(),
            task_name: invocation.task_name.clone(),
            status: TaskStatus::Success,
            result: Some(result),
            actions: Vec::new(),
            error: None,
            skip_reason: None,
        }
    }

    pub fn matches(&self, invocation: &Invocation) -> bool {
        self.target_id == invocation.execution_target_id
            && self.region == invocation.region
            && self.task_id == invocation.task_id
            && self.task_name == invocation.task_name
    }

    pub fn failure(invocation: &Invocation, error: String) -> Self {
        Self {
            target_id: invocation.execution_target_id.clone(),
            region: invocation.region.clone(),
            task_id: invocation.task_id.clone(),
            task_name: invocation.task_name.clone(),
            status: TaskStatus::Error,
            result: None,
            actions: Vec::new(),
            error: Some(error),
            skip_reason: None,
        }
    }

    pub fn skipped(invocation: &Invocation, reason: &str) -> Self {
        Self {
            target_id: invocation.execution_target_id.clone(),
            region: invocation.region.clone(),
            task_id: invocation.task_id.clone(),
            task_name: invocation.task_name.clone(),
            status: TaskStatus::Skipped,
            result: None,
            actions: Vec::new(),
            error: None,
            skip_reason: Some(reason.to_owned()),
        }
    }
}

pub fn read_message<T: DeserializeOwned>(reader: &mut impl BufRead) -> ProtocolResult<T> {
    let mut line = String::new();
    if reader.read_line(&mut line)? == 0 {
        return Err("task worker protocol reached unexpected EOF".into());
    }
    Ok(serde_json::from_str(&line)?)
}

pub fn write_message(message: &impl Serialize, writer: &mut impl Write) -> ProtocolResult<()> {
    serde_json::to_writer(&mut *writer, message)?;
    writer.write_all(b"\n")?;
    writer.flush()?;
    Ok(())
}

/// Built-in AWS tasks that run once for the configured target.
pub const AWS_CONFIGURED_TASKS: &[&str] = &[
    "list_storage_lens_usage",
    "list_sso_permission_assignment",
    "remove_unused_assigned_permission_set",
    "remove_idc_user",
    "remove_missing_group_assignments",
    "get_aws_sso_inline_policies",
    "get_organization_structure",
    "inactive_account_context",
    "inactive_account_cost_signal",
    "inactive_account_cloudtrail_signal",
    "inactive_account_report",
];
/// Built-in AWS tasks that run once per account across all selected regions.
pub const AWS_ACCOUNT_TASKS: &[&str] = &[
    "list_waf_cloudfront_resource",
    "list_route53_domain",
    "list_iam_role",
    "list_iam_user",
    "disable_old_access_key",
    "remove_cloudformation_stack",
    "remove_iam_role",
    "remove_iam_user",
    "set_iam_account_alias",
    "get_aws_inline_policies",
];
/// Built-in AWS tasks that run per account and region.
pub const AWS_REGIONAL_TASKS: &[&str] = &[
    "list_waf_regional_resource",
    "remove_default_vpc",
    "remove_lambda_version",
    "remove_non_org_cloudtrail",
    "count_subnets_with_timings",
    "compare_asg_to_cluster_instances",
    "detect_deprecated_lambda_runtimes",
    "list_lambdas_by_runtime",
    "count_vpc",
    "list_non_org_cloudtrail",
    "inactive_account_resource_signal",
];
pub fn aws_tasks() -> impl Iterator<Item = &'static str> {
    AWS_REGIONAL_TASKS
        .iter()
        .chain(AWS_ACCOUNT_TASKS)
        .chain(AWS_CONFIGURED_TASKS)
        .copied()
}

/// Only these two origins can be selected by pagerduty-sdk 0.3.1.
/// Keep other origins on the Python adapter until the SDK exposes an override.
pub fn pagerduty_origin(url: Option<&str>) -> Option<&'static str> {
    const US: &str = "https://api.pagerduty.com";
    const EU: &str = "https://api.eu.pagerduty.com";
    let origin = url.unwrap_or(US).trim();
    let origin = origin.strip_suffix('/').unwrap_or(origin);
    [US, EU]
        .into_iter()
        .find(|known| origin.eq_ignore_ascii_case(known))
}
