"""List repositories in an Artifactory instance."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from anvil.actions import ActionRecorder
from anvil.providers._global_token import ClientSession
from anvil.providers.tasks._task_helpers import require_provider

if TYPE_CHECKING:
    from pyartifactory import Artifactory

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "target"


def run(
    *,
    provider: str,
    execution_target_id: str,
    execution_target_name: str,
    execution_target_type: str,
    region: str,
    session: ClientSession[Artifactory],
    dry_run: bool,
    metadata: dict[str, object],
    dependency_data: dict[str, object],
    actions: ActionRecorder,
) -> dict[str, object]:
    """List repositories visible to the configured Artifactory token.

    Args:
        session: SDK session for the configured Artifactory instance.
        metadata: This task requires no metadata.
        actions: Recorder for the repository count.

    Returns:
        Repository count and summaries with each repository's key, type, and
        package type.

    Raises:
        RuntimeError: If the provider is incorrect or the SDK request fails.
    """
    require_provider(
        task_name="list_repository", provider=provider, expected="jfrog-artifactory"
    )
    try:
        repositories = session.client.repositories.list()
    except Exception as error:
        raise RuntimeError(
            f"Artifactory repository listing failed ({type(error).__name__})"
        ) from None
    summaries = [
        {
            "key": repository.key,
            "type": repository.type,
            "package_type": repository.package_type,
        }
        for repository in repositories
    ]
    __LOGGER__.info(
        f"Listed {len(summaries)} Artifactory repositories for {execution_target_name}"
    )
    actions.record(f"Listed {len(summaries)} Artifactory repositories")
    return {"repository_count": len(summaries), "repositories": summaries}
