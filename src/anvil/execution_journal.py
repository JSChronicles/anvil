"""Persist completed entities while a CLI run is active."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from time import perf_counter
from typing import TYPE_CHECKING, BinaryIO

from anvil._cancellation import cancellation_scope
from anvil.result_query import iter_target_records
from anvil.results import EntityResult, TargetResult

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence
    from pathlib import Path
    from anvil.providers.base import ExecutionTarget

current_run: ContextVar[RunJournal | None] = ContextVar("current_run", default=None)
current_target: ContextVar[EntityStream | None] = ContextVar(
    "current_target", default=None
)


class JournalError(OSError):
    """An incomplete write makes further appends unsafe."""


def _line(record: dict[str, object]) -> bytes:
    return (json.dumps(record, separators=(",", ":")) + "\n").encode()


@contextmanager
def recording(directory: Path, config: Path) -> Generator[RunJournal]:
    """Keep the journal on disk until the summary and all targets are published."""
    with (
        (directory / "results.jsonl").open("xb") as rows,
        (directory / "execution.jsonl").open("xb") as events,
    ):
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(events.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(events, fcntl.LOCK_EX | fcntl.LOCK_NB)
        journal = RunJournal(directory, config, rows, events)
        with current_run.set(journal), cancellation_scope(directory / "cancel.request"):
            yield journal
    if journal.finalized and not journal.pending and not journal.failed:
        (directory / "execution.jsonl").unlink()


class RunJournal:
    def __init__(
        self, directory: Path, config: Path, rows: BinaryIO, events: BinaryIO
    ) -> None:
        self.directory = directory
        self.config = config
        self.rows = rows
        self.events = events
        self.lock = threading.RLock()
        self.pending: set[tuple[int, str]] = set()
        self.offsets: dict[tuple[str, str], tuple[int, int]] = {}
        self.total = 0
        self.failed = False
        self.finalized = False
        self.log(
            {
                "event": "run",
                "version": 1,
                "config_sha256": hashlib.sha256(config.read_bytes()).hexdigest()
                if config.is_file()
                else None,
                "config_file": config.as_posix(),
                "config_file_resolved": config.resolve().as_posix(),
            }
        )

    def log(self, event: dict[str, object]) -> None:
        with self.lock:
            if self.failed:
                raise JournalError("Previous journal write failed")
            try:
                self.events.write(_line(event))
                self.events.flush()
            except (OSError, ValueError, TypeError) as error:
                self.failed = True
                raise JournalError("Cannot persist execution journal") from error

    def commit(
        self, index: int, target: TargetResult, engine: str, entity: EntityResult | None
    ) -> tuple[int, int]:
        """Commit the offset only after all rows in the block have been flushed."""
        with self.lock:
            if self.failed:
                raise JournalError("Previous result write failed")
            try:
                offset = self.rows.tell()
                count = 0
                for record in iter_target_records(target, config_file=self.config):
                    record["engine"] = engine
                    self.rows.write(_line(record))
                    count += 1
                self.rows.flush()
                length = self.rows.tell() - offset
                if count:
                    self.log(
                        {
                            "event": "completed",
                            "index": index,
                            "entity_id": entity.id if entity else None,
                            "offset": offset,
                            "length": length,
                            "records": count,
                        }
                    )
                    if entity:
                        self.pending.discard((index, entity.id))
                    self.total += count
                return offset, length
            except (OSError, TypeError, ValueError) as error:
                self.failed = True
                raise JournalError("Cannot persist results.jsonl") from error

    def remaining(self, index: int, target: TargetResult, engine: str) -> None:
        """Include standalone, configured-target and legacy engine replies exactly once."""
        for entity in target.entities:
            if (target.target_name, entity.id) not in self.offsets:
                self.commit(
                    index, replace(target, entities=[entity], tasks=[]), engine, entity
                )
        if target.tasks:
            self.commit(index, replace(target, entities=[]), engine, None)

    def restore(
        self, source: BinaryIO, target_name: str, entity: EntityResult
    ) -> dict[str, object]:
        payload = entity.to_dict()
        position = self.offsets.get((target_name, entity.id))
        if position is None:
            return payload
        offset, length = position
        source.seek(offset)
        if json.loads(source.readline())["entity_id"] != entity.id:
            raise JournalError("Stored entity ID mismatch")
        tasks = payload["tasks"]
        assert isinstance(tasks, list)
        for task in tasks:
            record = json.loads(source.readline())
            if record["entity_id"] != entity.id or record["task_id"] != task["task_id"]:
                raise JournalError("Stored task mismatch")
            task["result"] = record["result"]
            task["actions"] = record["actions"]
        if source.tell() != offset + length:
            raise JournalError("Stored entity length mismatch")
        return payload

    def write_target(
        self, path: Path, target: TargetResult, engine: str
    ) -> dict[str, object]:
        """Reassemble one entity at a time in the original target report order."""
        start = perf_counter()
        payload = (
            replace(target, entities=[]).to_dict()
            if target.entities
            else target.to_dict()
        )
        if target.entities:
            payload["total_entities"] = target.total_entities
        payload["engine"] = engine
        writing = 0.0
        with (
            (self.directory / "results.jsonl").open("rb") as source,
            path.open("wb") as output,
        ):

            def emit(chunk: str) -> None:
                nonlocal writing
                encoded = chunk.encode()
                before = perf_counter()
                output.write(encoded)
                writing += perf_counter() - before

            emit("{")
            for position, (key, value) in enumerate(payload.items()):
                emit((",\n" if position else "\n") + "  " + json.dumps(key) + ": ")
                if key != "entities":
                    emit(json.dumps(value, indent=2).replace("\n", "\n  "))
                    continue
                emit("[")
                for index, entity in enumerate(target.entities):
                    body = json.dumps(
                        self.restore(source, target.target_name, entity), indent=2
                    )
                    emit(
                        (",\n" if index else "\n")
                        + "    "
                        + body.replace("\n", "\n    ")
                    )
                emit(("\n  " if target.entities else "") + "]")
            emit("\n}")
            before = perf_counter()
            output.flush()
            writing += perf_counter() - before
            size = output.tell()
        return {
            "target": target.target_name,
            "serialization_seconds": perf_counter() - start - writing,
            "write_seconds": writing,
            "bytes": size,
        }


class ForwardJournal:
    """Send framed provider results to the parent CLI that owns the files."""

    def __init__(self, output: BinaryIO) -> None:
        self.output = output
        self.lock = threading.RLock()
        self.pending: set[tuple[int, str]] = set()

    def log(self, event: dict[str, object]) -> None:
        with self.lock:
            self.output.write(b"\x1e" + _line(event))
            self.output.flush()


forward_run: ContextVar[ForwardJournal | None] = ContextVar("forward_run", default=None)


class EntityStream:
    def __init__(
        self,
        run: RunJournal | ForwardJournal,
        index: int,
        target: TargetResult,
        entities: Sequence[ExecutionTarget],
        engine: str,
        retain: bool,
    ) -> None:
        self.run = run
        self.index = index
        self.target = target
        self.engine = engine
        self.retain = retain
        self.started: set[str] = set()
        with run.lock:
            run.log(
                {
                    "event": "plan",
                    "index": index,
                    "target": target.target_name,
                    "provider": target.provider,
                    "provider_engine": target.provider_engine,
                    "engine": engine,
                    "generated_at": target.generated_at,
                    "dry_run": target.dry_run,
                    "entities": [
                        {"id": item.id, "name": item.name, "type": item.type}
                        for item in entities
                    ],
                }
            )
            run.pending.update((index, item.id) for item in entities)

    def start(self, entity_id: str) -> None:
        with self.run.lock:
            if entity_id not in self.started:
                self.run.log(
                    {"event": "started", "index": self.index, "entity_id": entity_id}
                )
                self.started.add(entity_id)

    def complete(self, entity: EntityResult) -> EntityResult:
        if isinstance(self.run, ForwardJournal):
            self.run.log(
                {"event": "entity", "index": self.index, "entity": entity.to_dict()}
            )
        else:
            position = self.run.commit(
                self.index, replace(self.target, entities=[entity]), self.engine, entity
            )
        if not self.retain:
            entity = replace(
                entity,
                tasks=[replace(task, result=None, actions=[]) for task in entity.tasks],
            )
        if isinstance(self.run, RunJournal):
            with self.run.lock:
                self.run.offsets[self.target.target_name, entity.id] = position
        return entity
