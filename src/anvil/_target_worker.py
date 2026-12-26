"""Validate selected targets together and execute each in its own worker."""

import json
import os
import sys
from contextlib import nullcontext, redirect_stdout
from pathlib import Path

from anvil._cancellation import cancellation_scope
from anvil._worker_logging import configure_worker_logging
from anvil.execution_journal import ForwardJournal, forward_run
from anvil.runner import run_auth_checks, run_multiple_targets
from anvil.task_loader import TaskScope, resolve_tasks
from anvil.validators import load_config_descriptors


def _dispatch(request: dict) -> dict:
    """Prepare an SDK adapter without rereading the config or retry history."""
    operation = request["operation"]
    if operation == "aws":
        return {
            name: resolve_tasks(
                task_specs=[{"name": name}],
                provider_name="aws",
                supported_task_scopes=frozenset(TaskScope),
            )
            .ordered[0]
            .scope.value
            for name in request["names"]
        }
    if operation == "validate":
        from anvil.provider_loader import load_provider

        targets = request["targets"] if "targets" in request else [request["target"]]
        for raw in targets:
            loaded = load_config_descriptors(
                config={"schema_version": 2, "targets": [raw]}
            )
            target = loaded.targets[0]
            provider = load_provider(target.provider)
            resolve_tasks(
                task_specs=target.tasks,
                provider_name=target.provider,
                supported_task_scopes=provider.metadata.supported_task_scopes,
            )
            provider.resolve_target_filters(
                target=target,
                include_override=request["include"],
                exclude_override=request["exclude"],
            )
        return {}
    if operation not in {"auth", "run"}:
        raise ValueError("Unknown Python target worker operation")
    loaded = load_config_descriptors(
        config={"schema_version": 2, "targets": [request["target"]]}
    )
    if operation == "auth":
        return run_auth_checks(targets=loaded.targets).auth_results[0].to_dict()
    result = run_multiple_targets(
        targets=loaded.targets,
        max_parallel_targets=1,
        cli_dry_run=request["dry_run"],
        cli_include=request["include"],
        cli_exclude=request["exclude"],
        benchmark_enabled=request["benchmark"],
        rust_scheduler=True,
    )
    payload = result.target_results[0].to_dict() if result.target_results else {}
    if result.auth_results:
        payload["auth"] = result.auth_results[0].to_dict()
    return {
        "success": not (result.has_auth_failures or result.has_target_failures),
        "payload": payload,
    }


def main() -> None:
    """Keep standard output reserved for the response."""
    configure_worker_logging()
    journal = (
        ForwardJournal(sys.stdout.buffer)
        if os.environ.get("ANVIL_RESULT_EVENTS") == "1"
        else None
    )
    marker = os.environ.get("ANVIL_CANCEL_FILE")
    with (
        forward_run.set(journal),
        redirect_stdout(sys.stderr),
        cancellation_scope(Path(marker)) if marker else nullcontext(),
    ):
        response = _dispatch(json.load(sys.stdin.buffer))
    print(json.dumps(response))


if __name__ == "__main__":
    main()
