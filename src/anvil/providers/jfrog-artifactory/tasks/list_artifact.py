"""List artifact metadata in selected Artifactory repositories."""

from __future__ import annotations

import json
import logging

from anvil.actions import ActionRecorder
from anvil.providers._artifactory_session import ArtifactorySession
from anvil.providers.tasks._task_helpers import (
    metadata_int,
    metadata_string,
    metadata_string_array,
    require_provider,
)

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "target"
FIELDS = ("repo", "path", "name", "size", "modified")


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
    """List files through Artifactory Query Language without downloading them.

    Args:
        session: SDK session for the configured instance.
        metadata: Optional ``repositories`` narrows target-level repository
            filters. Optional ``path_prefix`` is a repository-relative folder
            path. Optional ``max_results`` defaults to 1,000.
        actions: Recorder for the artifact count.

    Returns:
        Artifact count and each file's repository, path, name, size, and modification date.

    Raises:
        RuntimeError: If a filter is invalid or the query fails.
    """
    task_name = "list_artifact"
    require_provider(
        task_name=task_name, provider=provider, expected="jfrog-artifactory"
    )
    requested = metadata_string_array(
        task_name=task_name, metadata=metadata, key="repositories"
    )
    prefix = metadata_string(task_name=task_name, metadata=metadata, key="path_prefix")
    if prefix is not None:
        prefix = prefix.rstrip("/")
        if any(part in {"", ".", ".."} for part in prefix.split("/")) or any(
            character in prefix for character in "*?\\"
        ):
            raise RuntimeError(
                "list_artifact metadata.path_prefix must be a repository-relative folder path"
            )
    max_results = metadata_int(
        task_name=task_name, metadata=metadata, key="max_results"
    )
    repositories = session.repository_types(requested)
    artifacts = []
    if repositories:
        conditions: list[dict[str, object]] = [
            {"type": "file"},
            {"$or": [{"repo": repository} for repository in sorted(repositories)]},
        ]
        if prefix is not None:
            conditions.append(
                {"$or": [{"path": prefix}, {"path": {"$match": f"{prefix}/*"}}]}
            )
        fields = ",".join(map(json.dumps, FIELDS))
        query = (
            f"items.find({json.dumps({'$and': conditions})}).include({fields})"
            f'.sort({{"$asc":["repo","path","name"]}}).limit({max_results})'
        )
        try:
            rows = session.client.search.aql(query).results
        except Exception as error:
            raise RuntimeError(
                f"Artifactory artifact listing failed ({type(error).__name__})"
            ) from None
        artifacts = [
            {field: row.get(field) for field in FIELDS} for row in rows[:max_results]
        ]
    message = f"Listed {len(artifacts)} Artifactory artifacts"
    __LOGGER__.info(f"{message} for {execution_target_name}")
    actions.record(message)
    return {"artifact_count": len(artifacts), "artifacts": artifacts}
