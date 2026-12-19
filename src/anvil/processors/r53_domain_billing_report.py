"""Build a Route 53 domain billing and expiry report across every organization."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from anvil.processors._report_common import (
    collect_task_results,
    dicts,
    int_option,
    render_report,
    text,
    title_from,
    write_report,
)

if TYPE_CHECKING:
    from anvil.processor_loader import ProcessorRunContext

__LOGGER__ = logging.getLogger(__name__)

DEFAULT_TITLE = "Route 53 Domain Billing Audit"
DEFAULT_REPORT = "r53-domain-billing.html"
DEFAULT_EXPIRING_DAYS = 90
TASK = "list_route53_domain"

COLUMNS = [
    {"key": "org", "label": "Org"},
    {"key": "account", "label": "Account"},
    {"key": "account_id", "label": "Account ID"},
    {"key": "domain", "label": "Domain"},
    {"key": "auto_renew", "label": "Auto-renew"},
    {"key": "expiry", "label": "Expires"},
    {"key": "days_to_expiry", "label": "Days left", "kind": "num"},
    {"key": "last_bill_date", "label": "Last billed"},
    {"key": "cost", "label": "Latest price (USD)", "kind": "num"},
]


def run(
    *, context: ProcessorRunContext, output: str | None, metadata: dict[str, object]
) -> dict[str, object]:
    """Write ``r53-domain-billing.html`` and ``r53-domain-billing.json``.

    One row per registered Route 53 domain across every organization and
    account in the run, with its latest billed price, auto-renew setting and
    days until expiry. Filters show domains without auto-renew and domains
    expiring within the warning window.

    Metadata:
        title: Optional report title. Defaults to ``Route 53 Domain Billing Audit``.
        expiring_days: Warning window in days. Default 90.

    Args:
        context: Completed run context provided by the Anvil processor runner.
        output: Optional HTML path. Defaults to
            ``reports/r53-domain-billing.html`` under the run directory.
        metadata: Processor metadata with the optional settings above.

    Returns:
        A payload with the written paths and summary counts.

    Raises:
        RuntimeError: If no ``list_route53_domain`` results are present or
            ``expiring_days`` is invalid.
    """
    title = title_from(metadata, DEFAULT_TITLE)
    window = int_option(metadata, "expiring_days", DEFAULT_EXPIRING_DAYS)
    results, errors = collect_task_results(context.target_results, [TASK])
    if not results and not errors:
        raise RuntimeError(
            "r53_domain_billing_report requires 'list_route53_domain' task results in the run"
        )

    now = datetime.now(UTC)
    rows = build_rows(results, window=window, now=now)
    summary = summarize(rows)
    cards = [
        {"label": "Domains", "agg": "count"},
        {"label": "Accounts with domains", "agg": "distinct", "key": "account_id"},
        {"label": "Latest billed (USD)", "agg": "sum", "key": "cost", "decimals": 2},
        {
            "label": "Auto-renew off",
            "agg": "true",
            "key": "f_no_renew",
            "tone": "warn",
            "filter": "f_no_renew",
        },
        {
            "label": f"Expiring ≤ {window} days",
            "agg": "true",
            "key": "f_expiring",
            "tone": "bad",
            "filter": "f_expiring",
        },
    ]
    page = render_report(
        title=title,
        subtitle="Registered Route 53 domains with their latest billed price and expiry.",
        generated_at=now.isoformat(),
        cards=cards,
        columns=COLUMNS,
        rows=rows,
        filters=[
            {"key": "f_no_renew", "label": "Auto-renew off"},
            {"key": "f_expiring", "label": f"Expiring ≤ {window} days"},
        ],
        facets=[{"key": "org", "label": "Organization"}],
        charts=[
            {
                "title": "Latest billed by organization (USD)",
                "group": "org",
                "value": "cost",
            },
            {"title": "Domains by account", "group": "account", "limit": 12},
        ],
        errors=errors,
    )
    path = write_report(
        run_dir=context.run_dir,
        output=output,
        default_name=DEFAULT_REPORT,
        page=page,
        payload={
            "generated_at": now.isoformat(),
            "title": title,
            "expiring_days": window,
            "summary": summary,
            "rows": rows,
            "collection_errors": errors,
        },
    )
    __LOGGER__.info(f"Wrote Route 53 domain report for {len(rows)} domain(s) to {path}")
    return {
        "report": str(path),
        "domain_count": len(rows),
        "summary": summary,
        "collection_error_count": len(errors),
    }


def build_rows(
    results: list[dict[str, Any]], *, window: int, now: datetime
) -> list[dict[str, Any]]:
    """Return one row per domain, soonest-expiring first."""
    rows: list[dict[str, Any]] = []
    for result in results:
        for domain in dicts(result["result"].get("domains")):
            days = _days_until(text(domain.get("expiry")), now)
            auto_renew = bool(domain.get("auto_renew"))
            expiring = days is not None and days <= window
            rows.append(
                {
                    "org": result["org"],
                    "account": result["account"],
                    "account_id": result["account_id"],
                    "domain": text(domain.get("domain_name")),
                    "auto_renew": "Yes" if auto_renew else "No",
                    "expiry": text(domain.get("expiry"))[:10],
                    "days_to_expiry": days,
                    "last_bill_date": text(domain.get("last_bill_date"))[:10],
                    "cost": round(float(domain.get("cost") or 0.0), 2),
                    "f_no_renew": not auto_renew,
                    "f_expiring": expiring,
                    "flagged": expiring and not auto_renew,
                }
            )
    rows.sort(
        key=lambda row: (
            row["days_to_expiry"] is None,
            row["days_to_expiry"] if row["days_to_expiry"] is not None else 0,
            row["domain"],
        )
    )
    return rows


def _days_until(expiry: str, now: datetime) -> int | None:
    """Return whole days from ``now`` to an ISO expiry, or ``None`` if unknown."""
    if not expiry:
        return None
    try:
        when = datetime.fromisoformat(expiry)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return (when - now).days


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Return headline counts for the report cards."""
    return {
        "domains": len(rows),
        "accounts": len({(row["org"], row["account_id"]) for row in rows}),
        "total_cost": round(sum(row["cost"] for row in rows), 2),
        "no_auto_renew": sum(row["f_no_renew"] for row in rows),
        "expiring": sum(row["f_expiring"] for row in rows),
    }
