"""Compare service account workflows using offline SDK and CLI doubles."""

import json
import logging
import os
import sys
import shutil
import subprocess

import pytest
from parity_artifacts import assert_provider_logs
from test_aws_workflow import BINARY, ROOT, standalone_cli
from test_discovery_parity import native_components, python_components
from tests.providers import test_onepassword_provider as offline

from anvil.descriptors import TargetDescriptor
from anvil.runner import run_multiple_targets


sdk_calls = offline.sdk_calls


@pytest.fixture(scope="module")
def op(tmp_path_factory):
    root = tmp_path_factory.mktemp("op")
    source = root / "fixture.rs"
    source.write_text(
        r"""
use std::{env,fs::OpenOptions,io::Write};
fn main(){
    assert_eq!(env::var("OP_SERVICE_ACCOUNT_TOKEN").unwrap(),"test-token");
    assert!(env::var_os("OP_CONNECT_TOKEN").is_none());
    let args=env::args().skip(1).collect::<Vec<_>>();
    let line=args.join(" ");
    writeln!(OpenOptions::new().create(true).append(true).open("calls").unwrap(),"{}",line).unwrap();
    if std::path::Path::new("deny").exists() && line.starts_with("item delete"){
        eprintln!("test-token secret");
        std::process::exit(1)
    }
    let vault=r#"{"id":"vault-id","name":"Example"}"#;
    let item=r#"{"id":"item-id","title":"Example login","category":"LOGIN","tags":["example"],"vault":{"id":"vault-id"},"created_at":"2025-01-01T00:00:00Z","updated_at":"2025-02-01T00:00:00Z","fields":[{"value":"secret"}]}"#;
    match line.as_str(){
        "whoami --format=json"=>println!("{{}}"),
        "vault list --format=json"=>println!("[{},{{\"id\":\"empty-vault\",\"name\":\"Empty\"}}]",vault),
        "vault get vault-id --format=json"=>println!("{}",vault),
        "item list --vault empty-vault --format=json"=>println!("[]"),
        "item list --vault vault-id --format=json"=>println!("[{}]",item),
        "item list --vault vault-id --format=json --include-archive"=>println!("[{},{}]",item,item.replace("item-id","archived").replace("\"fields\"","\"state\":\"ARCHIVED\",\"fields\"")),
        "item delete item-id --archive --vault vault-id"=>(),
        _=>panic!("unexpected op request"),
    }
}
""",
        encoding="utf-8",
    )
    binary = root / ("op" + BINARY.suffix)
    subprocess.run(["rustc", "--edition=2024", source, "-o", binary], check=True)
    return binary


def native(
    tmp_path,
    op,
    tasks,
    *,
    dry_run=True,
    mode="account",
    failed=False,
    discovery_failed=False,
    **options,
):
    binary = tmp_path / op.name
    shutil.copy2(op, binary)
    target = {
        "name": "fixture",
        "provider": {"name": "1password", "mode": mode},
        "tasks": tasks,
        "dry_run": dry_run,
        **options,
    }
    config = tmp_path / "local.yaml"
    config.write_text(
        json.dumps({"schema_version": 2, "targets": [target]}), encoding="utf-8"
    )
    result = standalone_cli(
        config,
        {"OP_SERVICE_ACCOUNT_TOKEN": "test-token", "OP_CONNECT_TOKEN": "wrong"},
        "run",
        "--config-file",
        config.name,
    )
    assert result.returncode == int(failed or discovery_failed), result.stderr
    (log,) = (tmp_path / "results/local").glob("*/results.jsonl")
    for value in ("test-token", "secret"):
        assert value not in result.stderr + result.stdout + log.read_text(
            encoding="utf-8"
        )
    rows = [
        r
        for r in map(json.loads, log.read_bytes().splitlines())
        if r["record_type"] == "task"
    ]
    assert bool(rows) is not discovery_failed
    assert all(
        r["provider_engine"] == r["task_engine"] == r["engine"] == "rust" for r in rows
    )
    return rows, (tmp_path / "calls").read_text().splitlines(), result.stderr


@pytest.mark.parametrize("dry_run", [True, False])
def test_account_parity(tmp_path, op, sdk_calls, dry_run, record_property, caplog):
    tasks: list[dict[str, object]] = [
        {
            "name": key.name,
            "metadata": {
                "vaults": ["vault-id"],
                "items": ["item-id", "archived"],
                "tags": ["example"],
            },
        }
        for key in sorted(native_components().intersection(python_components()))
        if key.kind == "task" and key.owner == "1password"
    ]
    rows, calls, stderr = native(tmp_path, op, tasks, dry_run=dry_run)
    caplog.set_level(logging.INFO, logger="anvil")
    result = run_multiple_targets(
        targets=[
            TargetDescriptor(
                name="fixture",
                provider="1password",
                mode="account",
                tasks=tasks,
                dry_run=dry_run,
            )
        ],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
    )
    (entity,) = result.target_results[0].entities
    assert len(rows) == len(entity.tasks) == len(tasks)
    for row, task in zip(rows, entity.tasks, strict=True):
        assert row["task_name"] == task.task_name
        assert row["status"] == task.status.value == "success"
        assert row["actions"] == task.actions
        assert row["result"] == task.result
        record_property("native_comparison", f"task/1password/{task.task_name}")
    for output in (stderr, caplog.text):
        assert_provider_logs(output, "1password", "fixture", 1)
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("anvil.providers.") and record.levelname == "INFO"
    ]
    assert messages
    for message in messages:
        assert any(
            "INFO" in line and message in line for line in stderr.splitlines()
        ), (message, stderr)
    assert calls.count("whoami --format=json") == 1
    assert (
        calls.count("item delete item-id --archive --vault vault-id")
        == sdk_calls.count("archive vault-id/item-id")
        == int(not dry_run)
    )


@pytest.mark.parametrize("missing", [True, False])
def test_archive_rejection(tmp_path, op, missing):
    if not missing:
        (tmp_path / "deny").touch()
    items = ["item-id", "unknown"] if missing else ["item-id"]
    rows, calls, _ = native(
        tmp_path,
        op,
        [{"name": "archive_item", "metadata": {"items": items}}],
        mode="vaults",
        include=["vault-id"],
        dry_run=False,
        failed=True,
    )
    assert rows[0]["status"] == "error"
    assert sum(c.startswith("item delete") for c in calls) == int(not missing)


@pytest.mark.parametrize("mode", ["account", "vaults"])
def test_filtered_inventory(tmp_path, op, mode):
    tasks = [
        {
            "name": "list_item",
            "metadata": {"categories": ["LOGIN"], "tags": ["example"]},
        }
    ]
    rows, calls, stderr = native(
        tmp_path, op, tasks, mode=mode, exclude=["empty-vault"]
    )
    assert_provider_logs(
        stderr, "1password", "fixture", 1, candidates=2 if mode == "vaults" else None
    )
    (row,) = rows
    assert row["result"]["vault_ids"] == ["vault-id"]
    assert row["result"]["item_count"] == 1
    assert calls.count("vault list --format=json") == 1
    assert not any("empty-vault" in call for call in calls)


def test_discovery_failure(tmp_path, op, sdk_calls, caplog):
    """Unknown vaults fail during discovery after a successful auth check."""
    tasks: list[dict[str, object]] = [{"name": "list_item"}]
    _, _, stderr = native(
        tmp_path, op, tasks, mode="vaults", exclude=["unknown"], discovery_failed=True
    )
    caplog.set_level(logging.INFO, logger="anvil")
    result = run_multiple_targets(
        targets=[
            TargetDescriptor(
                name="fixture", provider="1password", mode="vaults", tasks=tasks
            )
        ],
        max_parallel_targets=1,
        cli_dry_run=True,
        cli_include=None,
        cli_exclude=["unknown"],
    )
    assert result.has_target_failures
    for output in (stderr, caplog.text):
        assert_provider_logs(
            output, "1password", "fixture", candidates=2, discovery_failed=True
        )


def test_no_selection_expansion(tmp_path, op):
    rows, calls, _ = native(
        tmp_path,
        op,
        [{"name": "list_item", "metadata": {"vaults": ["empty-vault"]}}],
        include=["vault-id"],
        failed=True,
    )
    assert "outside the target selection" in rows[0]["error"]
    assert not any(call.startswith("item list") for call in calls)


def test_no_cli_and_no_python(tmp_path):
    config = tmp_path / "missing.yaml"
    config.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "targets": [
                    {
                        "name": "fixture",
                        "provider": {"name": "1password", "mode": "account"},
                        "tasks": [{"name": "list_vault"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    result = standalone_cli(
        config,
        {"OP_SERVICE_ACCOUNT_TOKEN": "test-token"},
        "run",
        "--config-file",
        config.name,
    )
    assert result.returncode != 0
    assert "test-token" not in result.stderr + result.stdout
    assert "op CLI" in result.stderr


def test_missing_cli_uses_python_sdk(tmp_path):
    """No op executable on PATH, and no access to real SDK or service accounts."""
    package = tmp_path / "onepassword"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "client.py").write_text(
        """
class Client:
    @classmethod
    async def authenticate(cls, **kwargs):
        assert kwargs["auth"] == "test-token"
        return cls()

    @property
    def vaults(self):
        return self

    async def list(self):
        return []

    def _finalizer(self):
        pass
""",
        encoding="utf-8",
    )
    config = tmp_path / "fallback.yaml"
    config.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "targets": [
                    {
                        "name": "fixture",
                        "provider": {"name": "1password", "mode": "account"},
                        "tasks": [{"name": "list_vault"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ANVIL_", "OP_"))}
    env.update(
        PATH=str(tmp_path),
        OP_SERVICE_ACCOUNT_TOKEN="test-token",
        ANVIL_PYTHON=sys.executable,
        PYTHONPATH=os.pathsep.join([str(tmp_path), str(ROOT / "src")]),
    )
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
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    (log,) = (tmp_path / "results/fallback").glob("*/results.jsonl")
    (row,) = [
        r
        for r in map(json.loads, log.read_bytes().splitlines())
        if r["record_type"] == "task"
    ]
    assert row["task_engine"] == row["provider_engine"] == "python"
    assert row["result"] == {"vault_count": 0, "vaults": []}
