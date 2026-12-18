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
        _build_html(title=title, rows=rows, summary=summary, generated_at=generated_at),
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

    head, tail = _HTML_TEMPLATE.split("__DATA__", 1)
    escaped = html.escape(title)
    return (
        head.replace("__TITLE__", escaped)
        + _json_for_script(payload)
        + tail.replace("__TITLE__", escaped)
    )


_HTML_TEMPLATE = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
