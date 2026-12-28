from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from google.auth.credentials import Credentials

from anvil.descriptors import TargetDescriptor
from anvil.execution_context import ExecutionContext
from anvil.providers.base import (
    ExecutionTarget,
    ProviderAuthResult,
    ProviderExecutionPlan,
    ProviderExecutionRuntime,
    ProviderMetadata,
    ProviderPreparation,
    ProviderPreparationCache,
    ProviderRegion,
    configured_or_default_regions,
    log_discovery_candidates,
    narrow_include,
    validate_region_selectors,
    validate_string_options,
)
from anvil.regions import is_region_selector, resolve_location_selectors
from anvil.results import ExecutionStatus
from anvil.singleflight import SingleFlightCache

__LOGGER__ = logging.getLogger(__name__)

ClientT = TypeVar("ClientT")

DEFAULT_REGIONS = ("us-central1",)
MODE_ORGANIZATION = "organization"
MODE_PROJECTS = "projects"
SUPPORTED_MODES = frozenset({MODE_ORGANIZATION, MODE_PROJECTS})
SUPPORTED_OPTIONS = frozenset(
    {"credentials_path", "organization_id", "quota_project_id"}
)
GCP_AVAILABLE_REGION_STATUS = "UP"
GCP_AVAILABLE_REGION_STATUSES = {GCP_AVAILABLE_REGION_STATUS}


@contextmanager
def closing_gcp_client(client: ClientT) -> Generator[ClientT, None, None]:
    """Close an operation-owned GCP client without masking failures.

    Args:
        client: Generated GCP SDK client owned by the current operation.

    Yields:
        The supplied client.
    """

    try:
        yield client
    except BaseException as operation_error:
        try:
            _close_gcp_client(client)
        except Exception as cleanup_error:
            operation_error.add_note(
                "GCP client cleanup also failed: "
                f"{type(cleanup_error).__name__}: {cleanup_error}"
            )
            __LOGGER__.warning(
                "GCP client cleanup failed while handling an operation error: "
                f"{type(cleanup_error).__name__}"
            )
        raise
    else:
        _close_gcp_client(client)


def _close_gcp_client(client: object) -> None:
    """Close a generated GCP client when it exposes cleanup."""

    close = getattr(client, "close", None)
    if callable(close):
        close()


@dataclass(frozen=True, slots=True)
class GcpProject:
    """GCP project identity discovered from Cloud Resource Manager."""

    project_id: str
    display_name: str | None = None


_GCP_PROJECT_DISCOVERY_CACHE = SingleFlightCache[object, tuple[GcpProject, ...]]()


@dataclass(frozen=True, slots=True)
class GcpExecutionTargetData:
    """GCP-specific data needed to prepare one project runtime."""

    project_id: str
    locations: list[str]
    credentials_path: str | None
    quota_project_id: str | None
    session_factory: "GcpSessionFactory"


@dataclass(frozen=True, slots=True)
class GcpSession:
    """Lazy GCP runtime session for one project and location."""

    project_id: str
    location: str
    credentials: Credentials
    quota_project_id: str | None = None


class GcpSessionFactory:
    """Create GCP credentials lazily so provider validation has no SDK dependency."""

    def _build_credentials(
        self,
        *,
        credentials_path: str | None = None,
        quota_project_id: str | None = None,
    ) -> Credentials:
        try:
            import google.auth
        except ImportError as error:
            raise RuntimeError(
                "GCP provider requires optional dependency 'google-auth' "
                "when building a GCP runtime session. Install GCP dependencies "
                "with 'uv sync --extra gcp' for a source checkout or "
                "'uv pip install \"anvil[gcp]\"' for an installed package."
            ) from error

        try:
            scopes = ["https://www.googleapis.com/auth/cloud-platform"]
            if credentials_path is not None:
                credentials, _ = google.auth.load_credentials_from_file(
                    credentials_path, scopes=scopes, quota_project_id=quota_project_id
                )
            else:
                credentials, _ = google.auth.default(
                    scopes=scopes, quota_project_id=quota_project_id
                )
            return credentials
        except Exception as error:
            raise RuntimeError(
                "GCP provider could not build a runtime session from configured "
                f"credentials: {error}"
            ) from error

    def create_session(
        self,
        *,
        project_id: str,
        location: str,
        credentials_path: str | None = None,
        quota_project_id: str | None = None,
    ) -> GcpSession:
        """Create a GCP session for a project/location pair."""

        credentials = self._build_credentials(
            credentials_path=credentials_path, quota_project_id=quota_project_id
        )
        return GcpSession(
            project_id=project_id,
            location=location,
            credentials=credentials,
            quota_project_id=quota_project_id,
        )

    def list_projects(
        self,
        *,
        credentials_path: str | None = None,
        quota_project_id: str | None = None,
    ) -> list[GcpProject]:
        """List GCP projects lazily through Cloud Resource Manager."""

        credentials = self._build_credentials(
            credentials_path=credentials_path, quota_project_id=quota_project_id
        )
        try:
            from google.cloud import resourcemanager_v3
        except ImportError as error:
            raise RuntimeError(
                "GCP project discovery requires optional dependency "
                "'google-cloud-resource-manager'. Install GCP dependencies with "
                "'uv sync --extra gcp' for a source checkout or "
                "'uv pip install \"anvil[gcp]\"' for an installed package."
            ) from error

        try:
            client = resourcemanager_v3.ProjectsClient(credentials=credentials)
            with closing_gcp_client(client):
                projects = []
                for project in client.search_projects():
                    project_id = getattr(project, "project_id", None)
                    display_name = getattr(project, "display_name", None)
                    if isinstance(project_id, str) and project_id.strip():
                        projects.append(
                            GcpProject(
                                project_id=project_id.strip(),
                                display_name=display_name
                                if isinstance(display_name, str)
                                else None,
                            )
                        )
            return sorted(projects, key=lambda item: item.project_id)
        except RuntimeError:
            raise
        except Exception as error:
            raise RuntimeError(
                f"GCP provider could not discover projects: {error}"
            ) from error

    def list_regions(
        self,
        *,
        project_id: str,
        credentials_path: str | None = None,
        quota_project_id: str | None = None,
    ) -> list[ProviderRegion]:
        """List Compute Engine regions available to one project."""

        credentials = self._build_credentials(
            credentials_path=credentials_path, quota_project_id=quota_project_id
        )
        try:
            from google.cloud import compute_v1
        except ImportError as error:
            raise RuntimeError(
                "GCP region discovery requires optional dependency "
                "'google-cloud-compute'. Install GCP dependencies with "
                "'uv sync --extra gcp' for a source checkout or "
                "'uv pip install \"anvil[gcp]\"' for an installed package."
            ) from error

        try:
            client = compute_v1.RegionsClient(credentials=credentials)
            with closing_gcp_client(client):
                regions = []
                for region in client.list(project=project_id):
                    region_name = getattr(region, "name", None)
                    status = getattr(region, "status", None)
                    if isinstance(region_name, str) and region_name.strip():
                        regions.append(
                            ProviderRegion(
                                name=region_name.strip(),
                                available=status == GCP_AVAILABLE_REGION_STATUS,
                                status=status if isinstance(status, str) else "unknown",
                            )
                        )
            return sorted(regions, key=lambda item: item.name)
        except RuntimeError:
            raise
        except Exception as error:
            raise RuntimeError(
                f"GCP provider could not discover regions for project "
                f"'{project_id}': {error}"
            ) from error


class GcpExecutionRuntime:
    """GCP runtime adapter for one explicit project target."""

    def __init__(self, *, data: GcpExecutionTargetData) -> None:
        self._data = data

    def build_session(self, *, region: str) -> GcpSession:
        """Build a lazy GCP session for one location."""

        return self._data.session_factory.create_session(
            project_id=self._data.project_id,
            location=region,
            credentials_path=self._data.credentials_path,
            quota_project_id=self._data.quota_project_id,
        )

    def record_region_outcome(
        self, *, region: str, duration_seconds: float, failed: bool, interrupted: bool
    ) -> None:
        """GCP runtime currently has no adaptive lifecycle state."""

    def close(self) -> None:
        """GCP runtime currently has no explicit resources to release."""


class GcpProvider:
    """GCP provider for explicit and discovered project targets."""

    metadata = ProviderMetadata(
        name="gcp",
        display_name="GCP",
        description="Google Cloud provider",
        default_regions=DEFAULT_REGIONS,
        supported_task_scopes=frozenset({"region", "target"}),
    )

    def __init__(self, *, session_factory: GcpSessionFactory | None = None) -> None:
        self._session_factory = session_factory or GcpSessionFactory()

    def validate_target(self, target: TargetDescriptor) -> None:
        """Validate GCP support for organization and explicit project targets."""

        if target.provider != self.metadata.name:
            raise ValueError("GCP provider supports provider 'gcp' targets only")
        if target.mode not in SUPPORTED_MODES:
            raise ValueError(f"Unsupported GCP target mode: {target.mode}")
        validate_string_options(target=target, allowed_options=SUPPORTED_OPTIONS)
        validate_region_selectors(
            target=target, selectors_allowed=target.mode == MODE_PROJECTS
        )
        if target.include is not None and target.exclude is not None:
            raise ValueError("GCP include and exclude filters are mutually exclusive")

    def resolve_target_filters(
        self,
        *,
        target: TargetDescriptor,
        include_override: list[str] | None,
        exclude_override: list[str] | None,
    ) -> tuple[list[str] | None, list[str] | None]:
        """Apply GCP discovery overrides or narrow configured projects."""

        if target.mode == MODE_ORGANIZATION or target.include is None:
            include = (
                include_override if include_override is not None else target.include
            )
            exclude = (
                exclude_override if exclude_override is not None else target.exclude
            )
        else:
            if exclude_override is not None:
                raise ValueError(
                    "GCP projects with configured include do not allow --exclude"
                )
            include = narrow_include(
                configured=target.include, override=include_override
            )
            exclude = None

        self.validate_target(replace(target, include=include, exclude=exclude))
        return include, exclude

    def auth_cache_key(self, target: TargetDescriptor) -> object | None:
        """Return a provider auth cache identity without loading GCP SDKs."""

        return (
            self.metadata.name,
            target.provider_options.get("credentials_path"),
            target.provider_options.get("quota_project_id"),
        )

    def auth_check(self, target: TargetDescriptor) -> ProviderAuthResult:
        """Report deferred GCP auth checks without live SDK calls."""

        self.validate_target(target)
        return ProviderAuthResult(
            status=ExecutionStatus.SUCCESS,
            source="deferred",
            message="GCP authentication is validated when a runtime session is built.",
        )

    def discover_regions(self, target: TargetDescriptor) -> list[ProviderRegion]:
        """Return configured/default GCP locations without live discovery."""

        return [
            ProviderRegion(name=location, available=True, status="configured")
            for location in configured_or_default_regions(
                configured=target.regions, default=self.metadata.default_regions
            )
        ]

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
        """Return empty preflight state for GCP target resolution."""

        self.validate_target(target)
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
        """Resolve GCP project IDs deterministically."""

        self.validate_target(target)
        if preparation is not None:
            raise TypeError("GCP does not accept provider preparation data")

        if target.mode == MODE_ORGANIZATION:
            raise NotImplementedError(
                "GCP organization discovery is not implemented yet. "
                "Use provider.mode 'projects' with include for explicit projects."
            )

        if target.include is None:
            projects = self._discover_projects(provider_options=target.provider_options)
            log_discovery_candidates(target, len(projects))
            project_ids = self._filter_discovered_project_ids(
                projects=projects, include=include, exclude=exclude
            )
        else:
            project_ids = include or target.include
        execution_targets = [
            self._execution_target(
                project_id=project_id,
                locations=self._resolve_locations(
                    target=target, project_id=project_id, regions=regions
                ),
                provider_options=target.provider_options,
            )
            for project_id in project_ids
        ]
        return ProviderExecutionPlan(execution_targets=execution_targets)

    def prepare_execution_runtime(
        self,
        *,
        target: TargetDescriptor,
        execution_target: ExecutionTarget,
        context: ExecutionContext,
    ) -> ProviderExecutionRuntime:
        """Prepare GCP runtime state for one explicit project."""

        self.validate_target(target)
        if execution_target.provider != self.metadata.name:
            raise ValueError(
                f"Execution target provider '{execution_target.provider}' is not gcp"
            )
        if not isinstance(execution_target.provider_data, GcpExecutionTargetData):
            raise TypeError("GCP execution target is missing GcpExecutionTargetData")

        return GcpExecutionRuntime(data=execution_target.provider_data)

    def _execution_target(
        self,
        *,
        project_id: str,
        locations: list[str],
        provider_options: dict[str, object],
    ) -> ExecutionTarget:
        data = GcpExecutionTargetData(
            project_id=project_id,
            locations=list(locations),
            credentials_path=self._string_option(
                provider_options=provider_options, option_name="credentials_path"
            ),
            quota_project_id=self._string_option(
                provider_options=provider_options, option_name="quota_project_id"
            ),
            session_factory=self._session_factory,
        )
        return ExecutionTarget(
            id=project_id,
            name=project_id,
            type="project",
            provider=self.metadata.name,
            regions=list(locations),
            metadata={"project_id": project_id},
            provider_data=data,
        )

    def _resolve_locations(
        self, *, target: TargetDescriptor, project_id: str, regions: list[str]
    ) -> list[str]:
        if not any(is_region_selector(region) for region in regions):
            return list(regions)

        discovered_regions = self._session_factory.list_regions(
            project_id=project_id,
            credentials_path=self._string_option(
                provider_options=target.provider_options, option_name="credentials_path"
            ),
            quota_project_id=self._string_option(
                provider_options=target.provider_options, option_name="quota_project_id"
            ),
        )
        return resolve_location_selectors(
            target_name=target.name,
            configured_locations=regions,
            location_statuses={
                region.name: region.status or "unknown" for region in discovered_regions
            },
            available_statuses=GCP_AVAILABLE_REGION_STATUSES,
            label="region",
        )

    def _discover_projects(
        self, *, provider_options: dict[str, object]
    ) -> list[GcpProject]:
        credentials_path = self._string_option(
            provider_options=provider_options, option_name="credentials_path"
        )
        quota_project_id = self._string_option(
            provider_options=provider_options, option_name="quota_project_id"
        )
        if type(self._session_factory) is not GcpSessionFactory:
            return self._session_factory.list_projects(
                credentials_path=credentials_path, quota_project_id=quota_project_id
            )

        discovery_key = self._project_discovery_cache_key(
            credentials_path=credentials_path, quota_project_id=quota_project_id
        )
        projects, _cache_hit, _cache_waited = (
            _GCP_PROJECT_DISCOVERY_CACHE.get_or_create(
                key=discovery_key,
                create=lambda: tuple(
                    self._session_factory.list_projects(
                        credentials_path=credentials_path,
                        quota_project_id=quota_project_id,
                    )
                ),
            )
        )
        return list(projects)

    def _project_discovery_cache_key(
        self, *, credentials_path: str | None, quota_project_id: str | None
    ) -> object:
        return (GcpSessionFactory, credentials_path, quota_project_id)

    def _filter_discovered_project_ids(
        self,
        *,
        projects: list[GcpProject],
        include: list[str] | None,
        exclude: list[str] | None,
    ) -> list[str]:
        discovered_ids = sorted(project.project_id for project in projects)
        discovered_set = set(discovered_ids)

        if include is not None:
            unknown = [
                project_id for project_id in include if project_id not in discovered_set
            ]
            if unknown:
                unknown_display = ", ".join(unknown)
                raise ValueError(
                    f"GCP include filter matched unknown project IDs: {unknown_display}"
                )
            project_ids = [project_id for project_id in include]
        else:
            project_ids = discovered_ids

        if exclude is not None:
            unknown = [
                project_id for project_id in exclude if project_id not in discovered_set
            ]
            if unknown:
                unknown_display = ", ".join(unknown)
                raise ValueError(
                    f"GCP exclude filter matched unknown project IDs: {unknown_display}"
                )
            excluded = set(exclude)
            project_ids = [
                project_id for project_id in project_ids if project_id not in excluded
            ]

        return project_ids

    def _string_option(
        self, *, provider_options: dict[str, object], option_name: str
    ) -> str | None:
        option = provider_options.get(option_name)
        return option if isinstance(option, str) else None


def create_provider_instance() -> GcpProvider:
    """Create the first-party GCP provider."""

    return GcpProvider()
