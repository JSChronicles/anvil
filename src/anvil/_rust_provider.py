"""Run the Rust task scheduler with Anvil's provider SDKs and Python tasks."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from threading import Lock
from time import perf_counter
from typing import IO, TYPE_CHECKING, TypedDict, cast

from anvil._rust_cloud import (
    RustDatadogProvider,
    RustGcpProvider,
    credential_environment,
)
from anvil._rust_engine import _find_executable, _target_result
from anvil.execution_journal import current_target
from anvil.progress import ProgressPhase
from anvil.results import TaskResult, WireTaskResult
from anvil.runner import _invoke_task
from anvil.task_context import merge_task_metadata, resolve_dependency_data

if TYPE_CHECKING:
    from anvil.descriptors import TargetDescriptor
    from anvil.execution_context import ExecutionContext
    from anvil.providers.base import ExecutionTarget, Provider, ProviderExecutionRuntime
    from anvil.results import TargetResult
    from anvil.task_loader import ResolvedTask

__LOGGER__ = logging.getLogger(__name__)


class _Invocation(TypedDict):
    task_id: str
    task_name: str
    execution_target_id: str
    region: str


class _Request(TypedDict):
    request_id: int
    target: int
    invocation: _Invocation
    dependencies: list[WireTaskResult]
    validate_only: bool


class _TargetRuntime:
    """Create the provider runtime once and retain its sessions across tasks."""

    def __init__(
        self,
        *,
        provider: Provider,
        target: TargetDescriptor,
        entity: ExecutionTarget,
        context: ExecutionContext,
    ) -> None:
        self._provider = provider
        self._target = target
        self._entity = entity
        self._context = context
        self._runtime: ProviderExecutionRuntime | None = None
        self._error: Exception | None = None
        self._lock = Lock()
        self._sessions: dict[str, object] = {}
        self._started: dict[str, float] = {}
        self._failed: set[str] = set()

    def session(self, region: str) -> object:
        """Get the session for a coordinate with one invocation in flight."""
        with self._lock:
            if self._error is not None:
                raise self._error
            if region in self._sessions:
                return self._sessions[region]
            if self._runtime is None:
                try:
                    self._runtime = self._provider.prepare_execution_runtime(
                        target=self._target,
                        execution_target=self._entity,
                        context=self._context,
                    )
                except Exception as error:
                    self._error = error
                    raise
            runtime = self._runtime
        started = perf_counter()
        session = runtime.build_session(region=region)
        with self._lock:
            self._sessions[region] = session
            self._started[region] = started
        return session

    def record_failure(self, region: str) -> None:
        """Record a failed invocation for later provider lifecycle reporting."""
        with self._lock:
            self._failed.add(region)

    def close_region(self, region: str) -> None:
        """Release a coordinate after all its tasks have settled."""
        with self._lock:
            if region not in self._sessions:
                return
            runtime = self._runtime
            assert runtime is not None
            session = self._sessions.pop(region)
            started = self._started.pop(region)
            failed = region in self._failed
            self._failed.discard(region)
        try:
            try:
                runtime.record_region_outcome(
                    region=region,
                    duration_seconds=perf_counter() - started,
                    failed=failed,
                    interrupted=self._context.cancel_event.is_set(),
                )
            finally:
                close = getattr(session, "close", None)
                if callable(close):
                    close()
        except Exception as error:
            __LOGGER__.warning(f"Rust provider session cleanup failed: {error}")

    def close(self) -> None:
        """Release the runtime and any sessions left after scheduler shutdown."""
        runtime = self._runtime
        if runtime is None:
            return
        try:
            for region in tuple(self._sessions):
                self.close_region(region)
        finally:
            self._runtime = None
            runtime.close()


def _send(stream: IO[str], message: dict[str, object]) -> None:
    """Write a complete protocol message to the Rust scheduler."""
    stream.write(json.dumps(message, allow_nan=False) + "\n")
    stream.flush()


def _restore_task(
    payload: WireTaskResult, results: dict[int, TaskResult]
) -> TaskResult:
    """Restore Python objects referenced by the Rust scheduler."""
    handle = payload["result"]
    if isinstance(handle, int):
        return results[handle]
    return TaskResult.from_wire(payload)


def _serve_invocation(
    *,
    request: _Request,
    tasks: dict[str, ResolvedTask],
    context: ExecutionContext,
    entity: ExecutionTarget,
    runtime: _TargetRuntime,
    results: dict[int, TaskResult],
    output: IO[str],
    output_lock: Lock,
) -> None:
    """Invoke a task and send Rust its status and an opaque result handle."""
    invocation = request["invocation"]
    region = invocation["region"]
    request_id = request["request_id"]
    status = "error"
    error_message = None
    actions: list[str] = []
    handle = None
    try:
        grouped: dict[str, list[TaskResult]] = {}
        with output_lock:
            for dependency in request["dependencies"]:
                result = _restore_task(dependency, results)
                grouped.setdefault(result.task_id, []).append(result)
        task = tasks[invocation["task_id"]]
        dependency_results = {
            task_id: matches[0] if len(matches) == 1 else tuple(matches)
            for task_id, matches in grouped.items()
        }
        if request["validate_only"]:
            resolve_dependency_data(
                references=task.dependency_data, dependency_results=dependency_results
            )
            status = "success"
        else:
            result = _invoke_task(
                task=task,
                execution_target=entity,
                region=region,
                session=runtime.session(region),
                context=context,
                dependency_results=dependency_results,
            )
            status = result.status.value
            error_message = result.error
            actions = result.actions
            handle = request_id
    except Exception as error:
        error_message = str(error) or type(error).__name__
    if status == "error":
        runtime.record_failure(region)
    with output_lock:
        if handle is not None:
            results[handle] = result
        _send(
            output,
            {
                "request_id": request_id,
                "result": {
                    "target_id": entity.id,
                    "task_id": invocation["task_id"],
                    "task_name": invocation["task_name"],
                    "region": region,
                    "status": status,
                    "result": handle,
                    "error": error_message,
                    "actions": actions,
                    "skip_reason": None,
                },
            },
        )


def execute_prepared_provider(
    *,
    provider: Provider,
    target: TargetDescriptor,
    context: ExecutionContext,
    execution_targets: list[ExecutionTarget],
    configured_target: ExecutionTarget | None = None,
    benchmark_data: dict[str, object] | None,
) -> TargetResult:
    """Schedule provider tasks in Rust and dispatch each to its configured runtime."""
    native_settings = None
    credentials_path = None
    native_tasks: dict[str, bool] = {}
    if isinstance(provider, RustDatadogProvider | RustGcpProvider):
        native_settings, credentials_path = provider.native_settings(
            target=target, execution_targets=execution_targets
        )
        names = (
            {"list_user", "list_dashboard", "list_monitor", "disable_user"}
            if isinstance(provider, RustDatadogProvider)
            else {"get_project_info"}
        )
        native_tasks = {
            task.id: bool(task.dependency_data)
            for task in context.tasks
            if (
                task.name in names
                and task.run.__module__
                == f"anvil.providers.{target.provider}.tasks.{task.name}"
            )
            or (
                task.name == "noop"
                and task.run.__module__ == "anvil.providers.tasks.noop"
            )
        }
    plan: dict[str, object] = {
        "name": target.name,
        "provider": target.provider,
        "targets": [
            {
                "id": entity.id,
                "name": entity.name,
                "type": entity.type,
                "regions": entity.regions,
                "metadata": entity.metadata,
            }
            for entity in execution_targets
        ],
        "tasks": [
            {
                "id": task.id,
                "name": task.name,
                "depends_on": task.depends_on,
                "always_run": task.always_run,
                "metadata": (
                    merge_task_metadata(
                        target_metadata=context.metadata, task_metadata=task.metadata
                    )
                    if task.id in native_tasks
                    else {}
                ),
            }
            for task in context.tasks
        ],
        "scopes": [task.scope.value for task in context.tasks],
        "max_workers": target.max_workers,
        "max_parallel_regions": context.max_parallel_regions,
        "fail_fast": context.fail_fast,
        "dry_run": context.dry_run,
        "native_tasks": native_tasks,
        "native_settings": native_settings,
        "notify_coordinate_complete": True,
    }
    tasks = {task.id: task for task in context.tasks}
    coordinates = list(execution_targets)
    if configured_target is not None:
        plan["configured"] = {
            "id": configured_target.id,
            "name": configured_target.name,
            "type": configured_target.type,
            "regions": configured_target.regions,
            "metadata": configured_target.metadata,
        }
        coordinates.append(configured_target)
    runtimes = [
        _TargetRuntime(provider=provider, target=target, entity=entity, context=context)
        for entity in coordinates
    ]
    results: dict[int, TaskResult] = {}
    output_lock = Lock()
    completed = 0
    payload = None
    stream = current_target.get()
    streamed = {}
    environment = credential_environment(credentials_path) or dict(os.environ)
    from anvil._cancellation import child_environment

    environment.update(child_environment())
    environment["ANVIL_RESULT_EVENTS"] = "1" if stream is not None else "0"
    started = perf_counter()
    with (
        ThreadPoolExecutor(
            max_workers=target.max_workers * context.max_parallel_regions
        ) as workers,
        subprocess.Popen(
            [_find_executable(), "run-prepared"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding="utf-8",
            env=environment,
        ) as child,
    ):
        assert child.stdin is not None and child.stdout is not None
        adapter_errors: list[BaseException] = []

        def abort_on_failure(future: Future[None]) -> None:
            if future.cancelled():
                return
            error = future.exception()
            if error is not None:
                adapter_errors.append(error)
                if child.poll() is None:
                    child.kill()

        try:
            _send(child.stdin, plan)
            for line in child.stdout:
                if stream is not None and line.startswith("\x1e"):
                    event = json.loads(line[1:])
                    if event["event"] == "started":
                        stream.start(event["entity_id"])
                    elif event["event"] == "entity":
                        entity = event["entity"]
                        entity["tasks"] = [
                            _restore_task(task, results).to_dict()
                            for task in entity["tasks"]
                        ]
                        restored = _target_result(
                            {**stream.target.to_dict(), "entities": [entity]}
                        ).entities[0]
                        streamed[restored.id] = stream.complete(restored)
                    else:
                        raise ValueError("Unexpected prepared result event")
                    continue
                message = json.loads(line)
                match message["type"]:
                    case "invoke":
                        request = cast(_Request, message)
                        index = request["target"]
                        future = workers.submit(
                            _serve_invocation,
                            request=request,
                            tasks=tasks,
                            context=context,
                            entity=coordinates[index],
                            runtime=runtimes[index],
                            results=results,
                            output=child.stdin,
                            output_lock=output_lock,
                        )
                        future.add_done_callback(abort_on_failure)
                    case "coordinate_complete":
                        runtimes[message["target"]].close_region(message["region"])
                    case "complete":
                        _close_runtime(runtimes[message["target"]])
                        completed += 1
                        if context.progress is not None:
                            context.progress.emit(
                                ProgressPhase.EXECUTING,
                                completed=completed,
                                total=len(execution_targets),
                            )
                    case "result":
                        payload = message
                        if message.get("cancelled"):
                            context.cancel_event.set()
                    case kind:
                        raise ValueError(f"Unexpected Rust provider message {kind!r}")
            if child.wait() or payload is None:
                raise RuntimeError(
                    f"Rust provider scheduler exited with status {child.returncode}"
                ) from next(iter(adapter_errors), None)
        finally:
            if child.poll() is None:
                child.kill()
            workers.shutdown(wait=True, cancel_futures=True)
            for runtime in runtimes:
                _close_runtime(runtime)

    payload["tasks"] = [
        _restore_task(task, results).to_dict() for task in payload["tasks"]
    ]
    if not streamed:
        for entity in payload["entities"]:
            entity["tasks"] = [
                _restore_task(task, results).to_dict() for task in entity["tasks"]
            ]
    payload["entities"].sort(key=lambda item: (item["name"].lower(), item["id"]))
    if benchmark_data is not None:
        benchmark_data["rust_scheduler_seconds"] = perf_counter() - started
    return replace(_target_result(payload, streamed or None), benchmark=benchmark_data)


def _close_runtime(runtime: _TargetRuntime) -> None:
    """Keep cleanup failures from preventing other runtimes from closing."""
    try:
        runtime.close()
    except Exception as error:
        __LOGGER__.warning(f"Rust provider runtime cleanup failed: {error}")
