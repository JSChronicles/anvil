//! One writer per run. Commit a complete entity block before releasing its payload.
use super::{create_run, mark_engines, path_text, row};
use crate::extensions::Programs;
use chrono::Utc;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::Mutex;

pub(crate) fn config_fingerprint(config: &Path) -> io::Result<String> {
    use std::fmt::Write as _;
    let mut encoded = String::with_capacity(64);
    for byte in Sha256::digest(fs::read(config)?) {
        write!(encoded, "{byte:02x}").expect("writing to String");
    }
    Ok(encoded)
}

type Key = (usize, String);
#[derive(Clone, Copy)]
struct Block {
    offset: u64,
    length: usize,
}

struct Writer {
    log: File,
    data: File,
    offset: u64,
    plans: HashMap<usize, Value>,
    pending: HashSet<Key>,
    blocks: HashMap<Key, Block>,
    failed: bool,
}

pub(crate) struct Journal<'run> {
    pub directory: PathBuf,
    config: Value,
    programs: &'run Programs,
    writer: Mutex<Writer>,
}

fn append(file: &mut File, event: &Value) -> io::Result<()> {
    let mut line = serde_json::to_vec(event)?;
    line.push(b'\n');
    file.write_all(&line)?;
    file.flush()
}

impl<'run> Journal<'run> {
    pub fn create(config: &Path, programs: &'run Programs) -> io::Result<Self> {
        let parent = Path::new("results").join(
            config
                .file_stem()
                .ok_or_else(|| io::Error::other("missing config name"))?,
        );
        fs::create_dir_all(&parent)?;
        let directory = create_run(&parent, &Utc::now().format("%Y-%m-%dT%H%M%SZ").to_string())?;
        fs::create_dir(directory.join("targets"))?;
        let data = File::create_new(directory.join("results.jsonl"))?;
        let mut log = File::create_new(directory.join("execution.jsonl"))?;
        log.lock()?;
        let fingerprint = config_fingerprint(config)?;
        let config = json!({"event":"run","version":1,"config_sha256":fingerprint,"config_file":path_text(config),"config_file_resolved":path_text(&config.canonicalize()?)});
        append(&mut log, &config)?;
        Ok(Self {
            directory,
            config,
            programs,
            writer: Mutex::new(Writer {
                log,
                data,
                offset: 0,
                plans: HashMap::new(),
                pending: HashSet::new(),
                blocks: HashMap::new(),
                failed: false,
            }),
        })
    }

    fn lock(&self) -> io::Result<std::sync::MutexGuard<'_, Writer>> {
        let writer = self
            .writer
            .lock()
            .map_err(|_| io::Error::other("result writer stopped"))?;
        if writer.failed {
            return Err(io::Error::other("previous result write failed"));
        }
        Ok(writer)
    }

    pub fn receive(&self, offset: usize, mut event: Value) -> io::Result<()> {
        let index = offset
            .checked_add(
                event["index"]
                    .as_u64()
                    .ok_or_else(|| io::Error::other("invalid target index"))?
                    as usize,
            )
            .ok_or_else(|| io::Error::other("target index overflow"))?;
        event["index"] = json!(index);
        let mut writer = self.lock()?;
        writer.failed = true;
        match event["event"].as_str() {
            Some("plan") => {
                event["engine"] = json!("rust");
                let entities = event["entities"]
                    .as_array()
                    .ok_or_else(|| io::Error::other("missing plan entities"))?;
                for entity in entities {
                    let id = entity["id"]
                        .as_str()
                        .ok_or_else(|| io::Error::other("missing planned entity ID"))?;
                    if !writer.pending.insert((index, id.to_owned())) {
                        return Err(io::Error::other("duplicate entity in plan"));
                    }
                }
                append(&mut writer.log, &event)?;
                event["entities"].take();
                writer.plans.insert(index, event);
            }
            Some("started") => append(&mut writer.log, &event)?,
            Some("entity") => {
                let mut entity = event["entity"].take();
                let mut plan = writer
                    .plans
                    .get(&index)
                    .ok_or_else(|| io::Error::other("entity before plan"))?
                    .clone();
                let provider = plan["provider"]
                    .as_str()
                    .ok_or_else(|| io::Error::other("missing provider"))?
                    .to_owned();
                mark_engines(
                    &mut plan,
                    &provider,
                    self.programs,
                    std::slice::from_mut(&mut entity),
                );
                let base = self.base(&plan);
                writer.entity(index, &base, &entity)?;
            }
            _ => return Err(io::Error::other("unknown result event")),
        }
        writer.failed = false;
        Ok(())
    }

    fn base(&self, target: &Value) -> Value {
        json!({"target_type":"target","target":target["target"],"generated_at":target["generated_at"],
        "dry_run":target["dry_run"],"entity_id":null,"entity_name":null,"entity_type":"configured_target",
        "provider":target["provider"],"provider_engine":target["provider_engine"],"entity_metadata":{},
        "config_file":self.config["config_file"],"config_file_resolved":self.config["config_file_resolved"]})
    }

    pub fn remaining(&self, index: usize, target: &Value) -> io::Result<()> {
        let mut writer = self.lock()?;
        let base = self.base(target);
        if !writer.plans.contains_key(&index) {
            for entity in target["entities"].as_array().into_iter().flatten() {
                writer.entity(index, &base, entity)?;
            }
        }
        for task in target["tasks"].as_array().into_iter().flatten() {
            let mut data = Vec::new();
            row(&mut data, &base, task, "task")
                .map_err(|error| io::Error::other(error.to_string()))?;
            writer.commit(index, None, &data, 1)?;
        }
        Ok(())
    }

    pub(super) fn reader(&self, index: usize) -> io::Result<Option<Reader>> {
        let writer = self.lock()?;
        if !writer.plans.contains_key(&index) {
            return Ok(None);
        }
        let blocks = writer
            .blocks
            .iter()
            .filter(|((target, _), _)| *target == index)
            .map(|((_, id), block)| (id.clone(), *block))
            .collect();
        Ok(Some(Reader {
            file: File::open(self.directory.join("results.jsonl"))?,
            blocks,
            bytes: Vec::new(),
        }))
    }

    pub fn unfinished(&self) -> io::Result<usize> {
        Ok(self.lock()?.pending.len())
    }

    pub fn finish(self) -> io::Result<()> {
        let complete = self.lock()?.pending.is_empty();
        drop(self.writer);
        if complete {
            fs::remove_file(self.directory.join("execution.jsonl"))?;
        } else {
            eprintln!(
                "Incomplete execution. Retained {}",
                self.directory.join("execution.jsonl").display()
            );
        }
        Ok(())
    }
}

impl Writer {
    fn entity(&mut self, index: usize, base: &Value, entity: &Value) -> io::Result<()> {
        let id = entity["id"]
            .as_str()
            .ok_or_else(|| io::Error::other("missing entity ID"))?;
        let mut fields = base.clone();
        for (field, key) in [
            ("provider", "provider"),
            ("entity_id", "id"),
            ("entity_name", "name"),
            ("entity_type", "type"),
            ("entity_metadata", "metadata"),
        ] {
            fields[field] = entity[key].clone();
        }
        let mut bytes = Vec::new();
        row(&mut bytes, &fields, entity, "entity")
            .map_err(|error| io::Error::other(error.to_string()))?;
        let mut count = 1;
        for task in entity["tasks"].as_array().into_iter().flatten() {
            row(&mut bytes, &fields, task, "task")
                .map_err(|error| io::Error::other(error.to_string()))?;
            count += 1;
        }
        self.commit(index, Some(id), &bytes, count)
    }

    fn commit(
        &mut self,
        index: usize,
        id: Option<&str>,
        bytes: &[u8],
        count: usize,
    ) -> io::Result<()> {
        self.data.write_all(bytes)?;
        self.data.flush()?;
        let block = Block {
            offset: self.offset,
            length: bytes.len(),
        };
        append(
            &mut self.log,
            &json!({"event":"completed","index":index,"entity_id":id,"offset":self.offset,"length":bytes.len(),"records":count}),
        )?;
        self.offset += bytes.len() as u64;
        if let Some(id) = id {
            let key = (index, id.to_owned());
            self.pending.remove(&key);
            self.blocks.insert(key, block);
        }
        Ok(())
    }
}

pub(super) struct Reader {
    file: File,
    blocks: HashMap<String, Block>,
    bytes: Vec<u8>,
}

impl Reader {
    pub fn restore(&mut self, stub: &Value) -> io::Result<Value> {
        let id = stub["id"]
            .as_str()
            .ok_or_else(|| io::Error::other("missing entity ID"))?;
        let block = self
            .blocks
            .get(id)
            .ok_or_else(|| io::Error::other("missing completed entity"))?;
        self.file.seek(SeekFrom::Start(block.offset))?;
        self.bytes.resize(block.length, 0);
        self.file.read_exact(&mut self.bytes)?;
        let mut records = serde_json::Deserializer::from_slice(&self.bytes).into_iter::<Value>();
        let header = records
            .next()
            .ok_or_else(|| io::Error::other("missing entity"))??;
        if header["entity_id"] != id {
            return Err(io::Error::other("entity mismatch"));
        }
        let mut restored = stub.clone();
        for task in restored["tasks"].as_array_mut().into_iter().flatten() {
            let mut record = records
                .next()
                .ok_or_else(|| io::Error::other("missing task"))??;
            record
                .as_object_mut()
                .ok_or_else(|| io::Error::other("invalid task"))?
                .retain(|key, _| {
                    matches!(
                        key.as_str(),
                        "task_id"
                            | "task_name"
                            | "task_engine"
                            | "region"
                            | "status"
                            | "started_at"
                            | "ended_at"
                            | "duration_seconds"
                            | "result"
                            | "error"
                            | "skip_reason"
                            | "actions"
                    )
                });
            *task = record;
        }
        if records.next().is_some() {
            return Err(io::Error::other("unexpected trailing task"));
        }
        Ok(restored)
    }
}
