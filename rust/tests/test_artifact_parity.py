"""Compare published CLI artifacts with the Python engine as the baseline."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from parity_artifacts import assert_provider_logs
from rich.console import ConsoleDimensions

from anvil import _rust_cloud, _rust_engine, _rust_provider, cli, runner
from anvil._rust_engine import _find_executable
from anvil.provider_loader import list_providers
from anvil.providers.azure.provider import AzureSessionFactory
from anvil.providers.cloudflare.session import CloudflareSessionFactory
from anvil.providers.datadog.session import DatadogSessionFactory
from test_aws_workflow import ACCOUNT, AwsResponses, aws_environment  # noqa: F401
from test_prepared_providers import clouds  # noqa: F401


def _invoke(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> int:
    """Invoke the normal CLI entry point."""
    monkeypatch.setattr("sys.argv", ["anvil", *arguments])
    with pytest.raises(SystemExit) as captured:
        cli.main()
    assert isinstance(captured.value.code, int)
    return captured.value.code


def _normalize(value: object) -> object:
    """Remove engine provenance, run timings, and backend diagnostics."""
    varying = {
        "engine",
        "provider_engine",
        "task_engine",
        "task_engines",
        "processor_engine",
        "benchmark",
        "generated_at",
        "started_at",
        "ended_at",
        "duration_seconds",
    }
    if isinstance(value, dict):
        return {
            key: _normalize(item) for key, item in value.items() if key not in varying
        }
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    return value


def _latest_run(parent: Path, previous: set[Path]) -> Path:
    """Locate the new run and track all previously seen directories."""
    current = set(parent.iterdir())
    (run,) = current - previous
    previous.update(current)
    return run


def _read_artifacts(
    run: Path, *, engine: str, has_target: bool = True, has_report: bool = True
) -> object:
    """Check the artifact layout and return comparable contents."""
    summary = json.loads((run / "summary.json").read_text(encoding="utf-8"))
    assert summary["engine"] == engine
    assert "result_write" in summary["benchmark"]
    targets = {
        target.name: json.loads(target.read_text(encoding="utf-8"))
        for target in (run / "targets").glob("*.json")
    }
    assert set(targets) == ({"fixture.json"} if has_target else set())
    assert all(target["dry_run"] is True for target in targets.values())
    assert all(target["engine"] == engine for target in targets.values())
    for target in targets.values():
        provider_engine = (
            "python" if engine == "python" or target["provider"] == "azure" else "rust"
        )
        assert target["provider_engine"] == provider_engine
        target_summary = summary["targets"][0]
        assert target_summary["provider_engine"] == provider_engine
        if has_report:
            assert target_summary["processors"] == [
                {
                    "name": "html_report",
                    "processor_engine": "python",
                    "status": "success",
                }
            ]
    results = [
        json.loads(line)
        for line in (run / "results.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert bool(results) is has_target
    if has_target:
        assert all(
            row["provider_engine"] == targets["fixture.json"]["provider_engine"]
            for row in results
        )
        engines: set[str] = set()
        for row in results:
            if row["record_type"] == "task":
                implementation = row["task_engine"]
                if row["status"] == "skipped":
                    assert implementation is None
                    continue
                assert implementation in {"rust", "python"}
                engines.add(implementation)
        assert summary["targets"][0]["task_engines"] == [
            engine for engine in ("rust", "python") if engine in engines
        ]
    assert all(row.get("engine") == summary.get("engine") for row in results)
    report = run / "reports/html-report.html"
    assert report.is_file() is has_report
    report_data = None
    if has_report:
        embedded = re.search(
            r'<script id="report-data" type="application/json">(.*?)</script>',
            report.read_text(encoding="utf-8"),
            re.DOTALL,
        )
        assert embedded is not None
        report_data = json.loads(embedded[1])
        assert report_data["summary"]["state"] == summary["state"]
        assert len(report_data["records"]) == len(results)
    return _normalize(
        {
            "summary": summary,
            "targets": targets,
            "results": results,
            "report": report_data,
        }
    )


def _configure_provider(
    provider: str,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> dict[str, object]:
    """Install local provider fixtures and return the YAML target settings."""
    if provider == "aws":
        environment = request.getfixturevalue("aws_environment")
        for name in list(os.environ):
            if name.upper().startswith("AWS_"):
                monkeypatch.delenv(name)
        for name in environment:
            if name.startswith("AWS_") or name == "NO_PROXY":
                monkeypatch.setenv(name, environment[name])
        return {
            "provider": {
                "name": "aws",
                "mode": "organization",
                "options": {"profile": "fixture"},
            },
            "include": [ACCOUNT],
            "regions": ["us-east-1"],
        }
    if provider == "datadog":
        monkeypatch.setenv("DD_PARITY_API_KEY", "fixture-api-key")
        monkeypatch.setenv("DD_PARITY_APP_KEY", "fixture-app-key")
        monkeypatch.setattr(_rust_cloud, "_operation", lambda **kwargs: None)
        monkeypatch.setattr(
            DatadogSessionFactory,
            "validate_auth",
            lambda self, *, settings: (
                self.resolve_auth_settings(settings=settings).source
            ),
        )
        monkeypatch.setattr(
            DatadogSessionFactory,
            "create_session",
            lambda *args, **kwargs: SimpleNamespace(close=lambda: None),
        )
        return {
            "provider": {
                "name": "datadog",
                "mode": "organization",
                "options": {
                    "api_key_env": "DD_PARITY_API_KEY",
                    "app_key_env": "DD_PARITY_APP_KEY",
                    "site": "datadoghq.com",
                },
            }
        }
    if provider == "azure":
        request.getfixturevalue("clouds")
        return {
            "provider": {"name": "azure", "mode": "subscriptions"},
            "include": ["sub-a"],
            "regions": ["eastus"],
        }
    if provider != "gcp":
        pytest.skip(f"Missing offline scheduler fixture for {provider}")
    request.getfixturevalue("clouds")
    credentials = tmp_path / "fixture-adc.json"
    credentials.write_text(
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
    monkeypatch.setattr(
        runner, "_load_rust_provider", lambda name: _rust_cloud.RustGcpProvider()
    )
    return {
        "provider": {
            "name": "gcp",
            "mode": "projects",
            "options": {"credentials_path": str(credentials)},
        },
        "include": ["project-a"],
        "regions": ["us-central1"],
    }


@pytest.mark.parametrize(
    ("provider", "failure"),
    [
        (provider, failure)
        for descriptor in list_providers()
        if _rust_engine.supports_rust_scheduler(descriptor.name)
        for provider in [descriptor.name]
        for failure in ("none", "task", "auth")
        if (provider, failure) != ("gcp", "auth")
    ],
)
def test_cli_artifacts_match_python(
    record_property,
    provider: str,
    failure: str,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Compare the artifact tree, parsed records, and failed-task rerun."""
    try:
        _find_executable()
    except FileNotFoundError:
        pytest.skip("build the Rust workflow executable first")
    monkeypatch.chdir(tmp_path)
    # Keep Rich log messages on a single line even on narrow CI terminals.
    monkeypatch.setattr("rich.console.Console.size", ConsoleDimensions(200, 40))
    if failure == "none":
        # Exercise Rich's colored progress output even in a plain local terminal.
        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.setenv("TERM", "xterm-256color")
        monkeypatch.setenv("FORCE_COLOR", "1")
    settings = _configure_provider(provider, request, monkeypatch, tmp_path)
    task = {"id": "check", "name": "noop_fail" if failure == "task" else "noop"}
    if provider == "aws" and failure == "none":
        task["name"] = "count_vpc"
    if provider == "datadog" and failure == "none":
        task = {
            "id": "check",
            "name": "disable_user",
            "metadata": {"users": ["fixture-user"]},
        }
    if failure == "auth":
        if provider == "aws":
            monkeypatch.setattr(AwsResponses, "deny_base_identity", True)
        elif provider == "datadog":
            monkeypatch.delenv("DD_PARITY_API_KEY")
        else:

            def deny_azure_auth(*args, **kwargs) -> None:
                raise RuntimeError("Azure fixture credentials denied")

            monkeypatch.setattr(AzureSessionFactory, "validate_auth", deny_azure_auth)
    document = {
        "schema_version": 2,
        "targets": [
            {
                "name": "fixture",
                **settings,
                "tasks": [
                    task,
                    {"id": "followup", "name": "noop", "depends_on": ["check"]},
                ],
                "post_run": [{"processor": "html_report", "run_on_failure": True}],
            }
        ],
    }
    config = tmp_path / "workflow.yaml"
    parent = tmp_path / "results/workflow"
    previous: set[Path] = set()
    artifacts = {}
    dispatched = {}
    auth_outcome = "deferred" if provider == "gcp" else "passed"
    candidates = 1 if provider == "aws" else None
    for engine in ("python", "rust"):
        config.write_text(yaml.safe_dump(document), encoding="utf-8")
        assert _invoke(
            monkeypatch,
            "run",
            "--config-file",
            str(config),
            "--engine",
            engine,
            "--dry-run",
            "--benchmark",
            "--progress",
            "bar" if failure == "none" else "off",
        ) == int(failure != "none")
        run = _latest_run(parent, previous)
        records = _read_artifacts(
            run,
            engine=engine,
            has_target=failure != "auth",
            has_report=failure != "auth",
        )
        output = capsys.readouterr().err
        assert_provider_logs(
            output,
            provider,
            "fixture",
            None if failure == "auth" else 1,
            candidates=candidates,
            auth="failed" if failure == "auth" else auth_outcome,
        )
        results_file = str(run / "results.jsonl")
        dispatched[engine] = {
            row["task_name"]
            for row in map(json.loads, Path(results_file).read_bytes().splitlines())
            if row["record_type"] == "task" and row.get("task_engine") == engine
        }
        assert (
            _invoke(monkeypatch, "results", "--results-file", results_file, "--jsonl")
            == 0
        )
        query = _normalize(
            [json.loads(row) for row in capsys.readouterr().out.splitlines()]
        )
        rerun = None
        if failure == "task":
            fixed = yaml.safe_load(config.read_text(encoding="utf-8"))
            fixed["targets"][0]["tasks"][0]["name"] = "noop"
            config.write_text(yaml.safe_dump(fixed), encoding="utf-8")
            assert (
                _invoke(
                    monkeypatch,
                    "results",
                    "--results-file",
                    results_file,
                    "--rerun",
                    "--benchmark",
                )
                == 0
            )
            assert_provider_logs(
                capsys.readouterr().err,
                provider,
                "fixture",
                1,
                auth=auth_outcome,
                candidates=candidates,
            )
            rerun = _read_artifacts(
                _latest_run(parent, previous), engine=engine, has_report=False
            )
        artifacts[engine] = (records, query, rerun)
    assert artifacts["rust"] == artifacts["python"]
    for name in dispatched["rust"] & dispatched["python"]:
        record_property("native_comparison", f"task/{provider}/{name}")


@pytest.mark.parametrize("engine", ["rust", "python"])
def test_singleton_provider_logs(tmp_path: Path, engine: str) -> None:
    """Exercise both provider clients without making API calls."""
    root = Path(__file__).resolve().parents[2]
    cli_path = (
        root / "rust/target/release" / ("anvil.exe" if os.name == "nt" else "anvil")
    )
    targets = [
        {
            "name": name,
            "provider": {
                "name": name,
                "mode": mode,
                "options": {"token_env": "TEST_ANVIL_TOKEN", **options},
            },
            "tasks": [{"name": "noop"}],
        }
        for name, mode, options in [
            ("pagerduty", "account", {}),
            (
                "jfrogartifactory",
                "instance",
                {"url": "https://example.invalid/artifactory"},
            ),
        ]
    ]
    config = tmp_path / "singleton.yaml"
    config.write_text(
        yaml.safe_dump({"schema_version": 2, "targets": targets}), encoding="utf-8"
    )
    run = subprocess.run(
        [
            cli_path,
            "run",
            "--config-file",
            config.name,
            "--engine",
            engine,
            "--dry-run",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "ANVIL_PYTHON": sys.executable
            if engine == "python"
            else str(tmp_path / "missing"),
            "PYTHONPATH": str(root / "src"),
            "TEST_ANVIL_TOKEN": "fixture-secret",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert run.returncode == 0, run.stderr
    assert "fixture-secret" not in run.stderr + run.stdout
    for name in ("pagerduty", "jfrogartifactory"):
        assert_provider_logs(run.stderr, name, name, 1)


def test_mixed_aws_azure_and_cloudflare_run_and_rerun(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Share one run and keep each failed target's scheduler when rerunning."""
    monkeypatch.chdir(tmp_path)
    aws = _configure_provider("aws", request, monkeypatch, tmp_path)
    azure = _configure_provider("azure", request, monkeypatch, tmp_path)
    native_aws = Mock(wraps=_rust_engine.run_rust_aws_target)
    prepared_rust = Mock(wraps=_rust_provider.execute_prepared_provider)
    monkeypatch.setattr(_rust_engine, "run_rust_aws_target", native_aws)
    monkeypatch.setattr(_rust_provider, "execute_prepared_provider", prepared_rust)
    monkeypatch.setattr(AwsResponses, "fail_region", "us-east-1")
    monkeypatch.setenv("CF_MIXED_TEST_TOKEN", "fixture-token")
    monkeypatch.setattr(
        CloudflareSessionFactory, "validate_client", lambda *_, **__: None
    )
    monkeypatch.setattr(
        CloudflareSessionFactory,
        "create_session",
        lambda *_, **__: SimpleNamespace(client=None),
    )
    monkeypatch.setattr(
        CloudflareSessionFactory, "close_session", lambda *_, **__: None
    )
    config = tmp_path / "mixed.yaml"
    document = {
        "schema_version": 2,
        "max_parallel_targets": 2,
        "targets": [
            {"name": "azure", **azure, "tasks": [{"name": "noop"}]},
            {"name": "aws", **aws, "tasks": [{"name": "count_vpc"}]},
            {
                "name": "cloudflare",
                "provider": {
                    "name": "cloudflare",
                    "mode": "accounts",
                    "options": {"api_token_env": "CF_MIXED_TEST_TOKEN"},
                },
                "include": ["a" * 32],
                "tasks": [{"id": "check", "name": "noop_fail"}],
            },
        ],
    }
    config.write_text(yaml.safe_dump(document), encoding="utf-8")
    assert (
        _invoke(
            monkeypatch,
            "run",
            "--config-file",
            str(config),
            "--engine",
            "rust",
            "--dry-run",
            "--progress",
            "bar",
        )
        == 1
    )

    parent = tmp_path / "results/mixed"
    previous: set[Path] = set()
    run = _latest_run(parent, previous)
    target_engines = {"azure": "rust", "aws": "rust", "cloudflare": "python"}

    def check_run(path: Path, expected: dict[str, str]) -> None:
        summary = json.loads((path / "summary.json").read_text(encoding="utf-8"))
        assert summary["engine"] == "mixed"
        assert summary["target_engines"] == expected
        assert [target["target"] for target in summary["targets"]] == list(expected)
        assert {
            file.stem: json.loads(file.read_bytes())["engine"]
            for file in (path / "targets").glob("*.json")
        } == expected
        records = [
            json.loads(line)
            for line in (path / "results.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert {row["target"]: row["engine"] for row in records} == expected
        assert all(row["dry_run"] for row in records)

    check_run(run, target_engines)
    monkeypatch.setattr(AwsResponses, "fail_region", None)
    document["targets"][2]["tasks"][0]["name"] = "noop"
    config.write_text(yaml.safe_dump(document), encoding="utf-8")
    assert (
        _invoke(
            monkeypatch,
            "results",
            "--results-file",
            str(run / "results.jsonl"),
            "--rerun",
        )
        == 0
    )
    check_run(_latest_run(parent, previous), {"aws": "rust", "cloudflare": "python"})
    assert [call.kwargs["target"].name for call in native_aws.call_args_list] == [
        "aws",
        "aws",
    ]
    assert [call.kwargs["target"].name for call in prepared_rust.call_args_list] == [
        "azure"
    ]


def _assert_field_order(actual: object, expected: object, path: str = "$") -> None:
    """Check serialized object order at every level, independent of timing values."""
    if isinstance(expected, dict):
        assert isinstance(actual, dict), path
        assert list(actual) == list(expected), path
        for key, value in expected.items():
            _assert_field_order(actual[key], value, f"{path}.{key}")
    elif isinstance(expected, list):
        assert isinstance(actual, list), path
        for index, (item, reference) in enumerate(zip(actual, expected, strict=True)):
            _assert_field_order(item, reference, f"{path}[{index}]")


@pytest.mark.parametrize("denied", [False, True])
def test_standalone_matches_python_writer(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    denied: bool,
) -> None:
    """Compare both writers with the same native engine and local AWS fixture."""
    from test_aws_workflow import standalone_cli

    monkeypatch.chdir(tmp_path)
    settings = _configure_provider("aws", request, monkeypatch, tmp_path)
    environment = request.getfixturevalue("aws_environment")
    monkeypatch.setattr(AwsResponses, "deny_base_identity", denied)
    config = tmp_path / "inventory.yaml"
    target = {**settings, "name": "inventory", "tasks": [{"name": "count_vpc"}]}
    config.write_text(
        yaml.safe_dump({"schema_version": 2, "targets": [target]}), encoding="utf-8"
    )
    args = ("run", "--engine", "rust", "--config-file", str(config), "--dry-run")
    root = tmp_path / "results/inventory"
    previous: set[Path] = set()

    def read_run() -> object:
        run = _latest_run(root, previous)
        return {
            "targets": [
                json.loads(path.read_bytes())
                for path in (run / "targets").glob("*.json")
            ],
            "summary": json.loads((run / "summary.json").read_bytes()),
            "rows": [
                json.loads(row)
                for row in (run / "results.jsonl").read_bytes().splitlines()
            ],
        }

    assert _invoke(monkeypatch, *args) == int(denied)
    expected = read_run()
    result = standalone_cli(config, environment, *args)
    assert result.returncode == int(denied), result.stderr
    actual = read_run()
    assert _normalize(actual) == _normalize(expected)
    _assert_field_order(actual, expected)


def test_standalone_noop_field_order(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compare native AWS smoke output to Python, including provider and task data."""
    from test_aws_workflow import standalone_cli

    monkeypatch.chdir(tmp_path)
    settings = _configure_provider("aws", request, monkeypatch, tmp_path)
    target = {**settings, "name": "smoke", "tasks": [{"name": "noop"}]}
    config = tmp_path / "noop.yaml"
    config.write_text(
        yaml.safe_dump({"schema_version": 2, "targets": [target]}), encoding="utf-8"
    )
    args = ("run", "--config-file", str(config), "--dry-run")
    previous: set[Path] = set()
    root = tmp_path / "results/noop"
    assert _invoke(monkeypatch, *args, "--engine", "python") == 0
    reference = _latest_run(root, previous)
    result = standalone_cli(config, request.getfixturevalue("aws_environment"), *args)
    assert result.returncode == 0, result.stderr
    native = _latest_run(root, previous)

    def records(directory: Path, name: str) -> list[dict]:
        data = (directory / name).read_bytes()
        if name.endswith(".jsonl"):
            return [json.loads(line) for line in data.splitlines()]
        return [json.loads(data)]

    for filename in ("summary.json", "targets/smoke.json", "results.jsonl"):
        expected = records(reference, filename)
        actual = records(native, filename)
        for records_for_engine, engine in ((actual, "rust"), (expected, "python")):
            for record in records_for_engine:
                assert list(record)[-1] == "engine"
                assert record["engine"] == engine
        if filename == "summary.json":
            for items, impl in ((actual, "rust"), (expected, "python")):
                assert items[0]["targets"][0]["task_engines"] == [impl]
                items[0]["targets"][0]["task_engines"] = []
        if filename == "targets/smoke.json":
            for items, impl in ((actual, "rust"), (expected, "python")):
                assert items[0]["provider_engine"] == impl
                assert items[0]["entities"][0]["tasks"][0]["task_engine"] == impl
        _assert_field_order(actual, expected, filename)
        assert _normalize(actual) == _normalize(expected)


def test_conflicting_rerun_history_stops_before_execution(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A legacy Python failure for the same target cannot silently switch engines."""
    monkeypatch.chdir(tmp_path)
    settings = _configure_provider("aws", request, monkeypatch, tmp_path)
    config = tmp_path / "history.yaml"
    target = {**settings, "name": "inventory", "tasks": [{"name": "count_vpc"}]}
    config.write_text(
        yaml.safe_dump({"schema_version": 2, "targets": [target]}), encoding="utf-8"
    )
    path = tmp_path / "results.jsonl"
    record = {
        "config_file_resolved": str(config),
        "record_type": "entity",
        "target": "inventory",
        "entity_id": ACCOUNT,
        "status": "error",
    }
    path.write_text(
        json.dumps(record) + "\n" + json.dumps({**record, "engine": "rust"}),
        encoding="utf-8",
    )
    assert _invoke(monkeypatch, "results", "--rerun", "--results-file", str(path)) == 1
    assert "Conflicting failure engines" in capsys.readouterr().err
    assert not AwsResponses.calls


def test_aws_rerun_routes_each_target_by_history(
    tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep a legacy Python target on Python alongside a Rust target in one AWS file."""
    monkeypatch.chdir(tmp_path)
    settings = _configure_provider("aws", request, monkeypatch, tmp_path)
    config = tmp_path / "mixed-history.yaml"
    target = {**settings, "tasks": [{"name": "count_vpc"}], "dry_run": True}
    targets = [{**target, "name": name} for name in ("native", "legacy")]
    config.write_text(
        yaml.safe_dump({"schema_version": 2, "targets": targets}), encoding="utf-8"
    )
    record = {
        "config_file_resolved": str(config),
        "record_type": "entity",
        "entity_id": ACCOUNT,
        "status": "error",
    }
    history = tmp_path / "history.jsonl"
    history.write_text(
        json.dumps({**record, "target": "legacy"})
        + "\n"
        + json.dumps({**record, "target": "native", "engine": "rust"}),
        encoding="utf-8",
    )
    native = Mock(wraps=_rust_engine.run_rust_aws_target)
    monkeypatch.setattr(_rust_engine, "run_rust_aws_target", native)
    assert (
        _invoke(monkeypatch, "results", "--rerun", "--results-file", str(history)) == 0
    )
    assert [call.kwargs["target"].name for call in native.call_args_list] == ["native"]
    (run,) = (tmp_path / "results/mixed-history").iterdir()
    summary = json.loads((run / "summary.json").read_bytes())
    assert summary["target_engines"] == {"native": "rust", "legacy": "python"}
