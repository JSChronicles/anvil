"""List CloudTrail trails that are not organization trails, with monthly cost."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime

from anvil.actions import ActionRecorder

__LOGGER__ = logging.getLogger(__name__)

CLOUDTRAIL_SERVICE = "AWS CloudTrail"
COST_EXPLORER_REGION = "us-east-1"


def _last_full_month(today: date | None = None) -> tuple[str, str, str]:
    """Return ``(start, end_exclusive, label)`` for the previous calendar month."""
    today = today or datetime.now(UTC).date()
    end = today.replace(day=1)
    start = (
        end.replace(year=end.year - 1, month=12)
        if end.month == 1
        else end.replace(month=end.month - 1)
    )
    return start.isoformat(), end.isoformat(), start.strftime("%Y-%m")


def _region_cloudtrail_cost(
    session, region: str, start: str, end: str
) -> dict[str, float]:
    """Fetch the account's CloudTrail cost in one region, by usage type.

    Returns:
        Mapping of usage type to unblended USD cost for the period.
    """
    client = session.client("ce", region_name=COST_EXPLORER_REGION)
    costs: dict[str, float] = {}
    kwargs = {
        "TimePeriod": {"Start": start, "End": end},
        "Granularity": "MONTHLY",
        "Metrics": ["UnblendedCost"],
        "Filter": {
            "And": [
                {"Dimensions": {"Key": "SERVICE", "Values": [CLOUDTRAIL_SERVICE]}},
                {"Dimensions": {"Key": "REGION", "Values": [region]}},
            ]
        },
        "GroupBy": [{"Type": "DIMENSION", "Key": "USAGE_TYPE"}],
    }
    while True:
        response = client.get_cost_and_usage(**kwargs)
        for period in response.get("ResultsByTime", []):
            for group in period.get("Groups", []):
                usage_type = group["Keys"][0]
                amount = float(group["Metrics"]["UnblendedCost"]["Amount"])
                costs[usage_type] = costs.get(usage_type, 0.0) + amount
        token = response.get("NextPageToken")
        if not token:
            return costs
        kwargs["NextPageToken"] = token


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
    """List non-organization CloudTrail trails homed in the current region, with cost.

    This is a read-only, region-scoped AWS task, so the YAML ``regions`` list
    decides exactly which regions are scanned. It calls CloudTrail
    ``describe_trails`` with ``includeShadowTrails=False`` so a multi-region
    trail is reported only from its home region, and it keeps trails whose
    ``IsOrganizationTrail`` flag is false. Run it against every account in an
    organization (not just the payer) to find account-local trails. The account
    ID and name for each result are already carried by the engine's execution
    target fields.

    After listing, only if trails were found, it makes one Cost Explorer call
    (``ce:GetCostAndUsage``) for the previous full calendar month's CloudTrail
    cost in this account and region, grouped by usage type. Cost Explorer
    cannot attribute cost to an individual trail, so the region's cost is split
    evenly across the non-org trails found and stored as
    ``estimated_monthly_cost_usd``. Treat it as an estimate: it is exact only
    for a region with one non-org trail and no other CloudTrail usage, and a
    multi-region trail's events are billed in the region where they occur, not
    its home region. If Cost Explorer fails (missing permission, or
    member-account access disabled), trails are still listed and the cost
    fields are ``None`` with ``cost_error`` set.

    Args:
        provider: Provider name for the current execution target.
        execution_target_id: Target AWS account ID.
        execution_target_name: Friendly name for the target account.
        execution_target_type: Provider target type.
        region: Current AWS region.
        session: Boto3 session scoped to the current region.
        dry_run: Whether execution is running in dry-run mode.
        metadata: Optional task metadata from YAML. ``include_cost`` (bool,
            default ``true``) controls whether Cost Explorer is queried.
        dependency_data: Ignored.
        actions: Action recorder provided by the engine.

    Returns:
        A payload with ``trail_count``, ``trails`` (each with ``trail_name``,
        ``trail_arn``, ``home_region``, ``is_multi_region``, and
        ``estimated_monthly_cost_usd``), ``cost_month``,
        ``region_monthly_cost_usd``, ``region_cost_by_usage_type``, and
        ``cost_error``.

    Raises:
        RuntimeError: If ``metadata.include_cost`` is not a boolean.
    """
    include_cost = metadata.get("include_cost", True)
    if not isinstance(include_cost, bool):
        raise RuntimeError(
            "list_non_org_cloudtrail metadata.include_cost must be a boolean"
        )

    client = session.client("cloudtrail")
    response = client.describe_trails(includeShadowTrails=False)

    trails: list[dict[str, object]] = []
    for trail in response.get("trailList", []):
        if trail.get("IsOrganizationTrail"):
            continue
        home_region = trail.get("HomeRegion", region)
        if home_region != region:
            continue
        trails.append(
            {
                "trail_name": trail.get("Name"),
                "trail_arn": trail.get("TrailARN"),
                "home_region": home_region,
                "is_multi_region": bool(trail.get("IsMultiRegionTrail")),
                "estimated_monthly_cost_usd": None,
            }
        )

    cost_month: str | None = None
    region_total: float | None = None
    by_usage_type: dict[str, float] | None = None
    cost_error: str | None = None

    if trails and include_cost:
        from botocore.exceptions import BotoCoreError, ClientError

        start, end, cost_month = _last_full_month()
        try:
            raw = _region_cloudtrail_cost(session, region, start, end)
        except (BotoCoreError, ClientError) as error:
            cost_error = f"Cost Explorer unavailable: {error}"
            __LOGGER__.warning(
                f"{cost_error} (account {execution_target_id}, region={region})"
            )
        else:
            by_usage_type = {usage: round(amount, 2) for usage, amount in raw.items()}
            region_total = round(sum(raw.values()), 2)
            per_trail = round(region_total / len(trails), 2)
            for trail in trails:
                trail["estimated_monthly_cost_usd"] = per_trail

    for trail in trails:
        cost = trail["estimated_monthly_cost_usd"]
        cost_text = (
            f", est. ${cost:.2f}/month ({cost_month})" if cost is not None else ""
        )
        __LOGGER__.info(
            f"Non-org trail '{trail['trail_name']}' in account "
            f"{execution_target_name} ({execution_target_id}), region={region}"
            f"{cost_text}"
        )
    cost_summary = (
        f"; CloudTrail cost in region for {cost_month}: ${region_total:.2f}"
        if region_total is not None
        else ""
    )
    actions.record(
        f"Found {len(trails)} non-organization CloudTrail trail(s) in account "
        f"{execution_target_id} region {region}{cost_summary}"
    )
    return {
        "trail_count": len(trails),
        "trails": trails,
        "cost_month": cost_month,
        "region_monthly_cost_usd": region_total,
        "region_cost_by_usage_type": by_usage_type,
        "cost_error": cost_error,
    }
