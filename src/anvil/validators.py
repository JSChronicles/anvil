from __future__ import annotations

import importlib.resources
import json
import logging
from functools import lru_cache

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from anvil._cli_launcher import native_operations_enabled, run_native_operation
from anvil.descriptors import LoadedConfig, TargetDescriptor

__LOGGER__ = logging.getLogger(__name__)

TARGETS_SCHEMA_FILE = "targets.schema.v2.json"

COMMON_SCHEMA_FILE = "common.schema.v2.json"
SCHEMA_BASE_URI = "https://anvil.local/schemas/"


def _load_schema_file(schema_file: str) -> dict:
    with (
        importlib.resources.files("anvil.schemas")
        .joinpath(schema_file)
        .open("r", encoding="utf-8")
    ) as handle:
        return json.load(handle)


def _validate_config_shape(config: dict) -> None:
    if config.get("schema_version") != 2:
        raise ValueError(
            "Unsupported config schema. Anvil v0.30 requires "
            "schema_version: 2 with top-level 'targets'."
        )

    if "targets" not in config:
        raise ValueError("schema_version 2 configs must contain top-level 'targets'")


@lru_cache(maxsize=1)
def _load_targets_schema() -> dict:
    return _load_schema_file(TARGETS_SCHEMA_FILE)


def _format_schema_error_location(*, config: dict, error) -> str:
    path_parts = list(error.path)
    location = ".".join(str(path) for path in path_parts) or "root"

    if len(path_parts) >= 2 and isinstance(path_parts[1], int):
        collection_name = path_parts[0]
        entry_index = path_parts[1]

        if collection_name != "targets":
            return location

        entries = config.get(collection_name, [])
        if not isinstance(entries, list) or not (0 <= entry_index < len(entries)):
            return location

        entry = entries[entry_index]
        if not isinstance(entry, dict):
            return location

        entry_name = entry.get("name")
        if not isinstance(entry_name, str) or not entry_name.strip():
            return location

        return f"target '{entry_name}' ({location})"

    return location


@lru_cache(maxsize=1)
def _build_schema_registry() -> Registry:
    schema_files = {COMMON_SCHEMA_FILE, TARGETS_SCHEMA_FILE}
    registry = Registry()

    for schema_file in schema_files:
        schema = _load_schema_file(schema_file)
        schema_uri = schema.get("$id")

        if not isinstance(schema_uri, str) or not schema_uri:
            schema_uri = f"{SCHEMA_BASE_URI}{schema_file}"

        registry = registry.with_resource(
            uri=schema_uri, resource=Resource.from_contents(schema)
        )

    return registry


def _rust_accepts_config(*, config: dict, schema: dict, registry: Registry) -> bool:
    if not native_operations_enabled():
        return False
    common_schema = registry.contents(f"{SCHEMA_BASE_URI}{COMMON_SCHEMA_FILE}")
    try:
        payload = json.dumps(
            {
                "config": config,
                "targets_schema": schema,
                "common_schema": common_schema,
            },
            allow_nan=False,
        )
        # JSON can coerce YAML mapping keys. Keep those documents on the Python path.
        if json.loads(payload)["config"] != config:
            return False
    except TypeError, ValueError, RecursionError:
        return False
    return (
        run_native_operation("--validate-schema", payload.encode("ascii")) == b"valid\n"
    )


def validate_config_schema(*, config: dict) -> None:
    """
    Validate config against the packaged JSON Schema selected by top-level branch.
    """
    schema_version = config.get("schema_version")

    if not isinstance(schema_version, int):
        raise ValueError(
            "Missing or invalid 'schema_version'. Anvil v0.30 requires "
            "schema_version: 2 with top-level 'targets'."
        )

    _validate_config_shape(config)
    schema = _load_targets_schema()
    registry = _build_schema_registry()
    if _rust_accepts_config(config=config, schema=schema, registry=registry):
        return

    validator = Draft202012Validator(schema, registry=registry)
    errors = sorted(validator.iter_errors(config), key=lambda error: error.path)

    if errors:
        messages: list[str] = []

        for error in errors:
            location = _format_schema_error_location(config=config, error=error)
            messages.append(f"{location}: {error.message}")

        raise ValueError("Config schema validation failed:\n" + "\n".join(messages))


def load_config_descriptors(*, config: dict) -> LoadedConfig:
    """
    Load and semantically validate target descriptors from config.

    Assumes schema validation has already succeeded.
    """
    _validate_config_shape(config)
    entries = config["targets"]
    max_parallel_targets = config.get("max_parallel_targets", 1)

    targets: list[TargetDescriptor] = []

    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"targets entry #{index} must be a mapping")

        normalized_entry = _normalize_target_entry(entry=entry, index=index)
        targets.append(TargetDescriptor(**normalized_entry))

    validate_target_descriptors(targets=targets)

    return LoadedConfig(max_parallel_targets=max_parallel_targets, targets=targets)


def _normalize_target_entry(*, entry: dict, index: int) -> dict:
    provider = entry.get("provider")
    if not isinstance(provider, dict):
        raise ValueError(f"targets entry #{index} requires provider mapping")

    provider_name = provider.get("name")
    provider_mode = provider.get("mode")
    provider_options = provider.get("options", {})

    if not isinstance(provider_name, str) or not provider_name.strip():
        raise ValueError(f"targets entry #{index} provider.name is required")
    if not isinstance(provider_mode, str) or not provider_mode.strip():
        raise ValueError(f"targets entry #{index} provider.mode is required")
    if provider_options is None:
        provider_options = {}
    if not isinstance(provider_options, dict):
        raise ValueError(f"targets entry #{index} provider.options must be a mapping")

    normalized = dict(entry)
    normalized["provider"] = provider_name
    normalized["mode"] = provider_mode
    normalized["provider_options"] = dict(provider_options)
    return normalized


def validate_target_descriptors(*, targets: list[TargetDescriptor]) -> None:
    """
    Validate semantic correctness across loaded target descriptors.
    """
    from anvil.provider_loader import load_provider

    seen_names: set[str] = set()

    for target in targets:
        if target.name in seen_names:
            raise ValueError(f"Duplicate target name detected: '{target.name}'")

        seen_names.add(target.name)
        provider = load_provider(target.provider)
        provider.validate_target(target)

        combined_concurrency = target.max_workers * target.max_parallel_regions
        if target.fail_fast and combined_concurrency > 10:
            __LOGGER__.warning(
                f"Target '{target.name}' has fail_fast enabled with "
                f"combined entity-region concurrency={combined_concurrency} "
                f"(max_workers={target.max_workers}, "
                f"max_parallel_regions={target.max_parallel_regions})"
            )
