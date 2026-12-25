use unicode_width::{UnicodeWidthChar, UnicodeWidthStr};

use super::{Phase, Row};

const DOTS: [char; 10] = ['⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏'];

pub(crate) fn fit(text: &str, width: usize, pad: bool) -> String {
    let cells = text.width();
    if cells <= width {
        return if pad {
            format!("{text}{}", " ".repeat(width - cells))
        } else {
            text.into()
        };
    }
    if width == 0 {
        return String::new();
    }
    let mut remaining = width - 1;
    let mut short = String::new();
    for ch in text.chars() {
        let size = ch.width().unwrap_or(0);
        if size > remaining {
            break;
        }
        short.push(ch);
        remaining -= size;
    }
    short.push('…');
    if pad {
        short.push_str(&" ".repeat(remaining));
    }
    short
}

fn paint(color: bool, style: &str, text: &str) -> String {
    if color && !text.is_empty() {
        format!("\x1b[{style}m{text}\x1b[0m")
    } else {
        text.into()
    }
}

fn status(row: &Row, tick: usize, width: usize, color: bool) -> String {
    let event = &row.event;
    let spinner = DOTS[tick % DOTS.len()];
    let duration = event
        .duration_seconds
        .map(|duration| format!(" · {duration:.1}s"))
        .unwrap_or_default();
    let (style, text) = match event.phase {
        Phase::Queued => ("2", "○ queued".into()),
        Phase::Preparing => ("36", format!("{spinner} preparing…")),
        Phase::Resolving => ("35", format!("{spinner} resolving…")),
        Phase::Completed => ("32", format!("✓ complete{duration}")),
        Phase::Failed => ("31", format!("✗ failed{duration}")),
        Phase::Cancelled => ("33", format!("⚠ cancelled{duration}")),
        Phase::Executing => {
            if let Some(total) = event.total {
                let done = event.completed.min(total);
                let count = format!("{done}/{total}");
                if width <= count.len() + 1 {
                    return paint(color, "1", &fit(&count, width, false));
                }
                let length = (width - count.len() - 1).min(12);
                let filled =
                    (length as f64 * done as f64 / total.max(1) as f64).round_ties_even() as usize;
                return format!(
                    "{}{}{}",
                    paint(color, "94", &"━".repeat(filled)),
                    paint(color, "38;5;59", &"━".repeat(length - filled)),
                    paint(color, "1", &format!(" {count}"))
                );
            }
            ("94", "executing…".into())
        }
    };
    paint(color, style, &fit(&text, width, false))
}

// Rich uses minima of 10, 16, 16 and 7 cells plus a single inter-column space.
// Reserve progress first, then truncate long labels and drop columns on narrow terminals.
pub(super) fn table(
    rows: &[Row],
    tick: usize,
    columns: usize,
    height: usize,
    color: bool,
) -> Vec<String> {
    let width = columns.saturating_sub(1).max(1);
    let mut widths = [10, 16, 16, 7];
    for row in rows {
        for (width, label) in widths.iter_mut().zip([&row.provider, &row.name, &row.mode]) {
            *width = (*width).max(label.width());
        }
    }
    let mut budget = width.saturating_sub(23);
    if width < 62 {
        widths[0] = 0;
    }
    if width < 52 {
        widths[3] = 0;
    }
    if width < 43 {
        widths[2] = 0;
    }
    if width < 32 {
        budget = width.saturating_sub(13);
    }
    if width < 21 {
        widths[1] = 0;
    }
    let mut used = widths
        .iter()
        .filter(|&&width| width != 0)
        .map(|width| width + 1)
        .sum::<usize>();
    while used > budget {
        let Some((_, largest)) = widths
            .iter_mut()
            .enumerate()
            .filter(|(index, width)| *index != 3 && **width > 4)
            .max_by_key(|(_, width)| **width)
        else {
            break;
        };
        *largest -= 1;
        used -= 1;
    }
    let available = width.saturating_sub(used);
    let mut heading = String::new();
    for (label, width) in ["PROVIDER", "TARGET", "MODE", "DRY RUN"]
        .into_iter()
        .zip(widths)
    {
        if width > 0 {
            heading.push_str(&fit(label, width, true));
            heading.push(' ');
        }
    }
    heading.push_str(&fit("PROGRESS", available, false));
    let mut lines = vec![String::new(), paint(color, "2;36", &heading)];
    let limit = height.saturating_sub(4).max(1);
    let overflow = rows.len() > limit;
    let visible = if overflow {
        limit.saturating_sub(1)
    } else {
        limit
    };
    for row in rows.iter().take(visible) {
        let mut line = String::new();
        for (index, (label, width)) in [
            row.provider.as_str(),
            &row.name,
            &row.mode,
            if row.dry_run { " true  " } else { " false " },
        ]
        .into_iter()
        .zip(widths)
        .enumerate()
        {
            if width == 0 {
                continue;
            }
            let cell = fit(label, width, true);
            match index {
                2 => line.push_str(&paint(color, "94", &cell)),
                3 => line.push_str(&paint(color, if row.dry_run { "1;33" } else { "2" }, &cell)),
                _ => line.push_str(&cell),
            }
            line.push(' ');
        }
        line.push_str(&status(row, tick, available, color));
        lines.push(line);
    }
    if overflow {
        let finished = rows.iter().filter(|row| row.event.phase.finished()).count();
        lines.push(fit(
            &format!(
                "… {} more · {finished}/{} finished",
                rows.len() - visible,
                rows.len()
            ),
            width,
            false,
        ));
    }
    lines
}
