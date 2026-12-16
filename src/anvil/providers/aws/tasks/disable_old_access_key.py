"""Disable or delete IAM access keys based on their age."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from anvil.actions import ActionRecorder
from anvil.providers.tasks._task_helpers import (
    metadata_bool,
    metadata_int,
    metadata_string_array,
)
from anvil.task_errors import TaskExecutionError

if TYPE_CHECKING:
    from boto3.session import Session

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "target"
TASK_NAME = "disable_old_access_key"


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
    """Disable or delete aged IAM user access keys in one AWS account.

    IAM is account-wide. The task discovers IAM users and reads current key
    status and creation dates using the account session.

    Args:
        session: Anvil's session for the selected AWS account.
        dry_run: Report eligible keys without changing IAM.
        metadata: Optional ``users`` lists exact IAM usernames. Omit it to
            process all IAM users in the account.
            ``min_age_days`` defaults to 120 and includes keys at the threshold.
            ``delete: true`` permanently deletes eligible keys, including
            keys already inactive. By default only active keys are disabled.
        dependency_data: Unused. The task discovers IAM users directly.
        actions: Records each planned or completed key change.

    Returns:
        The operation, age threshold, planned or changed keys, and
        ``missing_users`` for requested usernames absent from the account.

    Raises:
        RuntimeError: If task metadata is invalid.
        TaskExecutionError: If IAM fails, with any completed changes attached.
    """
    from botocore.exceptions import BotoCoreError, ClientError

    selected_names = (
        metadata_string_array(
            task_name=TASK_NAME, metadata=metadata, key="users", required=True
        )
        if "users" in metadata
        else None
    )
    min_age_days = metadata_int(
        task_name=TASK_NAME,
        metadata=metadata,
        key="min_age_days",
        default=120,
        minimum=0,
    )
    delete = metadata_bool(
        task_name=TASK_NAME, metadata=metadata, key="delete", default=False
    )
    operation = "delete" if delete else "disable"
    iam = session.client("iam")
    account_users = {
        user["UserName"]
        for page in iam.get_paginator("list_users").paginate()
        for user in page.get("Users", [])
    }
    if selected_names is None:
        users = sorted(account_users)
        missing_users: list[str] = []
    else:
        users = [name for name in selected_names if name in account_users]
        missing_users = [name for name in selected_names if name not in account_users]
        for name in missing_users:
            __LOGGER__.warning(
                f"IAM user {name} does not exist in account {execution_target_id}"
            )

    changes: list[dict[str, object]] = []
    result = {
        "operation": operation,
        "min_age_days": min_age_days,
        "planned": dry_run,
        "keys": changes,
        "missing_users": missing_users,
    }
    if not users:
        return result

    now = datetime.now(UTC)
    paginator = iam.get_paginator("list_access_keys")

    for user_name in users:
        try:
            # Finish pagination before modifying the collection.
            keys = [
                key
                for page in paginator.paginate(UserName=user_name)
                for key in page.get("AccessKeyMetadata", [])
            ]
            for key in keys:
                age_days = (now - key["CreateDate"]).days
                if age_days < min_age_days or (
                    not delete and key["Status"] != "Active"
                ):
                    continue
                key_id = key["AccessKeyId"]
                if dry_run:
                    message = f"(dry-run) Would {operation} IAM access key {key_id} for {user_name}"
                elif delete:
                    iam.delete_access_key(UserName=user_name, AccessKeyId=key_id)
                    message = f"Deleted IAM access key {key_id} for {user_name}"
                else:
                    iam.update_access_key(
                        UserName=user_name, AccessKeyId=key_id, Status="Inactive"
                    )
                    message = f"Disabled IAM access key {key_id} for {user_name}"
                changes.append(
                    {
                        "user_name": user_name,
                        "access_key_id": key_id,
                        "age_days": age_days,
                        "previous_status": key["Status"],
                    }
                )
                __LOGGER__.info(message)
                actions.record(message)
        except (BotoCoreError, ClientError) as error:
            raise TaskExecutionError(
                f"Could not {operation} IAM access keys for {user_name}: {error}",
                partial_result=result,
            ) from error
    return result
