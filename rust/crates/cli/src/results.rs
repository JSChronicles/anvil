mod recovery;
use std::error::Error;
use std::fs::File;
use std::io::{self, BufRead, BufReader, BufWriter, Write};
use std::path::PathBuf;

use serde::Deserialize;
use serde_json::Value;

#[derive(Deserialize)]
pub(crate) struct Query {
    paths: Vec<PathBuf>,
    #[serde(flatten)]
    filters: Filters,
    limit: Option<usize>,
    #[serde(default)]
    failures_only: bool,
}

#[derive(Deserialize)]
struct Filters {
    record_type: Option<String>,
    status: Option<String>,
    target: Option<String>,
    entity: Option<String>,
    region: Option<String>,
    task: Option<String>,
}

pub fn query_stdin() -> Result<(), Box<dyn Error>> {
    let query: Query = serde_json::from_reader(io::stdin().lock())?;
    scan(query, BufWriter::new(io::stdout().lock()))
}

pub(crate) fn scan(query: Query, mut output: impl Write) -> Result<(), Box<dyn Error>> {
    if query.limit == Some(0) {
        return Ok(());
    }
    let mut count = 0;
    let mut emit = |line: &str| -> Result<bool, Box<dyn Error>> {
        if line.trim_end_matches(['\r', '\n']).contains('\r') {
            return Err("bare carriage returns require Python newline handling".into());
        }
        let line = line.trim();
        if line.is_empty() {
            return Ok(false);
        }
        let record: Value = serde_json::from_str(line)?;
        if !record.is_object() {
            return Err("expected a JSONL object".into());
        }
        if query.filters.matches(&record)? && (!query.failures_only || is_failure(&record)?) {
            writeln!(output, "{line}")?;
            count += 1;
            if query.limit.is_some_and(|limit| count >= limit) {
                return Ok(true);
            }
        }

        Ok(false)
    };
    'files: for path in query.paths {
        if path.file_name().is_some_and(|name| name == "results.jsonl") {
            match File::open(path.with_file_name("execution.jsonl")) {
                Ok(log) => {
                    if recovery::scan(&path, log, query.failures_only, &mut emit)? {
                        break;
                    }
                    continue;
                }
                Err(error) if error.kind() == io::ErrorKind::NotFound => {}
                Err(error) => return Err(error.into()),
            }
        }
        for line in BufReader::new(File::open(path)?).lines() {
            if emit(&line?)? {
                break 'files;
            }
        }
    }
    output.flush()?;
    Ok(())
}

pub(crate) fn is_unsuccessful(record: &Value) -> bool {
    record["status"].as_str().is_some_and(|status| {
        status.eq_ignore_ascii_case("error") || status.eq_ignore_ascii_case("interrupted")
    })
}

fn is_failure(record: &Value) -> Result<bool, &'static str> {
    if !is_unsuccessful(record) {
        return Ok(false);
    }
    match &record["record_type"] {
        Value::Array(_) | Value::Object(_) => Err("invalid failure record type"),
        record_type => Ok(matches!(record_type.as_str(), Some("task" | "entity"))),
    }
}

impl Filters {
    fn matches(&self, record: &Value) -> Result<bool, &'static str> {
        Ok(
            matches_fields(record, &["record_type"], self.record_type.as_deref())?
                && self.matches_status(record)?
                && matches_fields(record, &["target"], self.target.as_deref())?
                && matches_fields(
                    record,
                    &["entity_id", "entity_name"],
                    self.entity.as_deref(),
                )?
                && matches_fields(record, &["region"], self.region.as_deref())?
                && matches_fields(record, &["task_id", "task_name"], self.task.as_deref())?,
        )
    }

    fn matches_status(&self, record: &Value) -> Result<bool, &'static str> {
        match self.status.as_deref() {
            Some("failed" | "failure" | "failures") => {
                Ok(matches_fields(record, &["status"], Some("error"))?
                    || matches_fields(record, &["status"], Some("interrupted"))?)
            }
            status => matches_fields(record, &["status"], status),
        }
    }
}

fn matches_fields(
    record: &Value,
    keys: &[&str],
    expected: Option<&str>,
) -> Result<bool, &'static str> {
    let Some(expected) = expected else {
        return Ok(true);
    };
    for key in keys {
        if let Some(actual) = record[*key].as_str() {
            if !actual.is_ascii() || !expected.is_ascii() {
                return Err("a result filter requires Python Unicode case handling");
            }
            if actual.eq_ignore_ascii_case(expected) {
                return Ok(true);
            }
        }
    }
    Ok(false)
}
