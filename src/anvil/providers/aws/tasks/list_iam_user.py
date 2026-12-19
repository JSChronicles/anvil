"""Inventory IAM users, their credentials and recent activity."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from anvil.actions import ActionRecorder
from anvil.providers.tasks._task_helpers import metadata_int, metadata_string_array

if TYPE_CHECKING:
    from botocore.client import BaseClient

__LOGGER__ = logging.getLogger(__name__)

# IAM is an account-wide, global service: one invocation per account.
TASK_SCOPE = "target"


def _access_keys(
    iam: BaseClient, user_name: str, now: datetime
) -> tuple[list[dict[str, object]], datetime | None]:
    """Return a user's access key records and latest key use.

    Args:
        iam: IAM client for the account.
        user_name: IAM user name.
        now: Reference time for the key ages.

    Returns:
        One dict per access key and the most recent recorded use, if any.
    """
    keys: list[dict[str, object]] = []
    latest_use: datetime | None = None
    for page in iam.get_paginator("list_access_keys").paginate(UserName=user_name):
        for key in page.get("AccessKeyMetadata", []):
            used = iam.get_access_key_last_used(AccessKeyId=key["AccessKeyId"])
            last_used = (used.get("AccessKeyLastUsed") or {}).get("LastUsedDate")
            created = key["CreateDate"]
            if last_used is not None and (latest_use is None or last_used > latest_use):
                latest_use = last_used
            keys.append(
                {
                    "access_key_id": key["AccessKeyId"],
                    "status": key["Status"],
                    "created": created.isoformat(),
                    "last_used": last_used.isoformat() if last_used else None,
                    "age_days": (now - created).days,
                    "inactive_days": (now - (last_used or created)).days,
                }
            )
    return keys, latest_use


def _login_profile(iam: BaseClient, user_name: str) -> dict[str, object] | None:
    """Return the user's IAM login profile, if present.

    Args:
        iam: IAM client for the account.
        user_name: IAM user name.

    Returns:
        The login profile on success or ``None`` on ``NoSuchEntity``.

    Raises:
        ClientError: For any IAM error other than ``NoSuchEntity``.
    """
    from botocore.exceptions import ClientError

    try:
        return iam.get_login_profile(UserName=user_name)["LoginProfile"]
    except ClientError as error:
        if error.response["Error"]["Code"] == "NoSuchEntity":
            return None
        raise


def _users(
    iam: BaseClient, selected_names: set[str] | None, inactive_days: int
) -> list[dict[str, object]]:
    """Return matching IAM users with credential details and activity status.

    Args:
        iam: IAM client for the account.
        selected_names: Exact usernames to include, or None for all users.
        inactive_days: Minimum number of days for the inactive label.

    Returns:
        One dict per user.
    """
    now = datetime.now(UTC)
    users: list[dict[str, object]] = []
    for page in iam.get_paginator("list_users").paginate():
        for user in page.get("Users", []):
            name = user["UserName"]
            if selected_names is not None and name not in selected_names:
                continue
            tags: list[dict[str, str]] = []
            for tag_page in iam.get_paginator("list_user_tags").paginate(UserName=name):
                tags.extend(tag_page.get("Tags", []))
            created = user["CreateDate"]
            last_login = user.get("PasswordLastUsed")
            login_profile = _login_profile(iam, name)
            console_access = login_profile is not None
            password_inactive_days = None
            if login_profile is not None:
                password_created = login_profile.get("CreateDate")
                # AWS can retain the last sign-in from a previous login profile.
                password_activity = max(
                    (
                        date
                        for date in (last_login, password_created)
                        if isinstance(date, datetime)
                    ),
                    default=None,
                )
                if password_activity is not None:
                    password_inactive_days = (now - password_activity).days
            keys, latest_key_use = _access_keys(iam, name, now)
            last_used = max(
                (date for date in (last_login, latest_key_use) if date is not None),
                default=None,
            )
            days_since_activity = (now - (last_used or created)).days
            active_keys = sum(key["status"] == "Active" for key in keys)
            users.append(
                {
                    "user_name": name,
                    "arn": user["Arn"],
                    "created": created.isoformat(),
                    "tags": [
                        {"key": tag["Key"], "value": tag["Value"]} for tag in tags
                    ],
                    "console_access": console_access,
                    "password_last_used": last_login.isoformat()
                    if last_login
                    else None,
                    "password_inactive_days": password_inactive_days,
                    "access_keys": keys,
                    "last_used_at": last_used.isoformat() if last_used else None,
                    "inactive_days": days_since_activity,
                    "inactive": days_since_activity >= inactive_days,
                    "no_console_or_active_keys": not console_access
                    and active_keys == 0,
                }
            )
    return users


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
) -> dict[str, object]:
    """List IAM users, their access credentials and inactivity status.

    Read-only; ``dry_run`` is not consulted because nothing is mutated. Target
    scoped, so it runs once per account. IAM is global, so ``region`` only
    selects the IAM endpoint the session uses.

    For each user the task returns tags, whether a console password exists
    (``GetLoginProfile``), the last console sign-in, and every access key with
    its status, creation date, age in days and last-used date. Inactivity is
    measured from the most recent password sign-in or current key use. When
    both dates are unavailable, inactivity is measured from user creation.
    Credential inactivity is measured separately for each key and console
    password. Creation time is used when the credential has no recorded use
    since creation.
    The credential flag checks for a console password and active access keys.
    IAM users can also have service-specific credentials.

    Args:
        provider: Provider name for the current execution target.
        execution_target_id: AWS account ID.
        execution_target_name: Friendly account name.
        execution_target_type: Provider target type.
        region: Region of the session; IAM is global so it is not used to filter.
        session: Boto3 session for the account.
        dry_run: Ignored; the task is read-only.
        metadata: Optional ``users`` list of exact IAM usernames. Omit it to
            list all users in the account. Optional ``inactive_days`` sets the
            minimum whole days for user and credential findings, default 60.
        dependency_data: Ignored.
        actions: Action recorder provided by the engine.

    Returns:
        The inactivity threshold, user count and IAM inventory. Each user
        includes credential details, last activity, days inactive and
        flags for inactivity and absence of a console password and active keys.

    Raises:
        RuntimeError: If task metadata is invalid.
    """
    selected_names = (
        set(
            metadata_string_array(
                task_name="list_iam_user", metadata=metadata, key="users", required=True
            )
        )
        if "users" in metadata
        else None
    )
    inactive_days = metadata_int(
        task_name="list_iam_user", metadata=metadata, key="inactive_days", default=60
    )
    __LOGGER__.debug(f"Listing IAM users in account {execution_target_id}")
    users = _users(session.client("iam"), selected_names, inactive_days)
    actions.record(f"Found {len(users)} IAM user(s) in account {execution_target_id}")
    return {"user_count": len(users), "inactive_days": inactive_days, "users": users}
