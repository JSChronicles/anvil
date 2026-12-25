"""Adapter for stateless provider executables discovered in native folders."""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING

from anvil._native_extensions import Component, invoke, prepare
from anvil.providers.base import (
    ExecutionTarget,
    Provider,
    ProviderAuthResult,
    ProviderExecutionPlan,
    ProviderMetadata,
    ProviderPreparation,
    ProviderRegion,
    narrow_include,
    validate_resolved_regions,
)
from anvil.results import ExecutionStatus

if TYPE_CHECKING:
    from anvil.descriptors import TargetDescriptor
    from anvil.execution_context import ExecutionContext
    from anvil.providers.base import ProviderPreparationCache


class _Runtime:
    """The provider process owns its SDK resources and returns plain coordinates."""

    def build_session(self, *, region: str) -> object:
        return {"region": region}

    def record_region_outcome(
        self, *, region: str, duration_seconds: float, failed: bool, interrupted: bool
    ) -> None:
        pass

    def close(self) -> None:
        pass


class _FolderProvider:
    def __init__(self, component: Component) -> None:
        self.program = prepare(component)
        self.__anvil_engine__ = "rust" if component.source else "external"
        self.metadata = ProviderMetadata(
            component.name, component.name, frozenset({"region"})
        )

    def validate_target(self, target: TargetDescriptor) -> None:
        validate_resolved_regions(regions=target.regions or [])

    def resolve_target_filters(
        self,
        *,
        target: TargetDescriptor,
        include_override: list[str] | None,
        exclude_override: list[str] | None,
    ) -> tuple[list[str] | None, list[str] | None]:
        include = narrow_include(configured=target.include, override=include_override)
        exclude = set(target.exclude or []) | set(exclude_override or [])
        if include is not None:
            selected = [item for item in include if item not in exclude]
            if not selected:
                raise ValueError("No provider targets match the selected filters")
            return selected, None
        return None, sorted(exclude) or None

    def auth_cache_key(self, target: TargetDescriptor) -> None:
        return None

    def _request(self, target: TargetDescriptor, operation: str) -> dict:
        document = asdict(target)
        document["provider"] = {
            "name": target.provider,
            "mode": document.pop("mode"),
            "options": document.pop("provider_options"),
        }
        result = invoke(self.program, {"operation": operation, "target": document})
        if not isinstance(result, dict):
            raise ValueError("Provider must return a JSON object")
        return result

    def auth_check(self, target: TargetDescriptor) -> ProviderAuthResult:
        response = self._request(target, "auth")
        if response.get("status") != "success":
            return ProviderAuthResult(
                ExecutionStatus.ERROR,
                target.provider,
                str(response.get("error", "Provider did not confirm authentication")),
            )
        return ProviderAuthResult(ExecutionStatus.SUCCESS, target.provider)

    def discover_regions(self, target: TargetDescriptor) -> list[ProviderRegion]:
        return [ProviderRegion(name) for name in target.regions or ()]

    def prepare_target(
        self,
        *,
        target: TargetDescriptor,
        context: ExecutionContext,
        include: list[str] | None,
        exclude: list[str] | None,
        cache: ProviderPreparationCache,
        benchmark: dict[str, object] | None,
    ) -> ProviderPreparation:
        return ProviderPreparation()

    def resolve_execution_targets(
        self,
        *,
        target: TargetDescriptor,
        regions: list[str],
        include: list[str] | None,
        exclude: list[str] | None,
        preparation: object | None = None,
    ) -> ProviderExecutionPlan:
        rows = self._request(target, "resolve")["targets"]
        targets = []
        seen: set[str] = set()
        for row in rows:
            identifier = row["id"]
            if (
                not isinstance(identifier, str)
                or not identifier.strip()
                or identifier in seen
            ):
                raise ValueError("Expected unique nonempty provider target IDs")
            seen.add(identifier)
            if (include is not None and identifier not in include) or identifier in (
                exclude or ()
            ):
                continue
            locations = row.get("regions", regions)
            validate_resolved_regions(regions=locations)
            targets.append(
                ExecutionTarget(
                    id=identifier,
                    name=row.get("name", identifier),
                    type=row.get("type", target.mode),
                    provider=target.provider,
                    regions=locations,
                    metadata=row.get("metadata", {}),
                )
            )
        return ProviderExecutionPlan(targets)

    def prepare_execution_runtime(
        self,
        *,
        target: TargetDescriptor,
        execution_target: ExecutionTarget,
        context: ExecutionContext,
    ) -> _Runtime:
        return _Runtime()


def load_native_provider(component: Component) -> Provider:
    """Construct the selected native provider without changing Python SDK lifecycles."""
    return _FolderProvider(component)
