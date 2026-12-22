"""Exercise crash recovery without relying on timing or a real AWS account."""

import json
from pathlib import Path

import pytest

from anvil.execution_journal import EntityStream, JournalError, recording
from anvil.providers.base import ExecutionTarget
from anvil.recovery import recover
from anvil.results import EntityResult, ExecutionStatus, TargetResult


def test_interruption_preserves_only_committed_blocks(tmp_path: Path) -> None:
    data = tmp_path / "results.jsonl"
    events = tmp_path / "execution.jsonl"
    planned = [
        ExecutionTarget(id=name, name=name, type="account", provider="aws", regions=[])
        for name in ("first", "second", "third")
    ]
    target = TargetResult(
        target_name="inventory",
        provider="aws",
        generated_at="now",
        dry_run=False,
        entities=[],
    )
    with recording(tmp_path, tmp_path / "config.yaml") as journal:
        stream = EntityStream(journal, 0, target, planned, "python", False)
        stream.start("first")
        stream.start("second")
        stream.complete(
            EntityResult(
                id="second",
                name="second",
                type="account",
                provider="aws",
                metadata={},
                status=ExecutionStatus.SUCCESS,
                tasks=[],
                started_at="now",
                ended_at="now",
                duration_seconds=0,
            )
        )
        assert [row["entity_id"] for row in recover(data, rerun=False)] == ["second"]
        with pytest.raises(ValueError, match="active"):
            list(recover(data, rerun=True))
    with data.open("ab") as output:
        output.write(b'{"entity_id":"first"}\n{"torn":')
    with events.open("ab") as output:
        output.write(b'{"event":"completed"')
    original = data.read_bytes()
    rows = list(recover(data, rerun=True))
    assert [(row["entity_id"], row.get("recovery_state")) for row in rows] == [
        ("second", None),
        ("first", "unconfirmed"),
        ("third", "not_started"),
    ]
    assert data.read_bytes() == original
    data.write_bytes(original[:3])
    assert (
        len(
            [
                row
                for row in recover(data, rerun=True)
                if row.get("recovery_state") == "unconfirmed"
            ]
        )
        == 2
    )


def test_disk_error_keeps_journal(tmp_path: Path) -> None:
    with recording(tmp_path, tmp_path / "config.yaml") as journal:
        journal.rows.close()
        target = TargetResult(
            target_name="inventory",
            provider="aws",
            generated_at="now",
            dry_run=True,
            entities=[],
        )
        with pytest.raises(JournalError):
            journal.commit(0, target, "python", None)
        journal.finalized = True
    assert json.loads((tmp_path / "execution.jsonl").read_text())["event"] == "run"


def test_finalization_removes_journal(tmp_path: Path) -> None:
    with recording(tmp_path, tmp_path / "config.yaml") as journal:
        journal.finalized = True
    assert not (tmp_path / "execution.jsonl").exists()
