"""Read per-account S3 storage totals from S3 Storage Lens CSV exports."""

from __future__ import annotations

import csv
import json
import logging
from collections import Counter
from contextlib import closing, nullcontext
from datetime import date
from itertools import chain
from typing import TYPE_CHECKING

from anvil.actions import ActionRecorder

if TYPE_CHECKING:
    from boto3 import Session
    from botocore.client import BaseClient

__LOGGER__ = logging.getLogger(__name__)

# The exports bucket is shared by several organizations, so the work belongs to
# the one configured target that can reach it, not to every account beneath it.
TASK_SCOPE = "configured_target"
DEFAULT_ROLE_NAME = "OrganizationAccountAccessRole"
BYTES_PER_TB = 1024**4


def _bucket_session(
    session: Session, *, account_id: str, current_account_id: str, role_name: str
) -> Session:
    """Return a session that can read the exports bucket, assuming a role if needed."""
    import boto3

    if account_id == current_account_id:
        return session
    sts = session.client("sts")
    credentials = sts.assume_role(
        RoleArn=f"arn:{sts.meta.partition}:iam::{account_id}:role/{role_name}",
        RoleSessionName="AnvilStorageLens",
    )["Credentials"]
    return boto3.Session(
        aws_access_key_id=credentials["AccessKeyId"],
        aws_secret_access_key=credentials["SecretAccessKey"],
        aws_session_token=credentials["SessionToken"],
    )


def _latest_export(
    s3: BaseClient, bucket: str, prefix: str
) -> tuple[str, list[str], list[str] | None] | None:
    """Return the latest export date, its CSV files, and any manifest CSV schema."""
    exports: dict[str, list[str]] = {}
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=prefix
    ):
        for item in page.get("Contents", []):
            key = item["Key"]
            if not key.endswith((".csv", "/manifest.json")):
                continue
            for part in key.split("/"):
                if not part.startswith("dt="):
                    continue
                try:
                    day = date.fromisoformat(part[3:]).isoformat()
                except ValueError:
                    continue
                exports.setdefault(day, []).append(key)
                break
    if not exports:
        return None
    day = max(exports)
    keys = sorted(set(exports[day]))
    manifests = [key for key in keys if key.endswith("/manifest.json")]
    report_directories = {
        key.rpartition("/")[0] for key in keys if key.endswith(".csv")
    }
    if len(manifests) > 1 or len(report_directories) > 1:
        raise ValueError(
            "Prefix must identify a single Storage Lens dashboard and report version"
        )
    if not manifests:
        return day, keys, None
    with closing(s3.get_object(Bucket=bucket, Key=manifests[0])["Body"]) as body:
        manifest = json.load(body)
    if manifest.get("reportFormat") != "CSV":
        raise ValueError("The Storage Lens manifest must describe a CSV export")
    report_keys = sorted({item["key"] for item in manifest["reportFiles"]})
    schema = manifest["reportSchema"].split(",")
    if not report_keys or any(not key.endswith(".csv") for key in report_keys):
        raise ValueError("The Storage Lens manifest must contain CSV report files")
    return day, report_keys, schema


def _account_storage_bytes(
    s3: BaseClient, bucket: str, key: str, schema: list[str] | None
) -> Counter[str]:
    """Sum account-level StorageBytes without counting bucket and prefix rollups."""
    totals: Counter[str] = Counter()
    with closing(s3.get_object(Bucket=bucket, Key=key)["Body"]) as body:
        lines = (line.decode("utf-8-sig") for line in body.iter_lines(keepends=True))
        first_line = next(lines, "")
        if not first_line:
            return totals
        first_row = next(csv.reader([first_line]))
        if {"aws_account_number", "metric_name", "metric_value"}.issubset(first_row):
            reader = csv.DictReader(chain([first_line], lines))
        elif schema is not None:
            reader = csv.DictReader(chain([first_line], lines), fieldnames=schema)
        else:
            raise ValueError(f"Storage Lens CSV is missing the expected columns: {key}")
        for row in reader:
            if (
                row.get("metric_name") != "StorageBytes"
                or row.get("record_type", "ACCOUNT") != "ACCOUNT"
            ):
                continue
            account_id = (row.get("aws_account_number") or "").replace(",", "").strip()
            value = (row.get("metric_value") or "0").replace(",", "").strip()
            if account_id:
                totals[account_id] += int(value)
    return totals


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
    """Total S3 storage per account from each organization's Storage Lens export.

    Read-only; ``dry_run`` is not consulted because nothing is mutated.
    Configured-target scoped: one invocation reads the exports for every listed
    organization from the shared exports bucket. ``region`` selects the S3
    endpoint only. When the bucket lives in another account the task assumes
    ``role_name`` there from the target's session.

    For each organization, read the newest daily CSV export under its prefix
    and sum account-level ``StorageBytes`` across all files for that day.

    Args:
        provider: Provider name for the current execution target.
        execution_target_id: Account ID of the configured target.
        execution_target_name: Friendly account name.
        execution_target_type: Provider target type.
        region: Region used for the S3 client.
        session: Boto3 session for the configured target.
        dry_run: Ignored; the task is read-only.
        metadata: Required ``bucket`` (str), ``bucket_account_id`` (str) and
            ``orgs`` (list of ``{org, prefix}`` mappings, one dashboard and report
            version per prefix). Optional
            ``role_name`` (str, default ``OrganizationAccountAccessRole``).
        dependency_data: Ignored.
        actions: Action recorder provided by the engine.

    Returns:
        A payload with ``orgs`` (each with ``org``, ``prefix``, ``export_keys``,
        ``export_date``, ``total_tb`` and ``accounts`` of ``account_id``,
        ``storage_bytes``, ``storage_tb``) and ``errors``.

    Raises:
        RuntimeError: If required metadata is missing or malformed.
    """
    from botocore.exceptions import BotoCoreError, ClientError

    bucket = metadata.get("bucket")
    bucket_account_id = metadata.get("bucket_account_id")
    orgs = metadata.get("orgs")
    role_name = metadata.get("role_name", DEFAULT_ROLE_NAME)
    if not isinstance(bucket, str) or not bucket:
        raise RuntimeError("list_storage_lens_usage requires metadata.bucket (str)")
    if not isinstance(bucket_account_id, str) or not bucket_account_id:
        raise RuntimeError(
            "list_storage_lens_usage requires metadata.bucket_account_id (str)"
        )
    if not isinstance(role_name, str) or not role_name:
        raise RuntimeError(
            "list_storage_lens_usage metadata.role_name must be a string"
        )
    if (
        not isinstance(orgs, list)
        or not orgs
        or not all(
            isinstance(item, dict)
            and isinstance(item.get("org"), str)
            and isinstance(item.get("prefix"), str)
            for item in orgs
        )
    ):
        raise RuntimeError(
            "list_storage_lens_usage requires metadata.orgs as a non-empty list of "
            "{org, prefix} mappings"
        )

    bucket_session = _bucket_session(
        session,
        account_id=bucket_account_id,
        current_account_id=execution_target_id,
        role_name=role_name,
    )
    s3 = bucket_session.client("s3", region_name=region)

    results: list[dict[str, object]] = []
    errors: list[dict[str, str]] = []
    with nullcontext() if bucket_session is session else closing(s3):
        for item in orgs:
            org, prefix = item["org"], item["prefix"]
            try:
                latest = _latest_export(s3, bucket, prefix)
                if latest is None:
                    __LOGGER__.warning(f"No Storage Lens CSV export under {prefix}")
                    errors.append(
                        {
                            "service": org,
                            "error": f"No Storage Lens CSV export under {prefix}",
                        }
                    )
                    continue
                export_date, keys, schema = latest
                totals: Counter[str] = Counter()
                for key in keys:
                    totals.update(_account_storage_bytes(s3, bucket, key, schema))
            except (
                BotoCoreError,
                ClientError,
                ValueError,
                KeyError,
                TypeError,
                csv.Error,
            ) as error:
                __LOGGER__.error(f"Storage Lens export for {org} failed: {error}")
                errors.append(
                    {"service": org, "error": f"{type(error).__name__}: {error}"}
                )
                continue
            accounts = [
                {
                    "account_id": account_id,
                    "storage_bytes": amount,
                    "storage_tb": round(amount / BYTES_PER_TB, 2),
                }
                for account_id, amount in sorted(totals.items())
            ]
            results.append(
                {
                    "org": org,
                    "prefix": prefix,
                    "export_keys": keys,
                    "export_date": export_date,
                    "total_tb": round(sum(totals.values()) / BYTES_PER_TB, 2),
                    "accounts": accounts,
                }
            )
    actions.record(
        f"Read Storage Lens exports for {len(results)} of {len(orgs)} organization(s) "
        f"from s3://{bucket} ({len(errors)} error(s))"
    )
    return {"orgs": results, "errors": errors}
