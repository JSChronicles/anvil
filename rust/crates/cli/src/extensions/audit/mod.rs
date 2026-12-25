//! Native inventory reports share the Python viewers and consume saved tasks only.
mod azure;
mod sso;
mod tables;
mod waf;

use super::{
    Result,
    html::{document, rows},
};
use chrono::{SecondsFormat, Utc};
use serde_json::{Value, json};
use std::{fs::File, io::Write, path::Path};

pub(super) struct Sidecars {
    data: Value,
    csv: Option<Vec<u8>>,
}

impl Sidecars {
    pub fn write(self, path: &Path) -> Result<()> {
        // Keep sidecars together and never overwrite a previous run's findings.
        let base = if self.csv.is_some() {
            path.with_file_name("findings.json")
        } else {
            path.with_extension("json")
        };
        if path == base || (self.csv.is_some() && path == base.with_extension("csv")) {
            return Err("report output must be a path for the HTML page".into());
        }
        let mut sidecar = base.clone();
        for suffix in 1.. {
            if !sidecar.try_exists()?
                && !sidecar.is_symlink()
                && (self.csv.is_none()
                    || (!sidecar.with_extension("csv").try_exists()?
                        && !sidecar.with_extension("csv").is_symlink()))
            {
                break;
            }
            let stem = base
                .file_stem()
                .ok_or("invalid report name")?
                .to_string_lossy();
            sidecar = base.with_file_name(format!("{stem}-{suffix}.json"));
        }
        let mut data = std::io::BufWriter::new(File::create_new(&sidecar)?);
        serde_json::to_writer_pretty(&mut data, &self.data)?;
        data.flush()?;
        if let Some(csv) = self.csv {
            let csv_path = sidecar.with_extension("csv");
            File::create_new(&csv_path)?.write_all(&csv)?;
            crate::logging::info(&format!("Report: {}", csv_path.display()));
        }
        crate::logging::info(&format!("Report: {}", sidecar.display()));
        Ok(())
    }
}

fn text(value: &Value) -> &str {
    value.as_str().unwrap_or_default()
}
fn first<'data>(values: &[&'data Value], default: &'data str) -> &'data str {
    values
        .iter()
        .map(|value| text(value))
        .find(|value| !value.is_empty())
        .unwrap_or(default)
}

struct Inventory {
    org: String,
    account: String,
    id: String,
    region: String,
    name: String,
    payload: Value,
}

fn owned_objects(value: Value) -> impl Iterator<Item = Value> {
    let items = match value {
        Value::Array(items) => items,
        _ => Vec::new(),
    };
    items.into_iter().filter(Value::is_object)
}

fn collect(targets: Vec<Value>, task_name: &str) -> (Vec<Inventory>, Vec<Value>, bool) {
    let waf = task_name == "waf_dashboard";
    let mut inventory = Vec::new();
    let mut errors = Vec::new();
    let mut found = false;
    for mut target in targets {
        let org = text(&target["target"]).to_owned();
        let configured = (!waf).then(|| (Value::Null, target["tasks"].take()));
        let entities = target["entities"].take();
        let accounts = owned_objects(entities).map(|mut entity| {
            let tasks = entity["tasks"].take();
            (entity, tasks)
        });
        for (entity, tasks) in configured.into_iter().chain(accounts) {
            let account = text(&entity["name"]);
            let id = text(&entity["id"]);
            let mut error = |source: &str, detail: &str, region: &str| {
                let mut entry = json!({
                    "org": org,
                    "account": account,
                    "account_id": id,
                    "source": source,
                    "error": detail,
                });
                if waf {
                    entry["region"] = json!(region);
                }
                errors.push(entry);
            };
            if !text(&entity["error"]).is_empty() {
                error("account access", text(&entity["error"]), "");
            }
            for mut task in owned_objects(tasks) {
                let name = text(&task["task_name"]);
                let azure_waf = waf && azure::is_task(name);
                let aws_waf = waf
                    && matches!(
                        name,
                        "list_waf_regional_resource" | "list_waf_cloudfront_resource"
                    );
                let cloudflare = waf
                    && ["list_zone", "list_dns", "list_account_waf"]
                        .iter()
                        .any(|prefix| name.starts_with(prefix));
                if !(azure_waf || aws_waf || cloudflare || (!waf && name == task_name)) {
                    continue;
                }
                found |= aws_waf || azure_waf;
                let region = text(&task["region"]);
                if task["status"] != "success" {
                    error(
                        name,
                        first(
                            &[&task["error"], &task["message"], &task["status"]],
                            "task did not succeed",
                        ),
                        region,
                    );
                    continue;
                }
                let payload = &task["result"];
                if !cloudflare {
                    for item in rows(&payload["errors"]) {
                        let message = text(&item["error"]);
                        if waf
                            && [
                                "EndpointConnectionError",
                                "(InvalidAction)",
                                "WAFInvalidParameterException",
                            ]
                            .iter()
                            .any(|marker| message.contains(marker))
                        {
                            continue;
                        }
                        let source = if waf {
                            first(&[&item["service"]], name)
                        } else {
                            first(&[&item["account_name"], &item["service"]], name)
                        };
                        error(source, message, region);
                    }
                }
                inventory.push(Inventory {
                    org: org.clone(),
                    account: account.to_owned(),
                    id: id.to_owned(),
                    region: region.to_owned(),
                    name: name.to_owned(),
                    payload: task["result"].take(),
                });
            }
        }
    }
    (inventory, errors, found)
}

pub(super) fn render(
    writer: &mut impl Write,
    processor: &str,
    targets: Vec<Value>,
    metadata: &Value,
) -> Result<Sidecars> {
    let task = match processor {
        "iam_roles_report" => "list_iam_role",
        "iam_users_report" => "list_iam_user",
        "s3_storage_report" => "list_storage_lens_usage",
        "r53_domain_billing_report" => "list_route53_domain",
        "sso_permissions_report" => "list_sso_permission_assignment",
        "waf_dashboard" => "waf_dashboard",
        _ => return Err("unknown built-in processor".into()),
    };
    let now = Utc::now();
    let generated = now.to_rfc3339_opts(SecondsFormat::Micros, false);
    let (inventory, errors, found) = collect(targets, task);
    if processor == "waf_dashboard" {
        if !found {
            return Err("waf_dashboard requires Azure WAF inventory, 'list_waf_regional_resource' or 'list_waf_cloudfront_resource' task results in the run".into());
        }
        return waf::render(writer, &inventory, errors, metadata, &generated);
    }
    if inventory.is_empty() && errors.is_empty() {
        return Err(format!("{processor} requires '{task}' task results in the run").into());
    }
    if processor == "sso_permissions_report" {
        return sso::render(writer, &inventory, errors, &generated);
    }
    tables::render(writer, processor, inventory, errors, metadata, now)
}
