"""List CloudFront distributions, their origins, and the web ACL attached to each."""

from __future__ import annotations

import logging

from anvil.actions import ActionRecorder

from anvil.providers.aws.tasks._waf_common import (
    error_text,
    list_web_acls,
    safe_collect,
)

__LOGGER__ = logging.getLogger(__name__)

# CloudFront and CLOUDFRONT-scope WAF are global control planes served from us-east-1.
GLOBAL_REGION = "us-east-1"
# One invocation per account: distributions are account-wide, not regional.
TASK_SCOPE = "target"


def _distributions(cloudfront) -> list[dict[str, object]]:
    resources: list[dict[str, object]] = []
    for page in cloudfront.get_paginator("list_distributions").paginate():
        for item in (page.get("DistributionList") or {}).get("Items", []):
            aliases = (item.get("Aliases") or {}).get("Items", [])
            origins = [
                origin["DomainName"]
                for origin in (item.get("Origins") or {}).get("Items", [])
            ]
            resources.append(
                {
                    "service": "CloudFront",
                    "name": item["Id"],
                    "arn": item["ARN"],
                    "region": "global",
                    "hostnames": sorted({item["DomainName"], *aliases}),
                    "origins": sorted(set(origins)),
                    # WAFv2 ACLs are returned as ARNs; classic WAF as a bare ID.
                    "web_acl_arn": item.get("WebACLId", ""),
                    "errors": [],
                }
            )
    return resources


def _by_acl(cloudfront, acl_arn: str) -> list[str]:
    """Return IDs of distributions attached to a web ACL (manual Marker loop)."""
    ids: list[str] = []
    request: dict[str, object] = {"WebACLId": acl_arn}
    while True:
        listing = (
            cloudfront.list_distributions_by_web_acl_id(**request).get(
                "DistributionList"
            )
            or {}
        )
        ids.extend(item["Id"] for item in listing.get("Items", []))
        if not listing.get("IsTruncated"):
            return ids
        request["Marker"] = listing["NextMarker"]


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
    """List CloudFront distributions and the CLOUDFRONT-scope web ACL on each.

    Read-only; ``dry_run`` is not consulted because nothing is mutated. Target
    scoped, so it runs once per account. CloudFront and CLOUDFRONT-scope WAF are
    global, so the task ignores ``region`` and builds ``cloudfront`` and
    ``wafv2`` clients explicitly in ``us-east-1``.

    Each distribution carries its default domain, aliases (custom domains) and
    origin domain names, so the processor can show resources that sit behind a
    distribution that has a WAF. The ACL comes from the distribution's
    ``WebACLId`` and is cross-checked with ``ListDistributionsByWebACLId`` for
    every CLOUDFRONT-scope ACL. ``GetWebACLForResource`` is not used because it
    does not support CloudFront.

    Args:
        provider: Provider name for the current execution target.
        execution_target_id: AWS account ID.
        execution_target_name: Friendly account name.
        execution_target_type: Provider target type.
        region: Unused; CloudFront is global.
        session: Boto3 session for the account.
        dry_run: Ignored; the task is read-only.
        metadata: Ignored; the task has no options.
        dependency_data: Ignored.
        actions: Action recorder provided by the engine.

    Returns:
        A payload with ``resource_count``, ``resources`` (each with ``service``,
        ``name``, ``arn``, ``hostnames``, ``origins``, ``web_acl_arn`` and
        ``errors``), ``web_acls`` and ``errors``.
    """
    from botocore.exceptions import BotoCoreError, ClientError

    errors: list[dict[str, str]] = []
    cloudfront = session.client("cloudfront", region_name=GLOBAL_REGION)
    resources = safe_collect("CloudFront", errors, lambda: _distributions(cloudfront))

    acls: list[dict[str, str]] = []
    try:
        acls = list_web_acls(
            session.client("wafv2", region_name=GLOBAL_REGION), "CLOUDFRONT"
        )
        attached: dict[str, str] = {}
        for acl in acls:
            for distribution_id in _by_acl(cloudfront, acl["arn"]):
                attached[distribution_id] = acl["arn"]
        for resource in resources:
            if not resource["web_acl_arn"]:
                resource["web_acl_arn"] = attached.get(str(resource["name"]), "")
    except (BotoCoreError, ClientError) as error:
        errors.append({"service": "WAF CLOUDFRONT", "error": error_text(error)})

    actions.record(
        f"Found {len(resources)} CloudFront distribution(s) and {len(acls)} CLOUDFRONT web ACL(s) "
        f"in account {execution_target_id} ({len(errors)} error(s))"
    )
    return {
        "resource_count": len(resources),
        "resources": resources,
        "web_acls": acls,
        "errors": errors,
    }
