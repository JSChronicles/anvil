"""List Route 53 registered domains with auto-renew, expiry and latest billed price."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from anvil.actions import ActionRecorder

if TYPE_CHECKING:
    from botocore.client import BaseClient

__LOGGER__ = logging.getLogger(__name__)

# Route 53 domain registration is a global service served from us-east-1.
GLOBAL_REGION = "us-east-1"
# One invocation per account: registered domains are account-wide, not regional.
TASK_SCOPE = "target"


def _billing_records(client: BaseClient) -> list[dict[str, Any]]:
    """Return every billing record, following ``NextPageMarker``.

    Args:
        client: ``route53domains`` client.

    Returns:
        All billing records the API returns.
    """
    records: list[dict[str, Any]] = []
    for page in client.get_paginator("view_billing").paginate():
        records.extend(page.get("BillingRecords", []))
    return records


def _domains(client: BaseClient) -> list[dict[str, Any]]:
    """Return every registered domain in the account.

    Args:
        client: ``route53domains`` client.

    Returns:
        One dict per domain, as returned by ``ListDomains``.
    """
    domains: list[dict[str, Any]] = []
    for page in client.get_paginator("list_domains").paginate():
        domains.extend(page.get("Domains", []))
    return domains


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
    """List Route 53 domains in one account and join each to its latest bill.

    Read-only; ``dry_run`` is not consulted because nothing is mutated. Target
    scoped, so it runs once per account. Route 53 domain registration is
    global, so the task ignores ``region`` and builds the ``route53domains``
    client explicitly in ``us-east-1``.

    The billing price is the ``Price`` of the most recent ``ViewBilling`` record
    for the domain, or ``0.0`` when the domain has no billing record.

    Args:
        provider: Provider name for the current execution target.
        execution_target_id: AWS account ID.
        execution_target_name: Friendly account name.
        execution_target_type: Provider target type.
        region: Unused; Route 53 domains is global.
        session: Boto3 session for the account.
        dry_run: Ignored; the task is read-only.
        metadata: Ignored; the task has no options.
        dependency_data: Ignored.
        actions: Action recorder provided by the engine.

    Returns:
        A payload with ``domain_count``, ``total_cost`` and ``domains`` (each
        with ``domain_name``, ``auto_renew``, ``transfer_lock``, ``expiry``,
        ``cost`` and ``last_bill_date``).
    """
    client = session.client("route53domains", region_name=GLOBAL_REGION)
    domains = _domains(client)
    __LOGGER__.debug(f"Account {execution_target_id} has {len(domains)} domain(s)")
    latest: dict[str, dict[str, Any]] = {}
    if domains:
        for record in _billing_records(client):
            name = record.get("DomainName")
            bill_date = record.get("BillDate")
            if (
                name
                and bill_date
                and (name not in latest or bill_date > latest[name]["BillDate"])
            ):
                latest[name] = record

    merged: list[dict[str, Any]] = []
    for domain in domains:
        record = latest.get(domain["DomainName"], {})
        expiry = domain.get("Expiry")
        bill_date = record.get("BillDate")
        merged.append(
            {
                "domain_name": domain["DomainName"],
                "auto_renew": bool(domain.get("AutoRenew", False)),
                "transfer_lock": bool(domain.get("TransferLock", False)),
                "expiry": expiry.isoformat() if expiry else None,
                "cost": round(float(record.get("Price", 0.0)), 2),
                "last_bill_date": bill_date.isoformat() if bill_date else None,
            }
        )
    total = round(sum(float(domain["cost"]) for domain in merged), 2)
    actions.record(
        f"Found {len(merged)} Route 53 domain(s) in account {execution_target_id}"
    )
    return {"domain_count": len(merged), "total_cost": total, "domains": merged}
