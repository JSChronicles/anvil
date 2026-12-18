from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from anvil.processor_loader import ProcessorRunContext


DEFAULT_TITLE = "AWS Inactive Accounts Report"
DEFAULT_OUTPUT = "inactive-account-status-report.html"
REPORT_RECORD_TYPE = "inactive_account_report"

NEUTRAL_SCORE = 50
SCORE_KEYS = ("cost_score", "activity_score", "iam_usage_score", "resource_score")
STATUS_ORDER = ("ACTIVE", "POSSIBLY_INACTIVE", "LIKELY_INACTIVE")
STATUS_DESCRIPTIONS = {
    "ACTIVE": "Enough cost, resource, and usage signal to be considered in use.",
    "POSSIBLY_INACTIVE": (
        "Some signals suggest low use. Review purpose and confirm with owners "
        "before taking action."
    ),
    "LIKELY_INACTIVE": (
        "Strong inactivity signals. Candidate for review and possible quarantine."
    ),
}


def run(
    *, context: ProcessorRunContext, output: str | None, metadata: dict[str, object]
) -> dict[str, object]:
    """Write a self-contained HTML report of AWS inactive-account findings.

    The processor reads the `inactive_account_report` task result from each
    completed target and renders status summary cards, a score legend, and a
    filterable, sortable account table with expandable per-account details.

    Metadata:
        title: Optional report title. Defaults to `AWS Inactive Accounts Report`.

    Args:
        context: Completed run context provided by the Anvil processor runner.
        output: Optional output path. Defaults to
            `reports/inactive-account-status-report.html` under the run directory.
        metadata: Processor metadata containing optional report settings.

    Returns:
        A payload containing the written output path, rendered account count, and
        per-status counts.

    Raises:
        RuntimeError: If no `inactive_account_report` task result is found.
    """
    title = _metadata_string(metadata=metadata, key="title", default=DEFAULT_TITLE)
    rows, generated_at = _load_rows(context=context)
    output_path = Path(output) if output is not None else _default_output_path(context)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        _build_html(title=title, rows=rows, generated_at=generated_at), encoding="utf-8"
    )

    return {
        "output": str(output_path),
        "account_count": len(rows),
        "status_counts": _status_counts(rows),
    }


def _metadata_string(*, metadata: dict[str, object], key: str, default: str) -> str:
    value = metadata.get(key, default)
    if isinstance(value, str) and value.strip():
        return value.strip()

    return default


def _default_output_path(context: ProcessorRunContext) -> Path:
    return context.run_dir / "reports" / DEFAULT_OUTPUT


def _load_rows(*, context: ProcessorRunContext) -> tuple[list[dict[str, object]], str]:
    rows: list[dict[str, object]] = []
    generated_at = ""
    found_report = False

    for target_result in context.target_results:
        target_name = _string(target_result.get("target"))
        if context.target_name is not None and target_name != context.target_name:
            continue

        for report in _report_results(target_result=target_result):
            found_report = True
            generated_at = generated_at or _string(target_result.get("generated_at"))
            accounts = report.get("accounts", [])
            if not isinstance(accounts, list):
                continue
            for account in accounts:
                if isinstance(account, dict):
                    rows.append(_row(target=target_name, account=account))

    if not found_report:
        raise RuntimeError(
            "inactive_account_html_report requires an "
            f"'{REPORT_RECORD_TYPE}' task result in the target results"
        )

    return rows, generated_at


def _report_results(*, target_result: dict[str, object]) -> list[dict[str, object]]:
    tasks = target_result.get("tasks", [])
    if not isinstance(tasks, list):
        return []

    reports: list[dict[str, object]] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        result = task.get("result")
        if isinstance(result, dict) and result.get("record_type") == REPORT_RECORD_TYPE:
            reports.append(result)

    return reports


def _row(*, target: str, account: dict[str, object]) -> dict[str, object]:
    scores = _mapping(account.get("scores"))
    signals = _mapping(account.get("signals"))
    cost = _mapping(signals.get("cost"))
    resources = _mapping(signals.get("resources"))
    ownership = _mapping(account.get("ownership_context"))
    resource_ownership = _mapping(ownership.get("resource_ownership"))
    account_tags = _mapping(ownership.get("account_tags"))
    account_owner_tags = _mapping(ownership.get("account_ownership_tags"))
    owner_counts = _mapping(resource_ownership.get("owner_counts"))
    contact = _mapping(ownership.get("operations_contact"))
    warnings = account.get("warnings", [])

    return {
        "target": target,
        "id": _string(account.get("account_id")),
        "name": _string(account.get("account_name")),
        "status": _string(account.get("status")),
        "score": _number(account.get("final_score")),
        "scores": {key: _number(scores.get(key)) for key in SCORE_KEYS},
        "avg_cost": _number(cost.get("avg_monthly_cost_3m")),
        "trend": _string(cost.get("cost_trend")),
        "resources": _number(resources.get("resource_count")),
        "env": _string(account_tags.get("Environment")),
        "operations_contact": _contact_label(contact),
        "account_owner": _string(account_owner_tags.get("Owner")),
        "resource_owners": sorted(str(owner) for owner in owner_counts),
        "recommendation": _string(account.get("recommendation")),
        "warnings": (
            [str(warning) for warning in warnings] if isinstance(warnings, list) else []
        ),
    }


def _contact_label(contact: dict[str, object]) -> str:
    """Format an Operations alternate contact as 'Name <email>'."""
    name = _string(contact.get("name"))
    email = _string(contact.get("email"))
    return " ".join(part for part in (name, f"<{email}>" if email else "") if part)


def _mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _number(value: object) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return value


def _status_counts(rows: list[dict[str, object]]) -> dict[str, int]:
    counts = {status: 0 for status in STATUS_ORDER}
    for row in rows:
        status = str(row["status"])
        counts[status] = counts.get(status, 0) + 1

    return counts


def _score_bands(rows: list[dict[str, object]]) -> dict[str, str]:
    """Return the observed final-score range for each status in this run."""
    scores_by_status: dict[str, list[float]] = {}
    for row in rows:
        scores_by_status.setdefault(str(row["status"]), []).append(
            _number(row["score"])
        )

    return {
        status: f"{min(scores)}-{max(scores)}"
        for status, scores in scores_by_status.items()
    }


def _neutral_signal_note(rows: list[dict[str, object]]) -> str:
    """Explain activity/IAM scores when no account has real telemetry for them."""
    if not rows:
        return ""

    neutral = all(
        isinstance(row["scores"], dict)
        and row["scores"].get("activity_score") == NEUTRAL_SCORE
        and row["scores"].get("iam_usage_score") == NEUTRAL_SCORE
        for row in rows
    )
    if not neutral:
        return ""

    return (
        "Activity and IAM usage scores are neutral "
        f"({NEUTRAL_SCORE}) for every account, so no CloudTrail-based signal "
        "contributed. Statuses reflect cost and resource signals only."
    )


def _json_for_script(payload: object) -> str:
    return (
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )


def _build_html(*, title: str, rows: list[dict[str, object]], generated_at: str) -> str:
    bands = _score_bands(rows)
    payload = {
        "rows": rows,
        "generated_at": generated_at,
        "rendered_at": datetime.now(timezone.utc).isoformat(),
        "statuses": [
            {
                "status": status,
                "description": STATUS_DESCRIPTIONS[status],
                "band": bands.get(status, ""),
            }
            for status in STATUS_ORDER
        ],
        "note": _neutral_signal_note(rows),
        "multi_target": len({row["target"] for row in rows}) > 1,
    }

    head, tail = _HTML_TEMPLATE.split("__DATA__", 1)
    escaped = html.escape(title)
    return (
        head.replace("__TITLE__", escaped)
        + _json_for_script(payload)
        + tail.replace("__TITLE__", escaped)
    )


_HTML_TEMPLATE = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
