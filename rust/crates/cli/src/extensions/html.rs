//! Render the same self-contained results viewer used by the Python processor.
use super::Result;
use serde_json::{Value, json};

const TEMPLATE: &str = include_str!("../../../../../src/anvil/processors/html_report.html");

pub(super) fn rows(value: &Value) -> impl Iterator<Item = &Value> {
    value
        .as_array()
        .into_iter()
        .flatten()
        .filter(|record| record.is_object())
}

fn records(targets: &[Value]) -> Vec<Value> {
    let mut records = Vec::new();
    for target in targets {
        if target
            .get("entities")
            .is_some_and(|entities| !entities.is_array())
        {
            continue;
        }
        let configured = json!({"type":"configured_target"});
        let entities = rows(&target["entities"]).map(|entity| (entity, &entity["tasks"], true));
        for (entity, tasks, include_entity) in
            std::iter::once((&configured, &target["tasks"], false)).chain(entities)
        {
            let base = json!({
                "target_type":"target","target":target["target"].as_str().unwrap_or_default(),
                "generated_at":target["generated_at"],"dry_run":target["dry_run"],
                "entity_id":entity["id"],"entity_name":entity["name"],"entity_type":entity["type"]
            });
            let root = include_entity.then_some(("entity", entity));
            for (kind, source) in root
                .into_iter()
                .chain(rows(tasks).map(|task| ("task", task)))
            {
                let mut record = base.clone();
                record["record_type"] = json!(kind);
                for key in [
                    "status",
                    "started_at",
                    "ended_at",
                    "duration_seconds",
                    "error",
                ] {
                    record[key] = source[key].clone();
                }
                if kind == "task" {
                    for key in ["task_id", "task_name", "region", "result", "skip_reason"] {
                        record[key] = source[key].clone();
                    }
                }
                records.push(record);
            }
        }
    }
    records
}

fn cards(rows: &[Value]) -> Value {
    let count = |status: &str| rows.iter().filter(|row| row["status"] == status).count();
    let failed = |kind: Option<&str>| {
        rows.iter()
            .filter(|row| {
                kind.is_none_or(|record_type| row["record_type"] == record_type)
                    && row["status"].as_str().is_some_and(|text| {
                        text.eq_ignore_ascii_case("error")
                            || text.eq_ignore_ascii_case("interrupted")
                    })
            })
            .count()
    };
    let unsuccessful = ["error", "interrupted"];
    json!([
        {"label":"Records","value":rows.len(),"mark":"ALL","filter":{}},
        {"label":"Succeeded","value":count("success"),"tone":"success","mark":"OK","filter":{"status":"success"}},
        {"label":"Unsuccessful","value":failed(None),"tone":"error","mark":"ATTN","filter":{"status":unsuccessful}},
        {"label":"Errors","value":count("error"),"tone":"error","mark":"ERR","filter":{"status":"error"}},
        {"label":"Interrupted","value":count("interrupted"),"tone":"interrupted","mark":"INT","filter":{"status":"interrupted"}},
        {"label":"Skipped","value":count("skipped"),"mark":"SKIP","filter":{"status":"skipped"}},
        {"label":"Failed entities","value":failed(Some("entity")),"tone":"error","mark":"ENT","filter":{"record_type":"entity","status":unsuccessful}},
        {"label":"Failed tasks","value":failed(Some("task")),"tone":"error","mark":"TASK","filter":{"record_type":"task","status":unsuccessful}}
    ])
}

pub(super) fn render(
    writer: &mut impl std::io::Write,
    targets: &[Value],
    summary: &Value,
    metadata: &Value,
) -> Result<()> {
    let records = records(targets);
    let mut viewer = json!({"records":null,"summary":summary,"cards":cards(&records)});
    viewer["records"] = Value::Array(records);
    document(writer, TEMPLATE, "Anvil Results Report", metadata, &viewer)
}

pub(super) fn document(
    writer: &mut impl std::io::Write,
    template: &str,
    default_title: &str,
    metadata: &Value,
    payload: &impl serde::Serialize,
) -> Result<()> {
    let title = metadata["title"]
        .as_str()
        .map(str::trim)
        .filter(|text| !text.is_empty())
        .unwrap_or(default_title)
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&#x27;");
    let (head, tail) = template
        .split_once("__DATA__")
        .ok_or("missing report data marker")?;
    writer.write_all(head.replace("__TITLE__", &title).as_bytes())?;
    payload.serialize(&mut serde_json::Serializer::with_formatter(
        &mut *writer,
        HtmlSafe,
    ))?;
    writer.write_all(tail.replace("__TITLE__", &title).as_bytes())?;
    Ok(())
}

/// Escape script terminators and JavaScript line separators as JSON is written.
/// Serde has already escaped quotes, backslashes and control characters.
struct HtmlSafe;
impl serde_json::ser::Formatter for HtmlSafe {
    fn write_string_fragment<W: ?Sized + std::io::Write>(
        &mut self,
        writer: &mut W,
        fragment: &str,
    ) -> std::io::Result<()> {
        let mut start = 0;
        for (index, character) in fragment.char_indices() {
            let escape = match character {
                '<' => b"\\u003c",
                '>' => b"\\u003e",
                '&' => b"\\u0026",
                '\u{2028}' => b"\\u2028",
                '\u{2029}' => b"\\u2029",
                _ => continue,
            };
            writer.write_all(&fragment.as_bytes()[start..index])?;
            writer.write_all(escape)?;
            start = index + character.len_utf8();
        }
        writer.write_all(&fragment.as_bytes()[start..])
    }
}
