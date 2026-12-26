"""
CLI entrypoint for Anvil config-driven provider target processing.
"""

from __future__ import annotations

import argparse
import datetime
import inspect
import json
import logging
import os
import shlex
import shutil
import sys
import time
import warnings
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from importlib import util as importlib_util
from pathlib import Path
from typing import Protocol

import yaml
from anvil._cli_launcher import package_version as _package_version
from anvil._components import DiscoveryIssue as DiscoveryIssue
from anvil._rust_catalog import select_tasks as select_native_tasks
from anvil._rust_catalog import task_listing as native_task_listing
from anvil import _cancellation
from anvil.execution_journal import current_run, recording
from anvil.descriptors import LoadedConfig, TargetDescriptor
from anvil.filename_utils import safe_filename_component
from anvil.processor_loader import (
    ProcessorDescriptor,
    ProcessorSpec,
    discover_processors,
    list_processors,
    load_completed_run_context,
    resolve_processor_output_path,
    run_configured_post_processors,
    run_processors,
)
from anvil.processor_validation import processor_validation_errors
from anvil.provider_loader import (
    ProviderDescriptor,
    discover_providers,
    list_providers,
    load_provider,
)
from anvil.provider_profiles import ProviderProfileConfig
from anvil.providers.base import validate_provider_contract
from anvil.result_query import (
    ResultFilters,
    build_rerun_targets,
    config_file_for_failure_records,
    format_records_jsonl,
    format_records_table,
    jsonl_path_for_run,
    parse_fields,
    project_records,
    query_result_records,
    render_records_in_rust,
)
from anvil.results import EngineResult, EngineState
from anvil.runner import run_auth_checks, run_multiple_targets
from anvil.task_loader import TaskDescriptor, discover_tasks, list_tasks
from anvil.task_validation import task_catalog_ambiguity_errors, task_validation_errors
from anvil.terminal import ProgressMode, TerminalProgress, interactive_progress_enabled
from anvil.validators import load_config_descriptors, validate_config_schema

__LOGGER__ = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WrittenRunResults:
    """Paths and summary metadata written for one Anvil run."""

    run_dir: Path
    summary_path: Path
    jsonl_path: Path
    summary: dict[str, object]
    target_result_paths: dict[str, Path]
    target_file_count: int
    jsonl_record_count: int


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """Result for one requested validation category."""

    label: str
    succeeded: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class DiagnosticCheck:
    """One offline diagnostic line emitted by default validation."""

    section: str
    status: str
    label: str
    detail: str | None = None


class ListableDescriptor(Protocol):
    """Descriptor fields needed for grouped CLI listing."""

    @property
    def name(self) -> str: ...

    @property
    def source(self) -> object: ...


class DetailDescriptor(ListableDescriptor, Protocol):
    """Descriptor fields needed for CLI detail output."""

    @property
    def load(self) -> Callable[[], Callable]: ...


class DiscoveryIssueDescriptor(Protocol):
    """Diagnostic fields shared by all component discovery issues."""

    @property
    def name(self) -> str: ...

    @property
    def source(self) -> object: ...

    @property
    def error(self) -> str: ...


def _load_targets_from_config_file(path: Path) -> LoadedConfig:
    return load_config_descriptors(config=_validated_config(path))


def _validated_config(path: Path) -> dict:
    """
    Read the YAML once for dependency discovery and descriptor loading.
    """
    __LOGGER__.debug(f"Loading config from {path}")

    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    with path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}

    validate_config_schema(config=raw)
    return raw


def _execution_config(path: Path, args: argparse.Namespace) -> LoadedConfig:
    configs = getattr(args, "validated_configs", None)
    if configs is None:
        return _load_targets_from_config_file(path)
    return load_config_descriptors(config=configs[path])


def _validate_cli_overrides(
    *, loaded_config: LoadedConfig, args: argparse.Namespace
) -> None:
    """Validate CLI filter overrides using each target's provider contract."""

    include = getattr(args, "include", None)
    exclude = getattr(args, "exclude", None)
    for target in loaded_config.targets:
        provider = load_provider(target.provider)
        provider.resolve_target_filters(
            target=target, include_override=include, exclude_override=exclude
        )


def _add_common_config_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config-file",
        required=True,
        nargs="+",
        type=Path,
        help=(
            "Path(s) to schema_version: 2 YAML config file(s) defining provider targets"
        ),
    )

    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--include",
        nargs="+",
        help=(
            "Narrow the configured target set to specific provider target IDs; "
            "mutually exclusive with --exclude"
        ),
    )
    group.add_argument(
        "--exclude",
        nargs="+",
        help=(
            "Discovery-config only: exclude discovered provider target IDs; "
            "mutually exclusive with --include"
        ),
    )


def _build_run_id() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H%M%SZ")


def _create_results_run_dir(*, config_file: Path) -> Path:
    parent = Path.cwd() / "results" / config_file.stem
    run_id = _build_run_id()
    run_dir = parent / run_id
    suffix = 1
    while True:
        try:
            run_dir.mkdir(parents=True)
        except FileExistsError:
            run_dir = parent / f"{run_id}-{suffix}"
            suffix += 1
        else:
            return run_dir


def _target_result_file_path(*, target_results_dir: Path, target_name: str) -> Path:
    safe_name = safe_filename_component(target_name)
    result_file = target_results_dir / f"{safe_name}.json"
    suffix = 1

    while result_file.exists():
        result_file = target_results_dir / f"{safe_name}-{suffix}.json"
        suffix += 1

    return result_file


def _write_run_results(
    *,
    config_file: Path,
    engine_result: EngineResult,
    engine: str = "python",
    dependency_seconds: float = 0.0,
    target_engines: dict[str, str] | None = None,
) -> WrittenRunResults:
    journal = current_run.get()
    if journal is None:
        with recording(_create_results_run_dir(config_file=config_file), config_file):
            return _write_run_results(
                config_file=config_file,
                engine_result=engine_result,
                engine=engine,
                dependency_seconds=dependency_seconds,
                target_engines=target_engines,
            )
    run_dir = journal.directory
    target_results_dir = run_dir / "targets"
    target_results_dir.mkdir()
    target_files: list[dict[str, object]] = []
    target_result_paths: dict[str, Path] = {}
    for index, target_result in enumerate(engine_result.target_results):
        result_file = _target_result_file_path(
            target_results_dir=target_results_dir, target_name=target_result.target_name
        )
        target_result_paths[target_result.target_name] = result_file
        selected = (
            target_engines[target_result.target_name]
            if target_engines is not None
            else engine
        )
        journal.remaining(index, target_result, selected)
        target_files.append(journal.write_target(result_file, target_result, selected))
    if engine_result.benchmark is not None:
        engine_result.benchmark["dependency_preparation_seconds"] = dependency_seconds
        engine_result.benchmark["result_write"] = {"target_files": target_files}
    jsonl_path = jsonl_path_for_run(run_dir=run_dir)
    jsonl_record_count = journal.total

    summary = engine_result.build_summary()
    summary["engine"] = engine
    if target_engines is not None:
        summary["target_engines"] = target_engines
    if journal.pending:
        summary["total_unfinished_entities"] = len(journal.pending)
    summary_path = run_dir / "summary.json"

    summary_json = json.dumps(summary, indent=2)
    staged = summary_path.with_suffix(".tmp")
    staged.write_text(summary_json, encoding="utf-8")
    staged.replace(summary_path)
    journal.finalized = True

    __LOGGER__.info(
        f"Wrote run results to {run_dir}: summary={summary_path}, "
        f"target_files={len(engine_result.target_results)}, "
        f"jsonl_records={jsonl_record_count}"
    )

    return WrittenRunResults(
        run_dir=run_dir,
        summary_path=summary_path,
        jsonl_path=jsonl_path,
        summary=summary,
        target_result_paths=target_result_paths,
        target_file_count=len(engine_result.target_results),
        jsonl_record_count=jsonl_record_count,
    )


def _summary_has_queryable_failures(summary: dict[str, object]) -> bool:
    for key in (
        "total_failed_entities",
        "total_interrupted_entities",
        "total_unfinished_entities",
        "total_failed_tasks",
    ):
        value = summary.get(key)
        if isinstance(value, int) and value > 0:
            return True

    return False


def _display_command_path(path: Path) -> str:
    try:
        display_path = f"./{path.resolve().relative_to(Path.cwd().resolve())}"
    except ValueError:
        display_path = str(path)

    display_path = display_path.replace("\\", "/")
    return shlex.quote(display_path)


def _print_failure_followups(*, results_file: Path) -> None:
    results_path = _display_command_path(results_file)
    print()
    print("View failures:")
    print(f"  anvil results --status failed --results-file {results_path}")
    print()
    print("Rerun failed entities:")
    print(f"  anvil results --status failed --results-file {results_path} --rerun")


def _execute_targets(
    *,
    targets: list[TargetDescriptor],
    max_parallel_targets: int,
    args: argparse.Namespace,
    cli_include: list[str] | None,
    cli_exclude: list[str] | None,
    rust_scheduler: bool = False,
    mixed_rust_targets: frozenset[str] = frozenset(),
    rust_aws_tasks: tuple[tuple[str, str], ...] = (),
) -> EngineResult:
    """Execute targets with the configured terminal progress renderer.

    Args:
        targets: Provider targets to execute.
        max_parallel_targets: Maximum targets executed concurrently.
        args: Parsed CLI arguments containing execution controls.
        cli_include: Optional CLI include override.
        cli_exclude: Optional CLI exclude override.
        rust_scheduler: Use Rust scheduling for the prepared provider targets.
        mixed_rust_targets: Configured target names routed to Rust.
        rust_aws_tasks: Python task names and scopes used by native AWS.

    Returns:
        Aggregated engine results for the configured targets.
    """

    terminal_progress: TerminalProgress | None = getattr(
        args, "terminal_progress", None
    )
    if terminal_progress is None:
        return run_multiple_targets(
            targets=targets,
            max_parallel_targets=max_parallel_targets,
            cli_dry_run=args.dry_run,
            cli_include=cli_include,
            cli_exclude=cli_exclude,
            benchmark_enabled=getattr(args, "benchmark", False),
            rust_scheduler=rust_scheduler,
            mixed_rust_targets=mixed_rust_targets,
            rust_aws_tasks=rust_aws_tasks,
        )

    with terminal_progress:
        return run_multiple_targets(
            targets=targets,
            max_parallel_targets=max_parallel_targets,
            cli_dry_run=args.dry_run,
            cli_include=cli_include,
            cli_exclude=cli_exclude,
            benchmark_enabled=getattr(args, "benchmark", False),
            progress_callback=terminal_progress.handle,
            rust_scheduler=rust_scheduler,
            mixed_rust_targets=mixed_rust_targets,
            rust_aws_tasks=rust_aws_tasks,
        )


def _run_single_config_file(*, config_file: Path, args: argparse.Namespace) -> int:
    loaded_config = None
    rust_plan = None
    target_engines = None
    from anvil._native_extensions import uses_native_aws_task

    if getattr(args, "engine", "python") == "rust" or (
        getattr(args, "auto_engine", False) and uses_native_aws_task(config_file)
    ):
        from anvil._rust_engine import plan_workflow

        rust_plan = plan_workflow(config_file)
        if rust_plan.compatibility_reason:
            __LOGGER__.info(
                "Using the Python engine for %s", rust_plan.compatibility_reason
            )

    using_rust = rust_plan is not None and rust_plan.compatibility_reason is None
    prepared_rust = rust_plan is not None and rust_plan.prepared_providers
    if (
        rust_plan is not None
        and using_rust
        and not prepared_rust
        and not rust_plan.mixed
    ):
        _prepare_dependencies(args, {"aws"} if rust_plan.python_tasks else set())
    with ExitStack() as stack:
        if (
            rust_plan is not None
            and using_rust
            and not prepared_rust
            and not rust_plan.mixed
        ):
            from anvil._rust_engine import run_rust_workflow

            if rust_plan.has_post_run:
                loaded_config = _load_targets_from_config_file(config_file)
            journal = stack.enter_context(
                recording(_create_results_run_dir(config_file=config_file), config_file)
            )
            engine_result = run_rust_workflow(
                config_file=config_file,
                include=args.include,
                exclude=args.exclude,
                dry_run=args.dry_run,
                benchmark=args.benchmark,
                python_tasks=rust_plan.python_tasks,
                retain_results=rust_plan.has_post_run,
                terminal_progress=getattr(args, "terminal_progress", None),
            )
            written_results = _write_run_results(
                dependency_seconds=getattr(args, "dependency_seconds", 0.0),
                config_file=config_file,
                engine_result=engine_result,
                engine="rust",
            )
        else:
            loaded_config = _execution_config(config_file, args)
            _validate_cli_overrides(loaded_config=loaded_config, args=args)
            if not hasattr(args, "validated_configs"):
                _prepare_dependencies(
                    args,
                    {
                        target.provider
                        for target in loaded_config.targets
                        if not (
                            target.provider == "aws"
                            and using_rust
                            and rust_plan is not None
                            and not rust_plan.python_tasks
                        )
                    },
                )
            mixed_rust_targets = frozenset()
            if rust_plan is not None and rust_plan.mixed:
                from anvil._rust_engine import RUST_PROVIDERS

                mixed_rust_targets = frozenset(
                    target.name
                    for target in loaded_config.targets
                    if target.provider in RUST_PROVIDERS
                )
                target_engines = _target_engines(
                    loaded_config.targets, mixed_rust_targets
                )
            journal = stack.enter_context(
                recording(_create_results_run_dir(config_file=config_file), config_file)
            )
            engine_result = _execute_targets(
                targets=loaded_config.targets,
                max_parallel_targets=loaded_config.max_parallel_targets,
                args=args,
                cli_include=args.include,
                cli_exclude=args.exclude,
                rust_scheduler=prepared_rust,
                mixed_rust_targets=mixed_rust_targets,
                rust_aws_tasks=rust_plan.python_tasks if rust_plan is not None else (),
            )
            written_results = _write_run_results(
                dependency_seconds=getattr(args, "dependency_seconds", 0.0),
                config_file=config_file,
                engine_result=engine_result,
                engine=_combined_engine(target_engines)
                if target_engines is not None
                else "rust"
                if using_rust
                else "python",
                target_engines=target_engines,
            )
        cancellation = _cancellation.current.get()
        cancelled = engine_result.state is EngineState.CANCELLED or (
            cancellation is not None and cancellation.is_set()
        )
        if loaded_config is not None and not cancelled:
            run_configured_post_processors(
                targets=loaded_config.targets,
                target_results=engine_result.target_results,
                run_dir=written_results.run_dir,
                summary_path=written_results.summary_path,
                summary=written_results.summary,
                target_result_paths=written_results.target_result_paths,
            )
    if journal.pending:
        __LOGGER__.warning(
            f"Incomplete execution. Retained {journal.directory / 'execution.jsonl'}"
        )
    if _summary_has_queryable_failures(written_results.summary):
        _print_failure_followups(results_file=written_results.jsonl_path)

    if cancelled:
        return 130
    return 0 if engine_result.state is EngineState.COMPLETED_SUCCESS else 1


def _target_engines(
    targets: list[TargetDescriptor], rust_targets: frozenset[str]
) -> dict[str, str]:
    """Report the selected scheduler for each configured target."""
    return {
        target.name: "rust" if target.name in rust_targets else "python"
        for target in targets
    }


def _combined_engine(target_engines: dict[str, str]) -> str:
    engines = set(target_engines.values())
    return next(iter(engines)) if len(engines) == 1 else "mixed"


def _prepare_dependencies(args: argparse.Namespace, providers: set[str]) -> None:
    """Activate only for the current command, including its Python worker children."""
    if not providers or getattr(args, "dependencies", None) == "off":
        args.dependency_seconds = 0.0
        return
    started = time.perf_counter()
    from anvil._dependencies import prepare, worker_environment

    directory = prepare(
        providers,
        getattr(args, "dependencies", None),
        getattr(args, "terminal_progress", None) is not None,
    )
    if directory is not None:
        from anvil._rust_engine import provider_worker

        python, paths = worker_environment(directory)
        previous = os.environ.get("PYTHONPATH")
        sys.path.insert(0, paths[0])
        args.dependency_scope.callback(sys.path.remove, paths[0])
        token = provider_worker.set(python)
        args.dependency_scope.callback(provider_worker.reset, token)
        os.environ["PYTHONPATH"] = os.pathsep.join(paths)
        if previous is None:
            args.dependency_scope.callback(os.environ.pop, "PYTHONPATH", None)
        else:
            args.dependency_scope.callback(
                os.environ.__setitem__, "PYTHONPATH", previous
            )
    args.dependency_seconds = time.perf_counter() - started


def _prepare_python_configs(args: argparse.Namespace) -> None:
    """Collect Python dependencies across a batch before starting the first target."""
    if getattr(args, "dependencies", None) == "off":
        return
    providers = set()
    args.validated_configs = {
        path: _validated_config(path) for path in args.config_file
    }
    for config in args.validated_configs.values():
        providers.update(
            target["provider"]["name"].strip().lower() for target in config["targets"]
        )
    _prepare_dependencies(args, providers)


def _cmd_run(args: argparse.Namespace) -> int:
    if getattr(args, "engine", None) == "python" and not getattr(
        args, "auto_engine", False
    ):
        _prepare_python_configs(args)
    exit_code = 0

    for config_file in args.config_file:
        run_exit_code = _run_single_config_file(config_file=config_file, args=args)
        if run_exit_code == 130:
            return 130
        if run_exit_code != 0:
            exit_code = 1

    return exit_code


def _cmd_auth_check(args: argparse.Namespace) -> int:
    if hasattr(args, "dependency_scope"):
        _prepare_python_configs(args)
    overall_exit_code = 0

    for config_file in args.config_file:
        loaded_config = _execution_config(config_file, args)
        _validate_cli_overrides(loaded_config=loaded_config, args=args)

        engine_result: EngineResult = run_auth_checks(targets=loaded_config.targets)

        auth_payload: dict[str, str | list[dict[str, object]]] = {
            "generated_at": engine_result.generated_at,
            "auth": [
                auth_result.to_dict() for auth_result in engine_result.auth_results
            ],
        }

        if not args.quiet:
            print(json.dumps(auth_payload, indent=2))

        if engine_result.state is not EngineState.COMPLETED_SUCCESS:
            overall_exit_code = 1

    return overall_exit_code


def _cmd_validate_auth(args: argparse.Namespace) -> int:
    if args.config_file is None:
        raise ValueError("--config-file is required with --auth")

    auth_args = argparse.Namespace(
        config_file=args.config_file,
        include=args.include,
        exclude=args.exclude,
        quiet=True,
    )
    if hasattr(args, "dependency_scope"):
        auth_args.dependency_scope = args.dependency_scope
        auth_args.dependencies = args.dependencies
    return _cmd_auth_check(auth_args)


def _validate_config_files(args: argparse.Namespace) -> None:
    if args.config_file is None:
        raise ValueError("--config-file is required for config validation")

    check_dependencies = getattr(args, "dependencies", None) == "check"
    if check_dependencies:
        _prepare_python_configs(args)
    for config_file in args.config_file:
        loaded_config = (
            load_config_descriptors(config=args.validated_configs[config_file])
            if check_dependencies
            else _load_targets_from_config_file(config_file)
        )
        _validate_cli_overrides(loaded_config=loaded_config, args=args)


def _print_grouped_listing(
    *, label: str, descriptors: Sequence[ListableDescriptor]
) -> None:
    """Print descriptors grouped by their source."""
    print(f"Available {label}:")

    current_source: str | None = None
    for descriptor in descriptors:
        source_label = str(descriptor.source)
        if source_label != current_source:
            if current_source is not None:
                print()

            print(f"{source_label}:")
            current_source = source_label

        print(f"  - {descriptor.name}")


def _detail_text(*, descriptor: DetailDescriptor) -> str:
    try:
        run = descriptor.load()
    except Exception as exc:
        raise ValueError(f"{descriptor.name} ({descriptor.source}): {exc}") from exc

    doc = inspect.getdoc(run)
    if doc is None:
        module = inspect.getmodule(run)
        if module is not None:
            doc = inspect.getdoc(module)

    if doc is None:
        raise ValueError(
            f"No detail available for {descriptor.name} ({descriptor.source})"
        )

    return f"{descriptor.name} ({descriptor.source})\n\n{doc}"


def _select_detail_descriptor(
    *, descriptors: Sequence[DetailDescriptor], name: str, label: str
) -> DetailDescriptor:
    matches = [descriptor for descriptor in descriptors if descriptor.name == name]
    if not matches:
        available_display = ", ".join(
            sorted({descriptor.name for descriptor in descriptors})
        )
        raise ValueError(
            f"Unknown {label}: {name}. Available {label}s: {available_display}"
        )

    if len(matches) > 1:
        source_display = ", ".join(str(descriptor.source) for descriptor in matches)
        raise ValueError(
            f"{label.capitalize()} '{name}' is ambiguous; found in multiple "
            f"sources: {source_display}"
        )

    return matches[0]


def _print_single_detail(
    *, descriptors: Sequence[DetailDescriptor], name: str, label: str
) -> None:
    descriptor = _select_detail_descriptor(
        descriptors=descriptors, name=name, label=label
    )
    print(_detail_text(descriptor=descriptor))


def _cmd_list(args: argparse.Namespace) -> int:
    _validate_list_args(args)

    if args.tasks is not None:
        if args.detail:
            descriptors = discover_tasks().tasks
            selected = select_native_tasks(descriptors, args.tasks, detail=True)
            if selected is None:
                _print_single_detail(
                    descriptors=descriptors, name=args.tasks[0], label="task"
                )
            else:
                print(_detail_text(descriptor=selected[0]))
            return 0

        descriptors = list_tasks()
        listing = native_task_listing(descriptors)
        if listing is None:
            _print_grouped_listing(label="tasks", descriptors=descriptors)
        else:
            print(listing, end="")
        return 0

    if getattr(args, "providers", False):
        _print_grouped_listing(label="providers", descriptors=list_providers())
        return 0

    if args.detail:
        _print_single_detail(
            descriptors=discover_processors().processors,
            name=args.processors[0],
            label="processor",
        )
        return 0

    _print_grouped_listing(label="processors", descriptors=list_processors())
    return 0


def _discovery_issue_messages(issues: Sequence[DiscoveryIssueDescriptor]) -> list[str]:
    return [f"{issue.name} ({issue.source}): {issue.error}" for issue in issues]


def _raise_validation_errors(errors: list[str]) -> None:
    if errors:
        raise ValueError("\n  - " + "\n  - ".join(errors))


def _select_task_descriptors(
    *, descriptors: list[TaskDescriptor], task_names: list[str]
) -> list[TaskDescriptor]:
    selected = select_native_tasks(descriptors, task_names)
    if selected is not None:
        return selected
    available_names = {descriptor.name for descriptor in descriptors}
    unknown_names = [name for name in task_names if name not in available_names]

    if unknown_names:
        available_display = ", ".join(sorted(available_names))
        unknown_display = ", ".join(unknown_names)
        raise ValueError(
            f"Unknown task(s): {unknown_display}. Available tasks: {available_display}"
        )

    requested_names = set(task_names)
    return [
        descriptor for descriptor in descriptors if descriptor.name in requested_names
    ]


def _validate_selected_tasks(task_names: list[str] | None) -> None:
    discovery = discover_tasks()
    errors: list[str] = []
    descriptors = discovery.tasks

    if task_names:
        try:
            descriptors = _select_task_descriptors(
                descriptors=discovery.tasks, task_names=task_names
            )
        except ValueError as exc:
            errors.append(str(exc))
            errors.extend(_discovery_issue_messages(discovery.issues))
            _raise_validation_errors(errors)
    else:
        errors.extend(_discovery_issue_messages(discovery.issues))

    provider_catalogs = getattr(discovery, "provider_catalogs", {})
    errors.extend(
        task_catalog_ambiguity_errors(
            provider_catalogs, task_names=set(task_names) if task_names else None
        )
    )
    errors.extend(task_validation_errors(descriptors))
    _raise_validation_errors(errors)


def _select_processor_descriptors(
    *, descriptors: list[ProcessorDescriptor], processor_names: list[str]
) -> list[ProcessorDescriptor]:
    requested_names = set(processor_names)
    available_names = {descriptor.name for descriptor in descriptors}
    unknown_names = [name for name in processor_names if name not in available_names]

    if unknown_names:
        available_display = ", ".join(sorted(available_names))
        unknown_display = ", ".join(unknown_names)
        raise ValueError(
            f"Unknown processor(s): {unknown_display}. "
            f"Available processors: {available_display}"
        )

    return [
        descriptor for descriptor in descriptors if descriptor.name in requested_names
    ]


def _validate_selected_processors(processor_names: list[str] | None) -> None:
    discovery = discover_processors()
    errors: list[str] = []
    processors = discovery.processors

    if processor_names:
        try:
            processors = _select_processor_descriptors(
                descriptors=discovery.processors, processor_names=processor_names
            )
        except ValueError as exc:
            errors.append(str(exc))
            errors.extend(_discovery_issue_messages(discovery.issues))
            _raise_validation_errors(errors)
    else:
        errors.extend(_discovery_issue_messages(discovery.issues))

    errors.extend(processor_validation_errors(processors))
    _raise_validation_errors(errors)


def _select_provider_descriptors(
    *, descriptors: list[ProviderDescriptor], provider_names: list[str]
) -> list[ProviderDescriptor]:
    descriptor_by_name = {descriptor.name: descriptor for descriptor in descriptors}
    unknown_names = [name for name in provider_names if name not in descriptor_by_name]

    if unknown_names:
        available_names = ", ".join(sorted(descriptor_by_name))
        unknown_display = ", ".join(unknown_names)
        raise ValueError(
            f"Unknown provider(s): {unknown_display}. "
            f"Available providers: {available_names}"
        )

    return [descriptor_by_name[name] for name in provider_names]


def _validate_selected_providers(provider_names: list[str] | None) -> None:
    discovery = discover_providers()
    errors: list[str] = []
    providers = discovery.providers

    if provider_names:
        requested_names = set(provider_names)
        errors.extend(
            _discovery_issue_messages(
                [issue for issue in discovery.issues if issue.name in requested_names]
            )
        )
        try:
            providers = _select_provider_descriptors(
                descriptors=discovery.providers, provider_names=provider_names
            )
        except ValueError as exc:
            errors.append(str(exc))
            errors.extend(_discovery_issue_messages(discovery.issues))
            _raise_validation_errors(errors)
    else:
        errors.extend(_discovery_issue_messages(discovery.issues))

    for descriptor in providers:
        try:
            provider = descriptor.load()
            validate_provider_contract(provider)
        except Exception as exc:
            errors.append(f"{descriptor.name} ({descriptor.source}): {exc}")

    _raise_validation_errors(errors)


def _validation_result(label: str, callback) -> ValidationResult:
    try:
        result = callback()
    except Exception as exc:
        return ValidationResult(label=label, succeeded=False, error=str(exc))

    if isinstance(result, int) and result != 0:
        return ValidationResult(label=label, succeeded=False)

    return ValidationResult(label=label, succeeded=True)


def _print_validation_summary(results: list[ValidationResult]) -> None:
    for result in results:
        status = "[OK]" if result.succeeded else "[ERROR]"
        print(f"{status:<8} {result.label}")
        if result.error is not None:
            for error_line in result.error.splitlines():
                if error_line:
                    print(f"         {error_line}")


def _cmd_validate(args: argparse.Namespace) -> int:
    results: list[ValidationResult] = []

    if args.config_file is not None and not args.auth:
        results.append(
            _validation_result("Config", lambda: _validate_config_files(args))
        )

    if args.tasks is not None:
        results.append(
            _validation_result("Tasks", lambda: _validate_selected_tasks(args.tasks))
        )

    if args.processors is not None:
        results.append(
            _validation_result(
                "Processors", lambda: _validate_selected_processors(args.processors)
            )
        )

    if getattr(args, "providers", None) is not None:
        results.append(
            _validation_result(
                "Providers", lambda: _validate_selected_providers(args.providers)
            )
        )

    if args.auth:
        results.append(
            _validation_result("Authentication", lambda: _cmd_validate_auth(args))
        )

    if not results:
        checks = _diagnostic_checks(args)
        if not args.quiet:
            _print_diagnostic_checks(checks)
        return 1 if any(check.status == "ERROR" for check in checks) else 0

    if not args.quiet:
        _print_validation_summary(results)
    return 0 if all(result.succeeded for result in results) else 1


def _module_available(module_name: str) -> bool:
    try:
        return importlib_util.find_spec(module_name) is not None
    except ModuleNotFoundError:
        return False


def _diagnostic_dependency_checks() -> list[DiagnosticCheck]:
    dependencies = [
        ("1password", "onepassword.client", "onepassword-sdk", "1password"),
        ("aws", "boto3", "boto3", "aws"),
        ("azure", "azure.identity", "azure-identity", "azure"),
        ("cloudflare", "cloudflare", "cloudflare", "cloudflare"),
        ("datadog", "datadog_api_client", "datadog-api-client", "datadog"),
        ("gcp", "google.auth", "google-auth", "gcp"),
        ("github", "github", "PyGithub", "github"),
        ("gitlab", "gitlab", "python-gitlab", "gitlab"),
        ("jfrogartifactory", "pyartifactory", "pyartifactory2", "jfrog-artifactory"),
        ("pagerduty", "pagerduty", "pagerduty", "pagerduty"),
    ]

    checks: list[DiagnosticCheck] = []
    for provider_name, module_name, package_name, extra_name in dependencies:
        if _module_available(module_name):
            checks.append(
                DiagnosticCheck(
                    section="Optional Dependencies",
                    status="OK",
                    label=provider_name,
                    detail=f"{package_name} importable",
                )
            )
        else:
            checks.append(
                DiagnosticCheck(
                    section="Optional Dependencies",
                    status="WARN",
                    label=provider_name,
                    detail=(
                        f"{package_name} not importable; install with "
                        f"'uv pip install \"anvil[{extra_name}]\"' or, for a "
                        f"source checkout, 'uv sync --extra {extra_name}'"
                        if extra_name is not None
                        else f"{package_name} not importable; reinstall anvil"
                    ),
                )
            )

    return checks


def _diagnostic_discovery_checks() -> list[DiagnosticCheck]:
    checks: list[DiagnosticCheck] = []

    provider_discovery = discover_providers()
    provider_names = ", ".join(
        descriptor.name for descriptor in provider_discovery.providers
    )
    checks.append(
        DiagnosticCheck(
            section="Discovery",
            status="OK",
            label="providers",
            detail=provider_names or "none",
        )
    )
    for issue in provider_discovery.issues:
        checks.append(
            DiagnosticCheck(
                section="Discovery",
                status="WARN",
                label=f"provider {issue.name}",
                detail=f"{issue.source}: {issue.error}",
            )
        )

    task_discovery = discover_tasks()
    checks.append(
        DiagnosticCheck(
            section="Discovery",
            status="OK" if not task_discovery.issues else "WARN",
            label="tasks",
            detail=f"{len(task_discovery.tasks)} discovered",
        )
    )
    for issue in task_discovery.issues:
        checks.append(
            DiagnosticCheck(
                section="Discovery",
                status="WARN",
                label=f"task {issue.name}",
                detail=f"{issue.source}: {issue.error}",
            )
        )

    processor_discovery = discover_processors()
    checks.append(
        DiagnosticCheck(
            section="Discovery",
            status="OK" if not processor_discovery.issues else "WARN",
            label="processors",
            detail=f"{len(processor_discovery.processors)} discovered",
        )
    )
    for issue in processor_discovery.issues:
        checks.append(
            DiagnosticCheck(
                section="Discovery",
                status="WARN",
                label=f"processor {issue.name}",
                detail=f"{issue.source}: {issue.error}",
            )
        )

    return checks


def _env_present(name: str) -> bool:
    return bool(os.environ.get(name))


def _diagnostic_auth_source_checks() -> list[DiagnosticCheck]:
    home = Path.home()
    aws_config_path = home / ".aws" / "config"
    anvil_config_path = ProviderProfileConfig().path
    anvil_config_exists = anvil_config_path.exists()
    checks = [
        DiagnosticCheck(
            section="Auth Sources",
            status="OK" if _env_present("AWS_PROFILE") else "WARN",
            label="AWS_PROFILE",
            detail="set" if _env_present("AWS_PROFILE") else "not set",
        ),
        DiagnosticCheck(
            section="Auth Sources",
            status="OK" if aws_config_path.exists() else "WARN",
            label="AWS config",
            detail=str(aws_config_path) if aws_config_path.exists() else "not found",
        ),
        DiagnosticCheck(
            section="Auth Sources",
            status="OK" if _env_present("GOOGLE_APPLICATION_CREDENTIALS") else "WARN",
            label="GOOGLE_APPLICATION_CREDENTIALS",
            detail=(
                "set" if _env_present("GOOGLE_APPLICATION_CREDENTIALS") else "not set"
            ),
        ),
        DiagnosticCheck(
            section="Auth Sources",
            status="OK" if _env_present("GITHUB_TOKEN") else "WARN",
            label="GITHUB_TOKEN",
            detail="set" if _env_present("GITHUB_TOKEN") else "not set",
        ),
        DiagnosticCheck(
            section="Auth Sources",
            status="OK" if anvil_config_exists else "WARN",
            label="Anvil config",
            detail=str(anvil_config_path) if anvil_config_exists else "not found",
        ),
    ]

    for executable_name in ("aws", "az", "gcloud", "gh"):
        executable_path = shutil.which(executable_name)
        checks.append(
            DiagnosticCheck(
                section="Auth Sources",
                status="OK" if executable_path else "WARN",
                label=f"{executable_name} executable",
                detail=executable_path or "not found on PATH",
            )
        )

    return checks


def _diagnostic_path_checks() -> list[DiagnosticCheck]:
    from anvil._cli_launcher import _find_frontend
    from anvil._rust_engine import _find_executable

    frontend = _find_frontend()
    try:
        engine = _find_executable()
    except FileNotFoundError:
        engine = None
    cwd = Path.cwd()
    results_dir = cwd / "results"
    return [
        DiagnosticCheck(
            section="Environment",
            status="OK",
            label="Python",
            detail=sys.version.split()[0],
        ),
        DiagnosticCheck(
            section="Environment",
            status="OK",
            label="Anvil",
            detail=_package_version("anvil"),
        ),
        DiagnosticCheck(
            section="Environment",
            status="OK" if frontend and frontend.is_file() else "WARN",
            label="Rust CLI",
            detail=str(frontend or "unavailable"),
        ),
        DiagnosticCheck(
            section="Environment",
            status="OK" if engine else "WARN",
            label="Native engine",
            detail=engine or "unavailable",
        ),
        DiagnosticCheck(
            section="Environment",
            status="OK",
            label="Working directory",
            detail=str(cwd),
        ),
        DiagnosticCheck(
            section="Environment",
            status="OK" if results_dir.is_dir() else "WARN",
            label="Results directory",
            detail=str(results_dir) if results_dir.exists() else "not created yet",
        ),
    ]


def _diagnostic_config_checks(args: argparse.Namespace) -> list[DiagnosticCheck]:
    checks: list[DiagnosticCheck] = []
    if args.config_file is None:
        return checks

    for config_file in args.config_file:
        try:
            loaded_config = _execution_config(config_file, args)
            _validate_cli_overrides(loaded_config=loaded_config, args=args)
        except Exception as error:
            checks.append(
                DiagnosticCheck(
                    section="Config",
                    status="ERROR",
                    label=str(config_file),
                    detail=str(error),
                )
            )
            continue

        provider_names = sorted({target.provider for target in loaded_config.targets})
        checks.append(
            DiagnosticCheck(
                section="Config",
                status="OK",
                label=str(config_file),
                detail=(
                    f"{len(loaded_config.targets)} target(s); "
                    f"providers: {', '.join(provider_names) or 'none'}"
                ),
            )
        )

    return checks


def _diagnostic_checks(args: argparse.Namespace) -> list[DiagnosticCheck]:
    return [
        *_diagnostic_path_checks(),
        *_diagnostic_dependency_checks(),
        *_diagnostic_discovery_checks(),
        *_diagnostic_auth_source_checks(),
        *_diagnostic_config_checks(args),
    ]


def _print_diagnostic_checks(checks: list[DiagnosticCheck]) -> None:
    print("Anvil Validation Diagnostics")

    current_section: str | None = None
    for check in checks:
        if check.section != current_section:
            print()
            print(check.section)
            current_section = check.section

        detail = f" {check.detail}" if check.detail else ""
        print(f"[{check.status}] {check.label}{detail}")


def _result_filters_from_args(args: argparse.Namespace) -> ResultFilters:
    return ResultFilters(
        record_type=args.type,
        status=args.status,
        target=args.target,
        entity=args.entity,
        region=args.region,
        task=args.task,
    )


def _load_filtered_result_records(
    args: argparse.Namespace,
    *,
    limit: int | None = None,
    native: bool = False,
    failures_only: bool = False,
) -> list[dict[str, object]]:
    return query_result_records(
        results_dir=Path.cwd() / "results",
        files=args.results_file,
        filters=_result_filters_from_args(args),
        limit=limit,
        native=native,
        failures_only=failures_only,
    )


def _print_query_payload(
    payload: list[dict[str, object]],
    *,
    fields: list[str] | None,
    output_json: bool,
    output_jsonl: bool,
) -> None:
    projected_payload = project_records(payload, fields=fields)

    if output_json:
        print(json.dumps(projected_payload, indent=2))
        return

    if output_jsonl:
        jsonl_payload = format_records_jsonl(projected_payload)
        if jsonl_payload:
            print(jsonl_payload)
        return

    print(format_records_table(payload, fields=fields))


def _emit_result_records(
    args: argparse.Namespace, records: list[dict[str, object]]
) -> None:
    fields = parse_fields(args.fields)
    output_format = "json" if args.json else "jsonl" if args.jsonl else "table"
    rendered = render_records_in_rust(
        records, fields=fields, output_format=output_format
    )
    if rendered is not None:
        if rendered:
            print(rendered)
        return
    _print_query_payload(
        records, fields=fields, output_json=args.json, output_jsonl=args.jsonl
    )


def _validate_results_rerun_args(
    args: argparse.Namespace, *, parser: argparse.ArgumentParser | None = None
) -> None:
    rejected_flags: list[str] = []
    if getattr(args, "type", None) is not None:
        rejected_flags.append("--type")
    if getattr(args, "fields", None) is not None:
        rejected_flags.append("--fields")
    if getattr(args, "limit", None) is not None:
        rejected_flags.append("--limit")
    if getattr(args, "json", False):
        rejected_flags.append("--json")
    if getattr(args, "jsonl", False):
        rejected_flags.append("--jsonl")
    if getattr(args, "results_dir", None) is not None:
        rejected_flags.append("--results-dir")
    if getattr(args, "processor", None) is not None:
        rejected_flags.append("--processor")
    if getattr(args, "output", None) is not None:
        rejected_flags.append("--output")
    if rejected_flags:
        rejected = ", ".join(rejected_flags)
        message = f"{rejected} cannot be used with --rerun"
        if parser is not None:
            parser.error(message)
        raise ValueError(message)


def _validate_results_processor_args(
    args: argparse.Namespace, *, parser: argparse.ArgumentParser | None = None
) -> None:
    rejected_flags: list[str] = []
    if getattr(args, "rerun", False):
        rejected_flags.append("--rerun")
    if getattr(args, "results_file", None) is not None:
        rejected_flags.append("--results-file")
    if getattr(args, "type", None) is not None:
        rejected_flags.append("--type")
    if getattr(args, "status", None) is not None:
        rejected_flags.append("--status")
    if getattr(args, "target", None) is not None:
        rejected_flags.append("--target")
    if getattr(args, "entity", None) is not None:
        rejected_flags.append("--entity")
    if getattr(args, "region", None) is not None:
        rejected_flags.append("--region")
    if getattr(args, "task", None) is not None:
        rejected_flags.append("--task")
    if getattr(args, "fields", None) is not None:
        rejected_flags.append("--fields")
    if getattr(args, "limit", None) is not None:
        rejected_flags.append("--limit")
    if getattr(args, "json", False):
        rejected_flags.append("--json")
    if getattr(args, "jsonl", False):
        rejected_flags.append("--jsonl")
    if getattr(args, "benchmark", False):
        rejected_flags.append("--benchmark")
    if getattr(args, "dry_run", None) is not None:
        rejected_flags.append("--dry-run")

    if getattr(args, "results_dir", None) is None:
        message = "--results-dir is required with --processor"
        if parser is not None:
            parser.error(message)
        raise ValueError(message)

    if rejected_flags:
        rejected = ", ".join(rejected_flags)
        message = f"{rejected} cannot be used with --processor"
        if parser is not None:
            parser.error(message)
        raise ValueError(message)


def _cmd_results(args: argparse.Namespace) -> int:
    if getattr(args, "processor", None) is not None:
        _validate_results_processor_args(args)
        return _cmd_results_processor(args)

    if getattr(args, "results_dir", None) is not None:
        raise ValueError("--results-dir requires --processor")
    if getattr(args, "output", None) is not None:
        raise ValueError("--output requires --processor")

    if args.rerun:
        _validate_results_rerun_args(args)
        return _cmd_results_rerun(args)

    records = _load_filtered_result_records(args, limit=args.limit, native=True)
    _emit_result_records(args, records)
    return 0


def _cmd_results_processor(args: argparse.Namespace) -> int:
    context = load_completed_run_context(results_dir=args.results_dir)
    output = (
        str(resolve_processor_output_path(run_dir=context.run_dir, output=args.output))
        if args.output is not None
        else None
    )
    specs = [ProcessorSpec(processor=args.processor, output=output, metadata={})]
    run_processors(specs=specs, context=context)
    return 0


def _cmd_results_rerun(args: argparse.Namespace) -> int:
    failures = _load_filtered_result_records(args, native=True, failures_only=True)
    if not failures:
        print("No matching failures to rerun.")
        return 0

    if not args.dry_run and any(
        record.get("recovery_state") == "unconfirmed"
        and record.get("dry_run") is not True
        for record in failures
    ):
        raise ValueError(
            "Interrupted work may have changed resources. Review the affected entities and use --rerun --dry-run to preview them."
        )
    records_by_config = config_file_for_failure_records(failures=failures)

    exit_code = 0
    for config_file, config_failures in records_by_config.items():
        loaded_config = _load_targets_from_config_file(config_file)
        rerun_targets = build_rerun_targets(
            loaded_config=loaded_config, failures=config_failures, native=True
        )
        if not rerun_targets:
            print(f"No configured targets matched failures for {config_file}.")
            continue

        # Older Python artifacts omit the engine. Preserve provenance per target
        # before combining scopes from multiple result files.
        rust_failure_targets = {
            name
            for record in config_failures
            if record.get("engine") == "rust"
            and isinstance(name := record.get("target"), str)
        }
        python_failure_targets = {
            name
            for record in config_failures
            if record.get("engine") != "rust"
            and isinstance(name := record.get("target"), str)
        }
        if conflicts := rust_failure_targets & python_failure_targets:
            raise ValueError(
                f"Conflicting failure engines for {', '.join(sorted(conflicts))}. "
                "Select one run with --results-file."
            )
        rust_plan = None
        if rust_failure_targets:
            from anvil._rust_engine import plan_workflow

            rust_plan = plan_workflow(config_file)
        per_target = rust_plan is not None and (
            rust_plan.mixed or bool(python_failure_targets)
        )
        prepared_rust = (
            rust_plan is not None and rust_plan.prepared_providers and not per_target
        )
        target_engines = None
        _prepare_dependencies(
            args,
            {
                target.provider
                for target in rerun_targets
                if not (
                    target.provider == "aws"
                    and target.name in rust_failure_targets
                    and rust_plan is not None
                    and rust_plan.compatibility_reason is None
                    and not rust_plan.python_tasks
                )
            },
        )
        with recording(_create_results_run_dir(config_file=config_file), config_file):
            if (
                rust_plan is not None
                and rust_plan.compatibility_reason is None
                and not prepared_rust
                and not per_target
            ):
                from anvil._rust_engine import run_rust_rerun

                engine_result = run_rust_rerun(
                    targets=rerun_targets,
                    max_parallel_targets=loaded_config.max_parallel_targets,
                    plan=rust_plan,
                    dry_run=args.dry_run,
                    benchmark=args.benchmark,
                    terminal_progress=getattr(args, "terminal_progress", None),
                )
                engine = "rust"
            else:
                mixed_rust_targets = frozenset()
                if per_target:
                    from anvil._rust_engine import RUST_PROVIDERS

                    mixed_rust_targets = frozenset(
                        target.name
                        for target in rerun_targets
                        if target.name in rust_failure_targets
                        and target.provider in RUST_PROVIDERS
                    )
                    target_engines = _target_engines(rerun_targets, mixed_rust_targets)
                if rust_plan is not None and rust_plan.compatibility_reason:
                    __LOGGER__.info(
                        "Using the Python engine for %s", rust_plan.compatibility_reason
                    )
                engine_result = _execute_targets(
                    targets=rerun_targets,
                    max_parallel_targets=loaded_config.max_parallel_targets,
                    args=args,
                    cli_include=None,
                    cli_exclude=None,
                    rust_scheduler=prepared_rust,
                    mixed_rust_targets=mixed_rust_targets,
                    rust_aws_tasks=rust_plan.python_tasks
                    if rust_plan is not None
                    else (),
                )
                engine = (
                    _combined_engine(target_engines)
                    if target_engines is not None
                    else "rust"
                    if prepared_rust
                    else "python"
                )
            written_results = _write_run_results(
                dependency_seconds=getattr(args, "dependency_seconds", 0.0),
                config_file=config_file,
                engine_result=engine_result,
                engine=engine,
                target_engines=target_engines,
            )
        if _summary_has_queryable_failures(written_results.summary):
            _print_failure_followups(results_file=written_results.jsonl_path)
        if engine_result.state is EngineState.CANCELLED:
            return 130
        if engine_result.state is not EngineState.COMPLETED_SUCCESS:
            exit_code = 1

    return exit_code


def _positive_int(value: str) -> int:
    try:
        parsed_value = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error

    if parsed_value < 1:
        raise argparse.ArgumentTypeError("must be greater than or equal to 1")

    return parsed_value


def _add_results_query_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--results-file",
        type=Path,
        dest="results_file",
        help=(
            "Result JSONL file(s) to query. Defaults to every results.jsonl file "
            "under ./results."
        ),
        nargs="+",
    )
    parser.add_argument(
        "--status", help="Filter by status: success, error, interrupted, or failed"
    )
    parser.add_argument(
        "--type", choices=["entity", "task"], help="Filter by result record type"
    )
    parser.add_argument("--target", help="Filter by target name")
    parser.add_argument("--entity", help="Filter by entity ID or entity name")
    parser.add_argument("--region", help="Filter by provider region/location")
    parser.add_argument("--task", help="Filter by task name")
    parser.add_argument(
        "--fields", help="Comma-separated result fields to include in output"
    )
    parser.add_argument(
        "--limit",
        type=_positive_int,
        help="Maximum number of records to print after filtering",
    )
    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument("--json", action="store_true", help="Output JSON")
    output_group.add_argument("--jsonl", action="store_true", help="Output JSONL")


def _add_log_level_arg(parser: argparse.ArgumentParser) -> None:
    """
    Add a standard log-level option to a parser.
    """
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Logging verbosity",
    )


def _add_dependencies_arg(
    parser: argparse.ArgumentParser, qualifier: str = "", *, offline_check: bool = False
) -> None:
    parser.add_argument(
        "--dependencies",
        choices=("auto", "check", "off"),
        help=(qualifier + "install" if qualifier else "Install")
        + " missing Python extras in a private cache, check only, or skip provider dependency preparation."
        + (
            " With --config-file, check also works offline without --auth."
            if offline_check
            else ""
        ),
    )


def _add_progress_arg(
    parser: argparse.ArgumentParser, *, rerun_only: bool = False
) -> None:
    """Add the standard interactive progress option to a parser.

    Args:
        parser: Parser receiving the option.
        rerun_only: Whether progress applies only to results reruns.
    """

    qualifier = "When rerunning, " if rerun_only else ""
    parser.add_argument(
        "--progress",
        choices=[mode.value for mode in ProgressMode],
        default=ProgressMode.AUTO.value,
        help=(
            f"{qualifier}show target progress automatically, force the live bar, "
            "or disable it"
        ),
    )


def _configure_cli_logging(
    *, log_level: str, progress_mode: ProgressMode
) -> TerminalProgress | None:
    """Configure standard or Rich-coordinated CLI logging.

    Args:
        log_level: Requested Python logging level name.
        progress_mode: Requested progress presentation mode.

    Returns:
        An interactive progress renderer when enabled, otherwise None.
    """

    if interactive_progress_enabled(mode=progress_mode):
        from rich.console import Console
        from rich.logging import RichHandler

        console = Console(
            stderr=True,
            force_terminal=True if progress_mode is ProgressMode.BAR else None,
        )
        logging.basicConfig(
            level=getattr(logging, log_level),
            format="%(message)s",
            handlers=[
                RichHandler(
                    console=console,
                    markup=False,
                    show_time=False,
                    show_path=True,
                    rich_tracebacks=True,
                )
            ],
            force=True,
        )
        return TerminalProgress(console=console)

    logging.basicConfig(
        level=getattr(logging, log_level),
        format=("%(levelname)-8s [%(filename)s:%(funcName)s:%(lineno)d] %(message)s"),
        force=True,
    )
    return None


def _validate_list_args(
    args: argparse.Namespace, *, parser: argparse.ArgumentParser | None = None
) -> None:
    selectors = [
        flag_name
        for flag_name in ("tasks", "processors", "providers")
        if (
            getattr(args, flag_name, False)
            if flag_name == "providers"
            else getattr(args, flag_name, None) is not None
        )
    ]
    if len(selectors) > 1:
        selector_display = ", ".join(f"--{selector}" for selector in selectors)
        message = f"{selector_display} cannot be used together"
        if parser is not None:
            parser.error(message)
        raise ValueError(message)

    detail = getattr(args, "detail", False)
    selected_names = args.tasks if args.tasks is not None else args.processors

    if detail and args.providers:
        message = "--detail cannot be used with --providers"
        if parser is not None:
            parser.error(message)
        raise ValueError(message)

    if detail and selected_names is not None and len(selected_names) != 1:
        message = "--detail requires exactly one task or processor name"
        if parser is not None:
            parser.error(message)
        raise ValueError(message)

    if not detail and selected_names:
        message = "task and processor names require --detail"
        if parser is not None:
            parser.error(message)
        raise ValueError(message)

    if not selectors:
        message = "One of --tasks, --processors, or --providers is required."
        if parser is not None:
            parser.error(message)
        raise ValueError(message)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="anvil",
        description="Anvil config-driven provider target processing runner",
    )
    parser.add_argument(
        "--version", action="version", version=f"anvil {_package_version('anvil')}"
    )

    subparsers = parser.add_subparsers(dest="command", required=False)

    run_parser = subparsers.add_parser(
        "run", help="Execute tasks from an organization or provider target config"
    )
    _add_common_config_args(run_parser)
    _add_log_level_arg(run_parser)
    _add_progress_arg(run_parser)
    run_parser.add_argument(
        "--engine",
        choices=("python", "rust"),
        default="python",
        help="Select the workflow scheduler. Rust can use Python workers for Python components.",
    )
    _add_dependencies_arg(run_parser)
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        default=None,
        help="Run without making changes",
    )
    run_parser.add_argument(
        "--benchmark",
        action="store_true",
        help=(
            "Include diagnostic phase timings in result JSON. "
            "This can significantly increase output size."
        ),
    )
    run_parser.set_defaults(func=_cmd_run)

    list_parser = subparsers.add_parser(
        "list", help="List discovered tasks or processors"
    )
    _add_log_level_arg(list_parser)
    list_parser.add_argument(
        "--tasks",
        nargs="*",
        default=None,
        metavar="TASK",
        help="List available tasks, or show detail for one task with --detail",
    )
    list_parser.add_argument(
        "--processors",
        nargs="*",
        default=None,
        metavar="PROCESSOR",
        help=(
            "List available processors, or show detail for one processor with --detail"
        ),
    )
    list_parser.add_argument(
        "--providers", action="store_true", help="List available providers"
    )
    list_parser.add_argument(
        "--detail",
        action="store_true",
        help="Show detailed documentation for one task or processor",
    )
    list_parser.set_defaults(func=_cmd_list)

    validate_parser = subparsers.add_parser(
        "validate", help="Validate tasks, processors, providers, and authentication"
    )
    _add_log_level_arg(validate_parser)
    _add_dependencies_arg(validate_parser, "With --auth, ", offline_check=True)
    validate_parser.add_argument(
        "--tasks",
        nargs="*",
        default=None,
        metavar="TASK",
        help="Validate all discovered tasks, or only the named tasks when provided",
    )
    validate_parser.add_argument(
        "--processors",
        nargs="*",
        default=None,
        metavar="PROCESSOR",
        help=(
            "Validate all discovered processors, or only the named processors "
            "when provided"
        ),
    )
    validate_parser.add_argument(
        "--providers",
        nargs="*",
        default=None,
        metavar="PROVIDER",
        help=(
            "Validate all discovered providers, or only the named providers "
            "when provided"
        ),
    )
    validate_parser.add_argument(
        "--auth",
        action="store_true",
        help="Validate authentication for configured runnable targets",
    )
    validate_parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress validation output and rely on the exit code",
    )
    validate_parser.add_argument(
        "--config-file",
        nargs="+",
        type=Path,
        help=(
            "Path(s) to YAML config file(s) to validate offline, or to use with --auth"
        ),
    )
    validate_group = validate_parser.add_mutually_exclusive_group()
    validate_group.add_argument(
        "--include",
        nargs="+",
        help=(
            "Narrow authentication targets to specific provider target IDs; "
            "mutually exclusive with --exclude"
        ),
    )
    validate_group.add_argument(
        "--exclude",
        nargs="+",
        help=(
            "Discovery-config only: exclude discovered provider target IDs; "
            "mutually exclusive with --include"
        ),
    )
    validate_parser.set_defaults(func=_cmd_validate)

    results_parser = subparsers.add_parser(
        "results", help="Query flattened run results"
    )
    _add_log_level_arg(results_parser)
    _add_progress_arg(results_parser, rerun_only=True)
    _add_dependencies_arg(results_parser, "With --rerun, ")
    _add_results_query_args(results_parser)
    results_parser.add_argument(
        "--rerun",
        action="store_true",
        help="Rerun failed targets narrowed to failed entities, regions, and tasks",
    )
    results_parser.add_argument(
        "--dry-run",
        action="store_true",
        default=None,
        help="With --rerun, run without making changes",
    )
    results_parser.add_argument(
        "--benchmark",
        action="store_true",
        help=(
            "With --rerun, "
            "Include diagnostic phase timings in result JSON. "
            "This can significantly increase output size."
        ),
    )
    results_parser.add_argument(
        "--results-dir",
        type=Path,
        help="Completed results run directory to process with --processor",
    )
    results_parser.add_argument(
        "--processor", help="Run a processor against a completed results directory"
    )
    results_parser.add_argument(
        "--output", help="Optional processor-owned output destination"
    )
    results_parser.set_defaults(func=_cmd_results)

    cache_parser = subparsers.add_parser(
        "cache", help="Manage Anvil's private Python provider cache"
    )
    cache_parser.add_argument(
        "operation",
        choices=("clean", "refresh", "gc"),
        help="Remove inactive entries, refresh compatible entries, or collect stale entries",
    )
    cache_parser.add_argument(
        "--days", type=_positive_int, help="Minimum unused days for gc (default: 30)"
    )
    cache_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview affected cache entries without changing them",
    )
    cache_parser.set_defaults(func=_cmd_cache, log_level="INFO")
    args = parser.parse_args()

    if not args.command:
        parser.error("the following arguments are required: command")
    if args.command == "cache" and args.days is not None and args.operation != "gc":
        cache_parser.error("--days requires cache gc")
    if args.command == "results" and args.dependencies and not args.rerun:
        results_parser.error("--dependencies requires --rerun")
    if (
        args.command == "validate"
        and args.dependencies
        and not args.auth
        and not (args.dependencies == "check" and args.config_file)
    ):
        validate_parser.error("--dependencies requires --auth")
    if args.command == "list":
        _validate_list_args(args, parser=list_parser)
    if args.command == "results" and args.rerun:
        _validate_results_rerun_args(args, parser=results_parser)
    if args.command == "results" and args.processor is not None:
        _validate_results_processor_args(args, parser=results_parser)
    if (
        args.command == "results"
        and args.processor is None
        and args.results_dir is not None
    ):
        results_parser.error("--results-dir requires --processor")
    if args.command == "results" and args.processor is None and args.output is not None:
        results_parser.error("--output requires --processor")
    if args.command == "validate" and args.auth and args.config_file is None:
        validate_parser.error("--config-file is required with --auth")
    _execute_command(args, args.func)


def _cmd_cache(args: argparse.Namespace) -> int:
    from anvil._dependencies import manage_cache

    return manage_cache(args.operation, dry_run=args.dry_run, days=args.days)


def _dispatch_native(handler: Callable[[argparse.Namespace], int]) -> None:
    """Invoke the handler selected by Rust with parsed arguments."""
    sys.argv[0] = __file__
    values = json.loads(os.environ.pop("ANVIL_CLI_ARGUMENTS"))
    for name in ("config_file", "results_file"):
        if values.get(name) is not None:
            values[name] = [Path(value) for value in values[name]]
    if values.get("results_dir") is not None:
        values["results_dir"] = Path(values["results_dir"])
    for name in ("limit", "days"):
        if values.get(name) is not None:
            values[name] = int(values[name])
    _execute_command(argparse.Namespace(**values), handler)


def _execute_command(
    args: argparse.Namespace, handler: Callable[[argparse.Namespace], int]
) -> None:
    log_level = (
        "CRITICAL"
        if args.command == "validate" and getattr(args, "quiet", False)
        else args.log_level
    )
    progress_supported = args.command == "run" or (
        args.command == "results" and getattr(args, "rerun", False)
    )
    progress_mode = ProgressMode(
        getattr(args, "progress", ProgressMode.OFF.value)
        if progress_supported
        else ProgressMode.OFF.value
    )
    args.terminal_progress = _configure_cli_logging(
        log_level=log_level, progress_mode=progress_mode
    )
    # Suppress repeated botocore SSO cache reads at INFO while keeping Anvil INFO logs.
    logging.getLogger("botocore.tokens").setLevel(logging.WARNING)
    logging.getLogger("botocore.credentials").setLevel(logging.WARNING)
    # Provider SDK INFO logs include credential probing and HTTP request details.
    # httpx backs the Cloudflare SDK's HTTP client and logs every request/response
    # at INFO by default.
    for sdk_logger_name in ("azure", "github", "google", "httpx", "httpcore"):
        logging.getLogger(sdk_logger_name).setLevel(logging.WARNING)
    # The Cloudflare SDK's pydantic models emit benign serializer warnings for a
    # known upstream scope-typing mismatch (PolicyResourceGroupScope); they carry
    # no actionable information for Anvil users.
    warnings.filterwarnings(
        "ignore", message=r"Pydantic serializer warnings:", category=UserWarning
    )

    try:
        with ExitStack() as scope:
            args.dependency_scope = scope
            exit_code = handler(args)
        raise SystemExit(exit_code)
    except Exception as error:
        __LOGGER__.error(f"Execution failed: {error}")
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
