"""Ensure each AWS account has an IAM account alias."""

from __future__ import annotations

import logging
import re

from anvil.actions import ActionRecorder
from anvil.task_errors import TaskExecutionError

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "target"
ALIAS_MIN_LENGTH = 3
ALIAS_MAX_LENGTH = 63
DEFAULT_PREFIXED_NAMES = ("audit", "log-archive", "sandbox")


def _normalize(value: str) -> str:
    """Lowercase a value and collapse non-alphanumeric runs into one hyphen."""
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _prefixed_names(metadata: dict[str, object]) -> tuple[str, ...]:
    """Return normalized account names that require the org prefix."""
    value = metadata.get("prefixed_account_names")
    if value is None:
        return DEFAULT_PREFIXED_NAMES
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise RuntimeError(
            "set_iam_account_alias requires metadata.prefixed_account_names "
            "to be a list of strings"
        )
    extra_names = (_normalize(name) for name in value)
    return tuple(
        dict.fromkeys(
            (*DEFAULT_PREFIXED_NAMES, *(name for name in extra_names if name))
        )
    )


def _prefix(metadata: dict[str, object]) -> str | None:
    """Return the normalized org prefix from metadata, if configured."""
    value = metadata.get("prefix")
    if value is None:
        return None
    if not isinstance(value, str) or not _normalize(value):
        raise RuntimeError(
            "set_iam_account_alias requires metadata.prefix to be a non-empty string"
        )
    return _normalize(value)


def _alias_from_name(
    account_name: str,
    *,
    prefix: str | None = None,
    prefixed_names: tuple[str, ...] = DEFAULT_PREFIXED_NAMES,
) -> str:
    """Convert an account name into a valid IAM account alias.

    IAM aliases are 3-63 characters of lowercase letters, digits, and single
    hyphens, and cannot start or end with a hyphen. Names listed in
    ``prefixed_names`` (such as the Control Tower Audit and Log Archive
    accounts) are prefixed with the org ``prefix`` so they stay unique across
    organizations.

    Raises:
        RuntimeError: If no valid alias can be derived from the name, or a
            prefixed account name has no configured prefix.
    """
    alias = _normalize(account_name)
    if alias in prefixed_names:
        if prefix is None:
            raise RuntimeError(
                f"set_iam_account_alias requires metadata.prefix for account "
                f"name '{account_name}'"
            )
        alias = f"{prefix}-{alias}"
    alias = alias[:ALIAS_MAX_LENGTH].strip("-")
    if len(alias) < ALIAS_MIN_LENGTH:
        raise RuntimeError(
            f"set_iam_account_alias cannot derive a valid alias from account "
            f"name '{account_name}'"
        )
    return alias


def _existing_aliases(iam_client) -> list[str]:
    """Return the account's current IAM aliases (AWS allows at most one)."""
    aliases: list[str] = []
    for page in iam_client.get_paginator("list_account_aliases").paginate():
        aliases.extend(page.get("AccountAliases", []))
    return aliases


def _with_prefix(alias: str, prefix: str) -> str:
    """Return ``alias`` prefixed with the org prefix, unless already prefixed."""
    if alias.startswith(f"{prefix}-"):
        return alias
    return f"{prefix}-{alias}"[:ALIAS_MAX_LENGTH].strip("-")


def _create_alias(iam_client, alias: str) -> bool:
    """Create an alias, returning False when it is already in use."""
    from botocore.exceptions import ClientError

    try:
        iam_client.create_account_alias(AccountAlias=alias)
    except ClientError as error:
        if error.response["Error"]["Code"] == "EntityAlreadyExists":
            return False
        raise
    return True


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
    """Create an IAM account alias from the account name when none exists.

    This target-scoped AWS task runs once per resolved account. IAM account
    aliases are account-global, so ``region`` only selects the IAM endpoint
    session. If the account already has an alias it is left untouched.
    Otherwise the account name is normalized to a valid alias (lowercase,
    digits, single hyphens, 3-63 characters) and created. Aliases are unique
    across all of AWS, so a collision is reported as a failure. In dry-run mode
    the planned alias is reported without calling ``create_account_alias``.

    Accounts whose normalized name is ``audit``, ``log-archive`` or ``sandbox``
    (plus any names in ``metadata.prefixed_account_names``) get
    ``<prefix>-<name>``, for example ``acme-log-archive`` for an account
    named ``Log archive``. Those accounts fail with a clear error when
    ``metadata.prefix`` is missing.

    If the alias is already taken and ``metadata.prefix`` is set, the task
    retries once with ``<prefix>-<alias>``. Without a prefix, or if the retry
    is also taken, the account fails with a conflict.

    Metadata:
        prefix: Org prefix, such as ``acme``. Required for default
            accounts and used for the conflict retry.
        prefixed_account_names: Optional extra account names that also get the
            prefix, added to the defaults ``audit``, ``log-archive`` and
            ``sandbox``.

    Args:
        provider: Provider name for the current execution target.
        execution_target_id: Target AWS account ID.
        execution_target_name: Friendly name for the target account, used as
            the alias source.
        execution_target_type: Provider target type.
        region: Current AWS region.
        session: Boto3 session scoped to the current region.
        dry_run: Whether execution is running in dry-run mode.
        metadata: Optional ``prefix`` and ``prefixed_account_names``.
        dependency_data: Ignored.
        actions: Action recorder provided by the engine.

    Returns:
        A payload with ``status`` (``exists``, ``planned``, or ``created``) and
        the account ``alias``.

    Raises:
        RuntimeError: If no valid alias can be derived from the account name,
            or metadata is invalid.
        TaskExecutionError: If the alias is already taken by another account.
        botocore.exceptions.ClientError: If an unexpected AWS API error occurs.
    """
    from botocore.exceptions import ClientError

    iam_client = session.client("iam")
    existing = _existing_aliases(iam_client)
    if existing:
        __LOGGER__.info(
            f"Account {execution_target_id} already has alias '{existing[0]}'"
        )
        actions.record(f"Account {execution_target_id} already has an alias")
        return {"status": "exists", "alias": existing[0]}

    alias = _alias_from_name(
        execution_target_name,
        prefix=_prefix(metadata),
        prefixed_names=_prefixed_names(metadata),
    )
    if dry_run:
        message = (
            f"(dry-run) Would create IAM alias '{alias}' for account "
            f"{execution_target_id}"
        )
        __LOGGER__.info(message)
        actions.record(message)
        return {"status": "planned", "alias": alias}

    retried_with_prefix = False
    if not _create_alias(iam_client, alias):
        prefix = _prefix(metadata)
        fallback = _with_prefix(alias, prefix) if prefix else None
        if fallback is None or fallback == alias:
            raise TaskExecutionError(
                f"set_iam_account_alias: alias '{alias}' is already in use",
                partial_result={"status": "conflict", "alias": alias},
            )
        __LOGGER__.info(f"Alias '{alias}' is taken; retrying with '{fallback}'")
        if not _create_alias(iam_client, fallback):
            raise TaskExecutionError(
                f"set_iam_account_alias: aliases '{alias}' and '{fallback}' "
                "are already in use",
                partial_result={"status": "conflict", "alias": fallback},
            )
        alias = fallback
        retried_with_prefix = True
    __LOGGER__.info(f"Created IAM alias '{alias}' for account {execution_target_id}")
    actions.record(f"Created IAM alias '{alias}' for account {execution_target_id}")
    result: dict[str, object] = {"status": "created", "alias": alias}
    if retried_with_prefix:
        result["retried_with_prefix"] = True
    return result
