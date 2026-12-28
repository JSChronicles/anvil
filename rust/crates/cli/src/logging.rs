//! Render worker diagnostics independently of the progress table and stdout.
use crate::progress::{self, terminal::Terminal};
use regex::Regex;
use serde::Deserialize;
use serde_json::Value;
use std::sync::{LazyLock, OnceLock};
use unicode_width::{UnicodeWidthChar, UnicodeWidthStr};

const LEVELS: [(&str, &str); 5] = [
    ("DEBUG", "32"),
    ("INFO", "34"),
    ("WARNING", "33"),
    ("ERROR", "1;31"),
    ("CRITICAL", "1;37;41"),
];

struct Settings {
    minimum: usize,
    color: bool,
}
static SETTINGS: OnceLock<Settings> = OnceLock::new();

pub fn configure(args: &Value) -> Option<Terminal> {
    let color = progress::interactive(args) && progress::colors();
    SETTINGS.get_or_init(|| Settings {
        minimum: if args["quiet"] == true {
            4
        } else {
            level(args["log_level"].as_str().unwrap_or("INFO")).unwrap_or(1)
        },
        color,
    });
    color.then(Terminal::open)
}

fn level(name: &str) -> Option<usize> {
    LEVELS
        .iter()
        .position(|(label, _)| label.eq_ignore_ascii_case(name))
}

#[derive(Deserialize)]
struct Record {
    level: String,
    message: String,
    file: Option<String>,
    line: Option<u32>,
    exception: Option<String>,
}

fn parse(line: &str) -> Option<Record> {
    if let Some(json) = line.strip_prefix("anvil-log ") {
        return serde_json::from_str(json).ok();
    }
    let (name, message) = line.split_once([' ', '\t', ':'])?;
    let name = name.trim_matches(['[', ']']);
    level(name)?;
    Some(Record {
        level: name.into(),
        message: message.trim_start().into(),
        file: None,
        line: None,
        exception: None,
    })
}

fn highlight(text: &str) -> String {
    // Match complete URLs before paths and numbers inside them.
    static TOKENS: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r#"(?x)
        (?P<url>https?://[^\s<>"']+) |
        (?P<path>(?:[a-zA-Z]:[\\/]|(?:\.{0,2}|~)/|[\w.-]+[\\/])[^\s<>"']+) |
        (?P<ip>\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b|(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}) |
        (?P<id>\b[0-9]{12}\b) |
        (?P<literal>\b(?:true|false|True|False|None|null)\b) |
        \b[0-9]+(?:\.[0-9]+)?\b"#,
        )
        .expect("valid log tokens")
    });
    TOKENS
        .replace_all(text, |captures: &regex::Captures<'_>| {
            let style = if captures.name("url").is_some() {
                "4;34"
            } else if captures.name("path").is_some() {
                "35"
            } else if captures.name("literal").is_some() {
                "1;35"
            } else {
                "1;36"
            };
            format!("\x1b[{style}m{}\x1b[0m", &captures[0])
        })
        .into_owned()
}

fn clean(text: &str) -> String {
    text.chars()
        .filter(|character| !character.is_control() || matches!(character, '\n' | '\t'))
        .collect()
}

impl Settings {
    fn render(&self, record: Record) -> Option<String> {
        let rank = level(&record.level)?;
        if rank < self.minimum {
            return None;
        }
        let (name, style) = LEVELS[rank];
        let message = clean(&record.message);
        let mut text = if self.color {
            format!("\x1b[{style}m{name:<8}\x1b[0m {}", highlight(&message))
        } else {
            format!("{name:<8} {message}")
        };
        if let Some(file) = record.file {
            let mut source =
                clean(file.rsplit(['/', '\\']).next().unwrap_or_default()).replace('\n', "");
            if let Some(line) = record.line {
                source.push_str(&format!(":{line}"));
            }
            if self.color {
                text.push_str(&format!("  \x1b[2m{source}\x1b[0m"));
            } else {
                text.push_str(&format!("  {source}"));
            }
        }
        if let Some(trace) = record.exception.filter(|traceback| !traceback.is_empty()) {
            let trace = clean(&trace);
            if self.color {
                text.push_str(&panel(&trace, Terminal::open().size().0));
            } else {
                text.push('\n');
                text.push_str(&trace);
            }
        }
        Some(text)
    }

    fn line(&self, line: &str) -> Option<String> {
        if let Some(record) = parse(line)
            && level(&record.level).is_some()
        {
            return self.render(record);
        }
        // Unknown stderr may already contain a library's own styling.
        Some(line.to_owned())
    }
}

/// Only display source lines provided by the worker. Never read paths from diagnostics.
fn panel(trace: &str, columns: usize) -> String {
    let width = columns.saturating_sub(5).min(108);
    if width < 12 {
        return format!("\n{}", highlight(trace));
    }
    let mut text = format!("\n\x1b[31m╭─ Traceback {}╮\x1b[0m", "─".repeat(width - 10));
    for line in trace.replace('\t', "    ").lines() {
        let mut piece = line;
        loop {
            let mut used = 0;
            let split = piece
                .char_indices()
                .find_map(|(offset, character)| {
                    used += character.width().unwrap_or_default();
                    (used > width).then_some(offset)
                })
                .unwrap_or(piece.len());
            let (part, rest) = piece.split_at(split);
            let pad = " ".repeat(width.saturating_sub(part.width()));
            text.push_str(&format!(
                "\n\x1b[31m│\x1b[0m {}{pad} \x1b[31m│\x1b[0m",
                highlight(part)
            ));
            if rest.is_empty() {
                break;
            }
            piece = rest;
        }
    }
    text.push_str(&format!("\n\x1b[31m╰{}╯\x1b[0m", "─".repeat(width + 2)));
    text
}

fn settings() -> &'static Settings {
    SETTINGS.get_or_init(|| Settings {
        minimum: 1,
        color: false,
    })
}

pub fn format_line(line: &str) -> Option<String> {
    settings().line(line)
}

#[track_caller]
pub fn info(message: &str) {
    event("INFO", message);
}

#[track_caller]
pub fn event(level: &str, message: &str) {
    let source = std::panic::Location::caller();
    if let Some(text) = settings().render(Record {
        level: level.into(),
        message: message.into(),
        file: Some(source.file().into()),
        line: Some(source.line()),
        exception: None,
    }) {
        eprintln!("{text}");
    }
}

pub fn failure(message: &str) {
    // A command failure must still be visible at --log-level CRITICAL.
    if settings().color {
        eprintln!("\x1b[1;31mERROR   \x1b[0m {}", highlight(&clean(message)));
    } else {
        eprintln!("{message}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn structured_diagnostic() {
        let event = r#"anvil-log {"level":"ERROR","message":"123456789012 10.0.0.1 https://example.org /tmp/demo C:\\logs\\a","file":"src/task.rs","line":9,"exception":"Traceback\nValueError"}"#;
        let colored = Settings {
            minimum: 0,
            color: true,
        }
        .line(event)
        .unwrap();
        for expected in [
            "\x1b[1;31mERROR",
            "\x1b[1;36m123456789012",
            "\x1b[1;36m10.0.0.1",
            "\x1b[4;34mhttps://example.org",
            "\x1b[35m/tmp/demo",
            "\x1b[35mC:\\logs\\a",
            "\x1b[2mtask.rs:9",
            "│\x1b[0m ValueError",
        ] {
            assert!(colored.contains(expected), "{colored:?}");
        }
        let plain = Settings {
            minimum: 3,
            color: false,
        }
        .line(event)
        .unwrap();
        assert!(!plain.contains('\x1b'));
        assert!(plain.ends_with("task.rs:9\nTraceback\nValueError"));
    }

    #[test]
    fn levels_and_fallback() {
        let settings = Settings {
            minimum: 2,
            color: true,
        };
        assert!(settings.line("INFO:filtered").is_none());
        assert!(settings.line("[DEBUG] hidden").is_none());
        for raw in [
            "anvil-log broken",
            "untyped diagnostic",
            "\x1b[32mexisting\x1b[0m",
        ] {
            assert_eq!(settings.line(raw).as_deref(), Some(raw));
        }
        for (name, style) in LEVELS {
            let text = Settings {
                minimum: 0,
                color: true,
            }
            .line(&format!("{name} message"))
            .unwrap();
            assert!(text.starts_with(&format!("\x1b[{style}m{name}")));
        }
    }
}
