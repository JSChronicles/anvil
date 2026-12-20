"""Compare Azure and GCP workflows using their normal provider adapters."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import yaml

from anvil import cli, runner
from anvil._rust_engine import _find_executable
from anvil.descriptors import TargetDescriptor
from anvil.providers.azure.provider import AzureSessionFactory, AzureSubscription
from anvil.providers.base import ProviderRegion
from anvil.providers.gcp.provider import GcpProject, GcpSessionFactory
from anvil.results import EngineState, TaskResult
from anvil.task_loader import ResolvedExecution, ResolvedTask, TaskScope

if TYPE_CHECKING:
    from anvil.results import EngineResult


@pytest.fixture
def clouds(monkeypatch: pytest.MonkeyPatch) -> Counter[tuple[str, str]]:
    """Serve cloud SDK responses locally while keeping the provider logic active."""
    try:
        _find_executable()
    except FileNotFoundError:
        pytest.skip("build the Rust workflow executable first")
    sessions: Counter[tuple[str, str]] = Counter()
    monkeypatch.setattr(runner, "_load_rust_provider", runner._load_provider)

    def azure_session(self, *, subscription_id, location, **_options):
        sessions[subscription_id, location] += 1
        return SimpleNamespace(id=subscription_id, location=location)

    def gcp_session(self, *, project_id, location, **_options):
        sessions[project_id, location] += 1
        return SimpleNamespace(id=project_id, location=location)

    monkeypatch.setattr(
        AzureSessionFactory, "validate_auth", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        AzureSessionFactory,
        "list_subscriptions",
        lambda *args, **kwargs: [AzureSubscription("sub-a")],
    )
    monkeypatch.setattr(
        AzureSessionFactory,
        "list_locations",
        lambda *args, **kwargs: [
            ProviderRegion("eastus", status="available"),
            ProviderRegion("westus", status="available"),
        ],
    )
    monkeypatch.setattr(AzureSessionFactory, "create_session", azure_session)
    monkeypatch.setattr(
        GcpSessionFactory,
        "list_projects",
        lambda *args, **kwargs: [GcpProject("project-a"), GcpProject("project-b")],
    )
    monkeypatch.setattr(
        GcpSessionFactory,
        "list_regions",
        lambda self, *, project_id, **kwargs: [
            ProviderRegion("us-central1", status="UP"),
            *(
                [ProviderRegion("us-east1", status="UP")]
                if project_id == "project-b"
                else []
            ),
        ],
    )
    monkeypatch.setattr(GcpSessionFactory, "create_session", gcp_session)
    return sessions


def _without_timing(result: EngineResult) -> list[dict[str, object]]:
    """Compare task and entity results independently of scheduler timings."""
    documents = [target.to_dict() for target in result.target_results]
    for target in documents:
        del target["generated_at"]
        entities = target["entities"]
        assert isinstance(entities, list)
        for entity in entities:
            for row in [entity, *entity["tasks"]]:
                for key in ("started_at", "ended_at", "duration_seconds"):
                    row.pop(key, None)
    return documents


def test_scoped_dependencies_match_python(
    clouds: Counter[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise per-entity location discovery, task scopes, and SDK session sharing."""

    def collect(*, session, region, actions, **_kwargs):
        assert session.location == region
        actions.record(f"Collected {region}")
        return {"location": region, "identity": session.id}

    def summarize(*, dependency_data, **_kwargs):
        sources = dependency_data["inputs"]
        results = [sources] if isinstance(sources, TaskResult) else sources
        return [item.result["location"] for item in results]

    def regional_check(*, dependency_data, region, **_kwargs):
        assert region in dependency_data["locations"]

    tasks = [
        ResolvedTask(name="collect", run=collect, depends_on=[]),
        ResolvedTask(
            name="summarize",
            run=summarize,
            depends_on=["collect"],
            scope=TaskScope.TARGET,
            dependency_data={"inputs": {"task_id": "collect"}},
        ),
        ResolvedTask(
            name="regional_check",
            run=regional_check,
            depends_on=["summarize"],
            dependency_data={"locations": {"task_id": "summarize", "path": "result"}},
        ),
    ]
    monkeypatch.setattr(
        runner,
        "resolve_tasks",
        lambda **kwargs: ResolvedExecution(ordered=tasks, adjacency={}),
    )
    targets = [
        TargetDescriptor(
            name="subscriptions", provider="azure", mode="tenant", regions=["all"]
        ),
        TargetDescriptor(
            name="projects", provider="gcp", mode="projects", regions=["all"]
        ),
    ]

    def run(*, rust_scheduler: bool) -> EngineResult:
        return runner.run_multiple_targets(
            targets=targets,
            max_parallel_targets=2,
            cli_dry_run=True,
            cli_include=None,
            cli_exclude=None,
            rust_scheduler=rust_scheduler,
        )

    python = run(rust_scheduler=False)
    clouds.clear()
    rust = run(rust_scheduler=True)
    assert rust.state is EngineState.COMPLETED_SUCCESS, rust.target_results
    assert _without_timing(rust) == _without_timing(python)
    assert clouds == {
        ("sub-a", "eastus"): 1,
        ("sub-a", "westus"): 1,
        ("project-a", "us-central1"): 1,
        ("project-b", "us-central1"): 1,
        ("project-b", "us-east1"): 1,
    }


@pytest.mark.parametrize("fail_fast", [False, True])
def test_session_closes_when_coordinate_settles(
    clouds: Counter[tuple[str, str]], monkeypatch: pytest.MonkeyPatch, fail_fast: bool
) -> None:
    """Keep the fan-in session open and close the other region before it runs."""
    created: Counter[str] = Counter()
    closed: Counter[str] = Counter()
    followed_up: list[str] = []

    def create_session(
        _factory: AzureSessionFactory, *, location: str, **_options: object
    ) -> SimpleNamespace:
        created[location] += 1

        def close() -> None:
            closed[location] += 1

        return SimpleNamespace(location=location, close=close)

    def collect(*, region: str, **_kwargs: object) -> None:
        if fail_fast and region == "westus":
            raise ValueError("expected fixture failure")

    def follow_up(*, region: str, **_kwargs: object) -> None:
        followed_up.append(region)

    def summarize(*, session: SimpleNamespace, **_kwargs: object) -> None:
        assert session.location == "eastus"
        assert closed == {"westus": 1}
        assert created == {"eastus": 1, "westus": 1}

    monkeypatch.setattr(AzureSessionFactory, "create_session", create_session)
    tasks = [
        ResolvedTask(name="collect", run=collect, depends_on=[]),
        ResolvedTask(name="follow_up", run=follow_up, depends_on=["collect"]),
        ResolvedTask(
            name="summarize",
            run=summarize,
            depends_on=["collect", "follow_up"],
            scope=TaskScope.TARGET,
            always_run=True,
        ),
    ]
    monkeypatch.setattr(
        runner,
        "resolve_tasks",
        lambda **kwargs: ResolvedExecution(ordered=tasks, adjacency={}),
    )
    outcome = runner.run_multiple_targets(
        targets=[
            TargetDescriptor(
                name="subscriptions",
                provider="azure",
                mode="tenant",
                regions=["eastus", "westus"],
                max_workers=1,
                max_parallel_regions=1,
                fail_fast=fail_fast,
            )
        ],
        max_parallel_targets=1,
        cli_dry_run=True,
        cli_include=None,
        cli_exclude=None,
        rust_scheduler=True,
    )
    expected_state = (
        EngineState.COMPLETED_WITH_FAILURES
        if fail_fast
        else EngineState.COMPLETED_SUCCESS
    )
    assert outcome.state is expected_state
    rows = outcome.target_results[0].entities[0].tasks
    assert next(task for task in rows if task.task_id == "summarize").status.is_success
    assert followed_up == (["eastus"] if fail_fast else ["eastus", "westus"])
    assert closed == {"eastus": 1, "westus": 1}


def test_target_scope_runs_first_and_fail_fast_keeps_finalizer(
    clouds: Counter[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preserve target-scope ordering and run finalizers for activated work."""
    calls: list[str] = []

    def initialize(**_kwargs):
        calls.append("initialize")

    def fail(**_kwargs):
        calls.append("fail")
        raise ValueError("expected fixture failure")

    def finalize(*, dependency_data, **_kwargs):
        assert dependency_data["failure"].error == "expected fixture failure"
        calls.append("finalize")

    def unrelated(**_kwargs):
        pytest.fail("fail-fast admitted an unrelated task")

    tasks = [
        ResolvedTask(name="fail", run=fail, depends_on=[]),
        ResolvedTask(
            name="initialize", run=initialize, depends_on=[], scope=TaskScope.TARGET
        ),
        ResolvedTask(name="unrelated", run=unrelated, depends_on=[]),
        ResolvedTask(
            name="finalize",
            run=finalize,
            depends_on=["fail"],
            always_run=True,
            dependency_data={"failure": {"task_id": "fail"}},
        ),
    ]
    monkeypatch.setattr(
        runner,
        "resolve_tasks",
        lambda **kwargs: ResolvedExecution(ordered=tasks, adjacency={}),
    )
    outcome = runner.run_multiple_targets(
        targets=[
            TargetDescriptor(
                name="projects",
                provider="gcp",
                mode="projects",
                include=["project-a"],
                regions=["us-central1"],
                max_workers=1,
                fail_fast=True,
            )
        ],
        max_parallel_targets=1,
        cli_dry_run=True,
        cli_include=None,
        cli_exclude=None,
        rust_scheduler=True,
    )
    assert outcome.state is EngineState.COMPLETED_WITH_FAILURES
    assert calls == ["initialize", "fail", "finalize"]
    assert [
        (task.task_id, task.status.value, task.skip_reason)
        for task in outcome.target_results[0].entities[0].tasks
    ] == [
        ("initialize", "success", None),
        ("fail", "error", None),
        ("unrelated", "skipped", "fail_fast"),
        ("finalize", "success", None),
    ]


def _fail_fast_records(
    engine: str, monkeypatch: pytest.MonkeyPatch, path: Path, *, fan_in: bool = False
) -> list[dict[str, object]]:
    """Run the CLI and return its JSONL records with run-specific fields removed."""
    path.mkdir()
    monkeypatch.chdir(path)
    config = path / "workflow.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "schema_version": 2,
                "targets": [
                    {
                        "name": "projects",
                        "provider": {"name": "gcp", "mode": "projects"},
                        "include": ["project-a", "project-b"],
                        "regions": ["us-central1"],
                        "max_workers": 1,
                        "fail_fast": True,
                        "tasks": [
                            {"name": "noop_fail"},
                            {
                                "id": "finalize",
                                "name": "noop",
                                "depends_on": ["noop_fail"],
                                "always_run": True,
                            },
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with monkeypatch.context() as patch:
        if fan_in:
            resolve_tasks = runner.resolve_tasks

            def resolve_with_finalizer(**kwargs) -> ResolvedExecution:
                graph = resolve_tasks(**kwargs)
                return replace(
                    graph,
                    ordered=[
                        replace(task, scope=TaskScope.TARGET)
                        if task.id == "finalize"
                        else task
                        for task in graph.ordered
                    ],
                )

            patch.setattr(runner, "resolve_tasks", resolve_with_finalizer)
        patch.setattr(
            "sys.argv",
            [
                "anvil",
                "run",
                "--config-file",
                str(config),
                "--engine",
                engine,
                "--dry-run",
            ],
        )
        with pytest.raises(SystemExit) as exit_info:
            cli.main()
        assert exit_info.value.code == 1
    (run_dir,) = (path / "results/workflow").iterdir()
    varying = {
        "engine",
        "config_file",
        "config_file_resolved",
        "generated_at",
        "started_at",
        "ended_at",
        "duration_seconds",
    }
    return [
        {key: value for key, value in json.loads(line).items() if key not in varying}
        for line in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
    ]


@pytest.mark.parametrize("fan_in", [False, True])
def test_fail_fast_jsonl_matches_python(
    clouds: Counter[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fan_in: bool,
) -> None:
    """Match queued-entity artifacts for both Python scheduling paths."""
    python_records = _fail_fast_records(
        "python", monkeypatch, tmp_path / "python", fan_in=fan_in
    )
    assert {record["entity_id"] for record in python_records} == (
        {"project-a", "project-b"} if fan_in else {"project-a"}
    )
    assert [
        record["status"]
        for record in python_records
        if record["entity_id"] == "project-a" and record.get("task_id") == "finalize"
    ] == ["success"]
    assert (
        _fail_fast_records("rust", monkeypatch, tmp_path / "rust", fan_in=fan_in)
        == python_records
    )


@pytest.mark.parametrize("fail_gcp", [False, True])
def test_cli_writes_azure_and_gcp_rust_artifacts(
    clouds: Counter[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fail_gcp: bool,
) -> None:
    """Select Rust from normal YAML and verify result artifacts identify the engine."""
    monkeypatch.chdir(tmp_path)
    create_gcp_session = GcpSessionFactory.create_session
    if fail_gcp:

        def unavailable(*args, **kwargs):
            raise RuntimeError("GCP session unavailable")

        monkeypatch.setattr(GcpSessionFactory, "create_session", unavailable)
    config = tmp_path / "workflow.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "schema_version": 2,
                "targets": [
                    {
                        "name": "azure",
                        "provider": {"name": "azure", "mode": "subscriptions"},
                        "include": ["sub-a"],
                        "regions": ["eastus"],
                    },
                    {
                        "name": "gcp",
                        "provider": {"name": "gcp", "mode": "projects"},
                        "include": ["project-a"],
                        "regions": ["us-central1"],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "sys.argv",
        ["anvil", "run", "--config-file", str(config), "--engine", "rust", "--dry-run"],
    )
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == int(fail_gcp)
    (run_dir,) = (tmp_path / "results/workflow").iterdir()
    records = [
        json.loads(line)
        for line in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert {row["engine"] for row in records} == {"rust"}
    assert all(row["dry_run"] for row in records)
    assert {
        (row["provider"], row["task_id"])
        for row in records
        if row["record_type"] == "task"
    } == {("azure", "noop"), ("gcp", "noop")}
    if fail_gcp:
        monkeypatch.setattr(GcpSessionFactory, "create_session", create_gcp_session)
        monkeypatch.setattr(
            "sys.argv",
            [
                "anvil",
                "results",
                "--results-file",
                str(run_dir / "results.jsonl"),
                "--rerun",
            ],
        )
        with pytest.raises(SystemExit) as rerun_exit:
            cli.main()
        assert rerun_exit.value.code == 0
        (rerun_dir,) = set(run_dir.parent.iterdir()) - {run_dir}
        rerun_rows = [
            json.loads(line)
            for line in (rerun_dir / "results.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert {row["engine"] for row in rerun_rows} == {"rust"}
        assert all(row["dry_run"] for row in rerun_rows)
        assert {
            (row["provider"], row["status"])
            for row in rerun_rows
            if row["record_type"] == "task"
        } == {("gcp", "success")}
