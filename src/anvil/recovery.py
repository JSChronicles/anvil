"""Read only committed JSONL blocks when an execution was interrupted."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

if TYPE_CHECKING:
    from collections.abc import Iterator


def _active(handle: BinaryIO) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBRLCK, 1)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError, PermissionError:
        return True
    return False


def _record(
    header: dict[str, Any], plan: dict[str, Any], entity: dict[str, str], started: bool
) -> dict[str, object]:
    reason = (
        "Execution interrupted. Outcome unconfirmed."
        if started
        else "Execution interrupted before entity started."
    )
    return {
        "target_type": "target",
        "target": plan["target"],
        "generated_at": plan["generated_at"],
        "dry_run": plan["dry_run"],
        "provider": plan["provider"],
        "provider_engine": plan["provider_engine"],
        "entity_id": entity["id"],
        "entity_name": entity["name"],
        "entity_type": entity["type"],
        "entity_metadata": {},
        "config_file": header["config_file"],
        "config_file_resolved": header["config_file_resolved"],
        "record_type": "entity",
        "status": "interrupted",
        "started_at": None,
        "ended_at": None,
        "duration_seconds": None,
        "error": reason,
        "engine": plan["engine"],
        "recovery_state": "unconfirmed" if started else "not_started",
    }


def recover(path: Path, *, rerun: bool) -> Iterator[dict[str, object]]:
    """Validate journal offsets and ignore an incomplete tail, without editing the source run."""
    pending: dict[tuple[int, str], tuple[dict[str, Any], dict[str, str]]] = {}
    started: set[tuple[int, str]] = set()
    with (
        path.with_name("execution.jsonl").open("rb") as journal,
        path.open("rb") as data,
    ):
        if _active(journal):
            if rerun:
                raise ValueError(f"Cannot rerun active execution {path}")
            for line in data:
                if line.endswith(b"\n"):
                    yield json.loads(line)
            return
        first = journal.readline()
        if not first.endswith(b"\n"):
            if data.read(1):
                raise ValueError(f"Missing execution journal header for {path}")
            return
        header = json.loads(first)
        if header.get("event") != "run" or header.get("version") != 1:
            raise ValueError(f"Unsupported execution journal for {path}")
        if rerun and (expected := header.get("config_sha256")):
            config = Path(header["config_file_resolved"])
            if hashlib.sha256(config.read_bytes()).hexdigest() != expected:
                raise ValueError(
                    "Configuration changed since the interrupted run. Restore the original file before rerunning."
                )
        size = os.fstat(data.fileno()).st_size
        position = 0
        for line in journal:
            if not line.endswith(b"\n"):
                break
            event = json.loads(line)
            index = event["index"]
            match event["event"]:
                case "plan":
                    for entity in event["entities"]:
                        pending[index, entity["id"]] = (event, entity)
                case "started":
                    started.add((index, event["entity_id"]))
                case "completed":
                    offset = event["offset"]
                    length = event["length"]
                    if offset != position or length <= 0:
                        raise ValueError(f"Invalid execution journal offset for {path}")
                    position += length
                    if position > size:
                        if event["entity_id"] is not None:
                            started.add((index, event["entity_id"]))
                        continue
                    block = data.read(length)
                    if not block.endswith(b"\n"):
                        raise ValueError(f"Incomplete committed block in {path}")
                    rows = [json.loads(row) for row in block.splitlines()]
                    identifier = event["entity_id"]
                    if len(rows) != event["records"] or any(
                        row.get("entity_id") != identifier for row in rows
                    ):
                        raise ValueError(f"Invalid entity block in {path}")
                    if identifier is not None:
                        planned = pending.pop((index, identifier), None)
                        if rows[0].get("record_type") != "entity" or (
                            planned
                            and any(
                                row.get("target") != planned[0]["target"]
                                for row in rows
                            )
                        ):
                            raise ValueError(f"Unexpected committed entity in {path}")
                    yield from rows
                case _:
                    raise ValueError(f"Unknown execution event for {path}")
        for key, (plan, entity) in pending.items():
            yield _record(header, plan, entity, key in started)
