"""Inventory permission targets that grant access to selected repositories."""

from __future__ import annotations

import logging

from anvil.actions import ActionRecorder
from anvil.providers._artifactory_session import ArtifactorySession
from anvil.providers.tasks._task_helpers import (
    metadata_int,
    metadata_string_array,
    require_provider,
)

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "target"


def _list_permissions(
    session: ArtifactorySession,
    repositories: dict[str, str],
    *,
    names: list[str] | None,
    max_results: int,
) -> list[dict[str, object]]:
    """Read permission grants and keep their matching repository targets."""
    if not repositories:
        return []
    selected_targets = set(repositories)
    repository_types = {repo_type.upper() for repo_type in repositories.values()}
    if repository_types.intersection({"LOCAL", "REMOTE", "DISTRIBUTION"}):
        selected_targets.add("ANY")
    selected_targets.update(
        f"ANY {repo_type}"
        for repo_type in repository_types
        if repo_type in {"LOCAL", "REMOTE", "DISTRIBUTION"}
    )
    api = session.client.permissions
    summaries: list[dict[str, object]] = []
    try:
        permission_names = (
            names
            if names is not None
            else [permission.name for permission in api.list()]
        )
        for name in permission_names:
            permission = api.get(name)
            resource = permission.resources.artifact
            if resource is None:
                continue
            targets = {
                key: target.model_dump(mode="json")
                for key, target in resource.targets.items()
                if key in selected_targets
            }
            if targets:
                summaries.append(
                    {
                        "name": permission.name,
                        "targets": targets,
                        "actions": resource.actions.model_dump(mode="json"),
                    }
                )
                if len(summaries) == max_results:
                    break
    except Exception as error:
        raise RuntimeError(
            f"Artifactory permission listing failed ({type(error).__name__})"
        ) from None
    return summaries


def run(
    *,
    provider: str,
    execution_target_id: str,
    execution_target_name: str,
    execution_target_type: str,
    region: str,
    session: ArtifactorySession,
    dry_run: bool,
    metadata: dict[str, object],
    dependency_data: dict[str, object],
    actions: ActionRecorder,
) -> dict[str, object]:
    """List repository permission targets and their user and group grants.

    Args:
        session: SDK session for the configured instance.
        metadata: Optional ``permissions`` selects permission names and
            ``repositories`` narrows target-level repository filters.
            Optional ``max_results`` defaults to 1,000.
        actions: Recorder for the permission count.

    Returns:
        Permission count and matching targets, path patterns, and grants.

    Raises:
        RuntimeError: If a filter is invalid or an SDK request fails.
    """
    task_name = "list_permission"
    require_provider(
        task_name=task_name, provider=provider, expected="jfrog-artifactory"
    )
    names = metadata_string_array(
        task_name=task_name, metadata=metadata, key="permissions"
    )
    requested = metadata_string_array(
        task_name=task_name, metadata=metadata, key="repositories"
    )
    max_results = metadata_int(
        task_name=task_name, metadata=metadata, key="max_results"
    )
    repositories = session.repository_types(requested)
    permissions = _list_permissions(
        session, repositories, names=names, max_results=max_results
    )
    message = f"Listed {len(permissions)} Artifactory repository permissions"
    __LOGGER__.info(f"{message} for {execution_target_name}")
    actions.record(message)
    return {"permission_count": len(permissions), "permissions": permissions}
