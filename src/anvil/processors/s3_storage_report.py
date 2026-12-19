"""Build an S3 storage report by organization and account from Storage Lens exports."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from anvil.processors._report_common import (
    collect_task_results,
    dicts,
    render_report,
    text,
    title_from,
    write_report,
)

if TYPE_CHECKING:
    from anvil.processor_loader import ProcessorRunContext

__LOGGER__ = logging.getLogger(__name__)

DEFAULT_TITLE = "S3 Storage Audit"
DEFAULT_REPORT = "s3-storage.html"
TASK = "list_storage_lens_usage"

COLUMNS = [
    {"key": "org", "label": "Org"},
    {"key": "account_id", "label": "Account ID"},
    {"key": "storage_tb", "label": "S3 storage (TB)", "kind": "num"},
    {"key": "share_pct", "label": "Share of org (%)", "kind": "num"},
    {"key": "export_date", "label": "Export date"},
]


def run(
    *, context: ProcessorRunContext, output: str | None, metadata: dict[str, object]
) -> dict[str, object]:
    """Write ``s3-storage.html`` and ``s3-storage.json`` from ``list_storage_lens_usage``.

    One row per organization and account with its S3 storage in TB and its share
    of the organization's total, plus per-organization totals as summary cards.
    Account IDs are shown as-is because Storage Lens exports carry no names.

    Metadata:
        title: Optional report title. Defaults to ``S3 Storage Audit``.

    Args:
        context: Completed run context provided by the Anvil processor runner.
        output: Optional HTML path. Defaults to ``reports/s3-storage.html``
            under the run directory.
        metadata: Processor metadata with the optional setting above.

    Returns:
        A payload with the written paths and per-organization totals.

    Raises:
        RuntimeError: If no ``list_storage_lens_usage`` results are present.
    """
    title = title_from(metadata, DEFAULT_TITLE)
    results, errors = collect_task_results(context.target_results, [TASK])
    if not results and not errors:
        raise RuntimeError(
            "s3_storage_report requires 'list_storage_lens_usage' task results in the run"
        )

    rows, org_totals = build_rows(results)
    generated_at = datetime.now(UTC).isoformat()
    cards = [
        {"label": "Total S3 (TB)", "agg": "sum", "key": "storage_tb", "decimals": 2},
        {"label": "Organizations", "agg": "distinct", "key": "org"},
        {"label": "Accounts", "agg": "count"},
    ]
    page = render_report(
        title=title,
        subtitle="Latest S3 Storage Lens export per organization, summed per account.",
        generated_at=generated_at,
        cards=cards,
        columns=COLUMNS,
        rows=rows,
        facets=[{"key": "org", "label": "Organization"}],
        charts=[
            {
                "title": "S3 storage by organization (TB)",
                "group": "org",
                "value": "storage_tb",
            },
            {
                "title": "Largest accounts (TB)",
                "group": "account_id",
                "value": "storage_tb",
                "limit": 12,
            },
        ],
        errors=errors,
    )
    path = write_report(
        run_dir=context.run_dir,
        output=output,
        default_name=DEFAULT_REPORT,
        page=page,
        payload={
            "generated_at": generated_at,
            "title": title,
            "org_totals_tb": org_totals,
            "rows": rows,
            "collection_errors": errors,
        },
    )
    __LOGGER__.info(f"Wrote S3 storage report for {len(rows)} account(s) to {path}")
    return {
        "report": str(path),
        "account_count": len(rows),
        "org_totals_tb": org_totals,
        "collection_error_count": len(errors),
    }


def build_rows(
    results: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """Return account rows (largest first) and the TB total per organization."""
    rows: list[dict[str, Any]] = []
    totals: dict[str, float] = {}
    for result in results:
        for org in dicts(result["result"].get("orgs")):
            name = text(org.get("org"))
            org_bytes = sum(
                int(item.get("storage_bytes") or 0)
                for item in dicts(org.get("accounts"))
            )
            totals[name] = float(org.get("total_tb") or 0.0)
            for account in dicts(org.get("accounts")):
                amount = int(account.get("storage_bytes") or 0)
                rows.append(
                    {
                        "org": name,
                        "account_id": text(account.get("account_id")),
                        "storage_tb": float(account.get("storage_tb") or 0.0),
                        "share_pct": round(100 * amount / org_bytes, 1)
                        if org_bytes
                        else 0.0,
                        "export_date": text(org.get("export_date")),
                    }
                )
    rows.sort(key=lambda row: (-row["storage_tb"], row["org"], row["account_id"]))
    return rows, totals
