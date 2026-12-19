"""List IAM Identity Center permission sets and who is assigned to them per account."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from typing import TYPE_CHECKING, Any

from anvil.actions import ActionRecorder
from anvil.providers.tasks._task_helpers import metadata_string

if TYPE_CHECKING:
    from botocore.client import BaseClient

__LOGGER__ = logging.getLogger(__name__)

# IAM Identity Center is owned by the organization's management account and is
# served from one home region, so the work belongs to the configured target.
TASK_SCOPE = "configured_target"

# Identity Center has no batch assignment API, so this is one call per
# account/permission set. Matches the standalone report this was ported from.
MAX_WORKERS = 5


class _PrincipalNames:
    """Thread-safe cache of group and user display names from the identity store."""

    def __init__(self, identity_store: BaseClient, identity_store_id: str) -> None:
        """Create a cache over one identity store.

        Args:
            identity_store: ``identitystore`` client.
            identity_store_id: ID of the identity store to query.
        """
        self._client = identity_store
        self._store_id = identity_store_id
        self._cache: dict[tuple[str, str], str | None] = {}
        self._lock = Lock()

    def name(self, principal_type: str, principal_id: str) -> str | None:
        """Return the display name, or ``None`` when the principal no longer exists.

        Args:
            principal_type: ``GROUP`` or ``USER``.
            principal_id: Identity store principal ID.

        Returns:
            The group display name, ``username (display name)`` for a user, or
            ``None`` when the principal was not found.

        Raises:
            ClientError: For any identity store error other than
                ``ResourceNotFoundException``.
        """
        from botocore.exceptions import ClientError

        cache_key = (principal_type, principal_id)
        with self._lock:
            if cache_key in self._cache:
                return self._cache[cache_key]
        try:
            if principal_type == "GROUP":
                value = self._client.describe_group(
                    IdentityStoreId=self._store_id, GroupId=principal_id
                )["DisplayName"]
            else:
                user = self._client.describe_user(
                    IdentityStoreId=self._store_id, UserId=principal_id
                )
                value = f"{user.get('UserName', '')} ({user.get('DisplayName', '')})".strip()
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            __LOGGER__.warning(f"{principal_type} {principal_id} not found")
            value = None
        with self._lock:
            self._cache[cache_key] = value
        return value


def _active_instance(sso_admin: BaseClient) -> dict[str, Any] | None:
    """Return the active Identity Center instance, or ``None`` if there is none."""
    for page in sso_admin.get_paginator("list_instances").paginate():
        for instance in page.get("Instances", []):
            if instance.get("Status") == "ACTIVE":
                return instance
    return None


def _permission_set_names(sso_admin: BaseClient, instance_arn: str) -> dict[str, str]:
    """Return a map of permission set ARN to name for the instance."""
    names: dict[str, str] = {}
    for page in sso_admin.get_paginator("list_permission_sets").paginate(
        InstanceArn=instance_arn
    ):
        for arn in page.get("PermissionSets", []):
            described = sso_admin.describe_permission_set(
                InstanceArn=instance_arn, PermissionSetArn=arn
            )["PermissionSet"]
            names[arn] = described.get("Name", arn)
    return names


def _accounts(organizations: BaseClient) -> list[dict[str, str]]:
    """Return the organization's ACTIVE accounts as ``account_id``/``account_name``."""
    accounts: list[dict[str, str]] = []
    for page in organizations.get_paginator("list_accounts").paginate():
        for account in page.get("Accounts", []):
            if account.get("State", account.get("Status")) == "ACTIVE":
                accounts.append(
                    {"account_id": account["Id"], "account_name": account["Name"]}
                )
    return accounts


def _account_assignments(
    sso_admin: BaseClient,
    names: _PrincipalNames,
    instance_arn: str,
    account: dict[str, str],
    permission_set_names: dict[str, str],
) -> dict[str, object]:
    """Return one account's permission sets with their group and user assignees.

    Args:
        sso_admin: ``sso-admin`` client.
        names: Shared principal name cache.
        instance_arn: Identity Center instance ARN.
        account: Account to inspect, with ``account_id`` and ``account_name``.
        permission_set_names: Map of permission set ARN to name.

    Returns:
        The account dict plus a sorted ``permission_sets`` list.
    """
    account_id = account["account_id"]
    provisioned: list[str] = []
    for page in sso_admin.get_paginator(
        "list_permission_sets_provisioned_to_account"
    ).paginate(InstanceArn=instance_arn, AccountId=account_id):
        provisioned.extend(page.get("PermissionSets", []))

    permission_sets: list[dict[str, object]] = []
    for arn in provisioned:
        groups: set[str] = set()
        users: set[str] = set()
        for page in sso_admin.get_paginator("list_account_assignments").paginate(
            InstanceArn=instance_arn, AccountId=account_id, PermissionSetArn=arn
        ):
            for assignment in page.get("AccountAssignments", []):
                principal_type = assignment["PrincipalType"]
                if principal_type not in {"GROUP", "USER"}:
                    continue
                label = names.name(principal_type, assignment["PrincipalId"])
                if label:
                    (groups if principal_type == "GROUP" else users).add(label)
        permission_sets.append(
            {
                "permission_set": permission_set_names.get(arn, arn),
                "arn": arn,
                "assigned_to_groups": sorted(groups),
                "assigned_to_users": sorted(users),
            }
        )
    permission_sets.sort(key=lambda item: str(item["permission_set"]))
    return {**account, "permission_sets": permission_sets}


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
    """List IAM Identity Center permission set assignments for every active account.

    Read-only; ``dry_run`` is not consulted because nothing is mutated.
    Configured-target scoped: it must run against the organization's management
    account, once. ``region`` must be the Identity Center home region (set it
    as the only entry in the YAML ``regions`` for the target); it is used for
    the ``sso-admin`` and ``identitystore`` clients.

    If the organization has no active Identity Center instance, the task
    returns ``sso_instance: null`` and no accounts rather than failing.

    Accounts are processed with a small thread pool (``MAX_WORKERS``) because
    the Identity Center API has no batch form. A failure for one account is
    reported in ``errors`` and does not stop the others.

    Args:
        provider: Provider name for the current execution target.
        execution_target_id: Management account ID.
        execution_target_name: Friendly account name.
        execution_target_type: Provider target type.
        region: Identity Center home region.
        session: Boto3 session for the management account.
        dry_run: Ignored; the task is read-only.
        metadata: Optional ``organization_name`` overrides the AWS account
            name shown in the Permissions Explorer.
        dependency_data: Ignored.
        actions: Action recorder provided by the engine.

    Returns:
        A payload with ``sso_instance`` (``arn``, ``identity_store_id``,
        ``owner_account_id``, ``owner_account_name``) or ``None``, ``accounts`` (each with
        ``account_id``, ``account_name`` and ``permission_sets`` carrying
        ``permission_set``, ``arn``, ``assigned_to_groups`` and
        ``assigned_to_users``), ``errors``, and the optional organization label.

    Raises:
        RuntimeError: If ``metadata.organization_name`` is malformed.
    """
    from botocore.config import Config

    organization_name = metadata_string(
        task_name="list_sso_permission_assignment",
        metadata=metadata,
        key="organization_name",
    )
    config = Config(
        max_pool_connections=30, retries={"max_attempts": 10, "mode": "adaptive"}
    )
    sso_admin = session.client("sso-admin", region_name=region, config=config)
    identity_store = session.client("identitystore", region_name=region, config=config)
    organizations = session.client("organizations", config=config)

    instance = _active_instance(sso_admin)
    if instance is None:
        actions.record(
            f"No active IAM Identity Center instance for account {execution_target_id}"
        )
        return {"sso_instance": None, "accounts": [], "errors": []}

    instance_arn = instance["InstanceArn"]
    owner_id = instance.get("OwnerAccountId") or execution_target_id
    org_accounts = _accounts(organizations)
    owner_name = next(
        (
            account["account_name"]
            for account in org_accounts
            if account["account_id"] == owner_id
        ),
        None,
    )
    permission_set_names = _permission_set_names(sso_admin, instance_arn)
    names = _PrincipalNames(identity_store, instance["IdentityStoreId"])

    accounts: list[dict[str, object]] = []
    errors: list[dict[str, str]] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {
            executor.submit(
                _account_assignments,
                sso_admin,
                names,
                instance_arn,
                account,
                permission_set_names,
            ): account
            for account in org_accounts
        }
        for future in as_completed(futures):
            account = futures[future]
            try:
                accounts.append(future.result())
            except Exception as error:  # isolate per-account failures
                __LOGGER__.error(
                    f"Identity Center assignments failed for account "
                    f"{account['account_id']}: {error}"
                )
                errors.append(
                    {
                        "account_name": account["account_name"],
                        "service": f"account {account['account_id']}",
                        "error": f"{type(error).__name__}: {error}",
                    }
                )
    accounts.sort(key=lambda item: str(item["account_name"]).lower())
    actions.record(
        f"Listed Identity Center assignments for {len(accounts)} account(s) "
        f"({len(errors)} error(s))"
    )
    return {
        "organization_name": organization_name,
        "sso_instance": {
            "arn": instance_arn,
            "identity_store_id": instance["IdentityStoreId"],
            "owner_account_id": owner_id,
            "owner_account_name": owner_name,
        },
        "accounts": accounts,
        "errors": errors,
    }
