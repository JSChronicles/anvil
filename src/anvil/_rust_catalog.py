"""Query Python-discovered task descriptors through the Rust CLI."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, TypedDict

from anvil._cli_launcher import native_operations_enabled, run_native_operation

if TYPE_CHECKING:
    from anvil.task_validation import TaskDescriptor


class _CatalogReply(TypedDict, total=False):
    listing: str
    matches: list[int]
    error: str


def _query(tasks: list[TaskDescriptor], **operation: object) -> _CatalogReply:
    if not native_operations_enabled():
        return {}
    payload = json.dumps(
        {
            "tasks": [
                {"name": task.name, "source": str(task.source)} for task in tasks
            ],
            **operation,
        }
    ).encode("ascii")
    reply = run_native_operation("--task-catalog", payload)
    if reply is None:
        return {}
    response: _CatalogReply = json.loads(reply)
    if "error" in response:
        raise ValueError(response["error"])
    return response


def task_listing(tasks: list[TaskDescriptor]) -> str | None:
    """Render the ordered task catalog, or defer to the Python CLI."""
    return _query(tasks, operation="list").get("listing")


def select_tasks(
    tasks: list[TaskDescriptor], names: list[str], *, detail: bool = False
) -> list[TaskDescriptor] | None:
    """Select task descriptors by name without loading the matched callables."""
    operation = (
        {"operation": "detail", "name": names[0]}
        if detail
        else {"operation": "select", "names": names}
    )
    matches = _query(tasks, **operation).get("matches")
    return None if matches is None else [tasks[index] for index in matches]
