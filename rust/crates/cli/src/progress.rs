//! Native counterpart of anvil.terminal.TerminalProgress. One writer owns stderr
//! while workers run, including during quiet periods between engine events.
mod render;
pub(crate) use render::fit;
pub(crate) mod terminal;

use serde::Deserialize;
use serde_json::Value;
use std::env;
use std::io::{self, IsTerminal, Write};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, SyncSender};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Phase {
    Queued,
    Preparing,
    Resolving,
    Executing,
    Completed,
    Failed,
    Cancelled,
}

impl Phase {
    fn finished(self) -> bool {
        matches!(self, Self::Completed | Self::Failed | Self::Cancelled)
    }
}

#[derive(Clone, Copy, Deserialize)]
struct Event {
    index: usize,
    phase: Phase,
    #[serde(default)]
    completed: usize,
    total: Option<usize>,
    duration_seconds: Option<f64>,
}

impl Event {
    fn new(index: usize, phase: Phase, duration_seconds: Option<f64>) -> Self {
        Self {
            index,
            phase,
            completed: 0,
            total: None,
            duration_seconds,
        }
    }
}

struct Row {
    provider: String,
    name: String,
    mode: String,
    dry_run: bool,
    event: Event,
}

fn label(value: &Value) -> String {
    value
        .as_str()
        .unwrap_or_default()
        .chars()
        .map(|ch| if ch.is_control() { ' ' } else { ch })
        .collect()
}

impl Row {
    fn new(index: usize, target: &Value, dry_run: bool) -> Self {
        let provider = label(&target["provider"]["name"]);
        Self {
            provider: match provider.as_str() {
                "aws" | "gcp" => provider.to_ascii_uppercase(),
                "azure" => "Azure".into(),
                "github" => "GitHub".into(),
                "gitlab" => "GitLab".into(),
                "cloudflare" => "Cloudflare".into(),
                "datadog" => "Datadog".into(),
                _ => provider,
            },
            name: label(&target["name"]),
            mode: label(&target["provider"]["mode"]),
            dry_run: dry_run || target["dry_run"] == true,
            event: Event::new(index, Phase::Queued, None),
        }
    }
}

enum Message {
    Update(Event),
    Log(String),
    End(Phase),
}

pub struct Live {
    sender: SyncSender<Message>,
    worker: Option<JoinHandle<()>>,
}

fn enabled(mode: &str, tty: bool, ci: &str, term: &str) -> bool {
    match mode {
        "off" => false,
        "bar" => true,
        _ => {
            tty && !matches!(
                ci.trim().to_ascii_lowercase().as_str(),
                "1" | "yes" | "true"
            ) && !term.trim().eq_ignore_ascii_case("dumb")
        }
    }
}

pub fn interactive(args: &Value) -> bool {
    let mode = args["progress"].as_str().unwrap_or("auto");
    let term = env::var("TERM").unwrap_or_default();
    enabled(
        mode,
        io::stderr().is_terminal(),
        &env::var("CI").unwrap_or_default(),
        &term,
    )
}

pub fn colors() -> bool {
    env::var_os("NO_COLOR").is_none()
        && !env::var("TERM")
            .unwrap_or_default()
            .eq_ignore_ascii_case("dumb")
}

impl Live {
    pub fn start(config: &Value, args: &Value) -> Option<Self> {
        if !interactive(args) {
            return None;
        }
        let color = colors();
        let rows = config["targets"]
            .as_array()?
            .iter()
            .enumerate()
            .map(|(index, target)| Row::new(index, target, args["dry_run"] == true))
            .collect();
        let (sender, receiver) = mpsc::sync_channel(128);
        let worker = thread::spawn(move || display(rows, receiver, color));
        Some(Self {
            sender,
            worker: Some(worker),
        })
    }

    pub fn phase(&self, index: usize, phase: Phase, duration: Option<f64>) {
        let _ = self
            .sender
            .send(Message::Update(Event::new(index, phase, duration)));
    }

    pub fn line(&self, line: String, offset: usize, engine: bool) {
        if engine
            && let Some(raw) = line.strip_prefix("anvil-progress ")
            && let Ok(mut event) = serde_json::from_str::<Event>(raw)
            && let Some(index) = event.index.checked_add(offset)
        {
            event.index = index;
            let _ = self.sender.send(Message::Update(event));
            return;
        }
        if let Some(line) = crate::logging::format_line(&line) {
            let _ = self.sender.send(Message::Log(line));
        }
    }

    pub fn finish(&mut self, phase: Phase) {
        if let Some(worker) = self.worker.take() {
            let _ = self.sender.send(Message::End(phase));
            let _ = worker.join();
        }
    }
}

impl Drop for Live {
    fn drop(&mut self) {
        self.finish(Phase::Failed);
    }
}

fn display(mut rows: Vec<Row>, receiver: Receiver<Message>, color: bool) {
    let terminal = terminal::Terminal::open();
    let start = Instant::now();
    let mut previous = 0;
    let mut dirty = true;
    let mut last = start;
    let mut size = terminal.size();
    loop {
        let mut log = None;
        let mut end = false;
        let mut immediate = previous == 0;
        if !immediate {
            match receiver.recv_timeout(Duration::from_millis(80)) {
                Ok(Message::Update(event)) => {
                    let Some(row) = rows.get_mut(event.index) else {
                        continue;
                    };
                    immediate =
                        row.event.phase != event.phase || event.total == Some(event.completed);
                    row.event = event;
                    dirty = true;
                }
                Ok(Message::Log(line)) => {
                    log = Some(line);
                    immediate = true;
                }
                Ok(Message::End(phase)) => {
                    for row in &mut rows {
                        if !row.event.phase.finished() {
                            row.event.phase =
                                if phase == Phase::Failed && row.event.phase == Phase::Queued {
                                    Phase::Cancelled
                                } else {
                                    phase
                                };
                        }
                    }
                    end = true;
                    immediate = true;
                }
                Err(RecvTimeoutError::Disconnected) => return,
                Err(RecvTimeoutError::Timeout) => {
                    dirty |= rows
                        .iter()
                        .any(|row| matches!(row.event.phase, Phase::Preparing | Phase::Resolving));
                }
            }
        }
        if !immediate && last.elapsed() < Duration::from_millis(75) {
            continue;
        }
        let current = terminal.size();
        if !immediate && !dirty && current == size {
            continue;
        }
        size = current;
        let lines = render::table(
            &rows,
            (start.elapsed().as_millis() / 80) as usize,
            size.0,
            size.1,
            color,
        );
        let mut frame = String::new();
        if previous > 0 {
            frame.push_str("\r\x1b[2K");
            for _ in 1..previous {
                frame.push_str("\x1b[1A\r\x1b[2K");
            }
        }
        if let Some(line) = log {
            frame.push_str(&line);
            frame.push('\n');
        }
        frame.push_str(&lines.join("\n"));
        if end {
            frame.push('\n');
        }
        let mut stderr = io::stderr().lock();
        if stderr
            .write_all(frame.as_bytes())
            .and_then(|_| stderr.flush())
            .is_err()
            || end
        {
            return;
        }
        previous = lines.len();
        dirty = false;
        last = Instant::now();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn modes() {
        assert!(enabled("auto", true, "false", "xterm"));
        assert!(!enabled("auto", false, "", "xterm"));
        assert!(!enabled("auto", true, " YES ", "xterm"));
        assert!(!enabled("auto", true, "", " DUMB "));
        assert!(enabled("bar", false, "1", "dumb"));
        assert!(!enabled("off", true, "", "xterm"));
    }

    #[test]
    fn layout_and_animation() {
        let mut row = Row::new(
            0,
            &json!({"provider":{"name":"aws","mode":"organization"},"name":"production"}),
            false,
        );
        row.event.phase = Phase::Resolving;
        let frame = |row: &Row, tick| render::table(std::slice::from_ref(row), tick, 96, 25, false);
        assert_eq!(
            frame(&row, 0)[1],
            "PROVIDER   TARGET           MODE             DRY RUN PROGRESS"
        );
        assert_eq!(
            frame(&row, 0)[2],
            "AWS        production       organization      false  ⠋ resolving…"
        );
        assert!(frame(&row, 1)[2].ends_with("⠙ resolving…"));
        row.event.phase = Phase::Executing;
        row.event.completed = 61;
        row.event.total = Some(100);
        assert!(frame(&row, 2)[2].ends_with("━━━━━━━━━━━━ 61/100"));
        let colors = render::table(&[row], 0, 96, 25, true);
        assert!(colors[2].contains("\x1b[94m━━━━━━━\x1b[0m\x1b[38;5;59m━━━━━"));
    }

    #[test]
    fn narrow_and_untrusted_labels() {
        use unicode_width::UnicodeWidthStr;
        let row = Row::new(
            0,
            &json!({"provider":{"name":"aws","mode":"organization"},"name":"🚀\n\u{1b}[2Jproduction-east-東京"}),
            true,
        );
        for columns in 10..110 {
            for line in render::table(std::slice::from_ref(&row), 0, columns, 25, false) {
                assert!(line.width() < columns, "{columns}: {line}");
                assert!(!line.chars().any(char::is_control));
            }
        }
    }
}
