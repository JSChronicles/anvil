"""Offline checks for the AWS benchmark and its public history."""

import json
import sys

import pytest

from benchmarks import history, run
from benchmarks.metrics import METRICS


def test_missing_engine_fields_are_rejected():
    task = {"task_name": run.IAM, "status": "success", "result": {"policies": {}}}
    target = {
        "dry_run": True,
        "entities": [{"id": "account", "status": "success", "tasks": [task]}],
    }
    with pytest.raises(ValueError):
        run.checked_results(target, "account", run.IAM, "python")


@pytest.mark.parametrize("mode", run.MODES)
def test_benchmark_assumes_only_the_configured_member_role(monkeypatch, mode):
    monkeypatch.delenv("BENCHMARK_ROLE_NAME", raising=False)
    account = "123456789012"
    for role in ("AnvilBenchmarkRole", "CustomBenchmarkRole"):
        if role == "CustomBenchmarkRole":
            monkeypatch.setenv("BENCHMARK_ROLE_NAME", role)
        (target,) = run.config(account, "noop", mode)["targets"]
        assert target["include"] == [account]
        assert target["provider"]["mode"] == "accounts"
        assert target["provider"]["options"]["role_name"] == role


def report(version="v0.10.0"):
    return {
        "version": version,
        "sha": "a" * 40,
        "regions": 17,
        "repeats": 5,
        "date": "2026-01-01",
        "seconds": {task: dict.fromkeys(run.MODES, 1.5) for task in run.TASKS},
    }


def test_release_files_are_append_only_and_sorted(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "HERE", tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    (data / "v0.9.0.json").write_text(json.dumps(report("v0.9.0")))
    source = tmp_path / "measurement.json"
    source.write_text(json.dumps(report()))
    monkeypatch.setattr(
        sys,
        "argv",
        ["history", "--record", str(source), "--tag", "v0.10.0", "--sha", "a" * 40],
    )
    history.main()
    assert [release["version"] for release in history.releases(data)] == [
        "v0.9.0",
        "v0.10.0",
    ]
    with pytest.raises(FileExistsError):
        history.main()


@pytest.mark.parametrize("field", ["account", "policies", "nan", "missing"])
def test_history_rejects_unsafe_or_partial_reports(tmp_path, field):
    data = report()
    if field == "nan":
        data["seconds"]["noop"]["mixed"] = float("nan")
    elif field == "missing":
        del data["seconds"]["count_vpc"]["rust"]
    else:
        data[field] = "private"
    path = tmp_path / "measurement.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        history.read_report(path)


def test_mixed_requires_python_tasks_in_every_region():
    tasks = [
        {
            "task_name": "python_noop",
            "task_engine": "python",
            "status": "success",
            "region": region,
            "result": {},
        }
        for region in run.REGIONS
    ]
    target = {
        "provider_engine": "rust",
        "dry_run": True,
        "entities": [{"id": "account", "status": "success", "tasks": tasks}],
    }
    assert len(run.checked_results(target, "account", "noop", "mixed")) == 17
    tasks[0]["task_engine"] = "rust"
    with pytest.raises(ValueError, match="task engine"):
        run.checked_results(target, "account", "noop", "mixed")
    tasks.pop(0)
    with pytest.raises(ValueError, match="coverage"):
        run.checked_results(target, "account", "noop", "mixed")


def test_medians_exclude_warmup_and_rotate_modes(monkeypatch):
    calls = []

    def measure(account, task, mode, *, workstation):
        assert not workstation
        calls.append(mode)
        return {"result": "private"}, dict.fromkeys(
            METRICS, (100, 1, 2, 3, 4, 5)[(len(calls) - 1) // 3]
        )

    monkeypatch.setattr(run, "TASKS", ("noop",))
    monkeypatch.setattr(run, "measure", measure)
    assert run.benchmark("account") == {
        metric: {"noop": dict.fromkeys(run.MODES, 3)} for metric in METRICS
    }
    assert calls[::3] == list(run.MODES) * 2


def test_inconsistent_results_abort_measurement(monkeypatch):
    monkeypatch.setattr(
        run, "measure", lambda account, task, mode, *, workstation: ({"mode": mode}, 1)
    )
    with pytest.raises(ValueError, match="Results changed"):
        run.benchmark("account")


def test_require_complete_resource_metrics(tmp_path):
    path = tmp_path / "current.json"
    data = report()
    data["cpu_seconds"] = data["seconds"]
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="fields"):
        history.read_report(path)
    for key in METRICS:
        data[key] = report()["seconds"]
    path.write_text(json.dumps(data))
    assert history.read_report(path) == data
    data["avg_rss_mib"]["noop"]["mixed"] = 0
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="avg_rss_mib"):
        history.read_report(path)


def test_compare_resource_regressions(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(history, "HERE", tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    for version, value, path in (
        ("v0.9.0", 1, data / "v0.9.0.json"),
        ("v0.10.0", 2, tmp_path / "current.json"),
    ):
        record = report(version)
        for key in METRICS:
            record[key] = {task: dict.fromkeys(run.MODES, value) for task in run.TASKS}
        path.write_text(json.dumps(record))
    monkeypatch.setattr(
        sys, "argv", ["history", "--compare", str(tmp_path / "current.json")]
    )
    history.main()
    lines = capsys.readouterr().out.splitlines()
    assert len([line for line in lines if line.startswith("::warning::")]) == 36
    assert all(
        "cpu_percent" not in line for line in lines if line.startswith("::warning::")
    )


def test_workstation_snapshot_is_separate_from_release_history(tmp_path, monkeypatch):
    output = tmp_path / "workstation.json"
    monkeypatch.setenv("BENCHMARK_ACCOUNT_ID", "123456789012")
    monkeypatch.setattr(sys, "argv", ["run", "--workstation", "--output", str(output)])

    def measure_snapshot(account, *, workstation):
        assert workstation
        return {metric: report()["seconds"] for metric in METRICS}

    monkeypatch.setattr(run, "benchmark", measure_snapshot)
    run.main()
    snapshot = json.loads(output.read_bytes())
    assert snapshot["version"] == "Development"
    assert snapshot["source"] == "local-aws"
    assert "123456789012" not in output.read_text()
    with pytest.raises(ValueError):
        history.read_report(output)
