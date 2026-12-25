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

from anvil.processors._output import report_files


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
    with report_files(path, with_json=True) as (report, companion):
        report.write(page)
        json.dump(payload, companion, indent=2, ensure_ascii=False)
        return Path(report.name)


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


_TEMPLATE = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
