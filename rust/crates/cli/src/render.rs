use std::borrow::Cow;
use std::fmt::Write as _;
use std::io::{self, IsTerminal, Write as _};

use indexmap::IndexMap;
use serde::ser::{Error as _, SerializeMap, SerializeSeq};
use serde::{Deserialize, Serialize, Serializer};
use serde_json::value::RawValue;
use unicode_width::UnicodeWidthStr;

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
        .write_all(render(&input, None)?.as_bytes())
        .map_err(serde_json::Error::io)
}

fn render(input: &str, width: Option<usize>) -> serde_json::Result<String> {
    let request: Request<'_> = serde_json::from_str(input)?;
    Ok(match request.format {
        Format::Table { columns } => table(&request.records, &columns, width)?,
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

fn table(
    records: &[OwnedRecord<'_>],
    columns: &[(String, String)],
    width: Option<usize>,
) -> serde_json::Result<String> {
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
    let mut headers: Vec<_> = columns.iter().map(|(_, header)| header.as_str()).collect();
    let mut rows = rows;
    let measure = |text: &str| {
        if width.is_some() {
            text.width()
        } else {
            text.chars().count()
        }
    };
    let mut widths: Vec<_> = headers
        .iter()
        .enumerate()
        .map(|(column_index, header)| {
            rows.iter()
                .map(|row| measure(&row[column_index]))
                .fold(measure(header), usize::max)
        })
        .collect();
    let mut compact = false;
    if let Some(limit) = width {
        let total =
            |sizes: &[usize]| sizes.iter().sum::<usize>() + 2 * sizes.len().saturating_sub(1);
        compact = total(&widths) > limit
            || rows
                .iter()
                .flatten()
                .any(|cell_text| cell_text.contains(char::is_control));
        if compact {
            for (column_index, (field, _)) in columns.iter().enumerate().rev() {
                if matches!(field.as_str(), "entity_metadata" | "entity_type")
                    || rows.iter().all(|row| row[column_index].is_empty())
                {
                    headers.remove(column_index);
                    widths.remove(column_index);
                    for row in &mut rows {
                        row.remove(column_index);
                    }
                    continue;
                }
                for row in &mut rows {
                    let text = if field == "error" {
                        error_summary(&row[column_index])
                    } else {
                        Cow::Borrowed(row[column_index].as_str())
                    };
                    row[column_index] = text.replace(char::is_control, " ");
                }
                widths[column_index] = rows
                    .iter()
                    .map(|row| row[column_index].width())
                    .fold(headers[column_index].width(), usize::max);
            }
            // Preserve identifiers on narrow terminals by switching to one field per line.
            let cap = (12..=limit).rev().find(|&cap| {
                widths.iter().map(|&size| size.min(cap)).sum::<usize>()
                    + 2 * widths.len().saturating_sub(1)
                    <= limit
            });
            let Some(cap) = cap else {
                return Ok(stacked(&headers, &rows, limit));
            };
            for size in &mut widths {
                *size = (*size).min(cap);
            }
        }
    }
    let line = |values: &[&str]| {
        values
            .iter()
            .zip(&widths)
            .map(|(&text, &size)| {
                if width.is_some() {
                    crate::progress::fit(text, size, true)
                } else {
                    format!("{text:<size$}")
                }
            })
            .collect::<Vec<_>>()
            .join("  ")
    };
    let divider = widths
        .iter()
        .map(|&size| "-".repeat(size))
        .collect::<Vec<_>>()
        .join("  ");
    let mut lines = vec![line(&headers), divider];
    for row in &rows {
        lines.push(line(&row.iter().map(String::as_str).collect::<Vec<_>>()));
    }
    if compact {
        lines.push(crate::progress::fit(
            FULL_RECORDS,
            width.unwrap_or_default(),
            false,
        ));
    }
    Ok(lines.join("\n"))
}

const FULL_RECORDS: &str = "Use --json for full records.";

fn stacked(headers: &[&str], rows: &[Vec<String>], limit: usize) -> String {
    use crate::progress::fit;
    let mut lines = Vec::new();
    for row in rows {
        for (header, value) in headers.iter().zip(row) {
            if !value.is_empty() {
                lines.push(fit(&format!("{header}: {value}"), limit, false));
            }
        }
        lines.push(String::new());
    }
    lines.push(fit(FULL_RECORDS, limit, false));
    lines.join("\n")
}

fn error_summary(text: &str) -> Cow<'_, str> {
    // Keep the service code visible even when only the first few words fit.
    if let Some((code, rest)) = text
        .strip_prefix("An error occurred (")
        .and_then(|value| value.split_once(") when calling the "))
        && let Some((operation, message)) = rest.split_once(" operation: ")
    {
        return Cow::Owned(format!("{code}: {operation}: {message}"));
    }
    // The SDK can repeat the nested STS service error before its debug response.
    let Some((_, service)) = text
        .strip_prefix("STS GetCallerIdentity:")
        .and_then(|message| message.split_once("service error: "))
    else {
        return Cow::Borrowed(text);
    };
    let detail = service
        .split_once(" (DispatchFailure(")
        .map_or(service, |(message, _)| message);
    if let Some((code, _)) = detail.split_once(": ")
        && let Some((first, _)) = detail.split_once(&format!(": {code}: "))
    {
        return Cow::Borrowed(first);
    }
    Cow::Borrowed(detail)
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
    let fields = args["fields"].as_str().map(|selection| {
        selection
            .split(',')
            .map(str::trim)
            .filter(|field| !field.is_empty())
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
    let width = (format == "table" && fields.is_none() && io::stdout().is_terminal())
        .then(|| crate::progress::terminal::Terminal::open().size().0);
    Ok(render(
        &serde_json::to_string(&Payload {
            records,
            fields,
            format,
            columns,
        })?,
        width,
    )?)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn normalized_service_errors_lead_with_the_code_in_compact_tables() {
        let error = "An error occurred (RegionDisabledException) when calling the AssumeRole operation: STS is not activated.";
        assert_eq!(
            error_summary(error),
            "RegionDisabledException: AssumeRole: STS is not activated."
        );
        assert_eq!(
            error_summary("connection timed out"),
            "connection timed out"
        );
    }

    #[test]
    fn terminal_summarizes_nested_sts_errors_without_changing_raw_output() {
        let reason = "RegionDisabledException: STS is not activated in this region";
        let error = format!(
            "STS GetCallerIdentity: dispatch failure: service error: {reason}: {reason} (DispatchFailure(raw response))"
        );
        let mut request = json!({
            "format": "table",
            "columns": [["entity_name", "entity_name"], ["entity_metadata", "entity_metadata"], ["error", "error"]],
            "records": [{"entity_name": "東京-test", "entity_metadata": {"id": "fixture"}, "error": error}]
        });
        let input = request.to_string();
        for width in [24, 80, 120] {
            let output = render(&input, Some(width)).unwrap();
            assert!(output.lines().all(|line| line.width() <= width));
            assert!(output.contains("東京-test"));
            assert!(!output.contains("raw response"));
        }
        let output = render(&input, Some(120)).unwrap();
        assert_eq!(output.matches(reason).count(), 1);
        assert!(render(&input, None).unwrap().contains(&error));
        request["format"] = json!("jsonl");
        assert!(
            render(&request.to_string(), Some(80))
                .unwrap()
                .contains(&error)
        );
    }
}
