"""
Remove old published Lambda function versions and repoint aliases to $LATEST.
"""

from __future__ import annotations

import logging
from typing import Any

from anvil.actions import ActionRecorder
from anvil.providers.tasks._task_helpers import metadata_string_array
from anvil.task_errors import TaskExecutionError

__LOGGER__ = logging.getLogger(__name__)

LATEST = "$LATEST"


def _repoint_aliases(
    *, lambda_client, function_name: str, dry_run: bool
) -> tuple[list[str], list[str]]:
    """Point every alias that targets a published version at $LATEST.

    Returns:
        Tuple of repointed alias names (planned when dry-run) and error messages.
    """
    from botocore.exceptions import ClientError

    repointed: list[str] = []
    errors: list[str] = []
    paginator = lambda_client.get_paginator("list_aliases")
    for page in paginator.paginate(FunctionName=function_name):
        for alias in page.get("Aliases", []):
            alias_name = alias["Name"]
            if alias["FunctionVersion"] == LATEST and not alias.get("RoutingConfig"):
                continue
            if dry_run:
                __LOGGER__.debug(
                    f"(dry-run) Would point {function_name}:{alias_name} at {LATEST}"
                )
                repointed.append(alias_name)
                continue
            try:
                lambda_client.update_alias(
                    FunctionName=function_name,
                    Name=alias_name,
                    FunctionVersion=LATEST,
                    RoutingConfig={"AdditionalVersionWeights": {}},
                    RevisionId=alias["RevisionId"],
                )
            except ClientError as error:
                code = error.response["Error"]["Code"]
                errors.append(f"update_alias {function_name}:{alias_name}: {code}")
                continue
            __LOGGER__.debug(f"Pointed {function_name}:{alias_name} at {LATEST}")
            repointed.append(alias_name)
    return repointed, errors


def _delete_versions(
    *, lambda_client, function_name: str, dry_run: bool
) -> tuple[list[str], list[str]]:
    """Delete every published version of a function except $LATEST.

    Returns:
        Tuple of deleted version numbers (planned when dry-run) and error messages.
    """
    from botocore.exceptions import ClientError

    deleted: list[str] = []
    errors: list[str] = []
    paginator = lambda_client.get_paginator("list_versions_by_function")
    versions = [
        version["Version"]
        for page in paginator.paginate(FunctionName=function_name)
        for version in page.get("Versions", [])
        if version["Version"] != LATEST
    ]
    for version in versions:
        if dry_run:
            __LOGGER__.debug(f"(dry-run) Would delete {function_name}:{version}")
            deleted.append(version)
            continue
        try:
            lambda_client.delete_function(FunctionName=function_name, Qualifier=version)
        except ClientError as error:
            code = error.response["Error"]["Code"]
            errors.append(f"delete_function {function_name}:{version}: {code}")
            continue
        __LOGGER__.debug(f"Deleted {function_name}:{version}")
        deleted.append(version)
    return deleted, errors


def run(
    *,
    provider: str,
    execution_target_id: str,
    execution_target_name: str,
    execution_target_type: str,
    region: str,
    session,
    dry_run: bool,
    metadata: dict[str, object],
    dependency_data: dict[str, object],
    actions: ActionRecorder,
) -> dict:
    """Delete old Lambda versions and repoint aliases to $LATEST in one region.

    Lambda is regional, so this task runs once per account and region and uses
    the scoped session's Lambda client. For every function whose name starts
    with one of the configured prefixes, aliases that target a published
    version (or use weighted routing) are repointed to $LATEST first, since a
    version still referenced by an alias cannot be deleted. Then every
    published version except $LATEST is deleted. $LATEST itself is never
    touched. Deleted versions cannot be restored.

    An alias update failure skips version deletions for that function. The task
    processes the other functions and then fails with the partial result attached.

    Args:
        provider: Provider name for the current execution target.
        execution_target_id: AWS account ID.
        execution_target_name: AWS account name.
        execution_target_type: Provider-specific target type.
        region: Region whose Lambda functions are processed.
        session: boto3 session scoped to the account and region.
        dry_run: When true, plan changes without calling mutating APIs.
        metadata: Task metadata from YAML. Requires ``function_name_prefixes``,
            a non-empty list of function name prefixes (for example
            ``["custodian-"]``).
        dependency_data: Runtime dependency inputs. This task requires none.
        actions: Action recorder provided by the Anvil engine.

    Returns:
        Planned or completed changes per function, plus totals.

    Raises:
        RuntimeError: If ``metadata.function_name_prefixes`` is missing or invalid.
        TaskExecutionError: If any alias update or version delete failed.
    """
    prefixes = tuple(
        metadata_string_array(
            task_name="remove_lambda_version",
            metadata=metadata,
            key="function_name_prefixes",
            required=True,
        )
    )

    lambda_client = session.client("lambda", region_name=region)
    function_names = [
        function["FunctionName"]
        for page in lambda_client.get_paginator("list_functions").paginate()
        for function in page.get("Functions", [])
        if function["FunctionName"].startswith(prefixes)
    ]

    functions: list[dict[str, Any]] = []
    errors: list[str] = []
    for function_name in function_names:
        repointed, alias_errors = _repoint_aliases(
            lambda_client=lambda_client, function_name=function_name, dry_run=dry_run
        )
        errors.extend(alias_errors)
        deleted: list[str] = []
        if not alias_errors:
            deleted, version_errors = _delete_versions(
                lambda_client=lambda_client,
                function_name=function_name,
                dry_run=dry_run,
            )
            errors.extend(version_errors)
        if repointed or deleted:
            functions.append(
                {
                    "function_name": function_name,
                    "aliases_repointed": repointed,
                    "versions_deleted": deleted,
                }
            )

    version_total = sum(len(function["versions_deleted"]) for function in functions)
    alias_total = sum(len(function["aliases_repointed"]) for function in functions)
    summary = (
        f"{version_total} Lambda versions and {alias_total} aliases "
        f"across {len(functions)} functions in {region}"
    )
    actions.record(
        f"(dry-run) Would remove/repoint {summary}"
        if dry_run
        else f"Removed/repointed {summary}"
    )

    result = {
        "planned": dry_run,
        "functions_matched": len(function_names),
        "functions_changed": functions,
        "versions_deleted_total": version_total,
        "aliases_repointed_total": alias_total,
        "errors": errors,
    }
    if errors:
        raise TaskExecutionError(
            f"{len(errors)} Lambda alias/version operations failed in {region}",
            partial_result=result,
        )
    return result
