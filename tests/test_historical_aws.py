"""Offline contract checks for the historical AWS workflow."""

import json
import sys
from pathlib import Path

import pytest

from benchmarks import historical
from benchmarks.metrics import METRICS


def test_historical_scope():
    versions = list(historical.RELEASES)
    assert (versions[0], versions[-1], len(versions)) == ("v0.30.0", "v0.45.0", 28)
    assert len(set(historical.RELEASES.values())) == 28
    for task in historical.TASKS:
        (target,) = historical.config("account", task)["targets"]
        assert target["include"] == ["account"]
        assert target["dry_run"]
        if task == historical.IAM:
            assert target["metadata"]["types"] == ["user", "role", "group"]
            assert target["regions"] == ["us-east-1"]
        else:
            assert len(set(target["regions"])) == 17


@pytest.mark.parametrize("field", ["task", "task_name"])
def test_require_complete_regional_results(field):
    tasks = [
        {field: "noop", "status": "success", "result": {}, "region": region}
        for region in historical.REGIONS
    ]
    target = {
        "dry_run": True,
        "entities": [{"id": "account", "status": "success", "tasks": tasks}],
    }
    assert len(historical.checked_results(target, "account", "noop")) == 17
    tasks.pop()
    with pytest.raises(ValueError, match="coverage"):
        historical.checked_results(target, "account", "noop")


def test_replay_excludes_warmup_and_raw_data(monkeypatch):
    samples = iter([100, 1, 5, 2, 4, 3] * 3)
    monkeypatch.setattr(
        historical,
        "measure",
        lambda *_: ({"private": "value"}, dict.fromkeys(METRICS, next(samples))),
    )
    assert historical.replay(Path("python"), "account") == {
        metric: {task: {"python": 3} for task in historical.TASKS} for metric in METRICS
    }


def test_replay_rejects_inventory_changes(monkeypatch):
    samples = iter([1, 2])
    monkeypatch.setattr(historical, "measure", lambda *_: ({"count": next(samples)}, 1))
    with pytest.raises(ValueError, match="Results changed"):
        historical.replay(Path("python"), "account")


def test_artifact_contains_only_public_measurements(tmp_path, monkeypatch):
    monkeypatch.setenv("BENCHMARK_ACCOUNT_ID", "123456789012")
    monkeypatch.setattr(sys, "argv", ["historical", "measure", str(tmp_path)])
    monkeypatch.setattr(
        historical,
        "measure",
        lambda *_: ({"private": "data"}, dict.fromkeys(METRICS, 1.2)),
    )
    historical.main()
    files = list((tmp_path / "reports").glob("*.json"))
    assert len(files) == 28
    for path in files:
        report = json.loads(path.read_text())
        assert set(report) == {"version", "sha", "date", "regions", "repeats", *METRICS}
        assert report["version"] == path.stem
        assert report["sha"] == historical.RELEASES[path.stem]
        assert report["seconds"] == {task: {"python": 1.2} for task in historical.TASKS}
