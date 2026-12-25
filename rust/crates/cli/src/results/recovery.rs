//! Recover a read-only view. The abandoned files are never repaired in place.
use std::collections::HashSet;
use std::error::Error;
use std::fs::{File, TryLockError};
use std::io::{BufRead, BufReader, Read};
use std::path::Path;

use indexmap::IndexMap;
use serde::Deserialize;
use serde_json::{Value, json};

type Result<T> = std::result::Result<T, Box<dyn Error>>;

#[derive(Deserialize)]
#[serde(tag = "event", rename_all = "snake_case")]
enum Entry {
    Plan {
        index: usize,
        target: String,
        provider: String,
        provider_engine: Value,
        engine: String,
        generated_at: String,
        dry_run: bool,
        entities: Vec<Entity>,
    },
    Started {
        index: usize,
        entity_id: String,
    },
    Completed {
        index: usize,
        entity_id: Option<String>,
        offset: u64,
        length: u64,
        records: usize,
    },
}
#[derive(Deserialize)]
struct Entity {
    id: String,
    name: String,
    #[serde(rename = "type")]
    kind: String,
}

pub(super) fn scan(
    path: &Path,
    log: File,
    rerun: bool,
    mut emit: impl FnMut(&str) -> Result<bool>,
) -> Result<bool> {
    let mut data = BufReader::new(File::open(path)?);
    match log.try_lock_shared() {
        Ok(()) => {}
        Err(TryLockError::WouldBlock) => {
            if rerun {
                return Err(format!("Cannot rerun active execution {}", path.display()).into());
            }
            let mut line = Vec::new();
            while data.read_until(b'\n', &mut line)? > 0 {
                if line.ends_with(b"\n") && emit(std::str::from_utf8(&line)?)? {
                    return Ok(true);
                }
                line.clear();
            }
            return Ok(false);
        }
        Err(TryLockError::Error(error)) => return Err(error.into()),
    }
    let size = data.get_ref().metadata()?.len();
    let mut journal = BufReader::new(log);
    let mut line = String::new();
    journal.read_line(&mut line)?;
    if !line.ends_with('\n') && size == 0 {
        return Ok(false);
    }
    let header: Value = serde_json::from_str(&line)?;
    if header["event"] != "run" || header["version"] != 1 {
        return Err("Unsupported execution journal".into());
    }
    if rerun && let Some(expected) = header["config_sha256"].as_str() {
        let config = header["config_file_resolved"]
            .as_str()
            .ok_or("Missing config path")?;
        if crate::artifacts::journal::config_fingerprint(Path::new(config))? != expected {
            return Err("Configuration changed since the interrupted run. Restore the original file before rerunning.".into());
        }
    }
    let mut pending = IndexMap::new();
    let mut started = HashSet::new();
    let mut position = 0;
    let mut bytes = Vec::new();
    loop {
        bytes.clear();
        if journal.read_until(b'\n', &mut bytes)? == 0 || !bytes.ends_with(b"\n") {
            break;
        }
        match serde_json::from_slice(&bytes)? {
            Entry::Plan {
                index,
                target,
                provider,
                provider_engine,
                engine,
                generated_at,
                dry_run,
                entities,
            } => {
                for entity in entities {
                    let record = json!({"target_type":"target","target":target,"generated_at":generated_at,
                        "dry_run":dry_run,"provider":provider,"provider_engine":provider_engine,
                        "entity_id":entity.id,"entity_name":entity.name,"entity_type":entity.kind,"entity_metadata":{},
                        "config_file":header["config_file"],"config_file_resolved":header["config_file_resolved"],
                        "record_type":"entity","status":"interrupted","started_at":null,"ended_at":null,
                        "duration_seconds":null,"engine":engine});
                    pending.insert((index, entity.id), record);
                }
            }
            Entry::Started { index, entity_id } => {
                started.insert((index, entity_id));
            }
            Entry::Completed {
                index,
                entity_id,
                offset,
                length,
                records,
            } => {
                if offset != position || length == 0 {
                    return Err("Invalid execution journal offset".into());
                }
                if length > size.saturating_sub(position) {
                    // Keep reading starts so later lost blocks remain unconfirmed.
                    position = position
                        .checked_add(length)
                        .ok_or("Journal offset overflow")?;
                    if let Some(id) = entity_id {
                        started.insert((index, id));
                    }
                    continue;
                }
                bytes.resize(usize::try_from(length)?, 0);
                data.read_exact(&mut bytes)?;
                position += length;
                let block = std::str::from_utf8(&bytes)?;
                if !block.ends_with('\n') || block.lines().count() != records {
                    return Err("Incomplete committed block".into());
                }
                let plan = entity_id
                    .as_ref()
                    .and_then(|id| pending.shift_remove(&(index, id.clone())));
                for (number, row) in block.lines().enumerate() {
                    let item: Value = serde_json::from_str(row)?;
                    if item["entity_id"].as_str() != entity_id.as_deref()
                        || (entity_id.is_some() && number == 0 && item["record_type"] != "entity")
                        || plan
                            .as_ref()
                            .is_some_and(|expected| item["target"] != expected["target"])
                    {
                        return Err("Unexpected committed entity".into());
                    }
                    if emit(row)? {
                        return Ok(true);
                    }
                }
            }
        }
    }
    for (key, mut record) in pending {
        let (state, reason) = if started.contains(&key) {
            ("unconfirmed", "Execution interrupted. Outcome unconfirmed.")
        } else {
            (
                "not_started",
                "Execution interrupted before entity started.",
            )
        };
        record["recovery_state"] = json!(state);
        record["error"] = json!(reason);
        if emit(&serde_json::to_string(&record)?)? {
            return Ok(true);
        }
    }
    Ok(false)
}
