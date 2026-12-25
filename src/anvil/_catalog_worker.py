"""Return Python descriptor metadata and contract diagnostics to the Rust CLI."""

import inspect
import json
import sys
from contextlib import redirect_stdout
from typing import Any


def _inspect(
    kind: str,
    names: list[str],
    validate: bool,
    detail: bool,
    native_providers: list[str],
) -> dict:
    """Load only the selected contracts, leaving listing and selection to Rust."""
    tasks = None
    discovery: Any
    if kind == "task":
        from anvil.task_loader import discover_tasks

        tasks = discover_tasks()
        discovery = tasks
    elif kind == "processor":
        from anvil.processor_loader import discover_processors

        discovery = discover_processors()
    else:
        from anvil.provider_loader import discover_providers

        discovery = discover_providers()
    descriptors = getattr(discovery, f"{kind}s")
    selected = [item for item in descriptors if not names or item.name in names]
    errors = []
    if validate:
        errors.extend(
            f"{issue.name} ({issue.source}): {issue.error}"
            for issue in discovery.issues
            if not names or issue.name in names
        )
        if tasks is not None:
            from anvil.task_validation import (
                task_catalog_ambiguity_errors,
                task_validation_errors,
            )

            errors.extend(
                task_catalog_ambiguity_errors(
                    tasks.provider_catalogs, task_names=set(names) if names else None
                )
            )
            errors.extend(task_validation_errors(selected))
        elif kind == "processor":
            from anvil.processor_validation import processor_validation_errors

            errors.extend(processor_validation_errors(selected))
        else:
            from anvil.providers.base import validate_provider_contract

            for item in selected:
                if item.source.origin == "stock" and item.name in native_providers:
                    continue
                try:
                    validate_provider_contract(item.load())
                except Exception as error:
                    errors.append(f"{item.name} ({item.source}): {error}")
    rows = []
    for descriptor in descriptors:
        doc = None
        if detail and descriptor.name in names and len(selected) == 1:
            obj = descriptor.load()
            doc = inspect.getdoc(obj) or inspect.getdoc(inspect.getmodule(obj))
        rows.append(
            {
                "name": descriptor.name,
                "source": str(descriptor.source),
                "provider": descriptor.source.provider or "",
                "stock": descriptor.source.origin == "stock",
                "doc": doc,
            }
        )
    return {"rows": rows, "errors": errors}


def main() -> None:
    """Use one short-lived interpreter for all requested Python catalogs."""
    request = json.load(sys.stdin.buffer)
    reply = {}
    with redirect_stdout(sys.stderr):
        for kind, names in request["selectors"].items():
            reply[kind] = _inspect(
                kind,
                names,
                request["validate"],
                request["detail"],
                request["native_providers"],
            )
    print(json.dumps(reply))


if __name__ == "__main__":
    main()
