"""Delete non-organization CloudTrail trails and, optionally, their linked resources."""

from __future__ import annotations

import functools
import logging
import re
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from anvil.actions import ActionRecorder
from anvil.task_errors import TaskExecutionError

__LOGGER__ = logging.getLogger(__name__)

LINKED_FLAGS = (
    "delete_s3_bucket",
    "delete_sns_topic",
    "delete_log_group",
    "delete_iam_role",
    "delete_kms_key",
)
# KMS keys cannot be deleted immediately; AWS enforces a 7-30 day waiting period.
KMS_MIN_WINDOW_DAYS = 7
KMS_MAX_WINDOW_DAYS = 30
CLOUDTRAIL_PRINCIPAL = "cloudtrail.amazonaws.com"
# Errors CloudTrail returns for regions the account has not opted in to.
DISABLED_REGION_CODES = {
    "UnrecognizedClientException",
    "InvalidClientTokenId",
    "AuthFailure",
    "OptInRequired",
}
S3_DELETE_BATCH = 1000
SNAPSHOT_WORKERS = 8
# Opt-in statuses Anvil treats as enabled when it resolves ``regions: [all]``.
ENABLED_REGION_STATUSES = ("ENABLED", "ENABLED_BY_DEFAULT")

# All-region trail listing per account, reused by that account's regions.
_SNAPSHOTS: dict[str, list[dict[str, object]] | RuntimeError] = {}
_SNAPSHOT_LOCKS: dict[str, threading.Lock] = {}
_SNAPSHOT_GUARD = threading.Lock()


def _bool_option(metadata: dict[str, object], key: str, default: bool) -> bool:
    value = metadata.get(key, default)
    if not isinstance(value, bool):
        raise RuntimeError(
            f"remove_non_org_cloudtrail metadata.{key} must be a boolean"
        )
    return value


def _parse_metadata(
    metadata: dict[str, object],
) -> tuple[set[str] | None, dict[str, bool], int]:
    """Validate selector and linked-resource metadata.

    Returns:
        Tuple of the selected trail names (``None`` when deleting all), the
        resolved linked-resource flags, and the KMS deletion waiting period.

    Raises:
        RuntimeError: If the selectors or any flag are missing or invalid.
    """
    trails = metadata.get("trails")
    delete_all = _bool_option(metadata, "all_non_org_trails", False)

    if trails is not None and (
        not isinstance(trails, list)
        or not trails
        or not all(isinstance(name, str) and name for name in trails)
    ):
        raise RuntimeError(
            "remove_non_org_cloudtrail metadata.trails must be a non-empty list "
            "of non-empty trail names"
        )
    if trails is None and not delete_all:
        raise RuntimeError(
            "remove_non_org_cloudtrail requires either metadata.trails (a "
            "non-empty list of trail names) or metadata.all_non_org_trails: true"
        )
    if trails is not None and delete_all:
        raise RuntimeError(
            "remove_non_org_cloudtrail metadata.trails and "
            "metadata.all_non_org_trails are mutually exclusive"
        )

    delete_linked = _bool_option(metadata, "delete_linked_resources", False)
    flags = {flag: _bool_option(metadata, flag, delete_linked) for flag in LINKED_FLAGS}

    window = metadata.get("kms_deletion_window_days", KMS_MIN_WINDOW_DAYS)
    if (
        isinstance(window, bool)
        or not isinstance(window, int)
        or not KMS_MIN_WINDOW_DAYS <= window <= KMS_MAX_WINDOW_DAYS
    ):
        raise RuntimeError(
            "remove_non_org_cloudtrail metadata.kms_deletion_window_days must be "
            f"an integer from {KMS_MIN_WINDOW_DAYS} to {KMS_MAX_WINDOW_DAYS}"
        )
    return (set(trails) if trails is not None else None), flags, window


def _outcome(
    action: str, name: str | None, reason: str | None = None
) -> dict[str, object]:
    """Build a linked-resource outcome record."""
    return {"action": action, "name": name, "reason": reason}


def _snapshot_trails(session) -> list[dict[str, object]]:
    """Return every trail visible in the account across all CloudTrail regions.

    Regions the account has not opted in to are skipped.

    Raises:
        RuntimeError: If any other region cannot be checked, since shared
            resources cannot then be proven unused.
    """
    from botocore.exceptions import BotoCoreError, ClientError

    # Create clients up front (sessions are not thread-safe); the API calls
    # themselves are independent, so run them concurrently.
    from botocore.config import Config

    # Only ask regions the account has enabled, using the same account
    # ``list_regions`` statuses Anvil uses to resolve ``regions: [all]``; calls
    # to disabled opt-in regions are slow to fail. Fall back to every CloudTrail
    # region if the enabled list cannot be read.
    regions = session.get_available_regions("cloudtrail")
    try:
        enabled = {
            region["RegionName"]
            for page in session.client("account")
            .get_paginator("list_regions")
            .paginate(RegionOptStatusContains=list(ENABLED_REGION_STATUSES))
            for region in page.get("Regions", [])
        }
        regions = [name for name in regions if name in enabled]
    except (ClientError, BotoCoreError) as error:
        __LOGGER__.warning(f"Could not read enabled regions, checking all: {error}")

    config = Config(connect_timeout=5, read_timeout=20, retries={"max_attempts": 2})
    clients = {
        region_name: session.client(
            "cloudtrail", region_name=region_name, config=config
        )
        for region_name in regions
    }

    def list_region(item: tuple[str, Any]) -> list[dict[str, object]]:
        region_name, client = item
        try:
            return client.describe_trails(includeShadowTrails=True).get("trailList", [])
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code in DISABLED_REGION_CODES:
                return []
            raise RuntimeError(
                f"cannot list trails in {region_name}: {code}"
            ) from error
        except BotoCoreError as error:
            raise RuntimeError(
                f"cannot list trails in {region_name}: {error}"
            ) from error

    trails: dict[str, dict[str, object]] = {}
    with ThreadPoolExecutor(max_workers=SNAPSHOT_WORKERS) as pool:
        for region_trails in pool.map(list_region, clients.items()):
            for trail in region_trails:
                key = str(trail.get("TrailARN", trail.get("Name", "")))
                trails.setdefault(key, trail)
    return list(trails.values())


def _account_snapshot(session, account_id: str) -> list[dict[str, object]]:
    """Return the account's all-region trail snapshot, taken once per process.

    Without this every region's task repeats the full all-region listing. Only
    threads for the same account wait on each other, and a failure is cached
    so the account's other regions fail fast.
    """
    with _SNAPSHOT_GUARD:
        lock = _SNAPSHOT_LOCKS.setdefault(account_id, threading.Lock())
    with lock:
        if account_id not in _SNAPSHOTS:
            try:
                _SNAPSHOTS[account_id] = _snapshot_trails(session)
            except RuntimeError as error:
                _SNAPSHOTS[account_id] = error
        cached = _SNAPSHOTS[account_id]
    if isinstance(cached, RuntimeError):
        raise cached
    return cached


def _bucket_sharing_note(*, s3, bucket: str, account_id: str) -> str | None:
    """Return a warning when the bucket policy shows other accounts use the bucket.

    Trails in other accounts or an organization trail cannot be seen from this
    account, so the bucket policy is inspected: any other 12-digit account ID,
    or an organization (``AWSLogs/o-...``) path, means it is a shared log
    bucket. This is informational only and does not block deletion.
    """
    from botocore.exceptions import ClientError

    try:
        policy = s3.get_bucket_policy(Bucket=bucket)["Policy"]
    except ClientError:
        return None

    other_accounts = set(re.findall(r"(?<!\d)\d{12}(?!\d)", policy)) - {account_id}
    if other_accounts:
        return (
            "shared bucket: policy references other account(s) "
            f"({', '.join(sorted(other_accounts))}); their trails will stop delivering"
        )
    if re.search(r"/AWSLogs/o-[a-z0-9]+/", policy):
        return "shared bucket: policy references an organization trail"
    return None


def _delete_s3_bucket(
    *, session, bucket: str, account_id: str, dry_run: bool
) -> dict[str, object]:
    """Empty (all versions and delete markers) and delete a bucket owned by the account."""
    from botocore.exceptions import ClientError

    s3 = session.client("s3")
    try:
        s3.head_bucket(Bucket=bucket, ExpectedBucketOwner=account_id)
    except ClientError as error:
        code = str(error.response["Error"]["Code"])
        if code in ("404", "NoSuchBucket"):
            return _outcome("already_gone", bucket)
        if code in ("403", "301", "400"):
            return _outcome(
                "skipped",
                bucket,
                "bucket is not owned by this account or is not accessible",
            )
        raise
    note = _bucket_sharing_note(s3=s3, bucket=bucket, account_id=account_id)
    if dry_run:
        return _outcome("planned", bucket, note)

    paginator = s3.get_paginator("list_object_versions")
    for page in paginator.paginate(Bucket=bucket):
        objects = [
            {"Key": item["Key"], "VersionId": item["VersionId"]}
            for item in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]
        ]
        for start in range(0, len(objects), S3_DELETE_BATCH):
            result = s3.delete_objects(
                Bucket=bucket,
                Delete={
                    "Objects": objects[start : start + S3_DELETE_BATCH],
                    "Quiet": True,
                },
            )
            if result.get("Errors"):
                first = result["Errors"][0]
                raise RuntimeError(
                    f"could not empty bucket (e.g. {first.get('Key')}: {first.get('Code')})"
                )
    s3.delete_bucket(Bucket=bucket)
    return _outcome("deleted", bucket, note)


def _delete_kms_key(
    *, session, key_arn: str, account_id: str, dry_run: bool, window_days: int
) -> dict[str, object]:
    """Schedule deletion of a customer-managed KMS key owned by the account.

    KMS never deletes a key immediately: the key is disabled and removed after
    ``window_days``, and ``cancel_key_deletion`` can restore it until then.
    """
    from botocore.exceptions import ClientError

    parts = key_arn.split(":")
    if len(parts) < 6 or not parts[5].startswith("key/") or parts[4] != account_id:
        return _outcome(
            "skipped", key_arn, "key is not a KMS key ARN owned by this account"
        )
    kms = session.client("kms", region_name=parts[3])
    try:
        key = kms.describe_key(KeyId=key_arn)["KeyMetadata"]
    except ClientError as error:
        if error.response["Error"]["Code"] == "NotFoundException":
            return _outcome("already_gone", key_arn)
        raise
    if key.get("KeyManager") != "CUSTOMER":
        return _outcome("skipped", key_arn, "AWS-managed key cannot be deleted")
    if key.get("KeyState") in ("PendingDeletion", "PendingReplicaDeletion"):
        return _outcome("already_gone", key_arn, "already scheduled for deletion")
    if dry_run:
        return _outcome(
            "planned", key_arn, f"deletion scheduled after {window_days} days"
        )
    kms.schedule_key_deletion(KeyId=key_arn, PendingWindowInDays=window_days)
    return _outcome("deleted", key_arn, f"scheduled for deletion in {window_days} days")


def _delete_sns_topic(
    *, session, topic_arn: str, account_id: str, dry_run: bool
) -> dict[str, object]:
    """Delete an SNS topic owned by the account."""
    parts = topic_arn.split(":")
    if len(parts) < 6 or parts[4] != account_id:
        return _outcome("skipped", topic_arn, "topic is not owned by this account")
    if dry_run:
        return _outcome("planned", topic_arn)
    session.client("sns", region_name=parts[3]).delete_topic(TopicArn=topic_arn)
    return _outcome("deleted", topic_arn)


def _delete_log_group(
    *, session, group_arn: str, account_id: str, dry_run: bool
) -> dict[str, object]:
    """Delete a CloudWatch Logs log group owned by the account."""
    from botocore.exceptions import ClientError

    parts = group_arn.split(":")
    if len(parts) < 7 or parts[4] != account_id:
        return _outcome("skipped", group_arn, "log group is not owned by this account")
    name = parts[6]
    if dry_run:
        return _outcome("planned", name)
    try:
        session.client("logs", region_name=parts[3]).delete_log_group(logGroupName=name)
    except ClientError as error:
        if error.response["Error"]["Code"] == "ResourceNotFoundException":
            return _outcome("already_gone", name)
        raise
    return _outcome("deleted", name)


def _trusts_only_cloudtrail(document: dict[str, object]) -> bool:
    """Return whether every statement of a trust policy allows only CloudTrail."""
    raw_statements = document.get("Statement", [])
    statements = (
        [raw_statements] if isinstance(raw_statements, dict) else raw_statements
    )
    if not isinstance(statements, list) or not statements:
        return False
    for statement in statements:
        if not isinstance(statement, dict):
            return False
        principal = statement.get("Principal", {})
        services = principal.get("Service") if isinstance(principal, dict) else None
        services = [services] if isinstance(services, str) else services
        if statement.get("Effect") != "Allow" or services != [CLOUDTRAIL_PRINCIPAL]:
            return False
    return True


def _delete_iam_role(
    *, session, role_arn: str, account_id: str, dry_run: bool
) -> dict[str, object]:
    """Delete a CloudTrail-to-CloudWatch role, but only if it trusts just CloudTrail."""
    from botocore.exceptions import ClientError

    parts = role_arn.split(":")
    if len(parts) < 6 or parts[4] != account_id or "role/" not in parts[5]:
        return _outcome("skipped", role_arn, "role is not owned by this account")
    name = parts[5].split("/")[-1]
    iam = session.client("iam")
    try:
        role = iam.get_role(RoleName=name)["Role"]
    except ClientError as error:
        if error.response["Error"]["Code"] == "NoSuchEntity":
            return _outcome("already_gone", name)
        raise
    if not _trusts_only_cloudtrail(role.get("AssumeRolePolicyDocument", {})):
        return _outcome(
            "skipped", name, "role trust policy allows more than CloudTrail"
        )
    if dry_run:
        return _outcome("planned", name)

    for page in iam.get_paginator("list_attached_role_policies").paginate(
        RoleName=name
    ):
        for policy in page.get("AttachedPolicies", []):
            iam.detach_role_policy(RoleName=name, PolicyArn=policy["PolicyArn"])
    for page in iam.get_paginator("list_role_policies").paginate(RoleName=name):
        for policy_name in page.get("PolicyNames", []):
            iam.delete_role_policy(RoleName=name, PolicyName=policy_name)
    iam.delete_role(RoleName=name)
    return _outcome("deleted", name)


def _cleanup_linked_resources(
    *,
    trail: dict[str, object],
    flags: dict[str, bool],
    blockers,
    session,
    account_id: str,
    dry_run: bool,
    errors: list[str],
    kms_window_days: int,
) -> dict[str, dict[str, object]]:
    """Delete the trail's linked resources that were requested and are unshared.

    Args:
        trail: The ``describe_trails`` record for the deleted trail.
        flags: Resolved ``delete_*`` flags.
        blockers: Callable ``(trail_key, value) -> list[str]`` naming trails
            that keep using a resource and are not being deleted.
        session: Boto3 session.
        account_id: Execution account ID.
        dry_run: Plan only when true.
        errors: List that failed-operation messages are appended to.
        kms_window_days: Waiting period for scheduled KMS key deletion.

    Returns:
        Outcome record per linked resource type.
    """
    from botocore.exceptions import ClientError

    # (flag, result key, trail key holding the resource, deleter, deleter argument)
    plan: tuple[tuple[str, str, str, Callable[..., dict[str, object]], str], ...] = (
        ("delete_s3_bucket", "s3_bucket", "S3BucketName", _delete_s3_bucket, "bucket"),
        (
            "delete_sns_topic",
            "sns_topic",
            "SnsTopicARN",
            _delete_sns_topic,
            "topic_arn",
        ),
        (
            "delete_log_group",
            "log_group",
            "CloudWatchLogsLogGroupArn",
            _delete_log_group,
            "group_arn",
        ),
        (
            "delete_iam_role",
            "iam_role",
            "CloudWatchLogsRoleArn",
            _delete_iam_role,
            "role_arn",
        ),
        (
            "delete_kms_key",
            "kms_key",
            "KmsKeyId",
            functools.partial(_delete_kms_key, window_days=kms_window_days),
            "key_arn",
        ),
    )
    outcomes: dict[str, dict[str, object]] = {}
    for flag, result_key, trail_key, deleter, argument in plan:
        value = trail.get(trail_key)
        if not value:
            continue
        if not flags[flag]:
            outcomes[result_key] = _outcome(
                "left_in_place", str(value), f"{flag} not enabled"
            )
            continue
        used_by = blockers(trail_key, value)
        if used_by:
            outcomes[result_key] = _outcome(
                "skipped",
                str(value),
                f"still used by trail(s): {', '.join(sorted(used_by))}",
            )
            continue
        # Deleters name their resource argument differently, so call them by keyword.
        deleter_kwargs: dict[str, Any] = {
            argument: value,
            "session": session,
            "account_id": account_id,
            "dry_run": dry_run,
        }
        try:
            outcomes[result_key] = deleter(**deleter_kwargs)
        except (ClientError, RuntimeError) as error:
            code = (
                error.response["Error"]["Code"]
                if isinstance(error, ClientError)
                else str(error)
            )
            outcomes[result_key] = _outcome("failed", str(value), code)
            errors.append(f"{result_key} {value} (trail {trail['Name']}): {code}")
    return outcomes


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
    """Delete non-organization CloudTrail trails and optionally their linked resources.

    This is a region-scoped AWS task and the destructive counterpart of
    ``list_non_org_cloudtrail``. It discovers trails the same way
    (``describe_trails`` with ``includeShadowTrails=False``, home region only)
    and never touches organization trails, whatever the selector says. Deleted
    trails cannot be restored.

    Exactly one selector is required so a missing config can never delete
    everything: ``trails`` deletes only the named non-org trails (exact names),
    ``all_non_org_trails: true`` deletes every non-org trail. A name that is an
    organization trail, or is homed in another region, is reported under
    ``trails_not_matched`` rather than failing.

    Linked resources are left alone unless requested, each behind its own
    boolean: ``delete_s3_bucket`` (emptied, including all versions, then
    deleted), ``delete_sns_topic``, ``delete_log_group``, ``delete_iam_role``
    (the CloudTrail-to-CloudWatch role, only if its trust policy allows
    nothing but CloudTrail), and ``delete_kms_key`` (customer-managed keys
    only; KMS cannot delete immediately, so deletion is scheduled after
    ``kms_deletion_window_days``, 7 to 30 and default 7, and can be cancelled
    until then). ``delete_linked_resources: true`` turns all five on; an
    explicit flag overrides it. A resource is skipped, with the reason
    recorded, if it belongs to another account (it cannot be deleted from this
    account's session) or if any trail in the account's enabled regions that
    is not itself being deleted still references it (organization trails
    included). A bucket whose policy names other accounts or an organization is
    still deleted, but the outcome carries a ``shared bucket`` warning because
    trails elsewhere will stop delivering. Other services using the same
    topic, bucket, role, or key cannot be detected, so review a dry run first.
    Object Lock or retention that blocks emptying a bucket fails that bucket
    only.

    Ordering makes failures recoverable: for each trail, requested linked
    resources are deleted first and the trail last. If any linked-resource
    deletion fails (or the account-wide usage check cannot run), that trail is
    kept and listed under ``trails_kept``, so the task fails and
    ``anvil results --status failed --results-file <file> --rerun`` re-finds
    the trail and retries the cleanup. Resources already deleted are reported
    as ``already_gone``, so reruns are idempotent. Resources skipped by the
    safety guards do not block deleting the trail.

    Individual failures do not stop the run; the task finishes the remaining
    work and then fails with the partial result attached.

    Args:
        provider: Provider name for the current execution target.
        execution_target_id: Target AWS account ID.
        execution_target_name: Friendly name for the target account.
        execution_target_type: Provider target type.
        region: Region whose home trails are processed.
        session: Boto3 session scoped to the current region.
        dry_run: When true, plan deletions without calling mutating APIs.
        metadata: Task metadata from YAML. Requires exactly one of ``trails``
            (non-empty list of trail names) or ``all_non_org_trails`` (``true``).
            Optional booleans: ``delete_linked_resources``, ``delete_s3_bucket``,
            ``delete_sns_topic``, ``delete_log_group``, ``delete_iam_role``,
            ``delete_kms_key``. Optional integer ``kms_deletion_window_days``
            (7 to 30, default 7).
        dependency_data: Runtime dependency inputs. This task requires none.
        actions: Action recorder provided by the engine.

    Returns:
        A payload with ``planned``, ``trail_count``, ``trails_deleted`` (each
        with its ``linked_resources`` outcomes; planned when dry-run),
        ``trails_kept`` (trails not deleted because cleanup failed, with the
        reason), ``trails_not_matched``, and ``errors``.

    Raises:
        RuntimeError: If the metadata is missing or invalid.
        TaskExecutionError: If any trail or linked-resource deletion failed.
    """
    from botocore.exceptions import ClientError

    selected_names, flags, kms_window_days = _parse_metadata(metadata)
    cleanup_requested = any(flags.values())

    client = session.client("cloudtrail", region_name=region)
    response = client.describe_trails(includeShadowTrails=False)

    candidates = [
        trail
        for trail in response.get("trailList", [])
        if not trail.get("IsOrganizationTrail")
        and trail.get("HomeRegion", region) == region
        and (selected_names is None or trail.get("Name") in selected_names)
    ]

    def being_deleted(trail: dict[str, object]) -> bool:
        return not trail.get("IsOrganizationTrail") and (
            selected_names is None or trail.get("Name") in selected_names
        )

    snapshot: list[dict[str, object]] | None = None
    snapshot_error: str | None = None
    if cleanup_requested and candidates:
        try:
            snapshot = _account_snapshot(session, execution_target_id)
        except RuntimeError as error:
            snapshot_error = f"linked-resource cleanup skipped: {error}"

    def blockers(trail_key: str, value: object) -> list[str]:
        return [
            str(other.get("Name"))
            for other in snapshot or []
            if other.get(trail_key) == value and not being_deleted(other)
        ]

    deleted: list[dict[str, object]] = []
    kept: list[dict[str, object]] = []
    errors: list[str] = []
    if snapshot_error:
        errors.append(snapshot_error)
    for trail in candidates:
        name = trail["Name"]
        arn = trail.get("TrailARN", name)
        entry: dict[str, object] = {
            "trail_name": name,
            "trail_arn": trail.get("TrailARN"),
            "home_region": trail.get("HomeRegion", region),
            "is_multi_region": bool(trail.get("IsMultiRegionTrail")),
        }
        # Linked resources go first and the trail last. The trail is the only
        # record of which bucket/topic/role belong to it, so it is kept (and a
        # rerun can find it again) unless every requested cleanup succeeded.
        if cleanup_requested:
            if snapshot is None:
                kept.append({**entry, "reason": snapshot_error})
                continue
            error_count = len(errors)
            entry["linked_resources"] = _cleanup_linked_resources(
                trail=trail,
                flags=flags,
                blockers=blockers,
                session=session,
                account_id=execution_target_id,
                dry_run=dry_run,
                errors=errors,
                kms_window_days=kms_window_days,
            )
            if len(errors) > error_count:
                kept.append(
                    {
                        **entry,
                        "reason": "linked resource cleanup failed; trail kept for rerun",
                    }
                )
                continue

        if dry_run:
            __LOGGER__.info(
                f"(dry-run) Would delete trail '{name}' in account "
                f"{execution_target_name} ({execution_target_id}), region={region}"
            )
        else:
            try:
                client.delete_trail(Name=arn)
            except ClientError as error:
                code = error.response["Error"]["Code"]
                errors.append(f"delete_trail {name}: {code}")
                continue
            __LOGGER__.info(
                f"Deleted trail '{name}' in account "
                f"{execution_target_name} ({execution_target_id}), region={region}"
            )
        deleted.append(entry)

    found_names = {trail["Name"] for trail in candidates}
    not_matched = sorted(selected_names - found_names) if selected_names else []

    linked_count = 0
    for entry in deleted:
        linked = entry.get("linked_resources")
        if isinstance(linked, dict):
            linked_count += sum(
                1
                for outcome in linked.values()
                if outcome["action"] in ("planned", "deleted")
            )
    summary = (
        f"{len(deleted)} non-organization CloudTrail trail(s) and {linked_count} "
        f"linked resource(s) in account {execution_target_id} region {region}"
    )
    actions.record(
        f"(dry-run) Would delete {summary}" if dry_run else f"Deleted {summary}"
    )

    result = {
        "planned": dry_run,
        "trail_count": len(deleted),
        "trails_deleted": deleted,
        "trails_kept": kept,
        "trails_not_matched": not_matched,
        "errors": errors,
    }
    if errors:
        raise TaskExecutionError(
            f"{len(errors)} CloudTrail deletions failed in {region}",
            partial_result=result,
        )
    return result
