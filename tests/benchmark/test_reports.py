"""Offline report benchmarks use only reproducible generated inputs."""

import json
from pathlib import Path

import pytest

from benchmarks.reports import run


@pytest.mark.parametrize("processor", run.REPORTS)
def test_generated_inputs(tmp_path: Path, processor: str) -> None:
    def inputs(name: str, count: int) -> dict:
        folder = tmp_path / name
        run.build_run(folder, processor, count)
        return {
            path.name: json.loads(path.read_bytes())
            for path in (folder / "targets").glob("*.json")
        }

    workload = inputs("first", 2)
    assert workload == inputs("second", 2)
    assert workload != inputs("small", 1)
    assert workload["sample.json"]["target"] == "sample"
    assert "sample-00002" in json.dumps(workload)


def test_report_comparison(tmp_path: Path) -> None:
    report = tmp_path / "audit.html"

    def render(timestamp: int, value: int) -> dict:
        data = json.dumps({"generated_at": timestamp, "rows": [value]})
        report.write_text(
            f'<script id="report-data" type="application/json">{data}</script>',
            encoding="utf-8",
        )
        return run.fingerprints(tmp_path, "html_report")

    baseline = render(1, 2)
    assert render(2, 2) == baseline
    assert render(1, 3) != baseline
    with pytest.raises(ValueError, match="Unexpected output"):
        run.fingerprints(tmp_path, "waf_dashboard")


@pytest.mark.parametrize("mismatch", [True, False])
def test_paired_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mismatch: bool
) -> None:
    calls = []

    def invoke(engine, processor, directory, folder):
        calls.append(engine)
        folder.mkdir(parents=True)
        changed = mismatch and len(calls) == 3
        (folder / "audit.sarif").write_text(
            json.dumps({"changed": changed}), encoding="utf-8"
        )
        return {"seconds": len(calls)}

    monkeypatch.setattr(run, "_invoke", invoke)
    if mismatch:
        with pytest.raises(ValueError, match="Report mismatch"):
            run.benchmark("sarif_report", 2, 2, tmp_path)
    else:
        samples = run.benchmark("sarif_report", 2, 2, tmp_path)
        assert calls == ["python", "rust", "rust", "python", "python", "rust"]
        assert samples["rust"] == [{"seconds": 3}, {"seconds": 6}]
        assert samples["python"] == [{"seconds": 4}, {"seconds": 5}]
    assert not list(tmp_path.iterdir())
