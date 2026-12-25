"""Python task worker used by Anvil's experimental Rust engine."""

from __future__ import annotations

import json
import sys
from contextlib import closing, nullcontext, redirect_stdout
from dataclasses import dataclass
from functools import cache, lru_cache
from time import perf_counter
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast

if TYPE_CHECKING:
    from collections.abc import Callable

    from anvil.providers.aws.provider import AwsExecutionRuntime
    from anvil.providers.aws.session import SessionFactory


class AwsSessionWire(TypedDict):
    """AWS session configuration in the shared task protocol."""

    profile: str | None
    access_strategy: str
    role_name: str | None
    role_session_name: str | None
    external_id: str | None
    bootstrap_region: NotRequired[str | None]


class Invocation(TypedDict):
    """Task arguments supplied by the Rust scheduler."""

    task_id: str
    task_name: str
    provider: str
    execution_target_id: str
    execution_target_name: str
    execution_target_type: str
    region: str
    dry_run: bool
    metadata: dict[str, object]
    dependency_data: dict[str, object]
    dependency_task_results: NotRequired[list[str]]
    aws_session: NotRequired[AwsSessionWire]


@dataclass(frozen=True)
class AwsSessionOptions:
    """Provider configuration for an already selected AWS account."""

    profile: str | None
    access_strategy: str
    role_name: str | None
    role_session_name: str | None
    external_id: str | None


@cache
def _assume_role_factory() -> SessionFactory:
    """Reuse the worker's thread-local Boto3 client builder across assumed roles."""
    from anvil.providers.aws.session import SessionFactory

    return SessionFactory()


@lru_cache(maxsize=8)
def _aws_runtime(
    account_id: str, bootstrap_region: str, options: AwsSessionOptions
) -> AwsExecutionRuntime:
    """Keep a bounded cache of credential providers and refresh state."""
    from anvil.execution_context import ExecutionContext
    from anvil.providers.aws.account import Account, AccountAccessStrategy
    from anvil.providers.aws.config import DEFAULT_ROLE_SESSION_NAME
    from anvil.providers.aws.provider import AwsExecutionRuntime
    from anvil.providers.aws.session import SessionFactory

    strategy = AccountAccessStrategy(options.access_strategy)
    # Each runtime still owns its credentials and refresh state. Direct sessions
    # can be customized by tasks, so keep their factory local to the runtime.
    factory = (
        _assume_role_factory()
        if strategy is AccountAccessStrategy.ASSUME_ROLE
        else SessionFactory()
    )
    return AwsExecutionRuntime(
        account=Account(
            account_id=account_id,
            account_alias=account_id,
            is_management=False,
            access_strategy=strategy,
            role_name=options.role_name,
            role_session_name=options.role_session_name or DEFAULT_ROLE_SESSION_NAME,
            external_id=options.external_id,
            base_session=factory.create_base_session(
                profile_name=options.profile, region_name=bootstrap_region
            ),
            context=ExecutionContext(
                regions=[bootstrap_region], dry_run=True, tasks=[], metadata={}
            ),
            regions=[bootstrap_region],
            session_factory=factory,
        )
    )


@lru_cache(maxsize=64)
def _aws_task(name: str) -> Callable[..., object]:
    """Load an installed AWS task of any execution scope."""
    from anvil.task_loader import TaskScope, resolve_tasks

    return (
        resolve_tasks(
            task_specs=[{"name": name}],
            provider_name="aws",
            supported_task_scopes=frozenset(TaskScope),
        )
        .ordered[0]
        .run
    )


def worker(task_names: list[str] | None = None) -> None:
    """Serve supported AWS tasks through the shared task protocol."""
    from anvil.actions import ActionRecorder
    from anvil.providers.tasks.noop import run as noop
    from anvil.results import TaskResult, WireTaskResult
    from anvil.task_errors import TaskExecutionError

    supported = {"noop", *(task_names or [])}

    def invoke(invocation: Invocation) -> dict[str, object]:
        actions: list[str] = []
        result = None
        error = None
        runtime: AwsExecutionRuntime | None = None
        started = perf_counter()
        try:
            if invocation["task_name"] not in supported:
                raise ValueError(f"unsupported task {invocation['task_name']!r}")
            dependency_data = dict(invocation["dependency_data"])
            for name in invocation.get("dependency_task_results", []):
                payload = dependency_data[name]
                dependency_data[name] = (
                    [
                        TaskResult.from_wire(row)
                        for row in cast("list[WireTaskResult]", payload)
                    ]
                    if isinstance(payload, list)
                    else TaskResult.from_wire(cast("WireTaskResult", payload))
                )
            with redirect_stdout(sys.stderr):
                if invocation["task_name"] == "noop":
                    run = noop
                    scoped_session = nullcontext({"region": invocation["region"]})
                else:
                    wire_options = invocation["aws_session"]
                    options = AwsSessionOptions(
                        profile=wire_options["profile"],
                        access_strategy=wire_options["access_strategy"],
                        role_name=wire_options["role_name"],
                        role_session_name=wire_options["role_session_name"],
                        external_id=wire_options["external_id"],
                    )
                    run = _aws_task(invocation["task_name"])
                    runtime = _aws_runtime(
                        invocation["execution_target_id"],
                        wire_options.get("bootstrap_region") or invocation["region"],
                        options,
                    )
                    scoped_session = closing(
                        runtime.build_session(region=invocation["region"])
                    )
                with scoped_session as session:
                    result = run(
                        provider=invocation["provider"],
                        execution_target_id=invocation["execution_target_id"],
                        execution_target_name=invocation["execution_target_name"],
                        execution_target_type=invocation["execution_target_type"],
                        region=invocation["region"],
                        session=session,
                        dry_run=invocation["dry_run"],
                        metadata=invocation["metadata"],
                        dependency_data=dependency_data,
                        actions=ActionRecorder(actions=actions),
                    )
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            if isinstance(exc, TaskExecutionError):
                result = exc.partial_result
        finally:
            if runtime is not None:
                runtime.record_region_outcome(
                    region=invocation["region"],
                    duration_seconds=perf_counter() - started,
                    failed=error is not None,
                    interrupted=False,
                )
        return {
            "target_id": invocation["execution_target_id"],
            "region": invocation["region"],
            "task_id": invocation["task_id"],
            "task_name": invocation["task_name"],
            "status": "error" if error is not None else "success",
            "result": result,
            "actions": actions,
            "error": error,
            "skip_reason": None,
        }

    print(
        json.dumps({"protocol_version": 1, "task_names": sorted(supported)}), flush=True
    )
    for line in sys.stdin:
        request = json.loads(line)
        match request["type"]:
            case "run":
                results = [invoke(invocation) for invocation in request["invocations"]]
                print(json.dumps({"results": results}), flush=True)
            case "stop":
                return
            case message_type:
                raise ValueError(f"unsupported message type {message_type!r}")
    raise RuntimeError("worker reached EOF before shutdown")


if __name__ == "__main__":
    from anvil._worker_logging import configure_worker_logging

    configure_worker_logging()
    worker(sys.argv[1:])
