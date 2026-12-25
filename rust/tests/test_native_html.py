"""Compare the standalone results viewer with the Python processor."""

import json
import os
from pathlib import Path

from test_aws_workflow import standalone_cli
from test_standalone_cloud import cloud_config


def parts(path: Path) -> tuple[str, object]:
    """Separate the shared viewer from JSON whose key order can vary."""
    html = path.read_text(encoding="utf-8")
    before, payload = html.split('<script id="report-data" type="application/json">')
    data, after = payload.split("</script>", 1)
    return before + after, json.loads(data)


def test_html_parity(tmp_path: Path) -> None:
    """Cover target tasks, entities, nested results, counters and script escaping."""
    from anvil.processor_loader import load_completed_run_context
    from anvil.processors import html_report

    directory = tmp_path / "run"
    (directory / "targets").mkdir(parents=True)
    text = '</script><script>alert("test")</script>&✓'
    (directory / "summary.json").write_text(
        json.dumps({"message": text}), encoding="utf-8"
    )
    target = {
        "target": "demo",
        "dry_run": True,
        "tasks": [{"task_id": "setup", "status": "success"}],
        "entities": [
            {
                "id": "id",
                "name": "name",
                "type": "project",
                "status": "error",
                "error": text,
                "tasks": [
                    {
                        "task_id": status,
                        "task_name": "test",
                        "region": "east",
                        "status": status,
                        "result": {"text": text},
                        "duration_seconds": 0.4,
                    }
                    for status in ("skipped", "error", "interrupted", "success")
                ],
            }
        ],
    }
    (directory / "targets/one.json").write_text(json.dumps(target), encoding="utf-8")
    expected = tmp_path / "python.html"
    html_report.run(
        context=load_completed_run_context(results_dir=directory),
        output=str(expected),
        metadata={},
    )
    result = standalone_cli(
        expected,
        dict(os.environ),
        "results",
        "--results-dir",
        str(directory),
        "--processor",
        "html_report",
    )
    assert result.returncode == 0, result.stderr
    actual = directory / "reports/html-report.html"
    assert text not in actual.read_text(encoding="utf-8")
    assert parts(actual) == parts(expected)


def test_html_post_run_without_python(tmp_path: Path) -> None:
    """Scope each report to its target and escape titles without a bridge."""
    config = cloud_config(tmp_path, "gcp", "projects", "noop")
    data = json.loads(config.read_bytes())
    target = data["targets"][0]
    target["post_run"] = [
        {
            "processor": "html_report",
            "output": "overview.html",
            "metadata": {"title": "<Test> & 'demo'"},
        }
    ]
    data["targets"].append({**target, "name": "other"})
    config.write_text(json.dumps(data), encoding="utf-8")
    result = standalone_cli(
        config, dict(os.environ), "run", "--config-file", config.name
    )
    assert result.returncode == 0, result.stderr
    reports = list((tmp_path / "results/cloud").glob("*/reports/*-overview.html"))
    assert len(reports) == 2
    for report in reports:
        view, payload = parts(report)
        assert "<title>&lt;Test&gt; &amp; &#x27;demo&#x27;</title>" in view
        assert isinstance(payload, dict)
        assert {row["target"] for row in payload["records"]} == {
            report.name.split("-")[0]
        }
