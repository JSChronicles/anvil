//! Account domain billing and configured-target Storage Lens exports.
use super::{Invocation, RegionalSession, RunResult, TaskResult, cleanup::finish, service_error};
use aws_credential_types::{Credentials, provider::SharedCredentialsProvider};
use aws_sdk_s3::Client as S3;
use aws_smithy_types::DateTime;
use chrono::{NaiveDate, SecondsFormat};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    io::{self, Cursor, Read},
};

fn iso(date: &DateTime) -> RunResult<String> {
    let date = chrono::DateTime::from_timestamp(date.secs(), date.subsec_nanos())
        .ok_or("invalid AWS timestamp")?;
    Ok(date.with_timezone(&chrono::Local).to_rfc3339_opts(
        if date.timestamp_subsec_micros() == 0 {
            SecondsFormat::Secs
        } else {
            SecondsFormat::Micros
        },
        false,
    ))
}
fn round(value: f64) -> f64 {
    (value * 100.0).round_ties_even() / 100.0
}
pub(super) async fn domains(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let client = session.client_in("us-east-1", aws_sdk_route53domains::Client::new);
    let mut domains = Vec::new();
    let mut pages = client.list_domains().into_paginator().send();
    while let Some(page) = pages.next().await {
        domains.extend(
            page.map_err(|error| service_error("ListDomains", error))?
                .domains()
                .iter()
                .cloned(),
        );
    }
    let mut latest = BTreeMap::new();
    if !domains.is_empty() {
        let mut pages = client.view_billing().into_paginator().send();
        while let Some(page) = pages.next().await {
            for record in page
                .map_err(|error| service_error("ViewBilling", error))?
                .billing_records()
            {
                if let (Some(name), Some(date)) = (record.domain_name(), record.bill_date()) {
                    let new = (*date, record.price());
                    if latest
                        .get(name)
                        .is_none_or(|(old, _): &(DateTime, f64)| date > old)
                    {
                        latest.insert(name.to_owned(), new);
                    }
                }
            }
        }
    }
    let mut rows = Vec::new();
    let mut total = 0.0;
    for domain in domains {
        let name = domain.domain_name().ok_or("missing domain name")?;
        let record = latest.get(name);
        let cost = round(record.map_or(0.0, |(_, price)| *price));
        total += cost;
        rows.push(json!({"domain_name":name,"auto_renew":domain.auto_renew().unwrap_or(false),"transfer_lock":domain.transfer_lock().unwrap_or(false),"expiry":domain.expiry().map(iso).transpose()?,"cost":cost,"last_bill_date":record.map(|(date,_)|iso(date)).transpose()?}));
    }
    anvil_task_contract::log(
        "DEBUG",
        format_args!(
            "Account {} has {} domain(s)",
            call.execution_target_id,
            rows.len()
        ),
    );
    Ok(finish(
        call,
        json!({"domain_count":rows.len(),"total_cost":round(total),"domains":rows}),
        vec![format!(
            "Found {} Route 53 domain(s) in account {}",
            rows.len(),
            call.execution_target_id
        )],
        None,
    ))
}

async fn s3_for_bucket(
    call: &Invocation,
    session: &RegionalSession,
    account: &str,
    role: &str,
) -> RunResult<S3> {
    if account == call.execution_target_id {
        return Ok(session.client(S3::new));
    }
    let partition = call
        .aws_session
        .as_ref()
        .and_then(|aws_session| aws_session.partition.as_deref())
        .unwrap_or(if call.region.starts_with("cn-") {
            "aws-cn"
        } else if call.region.starts_with("us-gov-") {
            "aws-us-gov"
        } else {
            "aws"
        });
    let reply = session
        .client(aws_sdk_sts::Client::new)
        .assume_role()
        .role_arn(format!("arn:{partition}:iam::{account}:role/{role}"))
        .role_session_name("AnvilStorageLens")
        .send()
        .await
        .map_err(|error| service_error("AssumeRole", error))?;
    let creds = reply
        .credentials()
        .ok_or("STS did not return credentials")?;
    let credentials = Credentials::new(
        creds.access_key_id(),
        creds.secret_access_key(),
        Some(creds.session_token().to_owned()),
        None,
        "AnvilStorageLens",
    );
    let config = session
        .config
        .clone()
        .into_builder()
        .credentials_provider(SharedCredentialsProvider::new(credentials))
        .build();
    Ok(S3::new(&config))
}
async fn object(client: &S3, bucket: &str, key: &str) -> RunResult<Vec<u8>> {
    let result = client
        .get_object()
        .bucket(bucket)
        .key(key)
        .send()
        .await
        .map_err(|error| service_error("GetObject", error))?;
    Ok(result.body.collect().await?.into_bytes().to_vec())
}
async fn latest(
    client: &S3,
    bucket: &str,
    prefix: &str,
) -> RunResult<Option<(String, Vec<String>, Option<Vec<String>>)>> {
    let mut exports: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut pages = client
        .list_objects_v2()
        .bucket(bucket)
        .prefix(prefix)
        .into_paginator()
        .send();
    while let Some(page) = pages.next().await {
        for item in page
            .map_err(|error| service_error("ListObjectsV2", error))?
            .contents()
        {
            let Some(key) = item
                .key()
                .filter(|key| key.ends_with(".csv") || key.ends_with("/manifest.json"))
            else {
                continue;
            };
            if let Some(day) = key
                .split('/')
                .filter_map(|part| part.strip_prefix("dt="))
                .find_map(|part| NaiveDate::parse_from_str(part, "%Y-%m-%d").ok())
            {
                exports
                    .entry(day.format("%Y-%m-%d").to_string())
                    .or_default()
                    .insert(key.to_owned());
            }
        }
    }
    let Some((day, keys)) = exports.pop_last() else {
        return Ok(None);
    };
    let manifests: Vec<_> = keys
        .iter()
        .filter(|key| key.ends_with("/manifest.json"))
        .collect();
    let dirs: BTreeSet<_> = keys
        .iter()
        .filter(|key| key.ends_with(".csv"))
        .map(|key| key.rsplit_once('/').map_or("", |(dir, _)| dir))
        .collect();
    if manifests.len() > 1 || dirs.len() > 1 {
        return Err(
            "Prefix must identify a single Storage Lens dashboard and report version".into(),
        );
    }
    if let Some(manifest) = manifests.first() {
        let data: Value = serde_json::from_slice(&object(client, bucket, manifest).await?)?;
        if data["reportFormat"] != "CSV" {
            return Err("The Storage Lens manifest must describe a CSV export".into());
        }
        let files: BTreeSet<_> = data["reportFiles"]
            .as_array()
            .ok_or("missing Storage Lens report files")?
            .iter()
            .map(|item| {
                item["key"]
                    .as_str()
                    .filter(|key| key.ends_with(".csv"))
                    .map(str::to_owned)
                    .ok_or("The Storage Lens manifest must contain CSV report files")
            })
            .collect::<Result<_, _>>()?;
        if files.is_empty() {
            return Err("The Storage Lens manifest must contain CSV report files".into());
        }
        let schema = data["reportSchema"]
            .as_str()
            .ok_or("missing Storage Lens report schema")?
            .split(',')
            .map(str::to_owned)
            .collect();
        return Ok(Some((day, files.into_iter().collect(), Some(schema))));
    }
    Ok(Some((day, keys.into_iter().collect(), None)))
}
fn collect_csv(
    input: impl Read,
    schema: Option<&[String]>,
    totals: &mut BTreeMap<String, i64>,
) -> RunResult<()> {
    let mut reader = csv::ReaderBuilder::new()
        .has_headers(false)
        .flexible(true)
        .from_reader(input);
    let mut records = reader.records();
    let Some(first) = records.next().transpose()? else {
        return Ok(());
    };
    let has_header = ["aws_account_number", "metric_name", "metric_value"]
        .iter()
        .all(|name| first.iter().any(|field| field == *name));
    let columns: Vec<String> = if has_header {
        first.iter().map(str::to_owned).collect()
    } else {
        schema
            .ok_or("Storage Lens CSV is missing the expected columns")?
            .to_vec()
    };
    let position = |name: &str| columns.iter().position(|column| column == name);
    let account = position("aws_account_number").ok_or("missing aws_account_number column")?;
    let metric = position("metric_name").ok_or("missing metric_name column")?;
    let value = position("metric_value").ok_or("missing metric_value column")?;
    let record_type = position("record_type");
    for row in (!has_header)
        .then_some(Ok(first))
        .into_iter()
        .chain(records)
    {
        let row = row?;
        if row.get(metric) != Some("StorageBytes")
            || record_type.is_some_and(|idx| row.get(idx) != Some("ACCOUNT"))
        {
            continue;
        }
        let id = row
            .get(account)
            .unwrap_or_default()
            .replace(',', "")
            .trim()
            .to_owned();
        if id.is_empty() {
            continue;
        }
        let amount = row
            .get(value)
            .filter(|value| !value.is_empty())
            .unwrap_or("0")
            .replace(',', "")
            .trim()
            .parse::<i64>()?;
        let total = totals.entry(id).or_default();
        *total = total
            .checked_add(amount)
            .ok_or("Storage Lens storage total overflow")?;
    }
    Ok(())
}

struct CsvBody {
    chunks: tokio::sync::mpsc::Receiver<Vec<u8>>,
    current: Cursor<Vec<u8>>,
}

impl Read for CsvBody {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        if buffer.is_empty() {
            return Ok(0);
        }
        loop {
            let count = self.current.read(buffer)?;
            if count != 0 {
                return Ok(count);
            }
            let Some(chunk) = self.chunks.blocking_recv() else {
                return Ok(0);
            };
            self.current = Cursor::new(chunk);
        }
    }
}

async fn read_csv(
    client: &S3,
    bucket: &str,
    key: &str,
    schema: Option<&[String]>,
) -> RunResult<BTreeMap<String, i64>> {
    let mut body = client
        .get_object()
        .bucket(bucket)
        .key(key)
        .send()
        .await
        .map_err(|error| service_error("GetObject", error))?
        .body;
    let (sender, chunks) = tokio::sync::mpsc::channel(2);
    let schema = schema.map(<[String]>::to_vec);
    // Keep the CSV parser off the async executor and retain only a few response chunks.
    let parser = tokio::task::spawn_blocking(move || {
        let mut totals = BTreeMap::new();
        collect_csv(
            CsvBody {
                chunks,
                current: Cursor::new(Vec::new()),
            },
            schema.as_deref(),
            &mut totals,
        )?;
        Ok::<_, Box<dyn std::error::Error + Send + Sync>>(totals)
    });
    let mut failure = None;
    while let Some(chunk) = body.next().await {
        match chunk {
            Ok(chunk) => {
                if sender.send(chunk.to_vec()).await.is_err() {
                    break;
                }
            }
            Err(error) => {
                failure = Some(error);
                break;
            }
        }
    }
    drop(sender);
    let totals = parser.await?;
    if let Some(error) = failure {
        return Err(error.into());
    }
    totals
}
pub(super) async fn storage(call: &Invocation, session: &RegionalSession) -> RunResult<TaskResult> {
    let field = |key: &str| {
        call.metadata
            .get(key)
            .and_then(Value::as_str)
            .filter(|value| !value.is_empty())
            .ok_or_else(|| format!("list_storage_lens_usage requires metadata.{key} (str)"))
    };
    let bucket = field("bucket")?;
    let account = field("bucket_account_id")?;
    let role = match call.metadata.get("role_name") {
        None => "OrganizationAccountAccessRole",
        Some(value) => value
            .as_str()
            .filter(|text| !text.is_empty())
            .ok_or("metadata.role_name must be a string")?,
    };
    let orgs = call
        .metadata
        .get("orgs")
        .and_then(Value::as_array)
        .filter(|list| !list.is_empty())
        .ok_or("metadata.orgs must be a non-empty list")?;
    let orgs = orgs
        .iter()
        .map(|item| {
            Ok((
                item["org"].as_str().ok_or("missing org")?,
                item["prefix"].as_str().ok_or("missing prefix")?,
            ))
        })
        .collect::<Result<Vec<_>, &str>>()?;
    let client = s3_for_bucket(call, session, account, role).await?;
    let mut results = Vec::new();
    let mut errors = Vec::new();
    for (org, prefix) in &orgs {
        let collected: RunResult<Value> = async {
            let (day, keys, schema) = latest(&client, bucket, prefix).await?
                .ok_or_else(|| format!("No Storage Lens CSV export under {prefix}"))?;
            let mut totals = BTreeMap::new();
            for key in &keys {
                for (account, bytes) in read_csv(&client, bucket, key, schema.as_deref()).await? {
                    let total = totals.entry(account).or_insert(0_i64);
                    *total = total.checked_add(bytes).ok_or("Storage Lens storage total overflow")?;
                }
            }
            let bytes_per_tb = 1024_f64.powi(4);
            let total = totals.values().try_fold(0_i64, |sum, amount| {
                sum.checked_add(*amount).ok_or("Storage Lens storage total overflow")
            })?;
            let accounts: Vec<_> = totals.into_iter().map(|(id, amount)| {
                json!({"account_id":id,"storage_bytes":amount,"storage_tb":round(amount as f64/bytes_per_tb)})
            }).collect();
            Ok(json!({"org":org,"prefix":prefix,"export_keys":keys,"export_date":day,"total_tb":round(total as f64/bytes_per_tb),"accounts":accounts}))
        }.await;
        match collected {
            Ok(row) => results.push(row),
            Err(error) => {
                if error.to_string().starts_with("No Storage Lens CSV export") {
                    anvil_task_contract::log("WARNING", &error);
                } else {
                    anvil_task_contract::log(
                        "ERROR",
                        format_args!("Storage Lens export for {org} failed"),
                    );
                }
                errors.push(json!({"service":org,"error":error.to_string()}))
            }
        }
    }
    Ok(finish(
        call,
        json!({"orgs":results,"errors":errors}),
        vec![format!(
            "Read Storage Lens exports for {} of {} organization(s) from s3://{bucket} ({} error(s))",
            results.len(),
            orgs.len(),
            errors.len()
        )],
        None,
    ))
}
