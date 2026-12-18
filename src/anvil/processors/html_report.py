from __future__ import annotations

import html
import json
from pathlib import Path
from typing import TYPE_CHECKING, cast

from anvil.results import TargetResult

if TYPE_CHECKING:
    from anvil.processor_loader import ProcessorRunContext


DEFAULT_TITLE = "Anvil Results Report"
DEFAULT_OUTPUT = "html-report.html"


def run(
    *, context: ProcessorRunContext, output: str | None, metadata: dict[str, object]
) -> dict[str, object]:
    """Write a self-contained HTML report for Anvil result records.

    The processor flattens completed Anvil target results into entity and task
    records, then writes an interactive HTML report with summary cards, filters,
    and expandable error/result details.

    Metadata:
        title: Optional report title. Defaults to `Anvil Results Report`.

    Args:
        context: Completed run context provided by the Anvil processor runner.
        output: Optional output path. Defaults to `reports/html-report.html`
            under the run directory.
        metadata: Processor metadata containing optional report settings.

    Returns:
        A payload containing the written output path and rendered record count.
    """
    title = _metadata_string(metadata=metadata, key="title", default=DEFAULT_TITLE)
    records = _load_records(context=context)
    output_path = Path(output) if output is not None else _default_output_path(context)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        _build_html(title=title, records=records, summary=context.summary),
        encoding="utf-8",
    )

    return {"output": str(output_path), "record_count": len(records)}


def _metadata_string(*, metadata: dict[str, object], key: str, default: str) -> str:
    value = metadata.get(key, default)
    if isinstance(value, str) and value.strip():
        return value.strip()

    return default


def _default_output_path(context: ProcessorRunContext) -> Path:
    return context.run_dir / "reports" / DEFAULT_OUTPUT


def _load_records(*, context: ProcessorRunContext) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    if context.target_result is not None:
        records.extend(_records_from_target_result(target_result=context.target_result))
    else:
        for target_result in context.target_results:
            if not _matches_context_target(
                context=context, target_result=target_result
            ):
                continue
            records.extend(_records_from_target_result(target_result=target_result))

    return records


def _matches_context_target(
    *, context: ProcessorRunContext, target_result: TargetResult | dict[str, object]
) -> bool:
    if context.target_name is None:
        return True

    if isinstance(target_result, TargetResult):
        return target_result.target_name == context.target_name

    target_name = _string_value(target_result.get("target"))
    return target_name == context.target_name


def _records_from_target_result(
    *, target_result: TargetResult | dict[str, object]
) -> list[dict[str, object]]:
    if isinstance(target_result, TargetResult):
        return _records_from_target_dict(target_result=target_result.to_dict())

    return _records_from_target_dict(target_result=target_result)


def _records_from_target_dict(
    *, target_result: dict[str, object]
) -> list[dict[str, object]]:
    target_name = _string_value(target_result.get("target"))
    entities = target_result.get("entities", [])
    if not isinstance(entities, list):
        return []

    records: list[dict[str, object]] = []
    configured_entity_record = {
        "target_type": "target",
        "target": target_name,
        "generated_at": target_result.get("generated_at"),
        "dry_run": target_result.get("dry_run"),
        "entity_id": None,
        "entity_name": None,
        "entity_type": "configured_target",
    }
    records.extend(
        _task_records(
            tasks=target_result.get("tasks", []), entity_record=configured_entity_record
        )
    )
    for entity_result in entities:
        if not isinstance(entity_result, dict):
            continue
        entity_result = cast(dict[str, object], entity_result)

        entity_record = {
            "target_type": "target",
            "target": target_name,
            "generated_at": target_result.get("generated_at"),
            "dry_run": target_result.get("dry_run"),
            "entity_id": entity_result.get("id"),
            "entity_name": entity_result.get("name"),
            "entity_type": entity_result.get("type"),
        }
        records.append(
            {
                **entity_record,
                "record_type": "entity",
                **_timed_status_record(entity_result),
                "error": entity_result.get("error"),
            }
        )

        records.extend(
            _task_records(
                tasks=entity_result.get("tasks", []), entity_record=entity_record
            )
        )

    return records


def _task_records(
    *, tasks: object, entity_record: dict[str, object]
) -> list[dict[str, object]]:
    if not isinstance(tasks, list):
        return []

    records: list[dict[str, object]] = []
    for task_result in tasks:
        if not isinstance(task_result, dict):
            continue
        task_result = cast(dict[str, object], task_result)
        records.append(
            {
                **entity_record,
                "record_type": "task",
                "task_id": task_result.get("task_id"),
                "task_name": task_result.get("task_name"),
                "region": task_result.get("region"),
                **_timed_status_record(task_result),
                "result": task_result.get("result"),
                "error": task_result.get("error"),
                "skip_reason": task_result.get("skip_reason"),
            }
        )
    return records


def _timed_status_record(record: dict[str, object]) -> dict[str, object]:
    return {
        "status": record.get("status"),
        "started_at": record.get("started_at"),
        "ended_at": record.get("ended_at"),
        "duration_seconds": record.get("duration_seconds"),
    }


def _string_value(value: object) -> str:
    if isinstance(value, str):
        return value

    return ""


def _build_html(
    *, title: str, records: list[dict[str, object]], summary: dict[str, object]
) -> str:
    payload = {"records": records, "summary": summary, "cards": _summary_cards(records)}
    head, tail = _HTML_TEMPLATE.split("__DATA__", 1)
    escaped = html.escape(title)
    return (
        head.replace("__TITLE__", escaped)
        + _json_for_script(payload)
        + tail.replace("__TITLE__", escaped)
    )


_HTML_TEMPLATE = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")


def _summary_cards(records: list[dict[str, object]]) -> list[dict[str, object]]:
    success_count = _count_status(records=records, status="success")
    error_count = _count_status(records=records, status="error")
    interrupted_count = _count_status(records=records, status="interrupted")
    unsuccessful_count = sum(1 for record in records if _is_unsuccessful(record))
    skipped_count = _count_status(records=records, status="skipped")
    failed_entities = sum(
        1
        for record in records
        if record.get("record_type") == "entity" and _is_unsuccessful(record)
    )
    failed_tasks = sum(
        1
        for record in records
        if record.get("record_type") == "task" and _is_unsuccessful(record)
    )

    # Each card's optional "filter" maps a record field to the value(s) it
    # selects; the report applies it when the card is clicked.
    unsuccessful = ["error", "interrupted"]
    return [
        {"label": "Records", "value": len(records), "mark": "ALL", "filter": {}},
        {
            "label": "Succeeded",
            "value": success_count,
            "tone": "success",
            "mark": "OK",
            "filter": {"status": "success"},
        },
        {
            "label": "Unsuccessful",
            "value": unsuccessful_count,
            "tone": "error",
            "mark": "ATTN",
            "filter": {"status": unsuccessful},
        },
        {
            "label": "Errors",
            "value": error_count,
            "tone": "error",
            "mark": "ERR",
            "filter": {"status": "error"},
        },
        {
            "label": "Interrupted",
            "value": interrupted_count,
            "tone": "interrupted",
            "mark": "INT",
            "filter": {"status": "interrupted"},
        },
        {
            "label": "Skipped",
            "value": skipped_count,
            "mark": "SKIP",
            "filter": {"status": "skipped"},
        },
        {
            "label": "Failed entities",
            "value": failed_entities,
            "tone": "error",
            "mark": "ENT",
            "filter": {"record_type": "entity", "status": unsuccessful},
        },
        {
            "label": "Failed tasks",
            "value": failed_tasks,
            "tone": "error",
            "mark": "TASK",
            "filter": {"record_type": "task", "status": unsuccessful},
        },
    ]


def _count_status(*, records: list[dict[str, object]], status: str) -> int:
    return sum(1 for record in records if record.get("status") == status)


def _is_unsuccessful(record: dict[str, object]) -> bool:
    status = record.get("status")
    return isinstance(status, str) and status.lower() in {"error", "interrupted"}


def _json_for_script(value: object) -> str:
    return (
        json.dumps(value, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
