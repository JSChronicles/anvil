"""Exercise discovered components through stock loaders and the shipped CLI."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from argparse import Namespace
from collections import Counter
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast

import pytest
import test_aws_workflow as aws
import test_native_aws_tasks as simulated
from test_native_html import parts
from parity_artifacts import assert_provider_logs

import yaml
from anvil import _rust_provider, cli, runner
from anvil.descriptors import TargetDescriptor
from anvil.execution_context import ExecutionContext
from anvil.processor_loader import discover_processors, load_completed_run_context
from anvil.processor_validation import validate_processors
from anvil.provider_loader import discover_providers, load_provider
from anvil.providers.base import (
    ExecutionTarget,
    Provider,
    ProviderAuthResult,
    ProviderExecutionPlan,
    ProviderPreparation,
    log_discovery_candidates,
    validate_provider_contract,
)
from anvil.results import ExecutionStatus
from anvil.task_loader import (
    TaskConfigError,
    TaskDiscoveryResult,
    TaskScope,
    discover_tasks,
    resolve_tasks,
)
from anvil.task_validation import task_catalog_ambiguity_errors, validate_tasks

aws_environment = aws.aws_environment
workflow_config = aws.workflow_config
operations = simulated.operations


@dataclass(frozen=True, order=True)
class Identity:
    kind: str
    owner: str
    name: str

    def __str__(self) -> str:
        return "/".join(filter(None, (self.kind, self.owner, self.name)))


@cache
def python_components() -> dict:
    """Keep provider-qualified identities, including universal tasks exactly once."""
    result = {}
    for kind, discover in (
        ("provider", discover_providers),
        ("task", discover_tasks),
        ("processor", discover_processors),
    ):
        found = discover()
        assert not found.issues, found.issues
        if isinstance(found, TaskDiscoveryResult):
            assert not task_catalog_ambiguity_errors(found.provider_catalogs)
        for item in getattr(found, kind + "s"):
            component = Identity(kind, item.source.provider or "", item.name)
            assert component not in result, component
            result[component] = item
    return result


@cache
def native_components() -> frozenset[Identity]:
    """Use the public listing with no interpreter, checkout or installed extensions."""
    result = set()
    with TemporaryDirectory() as folder:
        root = Path(folder)
        (root / ".git").mkdir()
        env = {"ANVIL_DEV_ROOT": "", "ANVIL_COMPONENT_ROOT": str(root)}
        for kind in ("provider", "task", "processor"):
            reply = aws.standalone_cli(root / "unused", env, "list", "--" + kind + "s")
            assert reply.returncode == 0, reply.stderr
            header, *rows = reply.stdout.splitlines()
            assert header == f"Available {kind}s:"
            owner = ""
            for row in rows:
                if not row:
                    continue
                if row.endswith(":"):
                    owner = row[:-1] if kind == "task" and row != "universal:" else ""
                    continue
                assert row.startswith("  - "), row
                key = Identity(kind, owner, row[4:])
                assert key not in result, key
                result.add(key)
    return frozenset(result)


def has_mutation_case(key: Identity) -> bool:
    return (
        key.kind == "task"
        and key.owner == "aws"
        and key.name in simulated.CLEANUP_CASES
    )


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "component" in metafunc.fixturenames:
        identities = sorted(python_components().keys() | native_components())
        metafunc.parametrize("component", identities, ids=str)
    if "mutation" in metafunc.fixturenames:
        mutations = sorted(
            key
            for key in native_components().intersection(python_components())
            if has_mutation_case(key)
        )
        metafunc.parametrize("mutation", mutations, ids=str)


def test_contract(component: Identity, record_property) -> None:
    """Validate each available Python contract and check native build completeness."""
    descriptor = python_components().get(component)
    if descriptor is not None:
        if component.kind == "provider":
            validate_provider_contract(descriptor.load())
        elif component.kind == "processor":
            validate_processors([descriptor])
        else:
            validate_tasks([descriptor])
            scopes = (
                load_provider(component.owner).metadata.supported_task_scopes
                if component.owner
                else frozenset(TaskScope)
            )
            resolved = resolve_tasks(
                provider_name=component.owner or "aws",
                task_specs=[{"name": component.name}],
                supported_task_scopes=scopes,
            ).ordered[0]
            assert resolved.run is descriptor.load()
            if component in native_components():
                # Check the declaration even for tasks with no simulated API.
                directory = (
                    aws.ROOT
                    / "rust/crates/engine/src/providers"
                    / component.owner
                    / "tasks"
                )
                source = (directory / f"{component.name}.rs").read_text(
                    encoding="utf-8"
                )
                declared = re.findall(r"\bScope::(\w+)", source)
                assert declared == [resolved.scope.value.title().replace("_", "")]
    native = component in native_components()
    record_property("python", descriptor is not None)
    record_property("native", native)
    if native and descriptor is not None and component.kind == "task":
        record_property("shared_task", str(component))
    if native and descriptor is not None and component.kind == "provider":
        record_property("shared_provider", str(component))
    if descriptor is None or not native:
        language = "Python" if descriptor is None else "Rust"
        record_property("missing_counterpart", f"{language} {component}")


def test_compiled_components_match_source_layout() -> None:
    """Catch stale builds and components silently omitted from both runtimes."""
    crates = aws.ROOT / "rust/crates"
    providers = crates / "engine/src/providers"
    expected = set()
    for path in providers.glob("*/provider.rs"):
        if not path.parent.name.startswith("_"):
            expected.add(Identity("provider", "", path.parent.name))
    for directory in [providers / "tasks", *providers.glob("*/tasks")]:
        owner = "" if directory.parent == providers else directory.parent.name
        if not owner.startswith("_"):
            expected.update(
                Identity("task", owner, path.stem)
                for path in directory.glob("*.rs")
                if not path.stem.startswith("_")
            )
    expected.update(
        Identity("processor", "", path.stem)
        for path in (crates / "cli/src/processors").glob("*.rs")
        if not path.stem.startswith("_")
    )
    assert native_components() == expected


@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "apply"])
def test_mutation_parity(
    mutation: Identity,
    dry_run: bool,
    workflow_config: Path,
    aws_environment: dict[str, str],
    record_property,
    operations: simulated.ApiCalls,
) -> None:
    """Compare actions and data against an independent ordered API write trace."""
    metadata, expected = simulated.CLEANUP_CASES[mutation.name]
    aws.configure_aws(
        workflow_config,
        regions=[aws.REGIONS[0]],
        dry_run=dry_run,
        tasks=[{"name": mutation.name, "metadata": metadata}],
    )
    results = []
    for engine in ("python", "rust"):
        operations.clear()
        # invoke checks exit code, scheduler, provider and every task's provenance.
        row = simulated.invoke(
            workflow_config,
            aws_environment,
            engine,
            expected_logs=(
                "(dry-run) Would"
                if dry_run
                else {
                    "remove_iam_user": "Removed IAM user",
                    "remove_iam_role": "Removed IAM role",
                    "set_iam_account_alias": "Created IAM alias",
                    "remove_cloudformation_stack": "Deleted stack",
                    "remove_idc_user": "Removed Identity Center user",
                    "remove_missing_group_assignments": "Removed GROUP",
                    "remove_non_org_cloudtrail": "Deleted trail",
                }[mutation.name],
            ),
        )[mutation.name]
        assert row["status"] == "success" and row["error"] is None
        writes = [
            op
            for op in operations
            if op.startswith(
                (
                    "Create",
                    "Delete",
                    "Detach",
                    "Deactivate",
                    "Remove",
                    "Untag",
                    "Schedule",
                )
            )
        ]
        assert writes == ([] if dry_run else list(expected))
        results.append(row)
    assert results[0] == results[1]
    record_property("native_comparison", str(mutation))


@pytest.mark.parametrize(
    "processor",
    sorted(
        key
        for key in native_components().intersection(python_components())
        if key.kind == "processor"
    ),
    ids=str,
)
def test_saved_run_parity(processor: Identity, tmp_path: Path) -> None:
    """An unrelated target must yield equivalent reports or input errors."""
    directory = tmp_path / "run"
    (directory / "targets").mkdir(parents=True)
    (directory / "summary.json").write_text("{}", encoding="utf-8")
    (directory / "targets/example.json").write_text(
        '{"target":"example"}', encoding="utf-8"
    )
    expected = tmp_path / "reference"
    result = aws.standalone_cli(
        expected,
        {},
        "results",
        "--results-dir",
        str(directory),
        "--processor",
        processor.name,
    )
    outputs = list((directory / "reports").glob("*"))
    try:
        python_components()[processor].load()(
            context=load_completed_run_context(results_dir=directory),
            output=str(expected),
            metadata={},
        )
    except RuntimeError as exc:
        message = f"{processor.name} requires"
        assert message in str(exc)
        assert result.returncode != 0 and message in result.stderr
        assert not outputs
    else:
        assert result.returncode == 0, result.stderr
        (actual,) = outputs
        if actual.suffix == ".html":
            assert parts(actual) == parts(expected)
        else:
            assert json.loads(actual.read_bytes()) == json.loads(expected.read_bytes())


def workflow_tasks() -> set[Identity]:
    target = yaml.safe_load((aws.EXAMPLES / "mixed-workflow.yaml").read_bytes())[
        "targets"
    ][0]
    result = set()
    for task in target["tasks"]:
        key = Identity("task", target["provider"]["name"], task["name"])
        if key not in python_components():
            key = Identity("task", "", task["name"])
        result.add(key)
    return result


def test_region_and_dependency_parity(
    record_property, workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Replay the documented mixed workflow over the same offline paginated API."""
    assert workflow_tasks() <= native_components().intersection(python_components())
    target = yaml.safe_load(workflow_config.read_bytes())["targets"][0]
    results = []
    for engine in ("python", "rust"):
        aws.AwsResponses.calls.clear()
        data = simulated.invoke_target(
            workflow_config,
            aws_environment,
            engine,
            expected_logs=(
                "VPC(s) in account",
                "No-op task executed for aws",
                "Resolving organization accounts",
            ),
        )
        (entity,) = data["entities"]
        assert entity["id"] == aws.ACCOUNT and entity["status"] == "success"
        assert data["dry_run"] is True
        assert [(row["region"], row["task_name"]) for row in entity["tasks"]] == [
            (region, task["name"])
            for region in target["regions"]
            for task in target["tasks"]
        ]
        assert [
            region
            for action, region in aws.AwsResponses.calls
            if action == "DescribeVpcs"
        ] == [aws.REGIONS[0], *aws.REGIONS]
        results.append(
            [
                {key: row[key] for key in ("result", "actions", "error", "status")}
                for row in entity["tasks"]
            ]
        )
    assert results[0] == results[1]
    for task in workflow_tasks():
        record_property("native_comparison", str(task))


def test_build_discovery_tracks_changes(tmp_path: Path) -> None:
    """Exercise the actual generators without rebuilding SDK dependencies."""
    crates = tmp_path / "rust/crates"
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "1.0.0"\n', encoding="utf-8"
    )
    output = tmp_path / "generated"
    output.mkdir()
    generators = {}
    for name in ("cli", "engine"):
        directory = crates / name
        directory.mkdir(parents=True)
        executable = tmp_path / (name + aws.BINARY.suffix)
        subprocess.run(
            [
                "rustc",
                "--edition=2024",
                aws.ROOT / "rust/crates" / name / "build.rs",
                "-o",
                executable,
            ],
            check=True,
        )
        generators[directory] = executable

    def generate(*, duplicate: bool = False) -> None:
        for directory, executable in generators.items():
            result = subprocess.run(
                [executable],
                cwd=directory,
                env={**os.environ, "OUT_DIR": str(output)},
                capture_output=True,
            )
            if duplicate:
                assert result.returncode != 0
                assert b"duplicates universal task" in result.stderr
            else:
                assert result.returncode == 0, result.stderr

    providers = crates / "engine/src/providers"
    provider = providers / "1example/provider.rs"
    task = provider.parent / "tasks/alpha.rs"
    processor = crates / "cli/src/processors/sample_report.rs"
    for path in (provider, task, processor, task.with_name("_ignored.rs")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    generate()
    sources = [output / "providers.rs", output / "components.rs"]
    for path in sources:
        text = path.read_text(encoding="utf-8")
        assert '"1example"' in text and '"alpha"' in text and "_ignored" not in text
    reports = output / "processors.rs"
    assert '"sample_report"' in reports.read_text(encoding="utf-8")
    renamed = task.rename(task.with_name("omega.rs"))
    generate()
    for path in sources:
        text = path.read_text(encoding="utf-8")
        assert '"omega"' in text and '"alpha"' not in text
    conflict = providers / "tasks/omega.rs"
    conflict.parent.mkdir()
    conflict.touch()
    generate(duplicate=True)
    conflict.unlink()
    renamed.unlink()
    processor.unlink()
    generate()
    for path in [*sources, reports]:
        text = path.read_text(encoding="utf-8")
        assert "omega" not in text and "sample_report" not in text


def offline_runtime(**kwargs):
    return SimpleNamespace(
        build_session=lambda **kw: kw["region"],
        record_region_outcome=lambda **kw: None,
        close=lambda: None,
    )


def shared_components(kind: str) -> list[Identity]:
    return sorted(
        key
        for key in native_components().intersection(python_components())
        if key.kind == kind
    )


@pytest.mark.parametrize("task", shared_components("task"), ids=str)
@pytest.mark.parametrize("fail", [False, True], ids=["preview", "partial-failure"])
def test_scheduler_parity(task, fail, monkeypatch, record_property, caplog):
    """Execute the two real schedulers with a deterministic offline task adapter.

    This checks scheduling and Python worker routing separately from native SDK behavior.
    """
    monkeypatch.setenv("ANVIL_RUST_ENGINE", str(aws.BINARY))
    owner = task.owner or "aws"
    specs = [
        {"id": "primary", "name": task.name},
        {"id": "consumer", "name": task.name, "depends_on": ["primary"]},
    ]
    target = TargetDescriptor(
        name="fixture", provider=owner, mode="offline", tasks=specs, max_workers=1
    )
    resolved = resolve_tasks(
        provider_name=owner,
        task_specs=specs,
        supported_task_scopes=frozenset(TaskScope),
    ).ordered
    scope = resolved[0].scope
    regions = ["east", "west"]

    def coordinate(name, kind):
        return ExecutionTarget(
            id=name,
            name=name,
            type=kind,
            provider=owner,
            regions=regions if kind == "entity" else ["global"],
        )

    entities = [coordinate(name, "entity") for name in ("first", "second")]
    configured = (
        coordinate("fixture", "configured_target")
        if scope == TaskScope.CONFIGURED_TARGET
        else None
    )

    provider = SimpleNamespace(
        prepare_execution_runtime=offline_runtime,
        prepare_configured_target_runtime=offline_runtime,
        metadata=load_provider(owner).metadata,
    )

    logger = logging.getLogger("anvil.parity.task")
    caplog.set_level(logging.INFO, logger=logger.name)

    def probe(task_id):
        def run(*, provider, execution_target_id, region, dry_run, actions, **kwargs):
            coordinate = f"{task}/{task_id}/{execution_target_id}/{region}"
            logger.info("Running %s", coordinate)
            actions.record(f"{task_id}/{execution_target_id}/{region}")
            if fail and task_id == "primary" and execution_target_id != "second":
                logger.error("Failed %s", coordinate)
                raise RuntimeError("offline failure")
            return {
                "provider": provider,
                "target": execution_target_id,
                "region": region,
                "dry_run": dry_run,
            }

        return run

    def execute(rust):
        caplog.clear()
        context = ExecutionContext(
            regions=regions,
            dry_run=not fail,
            tasks=[replace(t, run=probe(t.id)) for t in resolved],
            metadata={},
        )
        if rust:
            result = _rust_provider.execute_prepared_provider(
                provider=cast(Provider, provider),
                target=target,
                context=context,
                execution_targets=entities,
                benchmark_data=None,
                configured_target=configured,
            )
        else:
            result = runner._execute_provider_targets(
                provider=cast(Provider, provider),
                target=target,
                context=context,
                execution_targets=entities,
                benchmark_data=None,
                configured_execution_target=configured,
            )
        assert not result.error
        groups = [(entity.id, entity.tasks) for entity in result.entities]
        if result.tasks:
            groups.append(("fixture", result.tasks))
        rows = [
            (
                name,
                t.task_id,
                t.region,
                t.status.value,
                t.actions,
                t.result,
                t.error,
                t.skip_reason,
                t.task_engine,
            )
            for name, tasks in groups
            for t in tasks
        ]
        count = {
            TaskScope.REGION: 4,
            TaskScope.TARGET: 2,
            TaskScope.CONFIGURED_TARGET: 1,
        }[scope]
        assert len(rows) == 2 * count
        expected_logs = Counter()
        for name, task_id, region, status, actions, data, error, _, engine in rows:
            failed = fail and name != "second"
            expected = (
                ("error" if task_id == "primary" else "skipped")
                if failed
                else "success"
            )
            assert status == expected, error
            if status == "skipped":
                assert engine is None and not actions
            else:
                coordinate = f"{task}/{task_id}/{name}/{region}"
                expected_logs["INFO", f"Running {coordinate}"] += 1
                if status == "error":
                    expected_logs["ERROR", f"Failed {coordinate}"] += 1
                assert engine == "python"
                assert actions == [f"{task_id}/{name}/{region}"]
                if status == "success":
                    assert data == {
                        "provider": owner,
                        "target": name,
                        "region": region,
                        "dry_run": not fail,
                    }
                else:
                    assert error and "offline failure" in error
        logs = Counter(
            (r.levelname, r.getMessage())
            for r in caplog.records
            if r.name == logger.name
        )
        assert logs == expected_logs
        return rows, logs

    assert execute(False) == execute(True)
    record_property("scheduler_failure" if fail else "scheduler_preview", str(task))


@pytest.fixture(scope="module")
def native_provider_logs():
    """Capture one Rust test build for every provider using the cloud driver."""
    run = subprocess.run(
        [
            "cargo",
            "test",
            "--release",
            "--locked",
            "--offline",
            "--workspace",
            "--manifest-path",
            "rust/Cargo.toml",
            "provider_log_parity",
            "--",
            "--ignored",
            "--nocapture",
        ],
        cwd=aws.ROOT,
        capture_output=True,
        text=True,
        timeout=600,
        env={**os.environ, "ANVIL_LOG_EVENTS": "1"},
    )
    assert run.returncode == 0, run.stderr
    events = [
        json.loads(line.removeprefix("anvil-log "))
        for line in run.stderr.splitlines()
        if line.startswith("anvil-log ")
    ]
    assert events
    return "\n".join(f"{e['level']} {e['message']}" for e in events)


@pytest.mark.parametrize("identity", shared_components("provider"), ids=str)
def test_provider_log_parity(identity, request, monkeypatch, caplog, record_property):
    """Compare the two lifecycle implementations without requiring credentials."""
    owner = identity.name
    if owner == "aws":
        # AWS has its own scheduler. Exercise it against the local Organizations API.
        config = request.getfixturevalue("workflow_config")
        env = request.getfixturevalue("aws_environment")
        aws.set_tasks(config, [{"name": "count_vpc"}])
        for engine in ("python", "rust"):
            run = simulated.run_cli(config, env, engine)
            assert run.returncode == 0, run.stderr
            assert_provider_logs(run.stderr, owner, "rust-aws-mixed", 1, candidates=1)
    else:
        native = request.getfixturevalue("native_provider_logs")
        caplog.set_level(logging.INFO, logger="anvil")

        def resolve(*, target, **kwargs):
            if target.name == "unavailable":
                raise RuntimeError("private-discovery-detail")
            log_discovery_candidates(target, 2)
            return ProviderExecutionPlan(
                execution_targets=[
                    ExecutionTarget(
                        id="one",
                        name="one",
                        type="entity",
                        provider=owner,
                        regions=["global"],
                    )
                ]
            )

        provider = SimpleNamespace(
            metadata=load_provider(owner).metadata,
            resolve_target_filters=lambda **kw: (None, None),
            validate_target=lambda target: None,
            auth_cache_key=lambda target: None,
            auth_check=lambda target: ProviderAuthResult(
                status=ExecutionStatus.ERROR
                if target.name == "denied"
                else ExecutionStatus.SUCCESS,
                source="offline",
                message="private-auth-detail",
            ),
            prepare_target=lambda **kw: ProviderPreparation(),
            resolve_execution_targets=resolve,
            prepare_execution_runtime=offline_runtime,
            close=lambda: None,
        )
        monkeypatch.setattr(runner, "_load_provider", lambda name: provider)
        result = runner.run_multiple_targets(
            targets=[
                TargetDescriptor(
                    name=name,
                    provider=owner,
                    mode="offline",
                    regions=["global"],
                    tasks=[],
                )
                for name in ("denied", "unavailable", "filtered")
            ],
            max_parallel_targets=1,
            cli_dry_run=True,
            cli_include=None,
            cli_exclude=None,
        )
        assert {r.target_name: r.has_errors for r in result.target_results} == {
            "unavailable": True,
            "filtered": False,
        }
        for output in (native, caplog.text):
            assert_provider_logs(output, owner, "denied", auth="failed")
            assert_provider_logs(output, owner, "unavailable", discovery_failed=True)
            assert_provider_logs(output, owner, "filtered", 1, candidates=2)
            assert (
                "private-auth-detail" not in output
                and "private-discovery-detail" not in output
            )
    record_property("provider_logs", str(identity))


@cache
def example_targets():
    """Reuse shipped provider modes and settings, never credentials or endpoints."""
    targets = {}
    for path in sorted((aws.ROOT / "examples").glob("*.yaml")):
        for target in yaml.safe_load(path.read_bytes())["targets"]:
            targets.setdefault(target["provider"]["name"], []).append(target)
    return targets


@pytest.mark.parametrize("task", shared_components("task"), ids=str)
def test_offline_preflight(task, tmp_path, monkeypatch, record_property):
    """Resolve a provider target through Python and the Python-free native CLI."""
    monkeypatch.delenv("ANVIL_CLI_NATIVE", raising=False)
    monkeypatch.setenv("ANVIL_CONFIG", str(tmp_path / "empty.toml"))
    owner = task.owner or "aws"
    candidates = example_targets().get(owner, [])
    if not candidates:
        pytest.skip(f"Missing offline example target for {owner}")
    examples = sorted(
        candidates,
        key=lambda t: not any(x["name"] == task.name for x in t.get("tasks", [])),
    )
    config = tmp_path / "fixture.yaml"
    issues = []
    for example in examples:
        source = next(
            (item for item in example.get("tasks", []) if item["name"] == task.name), {}
        )
        spec = {
            "name": task.name,
            "metadata": source.get("metadata", {"members": ["offline-member"]}),
        }
        target = {
            key: value
            for key, value in example.items()
            if key in {"name", "provider", "regions", "include", "exclude", "metadata"}
        }
        target["tasks"] = [spec]

        def validate():
            config.write_text(
                json.dumps({"schema_version": 2, "targets": [target]}), encoding="utf-8"
            )
            return aws.standalone_cli(
                config,
                {"ANVIL_CONFIG": str(tmp_path / "empty.toml")},
                "validate",
                "--config-file",
                config.name,
            )

        reply = validate()
        if reply.returncode:
            issues.append(reply.stderr or reply.stdout)
            continue
        cli._validate_config_files(Namespace(config_file=[config]))
        resolve_tasks(
            provider_name=owner,
            task_specs=[spec],
            supported_task_scopes=load_provider(owner).metadata.supported_task_scopes,
        )
        spec["depends_on"] = ["missing_parent"]
        with pytest.raises(TaskConfigError, match="missing_parent"):
            resolve_tasks(
                provider_name=owner,
                task_specs=[spec],
                supported_task_scopes=load_provider(
                    owner
                ).metadata.supported_task_scopes,
            )
        rejected = validate()
        assert (
            rejected.returncode != 0
            and "missing_parent" in rejected.stderr + rejected.stdout
        )
        record_property("preflight", str(task))
        return
    pytest.fail(f"No matching offline preflight for {task}: {issues}")
