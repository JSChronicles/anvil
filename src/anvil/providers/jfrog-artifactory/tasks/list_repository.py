"""List repositories in an Artifactory instance."""

from __future__ import annotations

import logging

from anvil.actions import ActionRecorder
from anvil.providers._artifactory_session import ArtifactorySession
from anvil.providers.tasks._task_helpers import require_provider

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "target"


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
    """List visible repositories selected by the instance's include or exclude filter.

    Args:
        session: SDK session for the configured Artifactory instance.
        metadata: This task requires no metadata.
        actions: Recorder for the repository count.

    Returns:
        Repository count and summaries with each repository's key, type, and
        package type.

    Raises:
        RuntimeError: If the provider is incorrect, a filter key is unknown or
            inaccessible, or the SDK request fails.
    """
    require_provider(
        task_name="list_repository", provider=provider, expected="jfrog-artifactory"
    )
    try:
        repositories = (
            [] if session.include == () else session.client.repositories.list()
        )
    except Exception as error:
        raise RuntimeError(
            f"Artifactory repository listing failed ({type(error).__name__})"
        ) from None
    selected_keys = session.select_repository_keys(
        repository.key for repository in repositories
    )
    summaries = [
        {
            "key": repository.key,
            "type": repository.type,
            "package_type": repository.package_type,
        }
        for repository in repositories
        if repository.key in selected_keys
    ]
    __LOGGER__.info(
        f"Listed {len(summaries)} Artifactory repositories for {execution_target_name}"
    )
    actions.record(f"Listed {len(summaries)} Artifactory repositories")
    return {"repository_count": len(summaries), "repositories": summaries}
