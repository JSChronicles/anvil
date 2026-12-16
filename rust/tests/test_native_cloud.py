"""Exercise the native cloud task selection from the normal Anvil CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from anvil import _rust_cloud, cli, runner
from anvil._rust_engine import _find_executable
from anvil.descriptors import TargetDescriptor
from anvil.results import EngineState


@pytest.fixture(autouse=True)
def executable() -> None:
    """Require the locally built Rust workflow executable."""
    try:
        _find_executable()
    except FileNotFoundError:
        pytest.skip("build the Rust workflow executable first")


def test_datadog_native_dry_run_and_rerun(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Run a Datadog stock task in Rust and keep its rerun scoped to the organization."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DD_FIXTURE_API_KEY", "fixture-api-key")
    monkeypatch.setenv("DD_FIXTURE_APP_KEY", "fixture-app-key")
    calls = []

    def auth_probe(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(_rust_cloud, "_operation", auth_probe)
    config = tmp_path / "workflow.yaml"
    document = {
        "schema_version": 2,
        "targets": [
            {
                "name": "datadog-fixture",
                "provider": {
                    "name": "datadog",
                    "mode": "organization",
                    "options": {
                        "site": "datadoghq.eu",
                        "api_key_env": "DD_FIXTURE_API_KEY",
                        "app_key_env": "DD_FIXTURE_APP_KEY",
                    },
                },
                "tasks": [
                    {"id": "probe", "name": "noop"},
                    {
                        "id": "disable",
                        "name": "disable_user",
                        "depends_on": ["probe"],
                        "dependency_data": {
                            "probe": {"task_id": "probe", "path": "result.message"}
                        },
                    },
                ],
            }
        ],
    }
    config.write_text(yaml.safe_dump(document), encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv",
        ["anvil", "run", "--config-file", str(config), "--engine", "rust", "--dry-run"],
    )
    with pytest.raises(SystemExit) as failed:
        cli.main()
    assert failed.value.code == 1
    (first,) = (tmp_path / "results/workflow").iterdir()
    artifact = json.loads(
        (first / "targets/datadog-fixture.json").read_text(encoding="utf-8")
    )
    assert (
        artifact["entities"][0]["tasks"][1]["error"]
        == "disable_user requires metadata.users to be a non-empty array"
    )

    document["targets"][0]["tasks"][1]["metadata"] = {"users": ["fixture-user"]}
    config.write_text(yaml.safe_dump(document), encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv",
        ["anvil", "results", "--results-file", str(first / "results.jsonl"), "--rerun"],
    )
    with pytest.raises(SystemExit) as rerun:
        cli.main()
    assert rerun.value.code == 0
    (second,) = set(first.parent.iterdir()) - {first}
    summary = json.loads((second / "summary.json").read_text(encoding="utf-8"))
    assert summary["engine"] == "rust"
    assert (
        summary["auth"][0]["source"]
        == "environment:DD_FIXTURE_API_KEY+DD_FIXTURE_APP_KEY"
    )
    artifact = json.loads(
        (second / "targets/datadog-fixture.json").read_text(encoding="utf-8")
    )
    assert artifact["dry_run"] is True
    assert artifact["entities"][0]["type"] == "organization"
    assert artifact["entities"][0]["tasks"][1]["result"]["planned_count"] == 1
    assert len(calls) == 2
    assert calls[0]["settings"]["site"] == "datadoghq.eu"


def test_gcp_native_task_uses_target_credentials_file(tmp_path: Path) -> None:
    """Report native credential errors for an explicit project before API calls."""
    malformed = tmp_path / "malformed-adc.json"
    malformed.write_text("{}", encoding="utf-8")
    outcome = runner.run_multiple_targets(
        targets=[
            TargetDescriptor(
                name="gcp-fixture",
                provider="gcp",
                mode="projects",
                include=["fixture-project"],
                provider_options={
                    "credentials_path": str(malformed),
                    "quota_project_id": "quota",
                },
                tasks=[{"name": "get_project_info"}],
            )
        ],
        max_parallel_targets=1,
        cli_dry_run=True,
        cli_include=None,
        cli_exclude=None,
        rust_scheduler=True,
    )
    assert outcome.state is EngineState.COMPLETED_WITH_FAILURES
    assert not outcome.auth_results[0].is_error
    (task,) = outcome.target_results[0].entities[0].tasks
    assert (
        task.error
        == "GCP provider could not build a runtime session from configured credentials"
    )
