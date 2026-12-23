"""Expose native folder components through Anvil's lazy Python catalogs."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache, partial
from pathlib import Path
from typing import TYPE_CHECKING

from anvil._cli_launcher import _find_frontend, native_operations_enabled
from anvil._components import ComponentDescriptor, ComponentOrigin, ComponentSource

if TYPE_CHECKING:
    from anvil.actions import ActionRecorder
    from anvil.processor_loader import ProcessorRunContext


def processor_worker() -> None:
    """Resolve or run one Python processor for a native workflow over JSON stdin."""
    import sys
    from contextlib import redirect_stdout
    from dataclasses import replace

    from anvil._worker_logging import configure_worker_logging
    from anvil.processor_loader import (
        load_completed_run_context,
        load_processor_callable,
    )

    configure_worker_logging()
    request = json.load(sys.stdin.buffer)
    with redirect_stdout(sys.stderr):
        processor = load_processor_callable(request["processor"])
        if "directory" in request:
            context = load_completed_run_context(results_dir=Path(request["directory"]))
            name = request["target"]
            results = tuple(
                row for row in context.target_results if row["target"] == name
            )
            if len(results) != 1:
                raise ValueError(f"Expected one result for {name!r}")
            processor(
                context=replace(
                    context,
                    target_name=name,
                    target_results=results,
                    target_metadata=request["target_metadata"],
                ),
                output=request["output"],
                metadata=request["metadata"],
            )
    print("{}")


@dataclass(frozen=True)
class Component:
    kind: str
    provider: str
    name: str
    path: str
    source: bool


def _operation(flag: str, payload: object) -> bytes:
    frontend = _find_frontend()
    if frontend is None:
        raise RuntimeError("Rust component discovery requires the Anvil frontend")
    result = subprocess.run(
        [frontend, flag],
        input=json.dumps(payload).encode(),
        stdout=subprocess.PIPE,
        check=False,
    )
    if result.returncode:
        raise ValueError(f"Native component operation {flag} failed for {payload}")
    return result.stdout


@cache
def inventory() -> tuple[Component, ...]:
    """List component paths without building or launching them."""
    if not native_operations_enabled() or _find_frontend() is None:
        return ()
    return tuple(
        Component(**row) for row in json.loads(_operation("--discover-components", {}))
    )


@cache
def prepare(component: Component) -> Path:
    """Resolve a selected executable, compiling trusted development sources once."""
    return Path(json.loads(_operation("--prepare-component", {"path": component.path})))


def uses_native_aws_task(config: Path) -> bool:
    """Select the AWS worker path when a folder task needs scoped AWS context."""
    names = {
        item.name
        for item in inventory()
        if item.kind == "task" and item.provider in {"", "aws"}
    }
    if not names:
        return False
    import yaml
    from anvil.validators import validate_config_schema

    document = yaml.safe_load(config.read_text(encoding="utf-8"))
    validate_config_schema(config=document)
    return any(
        task["name"] in names
        for target in document["targets"]
        if target["provider"]["name"].strip().lower() == "aws"
        for task in target.get("tasks", [])
    )


def descriptors[T](
    kind: str, provider: str | None, loader: Callable[[Component], T]
) -> list[ComponentDescriptor[T]]:
    """Retain all candidates so existing catalog ambiguity checks still apply."""
    return [
        ComponentDescriptor(
            name=item.name,
            source=ComponentSource(
                origin=ComponentOrigin.PLUGIN,
                package=item.path,
                label=f"{item.provider or 'universal'} (Rust)",
                provider=item.provider or None,
            ),
            load=partial(loader, item),
        )
        for item in inventory()
        if item.kind == kind and (kind != "task" or item.provider == (provider or ""))
    ]


def invoke(program: Path, request: dict[str, object]) -> object:
    """Exchange a JSON request with a provider or processor."""
    response = subprocess.run(
        [program],
        input=json.dumps(request).encode(),
        stdout=subprocess.PIPE,
        check=True,
    )
    return json.loads(response.stdout)


def load_processor(component: Component) -> Callable:
    """Adapt the native report protocol to the existing processor contract."""
    program = prepare(component)

    def run(
        *, context: ProcessorRunContext, output: str | None, metadata: dict[str, object]
    ) -> object:
        """Render a report using the selected native component."""
        value = invoke(
            program,
            {
                "summary": context.summary,
                "summary_path": str(context.summary_path.resolve()),
                "run_dir": str(context.run_dir.resolve()),
                "target_name": context.target_name,
                "target_result_paths": {
                    name: str(path.resolve())
                    for name, path in context.target_result_paths.items()
                },
                "target_results": context.target_results,
                "target_metadata": context.target_metadata,
                "metadata": metadata,
                "output": output,
            },
        )
        if output is not None:
            path = Path(output)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as stream:
                stream.write(
                    value if isinstance(value, str) else json.dumps(value, indent=2)
                )
        else:
            print(json.dumps(value))
        return value

    vars(run)["__anvil_engine__"] = "rust" if component.source else "external"
    return run


def _wire(value: object) -> object:
    from anvil.results import TaskResult

    if isinstance(value, TaskResult):
        return value.to_dict()
    raise TypeError(f"Cannot serialize {type(value).__name__} as task input")


def load_task(component: Component) -> Callable:
    """Run an executable task in a Python-scheduled region."""
    program = prepare(component)

    def run(
        *,
        provider: str,
        execution_target_id: str,
        execution_target_name: str,
        execution_target_type: str,
        region: str,
        session: object,
        dry_run: bool,
        metadata: dict[str, object],
        dependency_data: dict[str, object],
        actions: ActionRecorder,
    ) -> object:
        """Execute the native task for this target and region."""
        invocation = {
            "task_id": component.name,
            "task_name": component.name,
            "provider": provider,
            "execution_target_id": execution_target_id,
            "execution_target_name": execution_target_name,
            "execution_target_type": execution_target_type,
            "region": region,
            "dry_run": dry_run,
            "metadata": metadata,
            "dependency_data": dependency_data,
        }
        request = json.dumps(
            {"type": "run", "invocations": [invocation]}, default=_wire
        )
        with subprocess.Popen(
            [program], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        ) as process:
            assert process.stdout is not None
            try:
                hello = json.loads(process.stdout.readline())
                if (
                    hello["protocol_version"] != 1
                    or component.name not in hello["task_names"]
                ):
                    raise ValueError(f"Incompatible native task {component.name}")
                reply, _ = process.communicate(
                    (request + '\n{"type":"stop"}\n').encode()
                )
                if process.returncode:
                    raise RuntimeError(
                        f"Native task {component.name} exited with {process.returncode}"
                    )
            finally:
                if process.poll() is None:
                    process.kill()
        batch = json.loads(reply)
        (result,) = batch["results"]
        if (
            result["target_id"],
            result["region"],
            result["task_id"],
            result["task_name"],
        ) != (execution_target_id, region, component.name, component.name):
            raise ValueError("Native task returned a mismatched result")
        for action in result["actions"]:
            actions.record(action)
        if result["status"] != "success":
            raise RuntimeError(
                result["error"] or result["skip_reason"] or result["status"]
            )
        return result["result"]

    vars(run)["__anvil_engine__"] = "rust" if component.source else "external"
    return run
