"""Offline PagerDuty integration checks with the standalone CLI."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from parity_artifacts import assert_provider_logs

from anvil.actions import ActionRecorder
from anvil.providers.pagerduty.tasks import remove_user

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "rust/target/release" / ("anvil.exe" if os.name == "nt" else "anvil")


def invoke(
    directory: Path, *args: str, token: str = "fixture-secret"
) -> subprocess.CompletedProcess[str]:
    """Prevent interpreter and credential discovery outside the fixture."""
    (directory / ".git").mkdir(exist_ok=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("ANVIL_", "PAGERDUTY_", "VIRTUAL_ENV"))
    }
    env.update(
        PATH=str(directory),
        HOME=str(directory),
        USERPROFILE=str(directory),
        FIXTURE_TOKEN=token,
    )
    return subprocess.run(
        [CLI, *args], cwd=directory, env=env, text=True, capture_output=True, timeout=20
    )


@pytest.mark.parametrize(
    ("origin", "auth"),
    [
        ("https://api.eu.pagerduty.com", "bearer"),
        ("https://api.pagerduty.com", "token"),
        ("https://custom.invalid:8443", "token"),
        ("https://custom.invalid:8443", "bearer"),
    ],
)
def test_cleanup_parity(
    record_property, tmp_path: Path, origin: str, auth: str
) -> None:
    """Compare planned removals and action order without contacting PagerDuty."""
    (tmp_path / "anvil.toml").write_text(
        f'[providers.pagerduty.demo]\ntoken_env="FIXTURE_TOKEN"\napi_url="{origin}/"\nauth_type="{auth}"\nsubdomain="Acme"\n',
        encoding="utf-8",
    )
    metadata: dict[str, object] = {"users": [" P1 ", "P2", "P1"]}
    target = {
        "name": "example",
        "provider": {
            "name": "pagerduty",
            "mode": "account",
            "options": {"profile": "demo"},
        },
        "tasks": [{"name": "remove_user", "metadata": metadata}],
        "dry_run": True,
    }
    (tmp_path / "example.yaml").write_text(
        json.dumps({"schema_version": 2, "targets": [target]}), encoding="utf-8"
    )
    args = ("--config-file", "example.yaml")
    assert invoke(tmp_path, "validate", *args, token="").returncode == 0
    missing = invoke(tmp_path, "validate", "--auth", *args, token="")
    assert missing.returncode == 1 and "FIXTURE_TOKEN" in missing.stdout
    checked = invoke(tmp_path, "validate", "--auth", *args)
    assert (
        checked.returncode == 0
        and "fixture-secret" not in checked.stdout + checked.stderr
    )
    result = invoke(tmp_path, "run", "--engine", "rust", "--dry-run", *args)
    assert result.returncode == 0, result.stderr
    assert_provider_logs(missing.stderr, "pagerduty", "example", auth="failed")
    assert_provider_logs(checked.stderr, "pagerduty", "example")
    assert_provider_logs(result.stderr, "pagerduty", "example", 1)
    (log,) = (tmp_path / "results/example").glob("*/results.jsonl")
    assert b"fixture-secret" not in log.read_bytes()
    row = next(
        item
        for item in map(json.loads, log.read_bytes().splitlines())
        if item["record_type"] == "task"
    )
    actions = ActionRecorder([])
    expected = remove_user.run(
        provider="pagerduty",
        execution_target_id="acme",
        execution_target_name="acme",
        execution_target_type="account",
        region="global",
        session=None,
        dry_run=True,
        metadata=metadata,
        dependency_data={},
        actions=actions,
    )
    assert row["result"] == expected and row["actions"] == actions.actions
    assert row["task_engine"] == row["provider_engine"] == "rust"
    record_property("native_comparison", "task/pagerduty/" + row["task_name"])
    assert row["entity_metadata"] == {
        "pagerduty_account": "acme",
        "pagerduty_api_url": origin,
        "pagerduty_auth_type": auth,
    }


def test_examples(tmp_path: Path) -> None:
    """The standalone CLI validates all shipped PagerDuty examples."""
    examples = sorted((ROOT / "examples").glob("*-pagerduty-*.yaml"))
    assert len(examples) >= 4
    result = invoke(tmp_path, "validate", "--config-file", *map(str, examples))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "origin",
    [
        "http://custom.invalid",
        "https://user:fixture-secret@custom.invalid",
        "https://custom.invalid/path",
        "https://custom.invalid?token=fixture-secret",
        "https://custom.invalid#fragment",
        "https://custom.invalid:99999",
        "https://custom.invalid//",
    ],
)
def test_invalid_origin_fails_without_credentials(tmp_path: Path, origin: str) -> None:
    """Reject unsafe origins at plan time without echoing the supplied URL."""
    (tmp_path / "custom.yaml").write_text(
        "schema_version: 2\ntargets:\n  - name: test\n"
        "    provider:\n      name: pagerduty\n      mode: account\n"
        f"      options: {{api_url: '{origin}'}}\n"
        "    tasks: [{name: list_user}]\n",
        encoding="utf-8",
    )
    result = invoke(tmp_path, "validate", "--config-file", "custom.yaml", token="")
    assert result.returncode == 1
    assert "HTTPS origin" in result.stderr
    assert "fixture-secret" not in result.stdout + result.stderr
