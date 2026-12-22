"""Offline workflows and preflight checks using the packaged Rust interface."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_aws_workflow import BINARY, ROOT, standalone_cli


def cloud_config(root: Path, provider: str, mode: str, task: str) -> Path:
    """Write a minimal target with no real credentials."""
    config = root / "cloud.yaml"
    target = {
        "name": "fixture",
        "provider": {"name": provider, "mode": mode, "options": {}},
        "dry_run": True,
        "tasks": [{"name": task}],
    }
    if provider == "gcp":
        adc = root / "fixture.json"
        adc.write_text(
            json.dumps(
                {
                    "type": "authorized_user",
                    "client_id": "fixture",
                    "client_secret": "fixture",
                    "refresh_token": "fixture",
                }
            ),
            encoding="utf-8",
        )
        target["provider"]["options"] = {"credentials_path": str(adc)}
        target["include"] = ["project-a", "project-b"]
    config.write_text(
        json.dumps({"schema_version": 2, "targets": [target]}), encoding="utf-8"
    )
    return config


def test_gcp_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Explicit project filters and deferred auth work without a Python SDK."""
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "missing"))
    config = cloud_config(tmp_path, "gcp", "projects", "noop")
    args = ("--config-file", config.name)
    auth = standalone_cli(config, dict(os.environ), "validate", "--auth", *args)
    assert auth.returncode == 0, auth.stderr
    assert json.loads(auth.stdout)["auth"][0]["source"] == "deferred"
    result = standalone_cli(
        config, dict(os.environ), "run", *args, "--include", "project-b", "--benchmark"
    )
    assert result.returncode == 0, result.stderr
    (file,) = (tmp_path / "results").glob("*/*/results.jsonl")
    entity, task = map(json.loads, file.read_bytes().splitlines())
    assert entity["entity_id"] == "project-b" and entity["entity_type"] == "project"
    assert task["engine"] == "rust" and task["region"] == "us-central1"
    timing = json.loads((file.parent / "summary.json").read_bytes())["benchmark"]
    assert timing["rust_subprocess_seconds"] > 0
    (target_file,) = timing["result_write"]["target_files"]
    assert target_file["bytes"] == (file.parent / "targets/fixture.json").stat().st_size


def test_failed_target_engines(tmp_path: Path) -> None:
    """Only dispatched components contribute to the engine breakdown."""
    config = cloud_config(tmp_path, "gcp", "projects", "noop_fail")
    data = json.loads(config.read_bytes())
    data["targets"][0]["post_run"] = [
        {"processor": "html_report", "output": "skip.html"},
        {"processor": "sarif_report", "output": "ran.sarif", "run_on_failure": True},
    ]
    config.write_text(json.dumps(data), encoding="utf-8")
    result = standalone_cli(
        config, dict(os.environ), "run", "--config-file", config.name
    )
    assert result.returncode != 0
    (path,) = (tmp_path / "results/cloud").glob("*/summary.json")
    (target,) = json.loads(path.read_bytes())["targets"]
    assert target["task_engines"] == ["rust"]
    assert target["processors"] == [
        {"name": "html_report", "processor_engine": None, "status": "skipped"},
        {"name": "sarif_report", "processor_engine": "rust", "status": "success"},
    ]


def test_historical_failures(tmp_path: Path) -> None:
    """Retry a legacy task by name without expanding to all configured projects."""
    config = cloud_config(tmp_path, "gcp", "projects", "noop")
    failure = {
        "record_type": "task",
        "config_file": config.name,
        "target": "fixture",
        "entity_id": "project-b",
        "entity_type": "project",
        "task_name": "noop",
        "status": "error",
        "region": "us-central1",
    }
    history = tmp_path / "history.jsonl"
    args = ("results", "--rerun", "--results-file", history.name)
    for engine in (None, "python"):
        if engine:
            failure["engine"] = engine
        history.write_text(json.dumps(failure), encoding="utf-8")
        result = standalone_cli(config, dict(os.environ), *args)
        assert result.returncode == 0, result.stderr
    files = list((tmp_path / "results/cloud").glob("*/results.jsonl"))
    assert len(files) == 2
    for path in files:
        entity, task = map(json.loads, path.read_bytes().splitlines())
        assert entity["entity_id"] == "project-b" and task["dry_run"] is True
    history.write_text(
        json.dumps(failure) + "\n" + json.dumps({**failure, "engine": "rust"}),
        encoding="utf-8",
    )
    assert (
        "Conflicting failure engines"
        in standalone_cli(config, dict(os.environ), *args).stderr
    )
    failure["task_name"] = "renamed"
    history.write_text(json.dumps(failure), encoding="utf-8")
    assert standalone_cli(config, dict(os.environ), *args).returncode == 1
    assert len(list((tmp_path / "results/cloud").iterdir())) == 2


def test_python_report_after_native_run(tmp_path: Path) -> None:
    """Resolve Python reports before workers start and retain native run provenance."""
    package = tmp_path / "fixture_processors"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "custom_report.py").write_text(
        "from pathlib import Path\n"
        "def run(*, context, output, metadata):\n"
        "    Path(output).write_text(context.target_name, encoding='utf-8')\n",
        encoding="utf-8",
    )
    distribution = tmp_path / "fixture_processors-1.dist-info"
    distribution.mkdir()
    (distribution / "METADATA").write_text(
        "Name: fixture-processors\nVersion: 1\n", encoding="utf-8"
    )
    (distribution / "entry_points.txt").write_text(
        "[anvil.processors]\nfixture = fixture_processors\n", encoding="utf-8"
    )
    config = cloud_config(tmp_path, "gcp", "projects", "noop")
    data = json.loads(config.read_bytes())
    target = data["targets"][0]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join((str(ROOT / "src"), str(tmp_path))),
        "ANVIL_PYTHON": sys.executable,
    }
    for name in ("missing_fixture_report", "custom_report"):
        target["post_run"] = [
            {"processor": name, "output": "custom.txt"},
            {"processor": "html_report", "output": "inventory.html"},
            {"processor": "sarif_report", "output": "inventory.sarif"},
        ]
        config.write_text(json.dumps(data), encoding="utf-8")
        result = subprocess.run(
            [
                BINARY.with_name("anvil" + BINARY.suffix),
                "run",
                "--config-file",
                config.name,
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            timeout=45,
        )
        if name == "missing_fixture_report":
            assert result.returncode == 1 and not (tmp_path / "results").exists()
        else:
            assert result.returncode == 0, result.stderr
    (run,) = (tmp_path / "results/cloud").iterdir()
    summary = json.loads((run / "summary.json").read_bytes())
    assert summary["engine"] == "rust"
    assert [
        item["processor_engine"] for item in summary["targets"][0]["processors"]
    ] == ["python", "rust", "rust"]
    assert (run / "reports/fixture-inventory.html").stat().st_size > 0
    assert (run / "reports/fixture-custom.txt").read_text(encoding="utf-8") == "fixture"
    assert (
        json.loads((run / "reports/fixture-inventory.sarif").read_bytes())["version"]
        == "2.1.0"
    )


def test_native_sarif_matches_python(tmp_path: Path) -> None:
    """Compare configured and per-entity finding conversion with the Python processor."""
    from anvil.processor_loader import load_completed_run_context
    from anvil.processors import sarif_report

    task = {
        "task_name": "detect_fixture",
        "task_id": "check",
        "region": "global",
        "result": {
            "sarif_findings": [
                {
                    "rule": {
                        "id": "fixture",
                        "short_description": "Check",
                        "level": "error",
                        "tags": ["demo"],
                        "precision": "high",
                    },
                    "message": "Needs attention",
                    "locations": [{"uri": "fixture.yaml", "startLine": 3}],
                    "fingerprint": "stable",
                    "properties": {"source": "test"},
                }
            ]
        },
    }
    target = {
        "target": "demo",
        "tasks": [task],
        "entities": [
            {"id": "project", "name": "name", "type": "project", "tasks": [task]}
        ],
    }
    directory = tmp_path / "run"
    (directory / "targets").mkdir(parents=True)
    (directory / "summary.json").write_text("{}", encoding="utf-8")
    (directory / "targets/demo.json").write_text(json.dumps(target), encoding="utf-8")
    expected = tmp_path / "expected.sarif"
    sarif_report.run(
        context=load_completed_run_context(results_dir=directory),
        output=str(expected),
        metadata={},
    )
    actual = standalone_cli(
        expected,
        dict(os.environ),
        "results",
        "--results-dir",
        str(directory),
        "--processor",
        "sarif_report",
    )
    assert actual.returncode == 0, actual.stderr
    assert json.loads((directory / "reports/anvil.sarif").read_bytes()) == json.loads(
        expected.read_bytes()
    )


def test_datadog_missing_keys(tmp_path: Path) -> None:
    """Missing credentials fail during auth, not offline validation."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("DD_")}
    config = cloud_config(tmp_path, "datadog", "organization", "list_user")
    args = ("validate", "--config-file", config.name)
    assert standalone_cli(config, env, *args).returncode == 0
    auth = standalone_cli(config, env, *args, "--auth")
    assert auth.returncode == 1
    assert "DD_API_KEY" in json.loads(auth.stdout)["auth"][0]["message"]
    failed = standalone_cli(config, env, "run", "--config-file", config.name)
    assert failed.returncode == 1
    (summary,) = (tmp_path / "results/cloud").glob("*/summary.json")
    assert json.loads(summary.read_bytes())["targets"][0]["has_failures"]
    invalid = cloud_config(tmp_path, "datadog", "organization", "disable_user")
    assert "metadata.users" in standalone_cli(invalid, env, *args).stderr
    assert (
        standalone_cli(config, env, *args, "--auth", "--include", "x").returncode == 1
    )


def test_azure_preflight(tmp_path: Path) -> None:
    """Validate the target offline without exposing the client secret."""
    config = cloud_config(tmp_path, "azure", "subscriptions", "count_resource_groups")
    data = json.loads(config.read_bytes())
    target = data["targets"][0]
    target["provider"]["options"] = {
        "tenant_id": "fixture",
        "client_id": "client",
        "client_secret": "secret-value",
    }
    for valid in [False, True]:
        if valid:
            target["include"] = ["fixture-subscription"]
        config.write_text(json.dumps(data), encoding="utf-8")
        result = standalone_cli(
            config, dict(os.environ), "validate", "--config-file", config.name
        )
        assert (result.returncode == 0) == valid, result.stderr
        assert "secret-value" not in result.stderr + result.stdout
    target["provider"]["options"] = {}
    config.write_text(json.dumps(data), encoding="utf-8")
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("AZURE_")
    }
    assert (
        standalone_cli(config, env, "validate", "--config-file", config.name).returncode
        == 0
    )


def test_azure_managed_identity(tmp_path: Path) -> None:
    """Validate managed identity against a local App Service endpoint without Python."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from time import time

    requests = []

    class Identity(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.headers.get("x-identity-header"))
            data = json.dumps(
                {
                    "access_token": "test-access-token",
                    "expires_on": str(int(time()) + 3600),
                    "resource": "https://management.azure.com",
                    "token_type": "Bearer",
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    config = cloud_config(tmp_path, "azure", "tenant", "count_resource_groups")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("AZURE_", "IDENTITY_", "MSI_"))
    }
    with ThreadingHTTPServer(("127.0.0.1", 0), Identity) as server:
        env.update(
            IDENTITY_ENDPOINT=f"http://127.0.0.1:{server.server_port}/token",
            IDENTITY_HEADER="test-secret",
            NO_PROXY="127.0.0.1",
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = standalone_cli(
                config, env, "validate", "--config-file", config.name, "--auth"
            )
        finally:
            server.shutdown()
            thread.join()
    assert result.returncode == 0, result.stdout + result.stderr
    assert requests == ["test-secret"]
    for value in ("test-access-token", "test-secret"):
        assert value not in result.stdout + result.stderr
