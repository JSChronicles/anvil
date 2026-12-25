"""Exercise the combined release and manual benchmark paths offline."""

import json
import sys
from pathlib import Path

import pytest

from benchmarks import history, run
from benchmarks.reports import DATASET, METRICS
from benchmarks.reports.fixtures import REPORTS
from benchmarks.reports.history import read_measurement


def _measurement() -> dict:
    return {
        "dataset": DATASET,
        "accounts": 200,
        "runs": 5,
        "platform": "linux",
        "sha": "a" * 40,
        "medians": {
            metric: {name: {"python": 1.0, "rust": 1.0} for name in REPORTS}
            for metric in METRICS
        },
    }


@pytest.mark.parametrize("field", ["samples", "sha", "missing", "accounts", "invalid"])
def test_reject_unpublishable_metrics(tmp_path: Path, field: str) -> None:
    record = _measurement()
    if field == "missing":
        del record["medians"]["seconds"]["html_report"]["python"]
    elif field == "invalid":
        record["medians"]["seconds"]["html_report"]["rust"] = float("nan")
    else:
        record[field] = "unexpected"
    path = tmp_path / "reports.json"
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError):
        read_measurement(path, "a" * 40)


def test_combined_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(history, "HERE", tmp_path)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    data = tmp_path / "data"
    data.mkdir()
    tag = "v1.0.0"
    sha = "a" * 40
    aws = {
        "version": tag,
        "sha": sha,
        "date": "2026-01-01",
        "regions": 17,
        "repeats": 5,
        "seconds": {task: dict.fromkeys(run.MODES, 1) for task in run.TASKS},
    }
    measurement = tmp_path / "measurement.json"
    measurement.write_text(json.dumps(aws))
    path = tmp_path / "reports.json"
    record = _measurement()
    path.write_text(json.dumps(record))

    def invoke(action: str) -> None:
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "history",
                action,
                str(measurement),
                "--reports",
                str(path),
                "--tag",
                tag,
                "--sha",
                sha,
            ],
        )
        history.main()

    invoke("--compare")
    assert "No compatible report baseline" in summary.read_text()
    assert not list(data.iterdir())
    invoke("--record")
    assert json.loads((data / f"{tag}.json").read_bytes()) == aws
    stored = data / "reports" / f"{tag}.json"
    assert json.loads(stored.read_bytes()) == record
    with pytest.raises(FileExistsError):
        invoke("--record")

    record["medians"]["seconds"]["html_report"]["rust"] = 1.2
    record["medians"]["cpu_seconds"]["html_report"]["python"] = 1.1
    record["medians"]["peak_rss_mib"]["html_report"]["python"] = 1.2
    record["medians"]["output_bytes"]["html_report"]["python"] = 2
    path.write_text(json.dumps(record))
    invoke("--compare")
    warnings = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("::warning::")
    ]
    assert warnings == [
        "::warning::html_report / python: +10.0% cpu_seconds",
        "::warning::html_report / rust: +20.0% seconds",
    ]
    assert "Compared with v1.0.0" in summary.read_text()
    stored.write_text(json.dumps({**record, "dataset": DATASET + 1}))
    invoke("--compare")
    assert "No compatible report baseline" in capsys.readouterr().out
