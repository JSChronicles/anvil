"""Connect Anvil provider policy to the native Datadog and GCP API clients."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import asdict
from typing import TYPE_CHECKING, cast

from anvil._rust_engine import _find_executable
from anvil.providers.base import ProviderRegion
from anvil.providers.datadog.provider import DatadogExecutionTargetData, DatadogProvider
from anvil.providers.datadog.session import (
    DatadogAuthenticationError,
    DatadogSessionFactory,
)
from anvil.providers.gcp.provider import GcpProject, GcpProvider, GcpSessionFactory

if TYPE_CHECKING:
    from anvil.descriptors import TargetDescriptor
    from anvil.providers.base import ExecutionTarget
    from anvil.providers.datadog.config import DatadogTargetSettings


def _operation(
    *,
    provider: str,
    operation: str,
    settings: dict[str, object],
    credentials_path: str | None = None,
    project_id: str | None = None,
) -> object:
    """Send a native operation without placing provider credentials on argv."""
    request = {
        "provider": provider,
        "operation": operation,
        "settings": {"provider": provider, **settings},
        "project_id": project_id,
    }
    process = subprocess.run(
        [_find_executable(), "provider-operation"],
        input=json.dumps(request) + "\n",
        env=credential_environment(credentials_path),
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    if process.returncode != 0:
        raise RuntimeError(
            f"Rust {provider} {operation} exited with status {process.returncode}"
        )
    reply = json.loads(process.stdout)
    if "error" in reply:
        raise RuntimeError(reply["error"])
    return reply["data"]


def credential_environment(credentials_path: str | None) -> dict[str, str] | None:
    """Override GCP ADC for a child process when the descriptor specifies a file."""
    if credentials_path is None:
        return None
    return {**os.environ, "GOOGLE_APPLICATION_CREDENTIALS": credentials_path}


class _DatadogSessionFactory(DatadogSessionFactory):
    def validate_auth(self, *, settings: DatadogTargetSettings) -> str:
        """Probe both Datadog keys with Rust and retain existing auth diagnostics."""
        source = self.resolve_auth_settings(settings=settings).source
        try:
            _operation(provider="datadog", operation="auth", settings=asdict(settings))
        except (OSError, RuntimeError, ValueError) as error:
            raise DatadogAuthenticationError(
                f"Datadog authentication validation failed for site '{settings.site}': {error}"
            ) from error
        return source


class _GcpSessionFactory(GcpSessionFactory):
    def list_projects(
        self,
        *,
        credentials_path: str | None = None,
        quota_project_id: str | None = None,
    ) -> list[GcpProject]:
        """Discover projects through the Rust Resource Manager client."""
        rows = cast(
            "list[dict[str, object]]",
            _operation(
                provider="gcp",
                operation="projects",
                settings={"quota_project_id": quota_project_id},
                credentials_path=credentials_path,
            ),
        )
        projects = []
        for row in rows:
            project_id = row.get("projectId")
            display_name = row.get("displayName")
            if isinstance(project_id, str) and project_id.strip():
                projects.append(
                    GcpProject(
                        project_id=project_id.strip(),
                        display_name=display_name
                        if isinstance(display_name, str)
                        else None,
                    )
                )
        return sorted(projects, key=lambda project: project.project_id)

    def list_regions(
        self,
        *,
        project_id: str,
        credentials_path: str | None = None,
        quota_project_id: str | None = None,
    ) -> list[ProviderRegion]:
        """Discover compute regions through Rust for one GCP project."""
        rows = cast(
            "list[dict[str, object]]",
            _operation(
                provider="gcp",
                operation="regions",
                settings={"quota_project_id": quota_project_id},
                credentials_path=credentials_path,
                project_id=project_id,
            ),
        )
        regions = []
        for row in rows:
            name = row.get("name")
            status = row.get("status")
            if isinstance(name, str) and name.strip():
                regions.append(
                    ProviderRegion(
                        name=name.strip(),
                        available=status == "UP",
                        status=status if isinstance(status, str) else "unknown",
                    )
                )
        return sorted(regions, key=lambda region: region.name)


class RustDatadogProvider(DatadogProvider):
    """Datadog policy with the native authentication probe."""

    __anvil_engine__ = "rust"

    def __init__(self) -> None:
        super().__init__(session_factory=_DatadogSessionFactory())

    def native_settings(
        self, *, target: TargetDescriptor, execution_targets: list[ExecutionTarget]
    ) -> tuple[dict[str, object], str | None]:
        """Return the profile-resolved site and credential source names."""
        data = execution_targets[0].provider_data
        if not isinstance(data, DatadogExecutionTargetData):
            raise TypeError("Datadog execution target is missing native settings")
        return {"provider": "datadog", **asdict(data.settings)}, None


class RustGcpProvider(GcpProvider):
    """GCP policy with native project and region discovery."""

    __anvil_engine__ = "rust"

    def __init__(self) -> None:
        super().__init__(session_factory=_GcpSessionFactory())

    def native_settings(
        self, *, target: TargetDescriptor, execution_targets: list[ExecutionTarget]
    ) -> tuple[dict[str, object], str | None]:
        """Return the target's quota-project and explicit credential file settings."""
        credentials_path = target.provider_options.get("credentials_path")
        return (
            {
                "provider": "gcp",
                "quota_project_id": target.provider_options.get("quota_project_id"),
            },
            credentials_path if isinstance(credentials_path, str) else None,
        )
