"""Inventory IAM roles and their last recorded use."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from anvil.actions import ActionRecorder
from anvil.providers.tasks._task_helpers import metadata_int, metadata_string_array

if TYPE_CHECKING:
    from boto3 import Session

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "target"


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
    """List IAM roles and flag those whose recorded use predates the threshold.

    Runs once per AWS account using ``iam:ListRoles`` and ``iam:GetRole``.
    AWS reports last use for up to 400 days. Roles without a recorded date
    have null inactivity fields and can be reviewed as "No recorded use".

    Args:
        provider: Provider name for the current execution target.
        execution_target_id: AWS account ID.
        execution_target_name: Friendly account name.
        execution_target_type: Provider target type.
        region: Session region. The IAM inventory covers the whole account.
        session: AWS session scoped to the account.
        dry_run: Ignored because all API calls are read-only.
        metadata: Optional ``roles`` array of exact IAM role names. Omit it to
            list all roles. Optional ``inactive_days`` sets the minimum whole
            days since last recorded use and defaults to 60.
        dependency_data: Ignored.
        actions: Action recorder provided by the engine.

    Returns:
        The inactivity threshold, role count and role records with their
        identity, creation date, last-use date, last-use region and inactivity.

    Raises:
        RuntimeError: If task metadata is invalid.
        ClientError: If IAM role collection fails.
    """
    selected_names = (
        set(
            metadata_string_array(
                task_name="list_iam_role", metadata=metadata, key="roles", required=True
            )
        )
        if "roles" in metadata
        else None
    )
    inactive_days = metadata_int(
        task_name="list_iam_role", metadata=metadata, key="inactive_days", default=60
    )
    iam = session.client("iam")
    now = datetime.now(UTC)
    roles: list[dict[str, object]] = []
    for page in iam.get_paginator("list_roles").paginate():
        for listed_role in page.get("Roles", []):
            name = listed_role["RoleName"]
            if selected_names is not None and name not in selected_names:
                continue
            __LOGGER__.debug(f"Reading last-use details for IAM role {name}")
            role = iam.get_role(RoleName=name)["Role"]
            usage = role.get("RoleLastUsed") or {}
            last_used = usage.get("LastUsedDate")
            days_since_use = (now - last_used).days if last_used is not None else None
            roles.append(
                {
                    "role_name": name,
                    "arn": role["Arn"],
                    "path": role["Path"],
                    "created": role["CreateDate"].isoformat(),
                    "last_used_at": last_used.isoformat()
                    if last_used is not None
                    else None,
                    "last_used_region": usage.get("Region"),
                    "inactive_days": days_since_use,
                    "inactive": days_since_use >= inactive_days
                    if days_since_use is not None
                    else None,
                }
            )

    actions.record(f"Found {len(roles)} IAM role(s) in account {execution_target_id}")
    return {"role_count": len(roles), "inactive_days": inactive_days, "roles": roles}
