"""Report AWS IAM role activity across the accounts in an Anvil run."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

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

TASK = "list_iam_role"

COLUMNS = [
    {"key": "org", "label": "Org"},
    {"key": "account", "label": "Account"},
    {"key": "account_id", "label": "Account ID"},
    {"key": "role_name", "label": "Role"},
    {"key": "path", "label": "Path"},
    {"key": "activity", "label": "Activity"},
    {"key": "last_used_at", "label": "Last recorded use"},
    {"key": "last_used_region", "label": "Last used region"},
    {"key": "inactive_days", "label": "Days since last use", "kind": "num"},
    {"key": "threshold_days", "label": "Threshold (days)", "kind": "num"},
    {"key": "created", "label": "Created"},
    {"key": "arn", "label": "ARN"},
]


def run(
    *, context: ProcessorRunContext, output: str | None, metadata: dict[str, object]
) -> dict[str, object]:
    """Write a filterable IAM roles report and its JSON data.

    Args:
        context: Completed run context containing ``list_iam_role`` results.
        output: Optional HTML path. Defaults to ``reports/iam-roles.html``
            in the run directory. The JSON report is written alongside it.
        metadata: Optional ``title`` for the report.

    Returns:
        The HTML path, role count, finding counts and collection error count.

    Raises:
        RuntimeError: If no role inventory results or collection errors exist.
    """
    title = title_from(metadata, "IAM Roles Audit")
    results, errors = collect_task_results(context.target_results, [TASK])
    if not results and not errors:
        raise RuntimeError("iam_roles_report requires 'list_iam_role' task results")

    rows: list[dict[str, object]] = []
    for result in results:
        payload = result["result"]
        for role in dicts(payload.get("roles")):
            inactive = role["inactive"]
            activity = "No recorded use"
            if isinstance(inactive, bool):
                activity = "Inactive" if inactive else "Below threshold"
            rows.append(
                {
                    **role,
                    "org": result["org"],
                    "account": result["account"],
                    "account_id": result["account_id"],
                    "threshold_days": payload["inactive_days"],
                    "activity": activity,
                    "f_inactive": inactive is True,
                    "f_no_recorded_use": inactive is None,
                    "flagged": inactive is True,
                }
            )
    rows.sort(
        key=lambda row: (
            text(row["org"]),
            text(row["account"]).casefold(),
            text(row["role_name"]).casefold(),
        )
    )

    filters = [
        {"key": "f_inactive", "label": "Inactive roles"},
        {"key": "f_no_recorded_use", "label": "No recorded use"},
    ]
    summary = {
        "roles": len(rows),
        "inactive_roles": sum(row["f_inactive"] is True for row in rows),
        "roles_without_recorded_use": sum(
            row["f_no_recorded_use"] is True for row in rows
        ),
    }
    generated_at = datetime.now(UTC).isoformat()
    page = render_report(
        title=title,
        subtitle="AWS reports up to 400 days of role activity.",
        generated_at=generated_at,
        cards=[
            {"label": "Roles", "agg": "count"},
            {"label": "Accounts", "agg": "distinct", "key": "account_id"},
            {
                "label": "Inactive roles",
                "agg": "true",
                "key": "f_inactive",
                "tone": "warn",
                "filter": "f_inactive",
            },
            {
                "label": "No recorded use",
                "agg": "true",
                "key": "f_no_recorded_use",
                "filter": "f_no_recorded_use",
            },
        ],
        columns=COLUMNS,
        rows=rows,
        filters=filters,
        facets=[{"key": "org", "label": "Organization"}],
        errors=errors,
    )
    path = write_report(
        run_dir=context.run_dir,
        output=output,
        default_name="iam-roles.html",
        page=page,
        payload={
            "generated_at": generated_at,
            "title": title,
            "summary": summary,
            "rows": rows,
            "collection_errors": errors,
        },
    )
    return {
        "report": str(path),
        "role_count": len(rows),
        "summary": summary,
        "collection_error_count": len(errors),
    }
