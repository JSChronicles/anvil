"""Run Anvil's existing noop task for the Rust proof of concept."""

from __future__ import annotations

import argparse
import json
import sys
from time import perf_counter
from typing import TYPE_CHECKING, cast

from anvil._rust_task_worker import worker

if TYPE_CHECKING:
    from anvil.descriptors import TargetDescriptor
    from anvil.execution_context import ExecutionContext
    from anvil.providers.base import ExecutionTarget, Provider


class FixtureRuntime:
    """Provide local sessions without loading an SDK or credentials."""

    def build_session(self, *, region: str) -> dict[str, str]:
        """Return the requested fixture session."""
        return {"region": region}

    def record_region_outcome(
        self, *, region: str, duration_seconds: float, failed: bool, interrupted: bool
    ) -> None:
        """Accept the runner's region outcome."""

    def close(self) -> None:
        """Finish the provider runtime."""


class FixtureProvider:
    """Supply the session protocol required by the Python runner."""

    def prepare_execution_runtime(
        self,
        *,
        target: TargetDescriptor,
        execution_target: ExecutionTarget,
        context: ExecutionContext,
    ) -> FixtureRuntime:
        """Build the runtime for one target."""
        return FixtureRuntime()


def baseline(targets: int, region_count: int, workers: int, dry_run: bool) -> None:
    """Execute the fixture through Anvil's existing provider scheduler."""
    from anvil.descriptors import TargetDescriptor
    from anvil.execution_context import ExecutionContext
    from anvil.providers.base import ExecutionTarget
    from anvil.providers.tasks.noop import run
    from anvil.runner import _execute_provider_targets
    from anvil.task_loader import ResolvedTask

    regions = [f"region-{index:08}" for index in range(region_count)]
    target = TargetDescriptor(
        name="noop-benchmark",
        provider="fixture",
        mode="local",
        tasks=[],
        max_workers=workers,
    )
    execution_targets = [
        ExecutionTarget(
            id=(target_id := f"target-{index:08}"),
            name=target_id,
            type="resource",
            provider=target.provider,
            regions=regions,
        )
        for index in range(targets)
    ]
    context = ExecutionContext(
        regions=regions,
        tasks=[ResolvedTask(name="noop", run=run, depends_on=[])],
        dry_run=dry_run,
        metadata={},
        fail_fast=False,
        max_parallel_regions=1,
    )
    print("ready", flush=True)
    expect("run")

    started = perf_counter()
    result = _execute_provider_targets(
        # This scheduler entry point only uses the provider's runtime hook.
        provider=cast("Provider", FixtureProvider()),
        target=target,
        context=context,
        execution_targets=execution_targets,
        benchmark_data=None,
    )
    tasks = [
        {
            "target_id": entity.id,
            "region": task.region,
            "task_id": task.task_id,
            "task_name": task.task_name,
            "status": task.status.value,
            "result": task.result,
            "actions": task.actions,
            "error": task.error,
            "skip_reason": task.skip_reason,
        }
        for entity in result.entities
        for task in entity.tasks
    ]
    execution_seconds = perf_counter() - started
    print(json.dumps({"execution_seconds": execution_seconds, "tasks": tasks}))


def expect(message: str) -> None:
    """Read the next command from the benchmark controller."""
    if sys.stdin.readline().rstrip() != message:
        raise RuntimeError(f"expected {message!r} from benchmark controller")


def main() -> None:
    """Select the baseline runner or persistent worker."""
    if sys.argv[1:] == ["worker"]:
        worker(["noop"])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", type=int)
    parser.add_argument("regions", type=int)
    parser.add_argument("workers", type=int)
    parser.add_argument("dry_run", choices=("true", "false"))
    args = parser.parse_args()
    expect("prepare")
    baseline(args.targets, args.regions, args.workers, args.dry_run == "true")


if __name__ == "__main__":
    main()
