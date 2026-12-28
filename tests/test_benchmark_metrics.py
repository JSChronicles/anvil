"""Resource measurement checks for the CLI and its workers."""

import sys
from types import SimpleNamespace

import pytest

from benchmarks.metrics import METRICS, profile, summarize


def test_separate_median_for_each_metric():
    rows = [
        {key: sample * weight for weight, key in enumerate(METRICS, 1)}
        for sample in [1, 3, 5, 4, 2]
    ]
    report = summarize({"noop": {"python": rows}})
    assert report == {
        key: {"noop": {"python": 3 * weight}} for weight, key in enumerate(METRICS, 1)
    }


def test_worker_resources_are_measured(tmp_path):
    pytest.importorskip("psutil")
    worker = (
        "import time; data = bytearray(64 * 1024 * 1024); "
        "stop = time.process_time() + 0.25\n"
        "while time.process_time() < stop: pass\n"
        "time.sleep(0.15)"
    )
    parent = (
        "import subprocess, sys; "
        f"subprocess.run([sys.executable, '-c', {worker!r}], check=True)"
    )
    row = profile([sys.executable, "-c", parent], tmp_path)
    assert row["peak_rss_mib"] >= 64
    assert 0 < row["avg_rss_mib"] <= row["peak_rss_mib"]
    assert row["cpu_seconds"] >= 0.2
    assert row["cpu_percent"] == pytest.approx(
        100 * row["cpu_seconds"] / row["seconds"]
    )


def test_memory_only_sampling_accepts_zero_cpu(tmp_path, monkeypatch):
    psutil = pytest.importorskip("psutil")
    monkeypatch.setattr("benchmarks.metrics.child_cpu", lambda: 0.0)
    monkeypatch.setattr(
        psutil.Process, "cpu_times", lambda self: SimpleNamespace(user=0, system=0)
    )
    command = [sys.executable, "-c", "import time; time.sleep(0.2)"]
    with pytest.raises(ValueError, match="Missing process measurements"):
        profile(command, tmp_path)
    row = profile(command, tmp_path, require_cpu=False)
    assert row["peak_rss_mib"] > 0
    assert row["cpu_seconds"] == 0
