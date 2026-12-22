"""Shared helpers for the table-style audit report processors.

Underscore-prefixed modules are not discovered as processors; the report
processors import from here instead.

``collect_task_results`` flattens engine target results (including results for
``configured_target`` tasks, which live on the target rather than an account),
and ``render_report`` writes one self-contained, filterable, sortable HTML page.
"""

from __future__ import annotations

import html
import json
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any


def text(value: object) -> str:
    """Return ``value`` as a string, with ``None`` as an empty string."""
    return value if isinstance(value, str) else ("" if value is None else str(value))


def dicts(value: object) -> list[dict[str, Any]]:
    """Return the dict items of a list, or an empty list for anything else."""
    return (
        [item for item in value if isinstance(item, dict)]
        if isinstance(value, list)
        else []
    )


def collect_task_results(
    target_results: Iterable[dict[str, object]], task_names: Iterable[str]
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Flatten the named tasks' results from every target in a run.

    Args:
        target_results: ``ProcessorRunContext.target_results``.
        task_names: Task names to keep.

    Returns:
        ``(results, errors)``. Each result has ``org`` (the configured target
        name), ``account_id``, ``account``, ``region``, ``task`` and ``result``.
        Configured-target tasks have an empty ``account_id``. ``errors`` lists
        failed accounts and tasks plus errors the tasks report in their payload.
    """
    wanted = frozenset(task_names)
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    def add(
        org: str, account_id: str, account: str, tasks: object, entity_error: object
    ) -> None:
        """Collect one target's or account's matching task results and errors."""
        if entity_error:
            errors.append(
                {
                    "org": org,
                    "account": account,
                    "account_id": account_id,
                    "source": "account access",
                    "error": text(entity_error),
                }
            )
        for task in dicts(tasks):
            name = text(task.get("task_name"))
            if name not in wanted:
                continue
            payload = task.get("result")
            payload = payload if isinstance(payload, dict) else {}
            region = text(task.get("region"))
            if task.get("status") != "success":
                detail = task.get("error") or task.get("message") or task.get("status")
                errors.append(
                    {
                        "org": org,
                        "account": account,
                        "account_id": account_id,
                        "source": name,
                        "error": text(detail) or "task did not succeed",
                    }
                )
                continue
            for item in dicts(payload.get("errors")):
                errors.append(
                    {
                        "org": org,
                        "account": account,
                        "account_id": account_id,
                        "source": text(
                            item.get("account_name") or item.get("service") or name
                        ),
                        "error": text(item.get("error")),
                    }
                )
            results.append(
                {
                    "org": org,
                    "account_id": account_id,
                    "account": account,
                    "region": region,
                    "task": name,
                    "result": payload,
                }
            )

    for target_result in target_results:
        org = text(target_result.get("target"))
        add(org, "", "", target_result.get("tasks"), None)
        for entity in dicts(target_result.get("entities")):
            add(
                org,
                text(entity.get("id")),
                text(entity.get("name")),
                entity.get("tasks"),
                entity.get("error"),
            )
    return results, errors


def write_report(
    *,
    run_dir: Path,
    output: str | None,
    default_name: str,
    page: str,
    payload: dict[str, object],
) -> Path:
    """Write the HTML page and a ``.json`` copy of ``payload`` next to it.

    Args:
        run_dir: The run directory; the default location is ``reports/`` in it.
        output: Optional explicit HTML path.
        default_name: HTML file name used when ``output`` is not given.
        page: HTML document text.
        payload: JSON-serializable report data.

    Returns:
        The HTML path.
    """
    path = Path(output) if output else run_dir / "reports" / default_name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(page, encoding="utf-8")
    path.with_suffix(".json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return path


def title_from(metadata: dict[str, object], default: str) -> str:
    """Return ``metadata['title']`` when it is a non-empty string, else ``default``."""
    value = metadata.get("title")
    return value.strip() if isinstance(value, str) and value.strip() else default


def int_option(metadata: dict[str, object], key: str, default: int) -> int:
    """Return a positive integer option from processor metadata.

    Raises:
        RuntimeError: If the value is present but not a positive integer.
    """
    value = metadata.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise RuntimeError(f"processor metadata.{key} must be a positive integer")
    return value


def json_for_script(payload: object) -> str:
    """Return JSON that is safe to embed inside a ``<script>`` element."""
    return (
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )


def render_report(
    *,
    title: str,
    subtitle: str,
    generated_at: str,
    cards: Sequence[Mapping[str, object]],
    columns: Sequence[Mapping[str, str]],
    rows: Sequence[Mapping[str, Any]],
    filters: Sequence[Mapping[str, str]] | None = None,
    facets: Sequence[Mapping[str, str]] | None = None,
    charts: Sequence[Mapping[str, object]] | None = None,
    errors: Sequence[Mapping[str, str]] | None = None,
) -> str:
    """Return a self-contained HTML report page in the WAF dashboard style.

    The page has a sticky filter sidebar, summary cards that recompute for the
    filtered rows, bar charts, a sortable table and CSV export.

    Args:
        title: Page heading.
        subtitle: One line shown under the heading.
        generated_at: ISO timestamp shown under the heading.
        cards: Summary cards, each ``{"label", "agg", "key", "tone", "filter",
            "decimals"}``. ``agg`` is ``count`` (rows), ``distinct`` (unique
            values of ``key``), ``sum`` (of ``key``) or ``true`` (rows whose
            ``key`` is true). ``tone`` (``bad`` or ``warn``) applies while the
            value is above zero. ``filter`` is a flag key; clicking the card
            toggles that checkbox filter.
        columns: Table columns, each ``{"key", "label"}`` plus an optional
            ``"kind": "num"`` (right-aligned, numeric sort).
        rows: One dict per row keyed by column key. Flag keys hold booleans;
            ``flagged`` marks a row for a red edge and for the red chart segment.
        filters: Checkbox filters, each ``{"key", "label"}``; a checked filter
            keeps only rows whose ``key`` is true.
        facets: Checkbox lists built from the distinct values of a row key,
            each ``{"key", "label"}``.
        charts: Bar charts, each ``{"title", "group", "value", "limit"}``.
            ``value`` is a numeric row key to sum, or omitted to count rows.
        errors: Collection errors shown in a collapsible section.

    Returns:
        The HTML document.
    """
    payload = {
        "columns": columns,
        "rows": rows,
        "filters": filters or [],
        "facets": facets or [],
        "charts": charts or [],
        "cards": cards,
        "errors": errors or [],
        "generated_at": generated_at,
    }
    return (
        _TEMPLATE.replace("__TITLE__", html.escape(title))
        .replace("__SUBTITLE__", html.escape(subtitle))
        .replace("__DATA__", json_for_script(payload))
    )


_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root {
  color-scheme: light;
  --color-fg:#1d232b; --color-fg-muted:#667085; --color-bg:#f6f7f9; --color-panel:#fff; --color-border-line:#d8dde5;
  --color-bad:#b42318; --color-warn:#b54708; --c-main:#3b82c4;
  --font-anthropic-sans: Inter, system-ui, -apple-system, "Segoe UI", Roboto, Arial, sans-serif;
  --font-anthropic-serif: Georgia, "Iowan Old Style", "Times New Roman", serif;
  --cds-font-size-title:1.75rem; --cds-font-size-heading:1.05rem; --cds-font-size-body:.875rem; --cds-font-size-caption:.75rem;
  --cds-font-weight-medium:600; --cds-gap-xs:4px; --cds-gap-sm:8px; --cds-gap-md:12px; --cds-gap-lg:20px;
  --cds-pad-md:12px; --cds-pad-lg:16px; --cds-radius:8px; --cds-ease-out:cubic-bezier(.2,.7,.2,1);
}
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) {
  color-scheme: dark; --color-fg:#e6e9ee; --color-fg-muted:#98a2b3; --color-bg:#12161c; --color-panel:#1b212a; --color-border-line:#2c3541;
  --color-bad:#f97066; --color-warn:#fdb022; --c-main:#6aa7e0; } }
:root[data-theme="dark"] {
  color-scheme: dark; --color-fg:#e6e9ee; --color-fg-muted:#98a2b3; --color-bg:#12161c; --color-panel:#1b212a; --color-border-line:#2c3541;
  --color-bad:#f97066; --color-warn:#fdb022; --c-main:#6aa7e0; }
* { box-sizing: border-box; }
body { margin: 0; background: var(--color-bg); color: var(--color-fg); font-family: var(--font-anthropic-sans); font-size: var(--cds-font-size-body); line-height: 1.45; }
.wa { display: grid; gap: var(--cds-gap-lg); max-width: 1600px; margin: 0 auto; padding: 22px max(16px, env(safe-area-inset-right, 0px)) 40px max(16px, env(safe-area-inset-left, 0px)); }
.top { display: flex; gap: 12px; align-items: flex-start; justify-content: space-between; flex-wrap: wrap; }
h1 { margin: 0; font-family: var(--font-anthropic-serif); font-weight: 400; font-size: var(--cds-font-size-title); letter-spacing: -0.01em; }
h2 { margin: 0 0 var(--cds-gap-xs); font-size: var(--cds-font-size-heading); font-weight: var(--cds-font-weight-medium); }
.takeaway { margin: var(--cds-gap-xs) 0 0; font-size: var(--cds-font-size-heading); line-height: 1.4; max-width: 70ch; }
.sub { margin: var(--cds-gap-xs) 0 0; color: var(--color-fg-muted); font-size: var(--cds-font-size-caption); }
button, input, select { font: inherit; }
.btn { padding: 7px 12px; cursor: pointer; color: var(--color-fg); background: var(--color-panel); border: 1px solid var(--color-border-line); border-radius: var(--cds-radius); }
.btn:hover { border-color: var(--color-fg-muted); }
.layout { display: grid; grid-template-columns: 15.5rem minmax(0, 1fr); gap: var(--cds-gap-lg); align-items: start; }
.main { display: grid; gap: var(--cds-gap-lg); min-width: 0; }
.filters { position: sticky; top: 12px; display: grid; gap: var(--cds-gap-md); padding: var(--cds-pad-md); border: 1px solid var(--color-border-line); border-radius: var(--cds-radius); background: var(--color-panel); max-height: calc(100vh - 2rem); overflow: auto; }
fieldset { border: 0; margin: 0; padding: 0; display: grid; gap: 2px; min-width: 0; }
legend { padding: 0; font-size: var(--cds-font-size-caption); letter-spacing: .06em; text-transform: uppercase; color: var(--color-fg-muted); display: flex; justify-content: space-between; align-items: center; width: 100%; margin-bottom: 2px; }
.lnk { all: unset; cursor: pointer; font-size: var(--cds-font-size-caption); letter-spacing: 0; text-transform: none; color: var(--color-fg-muted); text-decoration: underline dotted; }
.lnk:hover, .lnk:focus-visible { color: var(--color-fg); }
.opt { display: flex; align-items: center; gap: 8px; padding: 3px 2px; cursor: pointer; min-width: 0; }
.opt input { margin: 0; flex: none; width: 15px; height: 15px; }
.opt span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
input[type=search] { width: 100%; padding: 7px 9px; color: var(--color-fg); background: var(--color-bg); border: 1px solid var(--color-border-line); border-radius: var(--cds-radius); }
.opts-scroll { max-height: 11rem; overflow: auto; display: grid; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(8.5rem, 1fr)); gap: var(--cds-gap-sm); }
.card { all: unset; box-sizing: border-box; display: grid; gap: 2px; padding: var(--cds-pad-md); border: 1px solid var(--color-border-line); border-radius: var(--cds-radius); background: var(--color-panel); position: relative; overflow: hidden; }
.card::before { content: ""; position: absolute; left: 0; right: 0; bottom: 0; height: 3px; background: var(--color-border-line); }
.card[data-filter] { cursor: pointer; }
.card[data-filter]:hover { border-color: var(--color-fg-muted); }
.card:focus-visible { outline: 2px solid var(--color-fg); outline-offset: 2px; }
.card.on { border-color: var(--color-fg); box-shadow: inset 0 0 0 1px var(--color-fg); }
.card .k { font-size: var(--cds-font-size-caption); color: var(--color-fg-muted); letter-spacing: .04em; text-transform: uppercase; }
.card .v { font-family: var(--font-anthropic-serif); font-weight: 400; font-size: 2rem; line-height: 1.1; font-variant-numeric: tabular-nums; }
.card.bad { background: color-mix(in srgb, var(--color-bad) 9%, var(--color-panel)); border-color: color-mix(in srgb, var(--color-bad) 45%, var(--color-border-line)); }
.card.bad .v { color: var(--color-bad); } .card.bad::before { background: var(--color-bad); }
.card.warn .v { color: var(--color-warn); } .card.warn::before { background: var(--color-warn); }
.panel { padding: var(--cds-pad-lg); border: 1px solid var(--color-border-line); border-radius: var(--cds-radius); background: var(--color-panel); min-width: 0; }
.charts { display: grid; grid-template-columns: repeat(auto-fit, minmax(22rem, 1fr)); gap: var(--cds-gap-lg); }
.bars { position: relative; display: grid; gap: 6px; min-height: 2rem; }
.brow { display: grid; grid-template-columns: minmax(5rem, 9.5rem) minmax(0, 1fr) minmax(4rem, 7rem); gap: 10px; align-items: center; height: 24px; }
.blabel { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.track { display: flex; height: 18px; border-radius: 3px; overflow: hidden; background: color-mix(in srgb, var(--color-border-line) 55%, transparent); }
.seg { display: block; height: 100%; width: 0; flex: none; }
.seg-main { background: var(--c-main); } .seg-bad { background: var(--color-bad); }
.bnum { font-size: var(--cds-font-size-caption); color: var(--color-fg-muted); font-variant-numeric: tabular-nums; text-align: right; white-space: nowrap; }
.bnum b { color: var(--color-fg); font-weight: var(--cds-font-weight-medium); }
@media (prefers-reduced-motion: no-preference) { .seg { transition: width .6s var(--cds-ease-out); } }
.tablewrap { overflow: auto; max-height: 30rem; border: 1px solid var(--color-border-line); border-radius: var(--cds-radius); }
table.res { border-collapse: collapse; width: 100%; font-size: var(--cds-font-size-caption); }
table.res th { position: sticky; top: 0; z-index: 1; text-align: left; padding: 7px 10px; background: var(--color-panel); color: var(--color-fg-muted); font-weight: var(--cds-font-weight-medium); letter-spacing: .04em; text-transform: uppercase; border-bottom: 1px solid var(--color-border-line); white-space: nowrap; cursor: pointer; user-select: none; }
table.res th[aria-sort=ascending]::after { content: " \25B2"; } table.res th[aria-sort=descending]::after { content: " \25BC"; }
table.res td { padding: 6px 10px; border-bottom: 1px solid var(--color-border-line); vertical-align: top; max-width: 26rem; overflow-wrap: anywhere; }
table.res .num { text-align: right; font-variant-numeric: tabular-nums; }
table.res tr.flag td:first-child { box-shadow: inset 3px 0 var(--color-bad); }
.note { margin: var(--cds-gap-xs) 0 0; font-size: var(--cds-font-size-caption); color: var(--color-fg-muted); }
details.panel summary { cursor: pointer; font-weight: var(--cds-font-weight-medium); }
@media (max-width: 860px) {
  .layout { grid-template-columns: minmax(0, 1fr); }
  .filters { position: static; max-height: none; }
  .brow { grid-template-columns: minmax(4.5rem, 7rem) minmax(0, 1fr); row-gap: 2px; height: auto; }
  .brow .bnum { grid-column: 1 / -1; text-align: left; }
}
</style>
</head>
<body>
<div class="wa">
  <header class="top">
    <div>
      <h1>__TITLE__</h1>
      <p class="takeaway">__SUBTITLE__</p>
      <p class="sub" id="generated"></p>
    </div>
    <div style="display:flex; gap:8px;">
      <button type="button" class="btn" id="export">Export CSV</button>
      <button type="button" class="btn" id="theme" aria-label="Toggle light and dark mode">Theme</button>
    </div>
  </header>
  <div class="layout">
    <aside class="filters" aria-label="Filters" id="sidebar">
      <input type="search" id="q" placeholder="Search" aria-label="Search rows">
    </aside>
    <div class="main">
      <section class="cards" id="cards" aria-label="Summary"></section>
      <section class="charts" id="charts"></section>
      <section class="panel">
        <h2>Details</h2>
        <p class="note" id="count"></p>
        <div class="tablewrap"><table class="res"><thead><tr id="head"></tr></thead><tbody id="body"></tbody></table></div>
      </section>
      <details class="panel" id="errors" hidden><summary id="error-title"></summary>
        <div class="tablewrap" style="margin-top:8px"><table class="res"><thead><tr><th>Org</th><th>Account</th><th>Source</th><th>Error</th></tr></thead><tbody id="error-body"></tbody></table></div>
      </details>
    </div>
  </div>
</div>
<script id="report-data" type="application/json">__DATA__</script>
<script>
const DATA = JSON.parse(document.getElementById("report-data").textContent);
const $ = id => document.getElementById(id);
const LIMIT = 500;
const state = { query: "", flags: new Set(), facets: {}, sort: null, dir: 1 };
const el = (tag, value, cls) => { const element = document.createElement(tag); if (value !== undefined) element.textContent = value ?? ""; if (cls) element.className = cls; return element; };
const fmt = (number, decimals = 0) => Number(number).toLocaleString(undefined, { minimumFractionDigits: decimals, maximumFractionDigits: decimals });
$("generated").textContent = "Generated " + new Date(DATA.generated_at).toLocaleString();

// ---- sidebar: filters and facets
const sidebar = $("sidebar");
if (DATA.filters.length) {
  const fs = el("fieldset"); fs.append(el("legend", "Show only"));
  for (const filterSpec of DATA.filters) {
    const label = el("label", undefined, "opt"), box = el("input"); box.type = "checkbox"; box.dataset.flag = filterSpec.key;
    box.addEventListener("change", () => { box.checked ? state.flags.add(filterSpec.key) : state.flags.delete(filterSpec.key); render(); });
    label.append(box, el("span", filterSpec.label)); label.title = filterSpec.label; fs.append(label);
  }
  sidebar.append(fs);
}
for (const facet of DATA.facets) {
  const values = [...new Set(DATA.rows.map(row => String(row[facet.key] ?? "")))].filter(Boolean).sort((left, right) => left.localeCompare(right));
  state.facets[facet.key] = new Set(values);
  const fs = el("fieldset"), legend = el("legend"), links = el("span");
  legend.append(el("span", facet.label), links);
  const all = el("button", "all", "lnk"), none = el("button", "none", "lnk");
  all.type = none.type = "button";
  links.append(all, document.createTextNode(" · "), none);
  const list = el("div", undefined, "opts-scroll"), boxes = [];
  for (const value of values) {
    const label = el("label", undefined, "opt"), box = el("input"); box.type = "checkbox"; box.checked = true; box.value = value;
    box.addEventListener("change", () => { box.checked ? state.facets[facet.key].add(value) : state.facets[facet.key].delete(value); render(); });
    boxes.push(box); label.append(box, el("span", value)); label.title = value; list.append(label);
  }
  const setAll = on => { boxes.forEach(checkbox => { checkbox.checked = on; }); state.facets[facet.key] = new Set(on ? values : []); render(); };
  all.addEventListener("click", () => setAll(true)); none.addEventListener("click", () => setAll(false));
  fs.append(legend, list); sidebar.append(fs);
}

// ---- table header
for (const col of DATA.columns) {
  const th = el("th", col.label, col.kind === "num" ? "num" : ""); th.tabIndex = 0; th.dataset.key = col.key;
  const sort = () => { state.dir = state.sort === col.key ? -state.dir : 1; state.sort = col.key; render(); };
  th.addEventListener("click", sort); th.addEventListener("keydown", event => { if (event.key === "Enter") sort(); });
  $("head").append(th);
}

// ---- data
const HAY = DATA.rows.map(row => DATA.columns.map(column => String(row[column.key] ?? "")).join(" ").toLowerCase());
function view() {
  const query = state.query.trim().toLowerCase();
  const out = DATA.rows.filter((row, rowIndex) =>
    (!query || HAY[rowIndex].includes(query)) &&
    [...state.flags].every(flag => row[flag] === true) &&
    DATA.facets.every(facet => state.facets[facet.key].has(String(row[facet.key] ?? ""))));
  if (state.sort) {
    const col = DATA.columns.find(column => column.key === state.sort), num = col.kind === "num";
    out.sort((left, right) => state.dir * (num ? (Number(left[col.key]) || 0) - (Number(right[col.key]) || 0)
      : String(left[col.key] ?? "").localeCompare(String(right[col.key] ?? ""), undefined, { numeric: true })));
  }
  return out;
}
function aggregate(card, rows) {
  switch (card.agg) {
    case "distinct": return new Set(rows.map(row => row[card.key])).size;
    case "sum": return rows.reduce((total, row) => total + (Number(row[card.key]) || 0), 0);
    case "true": return rows.filter(row => row[card.key] === true).length;
    default: return rows.length;
  }
}
const cardEls = DATA.cards.map(card => {
  const cardElement = el(card.filter ? "button" : "div", undefined, "card");
  if (card.filter) { cardElement.type = "button"; cardElement.dataset.filter = card.filter; cardElement.addEventListener("click", () => {
    const box = sidebar.querySelector('[data-flag="' + card.filter + '"]'); if (box) { box.checked = !box.checked; box.dispatchEvent(new Event("change")); } }); }
  const valueElement = el("div", "", "v"); cardElement.append(el("div", card.label, "k"), valueElement); $("cards").append(cardElement); return { card, cardElement, valueElement };
});

// ---- charts
function makeChart(spec) {
  const panel = el("section", undefined, "panel"), bars = el("div", undefined, "bars");
  panel.append(el("h2", spec.title), bars); $("charts").append(panel);
  return rows => {
    const groups = new Map();
    for (const row of rows) {
      const groupKey = String(row[spec.group] ?? "") || "(none)", weight = spec.value ? (Number(row[spec.value]) || 0) : 1;
      const group = groups.get(groupKey) || { total: 0, bad: 0 }; group.total += weight; if (row.flagged === true) group.bad += weight; groups.set(groupKey, group);
    }
    const data = [...groups].sort((left, right) => right[1].total - left[1].total).slice(0, spec.limit || 12);
    const max = Math.max(1e-9, ...data.map(([, group]) => group.total));
    bars.replaceChildren();
    if (!data.length) { bars.append(el("p", "Nothing matches the current filters.", "note")); return; }
    for (const [name, group] of data) {
      const row = el("div", undefined, "brow"), track = el("div", undefined, "track");
      const main = el("i", undefined, "seg seg-main"), bad = el("i", undefined, "seg seg-bad");
      main.style.width = (100 * (group.total - group.bad) / max) + "%"; bad.style.width = (100 * group.bad / max) + "%";
      track.append(main, bad);
      const num = el("span", undefined, "bnum"), right = el("b", fmt(group.total, spec.value ? 2 : 0));
      num.append(right); if (group.bad) num.append(document.createTextNode(" · " + fmt(group.bad, spec.value ? 2 : 0) + " flagged"));
      const label = el("span", name, "blabel"); label.title = name;
      row.append(label, track, num); bars.append(row);
    }
  };
}
const drawCharts = DATA.charts.map(makeChart);

// ---- render
function render() {
  const rows = view();
  for (const { card, cardElement, valueElement } of cardEls) {
    const value = aggregate(card, rows);
    valueElement.textContent = fmt(value, card.decimals || 0);
    cardElement.classList.toggle("bad", card.tone === "bad" && value > 0); cardElement.classList.toggle("warn", card.tone === "warn" && value > 0);
    cardElement.classList.toggle("on", !!card.filter && state.flags.has(card.filter));
  }
  drawCharts.forEach(draw => draw(rows));
  for (const th of $("head").children) th.setAttribute("aria-sort", th.dataset.key === state.sort ? (state.dir > 0 ? "ascending" : "descending") : "none");
  const body = $("body"); body.replaceChildren();
  for (const row of rows.slice(0, LIMIT)) {
    const tr = document.createElement("tr"); if (row.flagged === true) tr.className = "flag";
    for (const column of DATA.columns) tr.append(el("td", row[column.key], column.kind === "num" ? "num" : ""));
    body.append(tr);
  }
  if (!rows.length) { const tr = document.createElement("tr"), td = el("td", "Nothing matches the current filters."); td.colSpan = DATA.columns.length; tr.append(td); body.append(tr); }
  $("count").textContent = fmt(rows.length) + " of " + fmt(DATA.rows.length) + " rows" + (rows.length > LIMIT ? " (first " + LIMIT + " shown; export for all)" : "");
}
const csvCell = value => { const text = String(value ?? ""); return /[",\n\r]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text; };
$("export").addEventListener("click", () => {
  const lines = [DATA.columns.map(column => csvCell(column.label)).join(",")];
  for (const row of view()) lines.push(DATA.columns.map(column => csvCell(row[column.key])).join(","));
  const downloadLink = document.createElement("a"); downloadLink.href = URL.createObjectURL(new Blob([lines.join("\r\n")], { type: "text/csv" }));
  downloadLink.download = document.title.toLowerCase().replace(/[^a-z0-9]+/g, "-") + ".csv"; downloadLink.click(); URL.revokeObjectURL(downloadLink.href);
});
let timer; $("q").addEventListener("input", event => { clearTimeout(timer); const value = event.target.value; timer = setTimeout(() => { state.query = value; render(); }, 150); });
$("theme").addEventListener("click", () => {
  const root = document.documentElement, dark = matchMedia("(prefers-color-scheme: dark)").matches;
  const now = root.dataset.theme || (dark ? "dark" : "light"); root.dataset.theme = now === "dark" ? "light" : "dark";
});
if (DATA.errors.length) {
  $("errors").hidden = false; $("error-title").textContent = DATA.errors.length + " collection error" + (DATA.errors.length === 1 ? "" : "s");
  for (const error of DATA.errors) { const tr = document.createElement("tr");
    [error.org, error.account ? error.account + (error.account_id ? " (" + error.account_id + ")" : "") : error.account_id, error.source, error.error].forEach(value => tr.append(el("td", value))); $("error-body").append(tr); }
}
render();
</script>
</body>
</html>
"""
