use std::fmt::Write as _;
use std::io::{self, Write as _};

use indexmap::IndexMap;
use serde::ser::{Error as _, SerializeMap, SerializeSeq};
use serde::{Deserialize, Serialize, Serializer};
use serde_json::value::RawValue;

type OwnedRecord<'a> = IndexMap<String, &'a RawValue>;

#[derive(Deserialize)]
struct Request<'a> {
    #[serde(borrow)]
    records: Vec<OwnedRecord<'a>>,
    fields: Option<Vec<String>>,
    #[serde(flatten)]
    format: Format,
}

#[derive(Deserialize)]
#[serde(tag = "format", rename_all = "snake_case")]
enum Format {
    Table { columns: Vec<(String, String)> },
    Json,
    Jsonl,
}

pub fn render_stdin() -> serde_json::Result<()> {
    let input = io::read_to_string(io::stdin().lock()).map_err(serde_json::Error::io)?;
    io::stdout()
        .lock()
        .write_all(render(&input)?.as_bytes())
        .map_err(serde_json::Error::io)
}

pub(crate) fn render(input: &str) -> serde_json::Result<String> {
    let request: Request<'_> = serde_json::from_str(input)?;
    Ok(match request.format {
        Format::Table { columns } => table(&request.records, &columns)?,
        Format::Json => {
            let records: Vec<_> = request
                .records
                .iter()
                .map(|record| PrettyRecord(project(record, request.fields.as_deref())))
                .collect();
            ascii_json(&serde_json::to_string_pretty(&records)?)
        }
        Format::Jsonl => {
            let lines = request
                .records
                .iter()
                .map(|record| {
                    serde_json::to_string(&PrettyRecord(project(record, request.fields.as_deref())))
                })
                .collect::<serde_json::Result<Vec<_>>>()?;
            ascii_json(&lines.join("\n"))
        }
    })
}

fn project<'a>(
    record: &'a OwnedRecord<'a>,
    fields: Option<&'a [String]>,
) -> IndexMap<&'a str, Option<&'a RawValue>> {
    match fields {
        Some(fields) => fields
            .iter()
            .map(|field| (field.as_str(), record.get(field).copied()))
            .collect(),
        None => record
            .iter()
            .map(|(key, &value)| (key.as_str(), Some(value)))
            .collect(),
    }
}

struct PrettyRecord<'a>(IndexMap<&'a str, Option<&'a RawValue>>);

impl Serialize for PrettyRecord<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let mut map = serializer.serialize_map(Some(self.0.len()))?;
        for (key, value) in &self.0 {
            map.serialize_entry(key, &value.map(PrettyValue))?;
        }
        map.end()
    }
}

struct PrettyValue<'a>(&'a RawValue);

impl Serialize for PrettyValue<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self.0.get().as_bytes().first() {
            Some(b'{') => {
                let values: OwnedRecord<'_> =
                    serde_json::from_str(self.0.get()).map_err(S::Error::custom)?;
                let mut map = serializer.serialize_map(Some(values.len()))?;
                for (key, value) in values {
                    map.serialize_entry(&key, &PrettyValue(value))?;
                }
                map.end()
            }
            Some(b'[') => {
                let values: Vec<&RawValue> =
                    serde_json::from_str(self.0.get()).map_err(S::Error::custom)?;
                let mut seq = serializer.serialize_seq(Some(values.len()))?;
                for value in values {
                    seq.serialize_element(&PrettyValue(value))?;
                }
                seq.end()
            }
            Some(b'"') => serde_json::from_str::<String>(self.0.get())
                .map_err(S::Error::custom)?
                .serialize(serializer),
            Some(b'-' | b'0'..=b'9') if self.0.get().contains(['.', 'e', 'E']) => {
                // Python's shortest round-trip float representation pads small exponents.
                // Keep integer tokens raw so even values wider than u128 survive.
                let number = self.0.get().parse::<f64>().map_err(S::Error::custom)?;
                let mut display = format!("{number:?}");
                if let Some((base, exp)) = display.split_once('e') {
                    let exponent = exp.parse::<i32>().map_err(S::Error::custom)?;
                    display = format!("{base}e{exponent:+03}");
                }
                RawValue::from_string(display)
                    .map_err(S::Error::custom)?
                    .serialize(serializer)
            }
            _ => self.0.serialize(serializer),
        }
    }
}

fn ascii_json(json: &str) -> String {
    // Non-ASCII characters in serialized JSON occur only inside strings.
    let mut escaped = String::with_capacity(json.len());
    for character in json.chars() {
        if character.is_ascii() && character != '\u{7f}' {
            escaped.push(character);
        } else {
            for unit in character.encode_utf16(&mut [0; 2]) {
                let _ = write!(escaped, "\\u{unit:04x}");
            }
        }
    }
    escaped
}

fn table(records: &[OwnedRecord<'_>], columns: &[(String, String)]) -> serde_json::Result<String> {
    if records.is_empty() {
        return Ok("No matching results.".into());
    }

    let rows = records
        .iter()
        .map(|record| {
            columns
                .iter()
                .map(|(field, _)| cell(record.get(field).copied()))
                .collect::<serde_json::Result<Vec<_>>>()
        })
        .collect::<serde_json::Result<Vec<_>>>()?;
    let widths: Vec<_> = columns
        .iter()
        .enumerate()
        .map(|(index, (_, header))| {
            rows.iter()
                .map(|row| row[index].chars().count())
                .fold(header.chars().count(), usize::max)
        })
        .collect();
    let header = table_row(columns.iter().map(|(_, header)| header), &widths);
    let divider = widths
        .iter()
        .map(|&width| "-".repeat(width))
        .collect::<Vec<_>>()
        .join("  ");
    let mut lines = vec![header, divider];
    lines.extend(rows.iter().map(|row| table_row(row.iter(), &widths)));
    Ok(lines.join("\n"))
}

fn table_row<'a>(values: impl Iterator<Item = &'a String>, widths: &[usize]) -> String {
    values
        .zip(widths.iter().copied())
        .map(|(value, width)| format!("{value:<width$}"))
        .collect::<Vec<_>>()
        .join("  ")
}

fn cell(value: Option<&RawValue>) -> serde_json::Result<String> {
    match value.map(RawValue::get) {
        None | Some("null") => Ok(String::new()),
        Some("true") => Ok("True".into()),
        Some("false") => Ok("False".into()),
        Some(value) if value.starts_with('"') => serde_json::from_str(value),
        Some(raw) => Ok(ascii_json(&serde_json::to_string(&PrettyValue(
            serde_json::from_str(raw)?,
        ))?)),
    }
}

pub(crate) fn standalone(
    rows: &str,
    args: &serde_json::Value,
) -> Result<String, Box<dyn std::error::Error>> {
    const DEFAULT: &[&str] = &[
        "record_type",
        "status",
        "target",
        "entity_id",
        "entity_name",
        "entity_metadata",
        "entity_type",
        "region",
        "task_id",
        "task_name",
        "error",
    ];
    const EXTRA: &[&str] = &[
        "actions",
        "config_file",
        "config_file_resolved",
        "dry_run",
        "engine",
        "task_engine",
        "provider_engine",
        "duration_seconds",
        "ended_at",
        "generated_at",
        "provider",
        "result",
        "skip_reason",
        "started_at",
        "target_type",
    ];
    let fields = args["fields"].as_str().map(|s| {
        s.split(',')
            .map(str::trim)
            .filter(|f| !f.is_empty())
            .collect::<Vec<_>>()
    });
    if let Some(names) = &fields {
        if names.is_empty() {
            return Err("--fields must include at least one field name".into());
        }
        for name in names {
            if !DEFAULT.contains(name) && !EXTRA.contains(name) {
                return Err(format!("Unknown result field: {name}").into());
            }
        }
    }
    let columns: Vec<_> = fields
        .as_deref()
        .unwrap_or(DEFAULT)
        .iter()
        .map(|&field| {
            (
                field,
                if field == "record_type" {
                    "type"
                } else {
                    field
                },
            )
        })
        .collect();
    let format = if args["json"] == true {
        "json"
    } else if args["jsonl"] == true {
        "jsonl"
    } else {
        "table"
    };
    // Keep key order and defer numeric conversion until rendering.
    #[derive(Serialize)]
    struct Payload<'a> {
        records: Vec<&'a RawValue>,
        fields: Option<Vec<&'a str>>,
        format: &'static str,
        columns: Vec<(&'a str, &'a str)>,
    }
    let records = rows
        .lines()
        .map(serde_json::from_str)
        .collect::<serde_json::Result<_>>()?;
    Ok(render(&serde_json::to_string(&Payload {
        records,
        fields,
        format,
        columns,
    })?)?)
}
