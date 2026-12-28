"""Exercise runtime discovery, cached compilation, and deployment of Rust components."""

import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from collections.abc import Iterator
from pathlib import Path

import pytest
from parity_artifacts import assert_provider_logs
from test_aws_workflow import ACCOUNT, aws_environment  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
CLI = ROOT / f"rust/target/release/anvil{EXE}"

TASK = """
use anvil_task_contract::{Invocation,TaskResult};
pub fn run(call: &Invocation) -> TaskResult {
    TaskResult::success(call,serde_json::json!({"version":1,"dry":call.dry_run,"region":call.region}))
}
"""
PROVIDER = """
use serde_json::{json, Value};
pub fn run(request:&Value)->anvil_task_contract::ProtocolResult<Value>{
    if request["target"]["provider"]["mode"]!="devices" {return Err("expected devices".into())}
    if request["operation"]=="auth" {return Ok(json!({"status":"success"}));}
    Ok(json!({"targets":[{"id":"test-a"},{"id":"test-b"}]}))
}
"""
PROCESSOR = """
use serde_json::{json,Value};
pub fn run(request:&Value)->anvil_task_contract::ProtocolResult<Value>{
    Ok(json!({"result":request["target_results"][0]["entities"][0]["tasks"][0]["result"]}))
}
"""
CONFIG = """
schema_version: 2
targets:
  - name: fixture
    provider: {name: localdemo, mode: devices}
    regions: [east]
    include: [test-a]
    tasks: [{name: inspect_device, id: inspect}]
    post_run: [{processor: render_device, output: summary.json}]
"""


def run_cli(
    root: Path, env: dict[str, str], *args: str, ok: bool = True
) -> subprocess.CompletedProcess[str]:
    """Call the actual public front end."""
    result = subprocess.run(
        [CLI, *args],
        cwd=root,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=180,
    )
    assert (result.returncode == 0) == ok, (result.stdout, result.stderr)
    return result


@pytest.fixture
def folders(tmp_path: Path) -> Iterator[dict[str, str]]:
    """Use a private trusted directory without touching user-installed plugins."""
    env = {**os.environ, "ANVIL_DEV_ROOT": str(tmp_path), "CARGO_NET_OFFLINE": "true"}
    for key in (
        "ANVIL_PYTHON",
        "ANVIL_COMPONENT_ROOT",
        "ANVIL_RUST_ENGINE",
        "PYTHONPATH",
    ):
        env.pop(key, None)
    provider = tmp_path / "providers/localdemo"
    (provider / "tasks").mkdir(parents=True)
    (tmp_path / "processors").mkdir()
    (provider / "provider.rs").write_text(PROVIDER, encoding="utf-8")
    (provider / "tasks/inspect_device.rs").write_text(TASK, encoding="utf-8")
    (tmp_path / "processors/render_device.rs").write_text(PROCESSOR, encoding="utf-8")
    (tmp_path / "config.yaml").write_text(CONFIG, encoding="utf-8")
    with TemporaryDirectory(dir=ROOT / "rust/target") as cache:
        env["ANVIL_COMPONENT_CACHE"] = cache
        yield env


def test_edit_and_deploy(tmp_path: Path, folders: dict[str, str]) -> None:
    """A new task should run on the next invocation without rebuilding Anvil."""
    env = folders
    cache = Path(env["ANVIL_COMPONENT_CACHE"])
    for kind, name in [
        ("tasks", "inspect_device"),
        ("providers", "localdemo"),
        ("processors", "render_device"),
    ]:
        assert name in run_cli(tmp_path, env, "list", "--" + kind).stdout
    assert not any(cache.iterdir())
    (tmp_path / "Cargo.toml").write_text(
        '[dependencies]\nsha2 = "0.11"\n', encoding="utf-8"
    )
    args = ("run", "--config-file", "config.yaml", "--dry-run")
    seen: set[Path] = set()

    def check(version: int, implementation: str = "rust") -> Path:
        root = tmp_path / "results/config"
        (run,) = set(root.iterdir()) - seen
        seen.add(run)
        report = json.loads((run / "reports/fixture-summary.json").read_bytes())
        assert report == {"result": {"version": version, "dry": True, "region": "east"}}
        rows = [
            json.loads(line)
            for line in (run / "results.jsonl").read_bytes().splitlines()
        ]
        assert [row["entity_id"] for row in rows] == ["test-a", "test-a"]
        target = json.loads((run / "targets/fixture.json").read_bytes())
        assert list(target) == [
            "target",
            "provider",
            "provider_engine",
            "generated_at",
            "dry_run",
            "total_entities",
            "tasks",
            "entities",
            "error",
            "engine",
        ]
        assert target["provider_engine"] == rows[1]["provider_engine"] == implementation
        assert (
            target["entities"][0]["tasks"][0]["task_engine"]
            == rows[1]["task_engine"]
            == implementation
        )
        summary = json.loads((run / "summary.json").read_bytes())["targets"][0]
        assert summary["task_engines"] == [implementation]
        assert summary["processors"] == [
            {
                "name": "render_device",
                "processor_engine": implementation,
                "status": "success",
            }
        ]
        for payload in (target["entities"][0]["tasks"][0], rows[1], report):
            assert list(payload["result"]) == ["version", "dry", "region"]
        return run

    assert "Building" in run_cli(tmp_path, env, *args).stderr
    first = check(1)
    cached = run_cli(tmp_path, env, *args)
    assert "Building" not in cached.stderr
    assert_provider_logs(cached.stderr, "localdemo", "fixture", 1, candidates=2)
    check(1)
    task = tmp_path / "providers/localdemo/tasks/inspect_device.rs"
    helper = task.with_name("_version.rs")
    helper.write_text("2", encoding="utf-8")
    task.write_text(
        TASK.replace('"version":1', '"version":include!("_version.rs")'),
        encoding="utf-8",
    )
    assert run_cli(tmp_path, env, *args).stderr.count("Building") == 1
    check(2)
    helper.write_text("3", encoding="utf-8")
    assert run_cli(tmp_path, env, *args).stderr.count("Building") == 1
    check(3)
    run_cli(
        tmp_path,
        env,
        "results",
        "--results-dir",
        str(first),
        "--processor",
        "render_device",
        "--output",
        "again.json",
    )
    assert (
        json.loads((first / "reports/again.json").read_bytes())["result"]["version"]
        == 1
    )
    deployed = tmp_path / "production"
    run_cli(tmp_path, env, "build-components", "--output", str(deployed))
    task.write_text("bad rust", encoding="utf-8")
    assert "build failed" in run_cli(tmp_path, env, *args, ok=False).stderr
    assert set((tmp_path / "results/config").iterdir()) == seen
    prod = {
        **env,
        "ANVIL_DEV_ROOT": "",
        "ANVIL_COMPONENT_ROOT": str(deployed),
        "PATH": str(deployed),
    }
    run_cli(tmp_path, prod, *args)
    check(3, "external")


def test_component_logs(tmp_path: Path, folders: dict[str, str]) -> None:
    """Render shared Python and Rust events above progress and filter plain logs."""
    import logging

    from anvil._worker_logging import WorkerFormatter

    event = WorkerFormatter().format(
        logging.LogRecord(
            "plugin", logging.ERROR, "plugin.py", 42, "failed 10.0.0.1", (), None
        )
    )
    task = tmp_path / "providers/localdemo/tasks/inspect_device.rs"
    task.write_text(
        TASK.replace(
            "    TaskResult::success",
            '    anvil_task_contract::log("WARNING", "account 123456789012");\n'
            '    eprintln!("DEBUG hidden");\n'
            f'    eprintln!("{{}}", r#"{event}"#);\n'
            "    TaskResult::success",
        ),
        encoding="utf-8",
    )
    env = {**folders, "TERM": "xterm-256color", "COLUMNS": "96"}
    env.pop("NO_COLOR", None)
    args = ("run", "--config-file", "config.yaml", "--dry-run", "--progress")
    run = run_cli(tmp_path, env, *args, "bar")
    assert not run.stdout and "anvil-log " not in run.stderr
    assert "\x1b[33mWARNING" in run.stderr and "inspect_device.rs:" in run.stderr
    assert "\x1b[1;36m123456789012" in run.stderr
    assert "\x1b[1;31mERROR" in run.stderr and "plugin.py:42" in run.stderr
    assert "\x1b[1;36m10.0.0.1" in run.stderr
    assert "hidden" not in run.stderr
    assert run.stderr.index("plugin.py:42") < run.stderr.rindex("✓ complete")
    plain = run_cli(tmp_path, env, *args, "off", "--log-level", "ERROR")
    assert "failed 10.0.0.1" in plain.stderr and "plugin.py:42" in plain.stderr
    assert "WARNING" not in plain.stderr and "\x1b" not in plain.stderr
    assert "anvil-log " not in plain.stderr and "hidden" not in plain.stderr


def test_retry_after_task_edit(tmp_path: Path, folders: dict[str, str]) -> None:
    """Keep failure reports opt-in and use the edited task on retry."""
    task = tmp_path / "providers/localdemo/tasks/inspect_device.rs"
    task.write_text(
        """
use anvil_task_contract::{Invocation,TaskResult};
pub fn run(call:&Invocation)->TaskResult {
    eprintln!("device unavailable");
    TaskResult::failure(call, "fixture failure".into())
}
""",
        encoding="utf-8",
    )
    config = CONFIG.replace(
        "output: summary.json}",
        "output: summary.json}, {processor: render_device, output: failure.json, run_on_failure: true}",
    )
    (tmp_path / "config.yaml").write_text(config, encoding="utf-8")
    run = run_cli(
        tmp_path,
        {**folders, "NO_COLOR": "1", "COLUMNS": "96"},
        "run",
        "--config-file",
        "config.yaml",
        "--dry-run",
        "--progress",
        "bar",
        ok=False,
    )
    assert "device unavailable" in run.stderr
    assert "1/1" in run.stderr and "✗ failed · " in run.stderr
    assert "anvil-progress " not in run.stderr
    root = tmp_path / "results/config"
    (first,) = root.iterdir()
    assert not (first / "reports/fixture-summary.json").exists()
    assert (first / "reports/fixture-failure.json").is_file()
    task.write_text(TASK, encoding="utf-8")
    run_cli(
        tmp_path,
        folders,
        "results",
        "--rerun",
        "--results-file",
        str(first / "results.jsonl"),
    )
    (second,) = set(root.iterdir()) - {first}
    entity, result = map(
        json.loads, (second / "results.jsonl").read_bytes().splitlines()
    )
    assert entity["entity_id"] == "test-a"
    assert result["task_id"] == "inspect" and result["status"] == "success"
    assert result["result"]["dry"] is True


def test_source_requires_trust_and_respects_provider(
    tmp_path: Path, folders: dict[str, str]
) -> None:
    """The working directory and production directory never authorize source builds."""
    # Assert standalone diagnostics even when pytest is launched inside uv.
    folders.pop("VIRTUAL_ENV", None)
    folders["PATH"] = str(tmp_path)
    env = {**folders, "ANVIL_DEV_ROOT": "", "ANVIL_COMPONENT_ROOT": str(tmp_path)}
    assert "inspect_device" not in run_cli(tmp_path, env, "list", "--tasks").stdout
    disabled = run_cli(tmp_path, env, "run", "--config-file", "config.yaml", ok=False)
    assert "unknown native provider" in disabled.stderr
    wrong_provider = CONFIG.replace("localdemo", "aws").replace(
        "devices", "organization"
    )
    (tmp_path / "other.yaml").write_text(wrong_provider, encoding="utf-8")
    rejected = run_cli(
        tmp_path, folders, "run", "--config-file", "other.yaml", ok=False
    )
    assert "unknown native task" in rejected.stderr
    assert not any(Path(folders["ANVIL_COMPONENT_CACHE"]).iterdir())


def test_aws_folder_and_python_task(
    tmp_path: Path, folders: dict[str, str], request: pytest.FixtureRequest
) -> None:
    """Execute an AWS task by name and then mix it with a Python dependency consumer."""
    fixture_env = request.getfixturevalue("aws_environment")
    env = {
        **{
            key: value
            for key, value in folders.items()
            if not key.upper().startswith("AWS_")
        },
        **{
            key: value
            for key, value in fixture_env.items()
            if key.startswith("AWS_") or key == "NO_PROXY"
        },
    }
    tasks = tmp_path / "providers/aws/tasks"
    tasks.mkdir(parents=True)
    (tasks / "report_vpc_count.rs").write_text(
        """
use anvil_task_contract::{Invocation,TaskResult};
pub fn run(call:&Invocation)->TaskResult {
    assert!(call.aws_session.is_some());
    TaskResult::success(call,serde_json::json!({"vpc_count": call.dependency_data["vpc_count"]}))
}
""",
        encoding="utf-8",
    )
    workflow = (
        (ROOT / "rust/examples/mixed-plugin-workflow.yaml")
        .read_text(encoding="utf-8")
        .replace("profile: chronicles", "profile: fixture")
    )
    (tmp_path / "aws.yaml").write_text(
        workflow.split("      - name: noop")[0], encoding="utf-8"
    )
    args = ("run", "--include", ACCOUNT, "--config-file", "aws.yaml")
    run_cli(tmp_path, env, *args)
    (first,) = (tmp_path / "results/aws").iterdir()
    (tmp_path / "aws.yaml").write_text(
        workflow.replace("name: noop", "name: count_subnets_with_timings"),
        encoding="utf-8",
    )
    env.update(ANVIL_PYTHON=sys.executable, PYTHONPATH=str(ROOT / "src"))
    run_cli(tmp_path, env, *args)
    (second,) = set((tmp_path / "results/aws").iterdir()) - {first}
    rows = [
        json.loads(line)
        for line in (second / "results.jsonl").read_bytes().splitlines()
    ]
    assert [row["task_id"] for row in rows[1:4]] == [
        "count_vpc",
        "report",
        "count_subnets_with_timings",
    ]
    assert rows[3]["result"]["summary"]["total_subnets"] == 1
    assert rows[2]["result"]["vpc_count"] == rows[1]["result"]["vpc_count"]
    assert all(row["status"] == "success" for row in rows)


def test_python_bridge_folders(tmp_path: Path, folders: dict[str, str]) -> None:
    """The same Rust components integrate into the existing Python catalog."""
    env = {**folders, "ANVIL_PYTHON": sys.executable, "PYTHONPATH": str(ROOT / "src")}
    (tmp_path / "processors/render_device.rs").write_text(
        """
use anvil_task_contract::{ProcessorRunContext, ProtocolResult};
use serde_json::{Value, json};

pub fn run(context: &ProcessorRunContext) -> ProtocolResult<Value> {
    assert_eq!(context.summary_path, context.run_dir.join("summary.json"));
    assert!(context.summary_path.is_file());
    assert!(context.output.as_ref().unwrap().starts_with(context.run_dir.join("reports")));
    assert_eq!(context.target_result_paths.len(), 1);
    assert!(context.target_result_paths["fixture"].is_file());
    if let Some(target) = context.target_result() {
        assert_eq!(context.target_name.as_deref(), Some("fixture"));
        assert_eq!(context.target_result_path(), Some(context.target_result_paths["fixture"].as_path()));
        assert_eq!(context.metadata["title"], "Devices");
        assert_eq!(context.target_metadata["team"], "operations");
        return Ok(json!({"result": target["entities"][0]["tasks"][0]["result"]}));
    }
    assert!(context.target_name.is_none());
    assert!(context.target_result_path().is_none());
    assert!(context.target_metadata.is_empty());
    Ok(json!({"targets": context.target_results.len(), "state": context.summary["state"]}))
}
""",
        encoding="utf-8",
    )
    (tmp_path / "config.yaml").write_text(
        CONFIG.replace(
            "    regions:", "    metadata: {team: operations}\n    regions:"
        ).replace(
            "output: summary.json", "output: summary.json, metadata: {title: Devices}"
        ),
        encoding="utf-8",
    )
    assert "inspect_device" in run_cli(tmp_path, env, "list", "--tasks").stdout
    assert not any(Path(env["ANVIL_COMPONENT_CACHE"]).iterdir())
    run_cli(
        tmp_path,
        env,
        "validate",
        "--tasks",
        "inspect_device",
        "--processors",
        "render_device",
        "--providers",
        "localdemo",
    )
    run_cli(
        tmp_path,
        {**env, "ANVIL_PYTHON": str(tmp_path / "missing-python")},
        "run",
        "--config-file",
        "config.yaml",
        "--dry-run",
    )
    (report,) = (tmp_path / "results/config").glob("*/reports/fixture-summary.json")
    assert json.loads(report.read_bytes())["result"]["version"] == 1
    run_cli(
        tmp_path,
        env,
        "run",
        "--config-file",
        "config.yaml",
        "--dry-run",
        "--engine",
        "python",
    )
    reports = list((tmp_path / "results/config").glob("*/reports/fixture-summary.json"))
    assert len(reports) == 2
    for report in reports:
        assert json.loads(report.read_bytes())["result"]["version"] == 1
        run_cli(
            tmp_path,
            env,
            "results",
            "--results-dir",
            str(report.parents[1]),
            "--processor",
            "render_device",
            "--output",
            "all.json",
        )
        assert json.loads(report.with_name("all.json").read_bytes()) == {
            "targets": 1,
            "state": "completed_success",
        }


def test_cloudtrail_post_run(tmp_path: Path, folders: dict[str, str]) -> None:
    """Render an entity task from YAML with no Python bridge or AWS access."""
    task = tmp_path / "providers/localdemo/tasks/list_non_org_cloudtrail.rs"
    task.write_text(
        TASK.replace('"version":1', '"trails":[{"trail_name":"Example"}]'),
        encoding="utf-8",
    )
    config = CONFIG.replace("inspect_device", "list_non_org_cloudtrail").replace(
        "render_device, output: summary.json",
        'non_org_cloudtrail_html_report, output: trails.html, metadata: {title: "<Audit> & __DATA__"}',
    )
    (tmp_path / "config.yaml").write_text(config, encoding="utf-8")
    run_cli(tmp_path, folders, "run", "--config-file", "config.yaml", "--dry-run")
    (report,) = (tmp_path / "results/config").glob("*/reports/fixture-trails.html")
    html = report.read_text(encoding="utf-8")
    assert "<title>&lt;Audit&gt; &amp; __DATA__</title>" in html
    assert '"trail_name":"Example"' in html
