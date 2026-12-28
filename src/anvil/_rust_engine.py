"""Launch the opt-in Rust workflow engine and restore its results."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryFile
from time import perf_counter
from typing import TYPE_CHECKING

import yaml

from anvil import _cancellation
from anvil._worker_logging import relay_diagnostic

from anvil.execution_journal import EntityStream, current_run
from anvil.providers.base import ExecutionTarget
from anvil.progress import (
    ProgressCallback,
    ProgressEvent,
    ProgressPhase,
    ProgressTarget,
)
from anvil.results import (
    AuthResult,
    EngineResult,
    EngineState,
    EntityResult,
    ExecutionStatus,
    TargetResult,
    TaskResult,
)
from anvil.validators import validate_config_schema

if TYPE_CHECKING:
    from collections.abc import Callable
    from anvil.descriptors import TargetDescriptor
    from anvil.terminal import TerminalProgress


@dataclass(frozen=True)
class WorkflowPlan:
    """Task backends and deployment constraints known before provider access."""

    python_tasks: tuple[tuple[str, str], ...] = ()
    compatibility_reason: str | None = None
    has_post_run: bool = False
    prepared_providers: bool = False
    mixed: bool = False


def supports_rust_scheduler(provider: str) -> bool:
    """Check for an account scheduler or a provider-owned preparation hook."""
    from anvil.provider_loader import prepared_factory

    return provider == "aws" or prepared_factory(provider) is not None


def _native_aws_tasks() -> set[str]:
    """Use the frontend's compiled identities, or source conventions in a checkout."""
    if os.environ.get("ANVIL_CLI_NATIVE") == "1" and "ANVIL_CLI_TASKS" in os.environ:
        return {
            name
            for provider, name in json.loads(os.environ["ANVIL_CLI_TASKS"])
            if provider in {"", "aws"}
        }
    root = Path(__file__).resolve().parents[2] / "rust/crates/engine/src/providers"
    return {
        path.stem
        for folder in (root / "tasks", root / "aws/tasks")
        for path in folder.glob("*.rs")
        if not path.stem.startswith("_")
    }


def plan_workflow(config_file: Path) -> WorkflowPlan:
    """Select the execution path using the normal Anvil config and task catalog."""
    with config_file.open(encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    if not isinstance(config, dict):
        raise ValueError("Anvil config must be a mapping")
    validate_config_schema(config=config)
    targets = config["targets"]
    providers = {target["provider"]["name"].strip().lower() for target in targets}
    supported = {name for name in providers if supports_rust_scheduler(name)}
    if providers and "aws" not in providers and providers == supported:
        return WorkflowPlan(prepared_providers=True)
    if not supported:
        return WorkflowPlan(compatibility_reason="this combination of providers")

    task_names = {
        task["name"]
        for target in targets
        if target["provider"]["name"].strip().lower() == "aws"
        for task in target.get("tasks", [])
    }
    if task_names:
        task_names.difference_update(_native_aws_tasks())
    python_tasks: list[tuple[str, str]] = []
    if task_names:
        from anvil.task_loader import (
            TaskScope,
            provider_task_descriptor_index,
            resolve_tasks,
        )

        catalog = provider_task_descriptor_index(provider_name="aws")
        for name in sorted(task_names & catalog.keys()):
            resolved = resolve_tasks(
                task_specs=[{"name": name}],
                provider_name="aws",
                supported_task_scopes=frozenset(TaskScope),
            ).ordered[0]
            python_tasks.append((name, resolved.scope.value))

    return WorkflowPlan(
        python_tasks=tuple(python_tasks),
        has_post_run=any(target.get("post_run") for target in targets),
        mixed=providers != {"aws"},
    )


def _find_executable() -> str:
    override = os.environ.get("ANVIL_RUST_ENGINE")
    if override:
        path = Path(override).resolve()
        if not path.is_file():
            raise FileNotFoundError(
                f"ANVIL_RUST_ENGINE does not point to a file: {path}"
            )
        return str(path)
    name = "anvil-rust-engine.exe" if os.name == "nt" else "anvil-rust-engine"
    bundled = Path(__file__).with_name("_bin") / name
    if bundled.is_file():
        return str(bundled)
    checkout = Path(__file__).resolve().parents[2]
    local = checkout / "rust/target/release" / name
    if local.is_file():
        return str(local)
    from anvil._cli_launcher import installed_binary

    sibling = installed_binary("anvil-rust-engine")
    if sibling is not None:
        return str(sibling)
    installed = shutil.which(name)
    if installed:
        return installed
    raise FileNotFoundError(
        "Rust engine executable not found. Install a wheel that bundles it, build it with "
        "cargo build --release --locked --manifest-path rust/Cargo.toml "
        "or set ANVIL_RUST_ENGINE to its path."
    )


def _target_result(
    payload: dict, streamed: dict[str, EntityResult] | None = None
) -> TargetResult:
    return TargetResult(
        target_name=payload["target"],
        benchmark=payload.get("benchmark"),
        provider=payload["provider"],
        provider_engine=payload.get("provider_engine"),
        generated_at=payload["generated_at"],
        dry_run=payload["dry_run"],
        entities=[
            streamed[entity["id"]]
            if streamed is not None
            else EntityResult(
                id=entity["id"],
                name=entity["name"],
                type=entity["type"],
                provider=entity["provider"],
                metadata=entity["metadata"],
                status=ExecutionStatus(entity["status"]),
                started_at=entity["started_at"],
                ended_at=entity["ended_at"],
                duration_seconds=entity["duration_seconds"],
                tasks=[TaskResult.from_wire(task) for task in entity["tasks"]],
                error=entity["error"],
                benchmark=entity.get("benchmark"),
            )
            for entity in payload["entities"]
        ],
        tasks=[TaskResult.from_wire(task) for task in payload["tasks"]],
        error=payload["error"],
    )


def _aws_auth_result(payload: dict) -> AuthResult:
    """Apply Anvil's AWS auth reporting conventions to the native result."""
    from anvil.providers.aws.auth import describe_auth_service_error, infer_auth_source

    profile = payload.get("profile")
    auth_source = infer_auth_source(profile)
    source = auth_source.value if "profile" in payload else payload["source"]
    message = payload["message"]
    remediation = payload["remediation"]
    if payload.get("service_code") or payload.get("service_message"):
        message, remediation = describe_auth_service_error(
            code=payload.get("service_code"),
            message=payload.get("service_message") or message,
            auth_source=auth_source,
            profile=profile,
        )
    return AuthResult(
        target_name=payload["target"],
        status=ExecutionStatus(payload["status"]),
        source=source,
        started_at=payload["started_at"],
        ended_at=payload["ended_at"],
        duration_seconds=payload["duration_seconds"],
        message=message,
        remediation=remediation,
    )


provider_worker: ContextVar[Path | None] = ContextVar("provider_worker", default=None)


def run_rust_workflow(
    *,
    config_file: Path | None,
    include: list[str] | None,
    exclude: list[str] | None,
    dry_run: bool | None,
    benchmark: bool,
    python_tasks: tuple[tuple[str, str], ...] = (),
    config_input: str | None = None,
    target_offset: int = 0,
    retain_results: bool = False,
    terminal_progress: TerminalProgress | None = None,
    progress_callback: ProgressCallback | None = None,
) -> EngineResult:
    """Execute a supported config and return results for Anvil's artifact writer."""
    command = [
        _find_executable(),
        "run",
        "--config-file",
        str(config_file) if config_file is not None else "-",
    ]
    if benchmark:
        command.append("--benchmark")
    if include:
        command.extend(("--include", *include))
    if exclude:
        command.extend(("--exclude", *exclude))
    if dry_run:
        command.append("--dry-run")
    if python_tasks:
        from anvil._native_extensions import inventory, prepare

        native = {
            item.name: item
            for item in inventory()
            if item.kind == "task" and item.provider in {"", "aws"}
        }
        if any(name not in native for name, _ in python_tasks):
            command.extend(("--python", str(provider_worker.get() or sys.executable)))
        for name, scope in python_tasks:
            if name in native:
                command.extend(("--task-component", f"{name}={prepare(native[name])}"))
            else:
                command.extend(
                    ("--python-task", name, "--task-scope", f"{name}={scope}")
                )
    started = perf_counter()
    journal = current_run.get()
    streams: dict[int, EntityStream] = {}
    completed: dict[str, dict[str, EntityResult]] = {}

    def receive(frame: dict) -> None:
        assert journal is not None
        index = frame["index"]
        if frame["event"] == "plan":
            target = _target_result(
                {**frame, "entities": [], "tasks": [], "error": None}
            )
            entities = [
                ExecutionTarget(**entry, provider=target.provider, regions=[])
                for entry in frame["entities"]
            ]
            streams[index] = EntityStream(
                journal, target_offset + index, target, entities, "rust", retain_results
            )
            completed[target.target_name] = {}
        elif frame["event"] == "started":
            streams[index].start(frame["entity_id"])
        elif frame["event"] == "entity":
            stream = streams[index]
            target = stream.target
            entity = _target_result(
                {
                    **target.to_dict(),
                    "entities": [frame["entity"]],
                    "tasks": [],
                    "error": None,
                }
            ).entities[0]
            completed[target.target_name][entity.id] = stream.complete(entity)
        else:
            raise ValueError("Unknown result frame")

    consumer = receive if journal is not None else None
    if terminal_progress is None and progress_callback is None:
        process = _run_with_diagnostics(command, config_input, None, [], consumer)
    else:
        config_text = config_input
        if config_text is None and config_file is not None:
            config_text = config_file.read_text(encoding="utf-8")
        config = yaml.safe_load(config_text or "")
        progress_targets = [
            ProgressTarget(
                index=index,
                name=target["name"],
                provider="aws",
                provider_display_name="AWS",
                mode=target["provider"]["mode"],
                dry_run=bool(dry_run or target.get("dry_run")),
            )
            for index, target in enumerate(config["targets"])
        ]
        if terminal_progress is not None:
            with terminal_progress:
                process = _run_with_diagnostics(
                    command,
                    config_input,
                    terminal_progress.handle,
                    progress_targets,
                    consumer,
                )
        else:
            assert progress_callback is not None
            process = _run_with_diagnostics(
                command, config_input, progress_callback, progress_targets, consumer
            )
    elapsed = perf_counter() - started
    if not process.stdout:
        raise RuntimeError(
            f"Rust engine exited with status {process.returncode} without a target result"
        )
    payload = json.loads(process.stdout)
    target_payloads = payload.get("targets", [payload])
    targets = []
    auth_results = []
    for target in target_payloads:
        if (auth := target.get("auth")) is not None:
            auth_result = _aws_auth_result(auth)
            auth_results.append(auth_result)
            if auth_result.is_error:
                continue
        targets.append(_target_result(target, completed.get(target["target"])))
    if any(auth.is_error for auth in auth_results):
        state = EngineState.AUTH_FAILED
    elif payload.get("cancelled") and not any(target.has_errors for target in targets):
        state = EngineState.CANCELLED
    elif process.returncode or any(target.has_failures for target in targets):
        state = EngineState.COMPLETED_WITH_FAILURES
    else:
        state = EngineState.COMPLETED_SUCCESS
    return EngineResult(
        state=state,
        generated_at=payload["generated_at"],
        auth_results=auth_results,
        target_results=targets,
        benchmark={
            "rust_subprocess_seconds": elapsed,
            "run_multiple_targets_seconds": elapsed,
            "target_count": len(target_payloads),
            "max_parallel_targets": payload.get("benchmark", {}).get(
                "max_parallel_targets", 1
            ),
        }
        if benchmark
        else None,
    )


def _run_with_diagnostics(
    command: list[str],
    config_input: str | None,
    callback: ProgressCallback | None,
    targets: list[ProgressTarget],
    receive: Callable[[dict], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Relay worker logs and optional progress while collecting target results."""
    if callback is not None:
        command = [*command, "--progress"]
    with (
        TemporaryFile(mode="w+t", encoding="utf-8") as config,
        TemporaryFile(mode="w+t", encoding="utf-8") as results,
    ):
        if config_input is not None:
            config.write(config_input)
            config.seek(0)
        with (
            subprocess.Popen(
                command,
                env={
                    **os.environ,
                    **_cancellation.child_environment(),
                    "ANVIL_RESULT_EVENTS": "1" if receive is not None else "0",
                    "ANVIL_LOG_EVENTS": "1",
                    "ANVIL_LOG_THRESHOLD": str(logging.getLogger().getEffectiveLevel()),
                },
                stdin=config if config_input is not None else None,
                stdout=subprocess.PIPE if receive is not None else results,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                errors="replace",
            ) as child,
            ThreadPoolExecutor(max_workers=1) as reader,
        ):

            def drain() -> None:
                assert child.stdout is not None and receive is not None
                try:
                    for line in child.stdout:
                        if line.startswith("\x1e"):
                            receive(json.loads(line[1:]))
                        else:
                            results.write(line)
                except BaseException:
                    if child.poll() is None:
                        child.kill()
                    raise

            frames = reader.submit(drain) if receive is not None else None
            assert child.stderr is not None
            for line in child.stderr:
                prefix = "anvil-progress "
                if callback is None or not line.startswith(prefix):
                    relay_diagnostic(line)
                    continue
                event = json.loads(line.removeprefix(prefix))
                callback(
                    ProgressEvent(
                        target=targets[event["index"]],
                        phase=ProgressPhase(event["phase"]),
                        completed=event["completed"],
                        total=event["total"],
                        duration_seconds=event["duration_seconds"],
                    )
                )
            returncode = child.wait()
            if frames is not None:
                frames.result()
        results.seek(0)
        return subprocess.CompletedProcess(command, returncode, stdout=results.read())


def run_rust_rerun(
    *,
    targets: list[TargetDescriptor],
    max_parallel_targets: int,
    plan: WorkflowPlan,
    dry_run: bool | None,
    benchmark: bool,
    terminal_progress: TerminalProgress | None = None,
) -> EngineResult:
    """Send the normal rerun planner's narrowed scope without editing its config."""
    return run_rust_workflow(
        config_file=None,
        config_input=_aws_config_input(targets, max_parallel_targets),
        include=None,
        exclude=None,
        dry_run=dry_run,
        benchmark=benchmark,
        python_tasks=plan.python_tasks,
        retain_results=plan.has_post_run,
        terminal_progress=terminal_progress,
    )


def _aws_config_input(
    targets: list[TargetDescriptor], max_parallel_targets: int
) -> str:
    """Serialize validated AWS targets for the native runner's stdin."""
    entries = []
    for target in targets:
        entry = asdict(target)
        entry["provider"] = {
            "name": entry["provider"],
            "mode": entry.pop("mode"),
            "options": entry.pop("provider_options"),
        }
        entries.append(
            {key: value for key, value in entry.items() if value is not None}
        )

    return json.dumps(
        {
            "schema_version": 2,
            "max_parallel_targets": max_parallel_targets,
            "targets": entries,
        }
    )


def run_rust_aws_target(
    *,
    target: TargetDescriptor,
    target_offset: int,
    include: list[str] | None,
    exclude: list[str] | None,
    dry_run: bool | None,
    benchmark: bool,
    python_tasks: tuple[tuple[str, str], ...],
    progress_callback: ProgressCallback | None,
) -> EngineResult:
    """Execute one native AWS target in a mixed workflow's coordinator slot."""
    return run_rust_workflow(
        config_file=None,
        config_input=_aws_config_input([target], 1),
        target_offset=target_offset,
        retain_results=bool(target.post_run),
        include=include,
        exclude=exclude,
        dry_run=dry_run,
        benchmark=benchmark,
        python_tasks=python_tasks,
        progress_callback=progress_callback,
    )
