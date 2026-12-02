from __future__ import annotations

import html
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from anvil.processor_loader import ProcessorRunContext


DEFAULT_TITLE = "AWS Non-Organization CloudTrail Report"
DEFAULT_OUTPUT = "non-org-cloudtrail-report.html"
TASK_NAME = "list_non_org_cloudtrail"


def run(
    *, context: ProcessorRunContext, output: str | None, metadata: dict[str, object]
) -> dict[str, object]:
    """Write a self-contained HTML report of non-organization CloudTrail trails.

    The processor reads the ``list_non_org_cloudtrail`` task result for every
    account and region in the completed target, then renders one row per trail
    with the account name, account ID, region, trail name, and estimated
    monthly cost, grouped by account. Each account shows a subtotal, and the
    report ends with a grand total. Cost is the per-trail estimate produced by
    the task (the account and region CloudTrail cost split across that
    region's non-org trails), so each total is a sum of listed trail estimates.

    Metadata:
        title: Optional report title. Defaults to
            ``AWS Non-Organization CloudTrail Report``.

    Args:
        context: Completed run context provided by the Anvil processor runner.
        output: Optional output path. Defaults to
            ``reports/non-org-cloudtrail-report.html`` under the run directory.
        metadata: Processor metadata containing optional report settings.

    Returns:
        A payload with the written output path, ``trail_count``,
        ``account_count``, ``total_monthly_cost_usd``, ``cost_month``, and
        ``trails_without_cost``.

    Raises:
        RuntimeError: If no ``list_non_org_cloudtrail`` task result is found.
    """
    title = _metadata_string(metadata=metadata, key="title", default=DEFAULT_TITLE)
    rows, cost_month, generated_at, failed_tasks, found = _load_rows(context=context)
    if not found:
        raise RuntimeError(
            f"non_org_cloudtrail_html_report requires '{TASK_NAME}' task results "
            "in the target results"
        )

    summary = _summary(rows=rows, cost_month=cost_month, failed_tasks=failed_tasks)
    output_path = Path(output) if output is not None else _default_output_path(context)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        _build_html(
            title=title, rows=rows, summary=summary, generated_at=generated_at
        ),
        encoding="utf-8",
    )

    return {
        "output": str(output_path),
        "trail_count": summary["trail_count"],
        "account_count": summary["account_count"],
        "total_monthly_cost_usd": summary["total_monthly_cost_usd"],
        "cost_month": cost_month,
        "trails_without_cost": summary["trails_without_cost"],
    }


def _metadata_string(*, metadata: dict[str, object], key: str, default: str) -> str:
    value = metadata.get(key, default)
    if isinstance(value, str) and value.strip():
        return value.strip()

    return default


def _default_output_path(context: ProcessorRunContext) -> Path:
    return context.run_dir / "reports" / DEFAULT_OUTPUT


def _load_rows(
    *, context: ProcessorRunContext
) -> tuple[list[dict[str, object]], str, str, int, bool]:
    """Flatten task results into trail rows.

    Returns:
        Tuple of rows, cost month, generated timestamp, count of failed task
        runs, and whether any matching task result was found.
    """
    rows: list[dict[str, object]] = []
    cost_month = ""
    generated_at = ""
    failed_tasks = 0
    found = False

    for target_result in context.target_results:
        target_name = _string(target_result.get("target"))
        if context.target_name is not None and target_name != context.target_name:
            continue
        generated_at = generated_at or _string(target_result.get("generated_at"))

        entities = target_result.get("entities", [])
        if not isinstance(entities, list):
            continue
        for entity in entities:
            if not isinstance(entity, dict):
                continue
            tasks = entity.get("tasks", [])
            if not isinstance(tasks, list):
                continue
            for task in tasks:
                if not isinstance(task, dict) or task.get("task_name") != TASK_NAME:
                    continue
                found = True
                result = task.get("result")
                if task.get("status") != "success" or not isinstance(result, dict):
                    failed_tasks += 1
                    continue
                cost_month = cost_month or _string(result.get("cost_month"))
                cost_error = _string(result.get("cost_error"))
                for trail in _trails(result):
                    rows.append(
                        {
                            "target": target_name,
                            "account_name": _string(entity.get("name")),
                            "account_id": _string(entity.get("id")),
                            "region": _string(trail.get("home_region"))
                            or _string(task.get("region")),
                            "trail_name": _string(trail.get("trail_name")),
                            "trail_arn": _string(trail.get("trail_arn")),
                            "is_multi_region": bool(trail.get("is_multi_region")),
                            "cost": _cost(trail.get("estimated_monthly_cost_usd")),
                            "cost_error": cost_error,
                        }
                    )

    return rows, cost_month, generated_at, failed_tasks, found


def _trails(result: dict[str, object]) -> list[dict[str, object]]:
    trails = result.get("trails", [])
    if not isinstance(trails, list):
        return []

    return [trail for trail in trails if isinstance(trail, dict)]


def _summary(
    *, rows: list[dict[str, object]], cost_month: str, failed_tasks: int
) -> dict[str, object]:
    costs = [row["cost"] for row in rows if isinstance(row["cost"], (int, float))]
    return {
        "trail_count": len(rows),
        "account_count": len({row["account_id"] for row in rows}),
        "total_monthly_cost_usd": round(sum(costs), 2),
        "trails_without_cost": len(rows) - len(costs),
        "cost_month": cost_month,
        "failed_tasks": failed_tasks,
    }


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _cost(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _json_for_script(payload: object) -> str:
    return (
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )


def _build_html(
    *,
    title: str,
    rows: list[dict[str, object]],
    summary: dict[str, object],
    generated_at: str,
) -> str:
    payload = {
        "rows": rows,
        "summary": summary,
        "generated_at": generated_at,
        "rendered_at": datetime.now(UTC).isoformat(),
        "multi_target": len({row["target"] for row in rows}) > 1,
    }

    return _HTML_TEMPLATE.replace("__TITLE__", html.escape(title)).replace(
        "__DATA__", _json_for_script(payload)
    )


_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root {
  color-scheme: light dark;
  --bg: #f6f7f9; --panel: #ffffff; --text: #1d232b; --muted: #667085;
  --border: #d8dde5; --accent: #255e9c; --warn: #915c00; --warn-bg: #fff4df;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #12161c; --panel: #1b212a; --text: #e6e9ee; --muted: #98a2b3;
    --border: #2c3541; --accent: #6ea8e6; --warn: #f0b44c; --warn-bg: #37290f;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text);
  font: 14px/1.45 Arial, Helvetica, sans-serif; }
header { background: #202a37; color: #fff; padding: 22px 28px; }
h1 { margin: 0 0 6px; font-size: 24px; }
header p { margin: 0; color: #d3dae5; }
main { padding: 22px 28px 36px; max-width: 1500px; margin: auto; }
.cards { display: grid; gap: 14px; margin-bottom: 14px;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); }
.card { background: var(--panel); border: 1px solid var(--border);
  border-left: 5px solid var(--accent); border-radius: 6px; padding: 14px 16px; }
.card .label { font-size: 12px; text-transform: uppercase; color: var(--muted); }
.card .value { font-size: 34px; font-weight: 700; line-height: 1.1; }
.card .desc { font-size: 12px; color: var(--muted); margin-top: 6px; }
.note { background: var(--warn-bg); color: var(--warn); border: 1px solid var(--warn);
  border-radius: 6px; padding: 10px 14px; margin-bottom: 14px; font-size: 13px; }
.note[hidden] { display: none; }
.info { background: var(--panel); border: 1px solid var(--border); border-radius: 6px;
  padding: 10px 14px; margin-bottom: 14px; color: var(--muted); font-size: 13px; }
.bar { display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
input, select { background: var(--panel); color: var(--text);
  border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px; font: inherit; }
input { flex: 1; min-width: 220px; }
.count { color: var(--muted); margin: 8px 2px; font-size: 13px; }
.table-wrap { background: var(--panel); border: 1px solid var(--border);
  border-radius: 6px; overflow: auto; max-height: 70vh; }
table { border-collapse: collapse; width: 100%; }
th, td { padding: 8px 10px; border-bottom: 1px solid var(--border);
  text-align: left; white-space: nowrap; }
th { position: sticky; top: 0; background: var(--panel); cursor: pointer;
  font-size: 12px; text-transform: uppercase; color: var(--muted); user-select: none; }
tfoot td { position: sticky; bottom: 0; background: var(--panel); font-weight: 700;
  border-top: 2px solid var(--border); border-bottom: 0; }
.num { text-align: right; }
tr.account td { background: var(--bg); font-weight: 700; border-top: 2px solid var(--border); }
td.indent { padding-left: 28px; }
.na { color: var(--muted); }
</style>
</head>
<body>
<header><h1>__TITLE__</h1><p id="subtitle"></p></header>
<main>
<div class="cards" id="cards"></div>
<div class="note" id="note" hidden></div>
<div class="info">Cost is an <b>estimate</b>: Cost Explorer reports CloudTrail cost per account,
region and usage type, not per trail. The task splits each region's cost evenly across that
region's non-organization trails, so the total below equals the account/region CloudTrail cost
for trails found. Organization trails are excluded.</div>
<div class="bar">
  <input id="search" type="search" placeholder="Search account, account ID, trail, region">
  <select id="region-filter" aria-label="Region"></select>
  <select id="target-filter" aria-label="Target" hidden></select>
  <select id="sort" aria-label="Sort accounts">
    <option value="cost">Accounts by cost (high to low)</option>
    <option value="name">Accounts by name</option>
  </select>
</div>
<div class="count" id="count"></div>
<div class="table-wrap"><table>
  <thead><tr id="head"></tr></thead><tbody id="body"></tbody><tfoot id="foot"></tfoot>
</table></div>
</main>
<script id="report-data" type="application/json">__DATA__</script>
<script>
const DATA = JSON.parse(document.getElementById("report-data").textContent);
const ROWS = DATA.rows, SUMMARY = DATA.summary;
const COLUMNS = [
  ["trail_name", "Trail"], ["region", "Region"], ["multi", "Multi-region"],
  ["cost", "Est. $/month", true]
];
ROWS.forEach(row => { row.multi = row.is_multi_region ? "yes" : "no"; });

const el = id => document.getElementById(id);
const esc = text => String(text).replace(/[&<>"']/g,
  character => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[character]));
const money = value => "$" + Number(value).toLocaleString(undefined,
  {minimumFractionDigits: 2, maximumFractionDigits: 2});

let regionFilter = "", targetFilter = "";

const generated = DATA.generated_at ? new Date(DATA.generated_at).toLocaleString() : "";
const month = SUMMARY.cost_month ? " · cost month " + SUMMARY.cost_month : "";
el("subtitle").textContent = SUMMARY.trail_count + " trails" + month +
  (generated ? " · generated " + generated : "");

el("cards").innerHTML = [
  ["Total monthly cost", money(SUMMARY.total_monthly_cost_usd),
    "Sum of estimated trail costs" + (SUMMARY.cost_month ? " for " + SUMMARY.cost_month : "")],
  ["Non-org trails", SUMMARY.trail_count, "Across all listed accounts and regions"],
  ["Accounts with trails", SUMMARY.account_count, "Accounts with at least one non-org trail"]
].map(card => `<div class="card"><div class="label">${esc(card[0])}</div>
  <div class="value">${esc(card[1])}</div><div class="desc">${esc(card[2])}</div></div>`).join("");

const warnings = [];
if (SUMMARY.trails_without_cost) warnings.push(SUMMARY.trails_without_cost +
  " trail(s) have no cost (Cost Explorer unavailable or disabled) and are not in the total.");
if (SUMMARY.failed_tasks) warnings.push(SUMMARY.failed_tasks +
  " account/region task run(s) failed or were skipped, so their trails are missing.");
if (warnings.length) { el("note").innerHTML = warnings.map(esc).join("<br>"); el("note").hidden = false; }

const regions = [...new Set(ROWS.map(row => row.region))].sort();
el("region-filter").innerHTML = '<option value="">All regions</option>' +
  regions.map(region => `<option value="${esc(region)}">${esc(region)}</option>`).join("");
if (DATA.multi_target) {
  const targets = [...new Set(ROWS.map(row => row.target))].sort();
  el("target-filter").innerHTML = '<option value="">All targets</option>' +
    targets.map(target => `<option value="${esc(target)}">${esc(target)}</option>`).join("");
  el("target-filter").hidden = false;
}
el("head").innerHTML = COLUMNS.map(
  column => `<th class="${column[2] ? "num" : ""}">${column[1]}</th>`).join("");

function cell(row, key) {
  if (key === "cost") return row.cost === null ? '<span class="na">n/a</span>' : money(row.cost);
  return esc(row[key]);
}

// One group per account (within a target); cost sums the account's listed trails.
function groupByAccount(rows) {
  const groups = new Map();
  rows.forEach(row => {
    const key = row.target + "|" + row.account_id;
    if (!groups.has(key)) groups.set(key, {
      target: row.target, name: row.account_name, id: row.account_id, rows: [], total: 0});
    const group = groups.get(key);
    group.rows.push(row);
    group.total += row.cost || 0;
  });
  return [...groups.values()];
}

function render() {
  const query = el("search").value.toLowerCase();
  const rows = ROWS.filter(row =>
    (!regionFilter || row.region === regionFilter) &&
    (!targetFilter || row.target === targetFilter) &&
    (!query || [row.account_name, row.account_id, row.trail_name, row.region]
      .join(" ").toLowerCase().includes(query)));
  const groups = groupByAccount(rows);
  groups.forEach(group => group.rows.sort((left, right) =>
    (right.cost || 0) - (left.cost || 0) || left.trail_name.localeCompare(right.trail_name)));
  groups.sort(el("sort").value === "name"
    ? (left, right) => left.name.localeCompare(right.name)
    : (left, right) => right.total - left.total || left.name.localeCompare(right.name));

  const total = groups.reduce((sum, group) => sum + group.total, 0);
  el("count").textContent = rows.length + " of " + ROWS.length + " trails in " +
    groups.length + " accounts";
  el("body").innerHTML = groups.map(group => {
    const label = esc(group.name || "(unnamed)") + " <span class=\\"na\\">" + esc(group.id) +
      (DATA.multi_target ? " · " + esc(group.target) : "") + "</span>";
    return `<tr class="account"><td colspan="${COLUMNS.length - 1}">${label} ·
        ${group.rows.length} trail${group.rows.length === 1 ? "" : "s"}</td>
      <td class="num">${money(group.total)}</td></tr>` +
      group.rows.map(row => "<tr>" + COLUMNS.map((column, index) =>
        `<td class="${column[2] ? "num" : ""}${index === 0 ? " indent" : ""}">${cell(row, column[0])}</td>`
      ).join("") + "</tr>").join("");
  }).join("");
  el("foot").innerHTML = `<tr><td colspan="${COLUMNS.length - 1}">Total per month, all accounts shown</td>
    <td class="num">${money(total)}</td></tr>`;
}

el("region-filter").addEventListener("change", event => { regionFilter = event.target.value; render(); });
el("target-filter").addEventListener("change", event => { targetFilter = event.target.value; render(); });
el("sort").addEventListener("change", render);
el("search").addEventListener("input", render);
render();
</script>
</body>
</html>
"""
