"""List published Artifactory build names."""

from __future__ import annotations

import logging
from urllib.parse import unquote

from anvil.actions import ActionRecorder
from anvil.providers._artifactory_session import ArtifactorySession
from anvil.providers.tasks._task_helpers import (
    metadata_int,
    metadata_string_array,
    require_provider,
)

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
    """List build-info names visible in the Artifactory instance.

    Args:
        session: SDK session for the configured instance.
        metadata: Optional ``builds`` selects exact build names. Optional
            ``max_results`` defaults to 1,000. Use build names to scope this
            task because build-info is separate from artifact repositories.
        actions: Recorder for the build count.

    Returns:
        Build count, names, and last run start timestamps.

    Raises:
        RuntimeError: If a filter is invalid or the SDK request fails.
    """
    task_name = "list_build"
    require_provider(
        task_name=task_name, provider=provider, expected="jfrog-artifactory"
    )
    requested = metadata_string_array(
        task_name=task_name, metadata=metadata, key="builds"
    )
    selected = set(requested) if requested is not None else None
    max_results = metadata_int(
        task_name=task_name, metadata=metadata, key="max_results"
    )
    try:
        builds = session.client.builds.list().builds or []
    except Exception as error:
        raise RuntimeError(
            f"Artifactory build listing failed ({type(error).__name__})"
        ) from None
    summaries = []
    for build in builds:
        name = unquote(build.uri.removeprefix("/"))
        if selected is None or name in selected:
            summaries.append({"name": name, "last_started": build.last_started})
            if len(summaries) == max_results:
                break
    message = f"Listed {len(summaries)} Artifactory builds"
    __LOGGER__.info(f"{message} for {execution_target_name}")
    actions.record(message)
    return {"build_count": len(summaries), "builds": summaries}
