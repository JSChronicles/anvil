"""Deprovision IAM Identity Center permission sets with no assignments."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from anvil.actions import ActionRecorder
from anvil.providers.aws.tasks.list_sso_permission_assignment import _active_instance
from anvil.providers.tasks._task_helpers import metadata_string, metadata_string_array
from anvil.task_errors import TaskExecutionError

if TYPE_CHECKING:
    from collections.abc import Callable

    from boto3.session import Session
    from botocore.client import BaseClient

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "configured_target"
TASK_NAME = "remove_unused_assigned_permission_set"
POLL_ATTEMPTS = 60
POLL_INTERVAL_SECONDS = 2


def _has_assignments(
    sso_admin: BaseClient, instance_arn: str, account_id: str, permission_set_arn: str
) -> bool:
    """Check all assignment pages for a single account and permission set."""
    return any(
        page.get("AccountAssignments")
        for page in sso_admin.get_paginator("list_account_assignments").paginate(
            InstanceArn=instance_arn,
            AccountId=account_id,
            PermissionSetArn=permission_set_arn,
        )
    )


def _wait_for_assignment(
    get_status: Callable[[], dict[str, Any]], *, operation: str, request_id: str
) -> None:
    """Wait for an asynchronous assignment change and report failure or timeout."""
    for attempt in range(POLL_ATTEMPTS):
        status = get_status()
        if status["Status"] == "SUCCEEDED":
            return
        if status["Status"] == "FAILED":
            raise RuntimeError(
                f"{operation} request {request_id} failed: "
                f"{status.get('FailureReason') or 'No failure reason returned'}"
            )
        if attempt + 1 < POLL_ATTEMPTS:
            time.sleep(POLL_INTERVAL_SECONDS)
    raise RuntimeError(f"Timed out waiting for {operation} request {request_id}")


def run(
    *,
    provider: str,
    execution_target_id: str,
    execution_target_name: str,
    execution_target_type: str,
    region: str,
    session: Session,
    dry_run: bool,
    metadata: dict[str, object],
    dependency_data: dict[str, object],
    actions: ActionRecorder,
) -> dict[str, object]:
    """Deprovision unused IAM Identity Center permission sets in selected accounts.

    Run from the Identity Center instance owner's configured target. For each
    provisioned set with zero assignments, live execution creates one temporary
    assignment and removes it after creation succeeds. Use a dedicated empty
    group or a dedicated user with sign-in disabled as the temporary principal.

    Args:
        execution_target_id: AWS account ID that owns the Identity Center instance.
        region: Default endpoint region for IAM Identity Center.
        session: Anvil's AWS session for the instance owner.
        dry_run: Discover candidates without creating or removing assignments.
        metadata: Requires ``accounts``, a list of AWS account IDs. Live runs also
            require ``temporary_principal_id`` and ``temporary_principal_type``
            (``GROUP`` or ``USER``). Set ``identity_center_region`` if the instance
            home region differs from the target's first region.
        actions: Records planned work and temporary grants as they complete.

    Returns:
        Candidates, completed deprovisions, and skipped sets that gained assignments.

    Raises:
        RuntimeError: If metadata is invalid or the session cannot find its instance.
        TaskExecutionError: If a live change fails, with recovery data attached.
    """
    from botocore.exceptions import BotoCoreError, ClientError

    accounts = metadata_string_array(
        task_name=TASK_NAME, metadata=metadata, key="accounts", required=True
    )
    if any(
        len(account) != 12 or not account.isascii() or not account.isdecimal()
        for account in accounts
    ):
        raise RuntimeError(
            f"{TASK_NAME} metadata.accounts must contain 12-digit AWS account IDs"
        )
    principal_id = metadata_string(
        task_name=TASK_NAME, metadata=metadata, key="temporary_principal_id"
    )
    principal_type = metadata_string(
        task_name=TASK_NAME, metadata=metadata, key="temporary_principal_type"
    )
    if (principal_type is not None or not dry_run) and principal_type not in {
        "GROUP",
        "USER",
    }:
        raise RuntimeError(
            f"{TASK_NAME} metadata.temporary_principal_type must be GROUP or USER"
        )
    if not dry_run and principal_id is None:
        raise RuntimeError(
            f"{TASK_NAME} requires metadata.temporary_principal_id for live runs"
        )
    home_region = (
        metadata_string(
            task_name=TASK_NAME, metadata=metadata, key="identity_center_region"
        )
        or region
    )

    sso_admin = session.client("sso-admin", region_name=home_region)
    instance = _active_instance(sso_admin)
    if instance is None or instance.get("OwnerAccountId") != execution_target_id:
        raise RuntimeError(
            f"{TASK_NAME} requires the active Identity Center instance owner in {home_region}"
        )
    instance_arn = instance["InstanceArn"]
    provisioned = sso_admin.get_paginator("list_permission_sets_provisioned_to_account")
    candidates: list[dict[str, str]] = []
    for account_id in accounts:
        for page in provisioned.paginate(
            InstanceArn=instance_arn, AccountId=account_id
        ):
            for permission_set_arn in page.get("PermissionSets", []):
                if not _has_assignments(
                    sso_admin, instance_arn, account_id, permission_set_arn
                ):
                    candidates.append(
                        {
                            "account_id": account_id,
                            "permission_set_arn": permission_set_arn,
                        }
                    )

    removed: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    result = {
        "instance_arn": instance_arn,
        "planned": dry_run,
        "candidates": candidates,
        "removed": removed,
        "skipped": skipped,
    }
    for candidate in candidates:
        account_id = candidate["account_id"]
        permission_set_arn = candidate["permission_set_arn"]
        label = f"{permission_set_arn} in account {account_id}"
        if dry_run:
            actions.record(
                f"(dry-run) Would deprovision {label} via a temporary assignment"
            )
            continue
        assignment = {
            "InstanceArn": instance_arn,
            "TargetId": account_id,
            "TargetType": "AWS_ACCOUNT",
            "PermissionSetArn": permission_set_arn,
            "PrincipalId": principal_id,
            "PrincipalType": principal_type,
        }
        recovery = dict(assignment)
        try:
            if _has_assignments(
                sso_admin, instance_arn, account_id, permission_set_arn
            ):
                skipped.append(candidate)
                __LOGGER__.info(f"Skipping {label} because it gained an assignment")
                continue
            creation = sso_admin.create_account_assignment(**assignment)
            create_id = creation["AccountAssignmentCreationStatus"]["RequestId"]
            recovery["creation_request_id"] = create_id
            _wait_for_assignment(
                lambda: sso_admin.describe_account_assignment_creation_status(
                    InstanceArn=instance_arn,
                    AccountAssignmentCreationRequestId=create_id,
                )["AccountAssignmentCreationStatus"],
                operation="creation",
                request_id=create_id,
            )
            actions.record(f"Created temporary assignment for {label}")
            deletion = sso_admin.delete_account_assignment(**assignment)
            delete_id = deletion["AccountAssignmentDeletionStatus"]["RequestId"]
            recovery["deletion_request_id"] = delete_id
            _wait_for_assignment(
                lambda: sso_admin.describe_account_assignment_deletion_status(
                    InstanceArn=instance_arn,
                    AccountAssignmentDeletionRequestId=delete_id,
                )["AccountAssignmentDeletionStatus"],
                operation="deletion",
                request_id=delete_id,
            )
        except (BotoCoreError, ClientError, RuntimeError) as error:
            raise TaskExecutionError(
                f"Could not deprovision {label}: {error}. Check the temporary assignment before retrying.",
                partial_result={**result, "assignment_to_check": recovery},
            ) from error
        removed.append(candidate)
        actions.record(f"Removed temporary assignment for {label}")
    return result
