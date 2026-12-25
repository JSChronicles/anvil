"""Build the Permissions Explorer from Identity Center assignment results."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from anvil.processors._output import report_files
from anvil.processors._report_common import (
    collect_task_results,
    dicts,
    json_for_script,
    text,
)

if TYPE_CHECKING:
    from anvil.processor_loader import ProcessorRunContext

__LOGGER__ = logging.getLogger(__name__)

TASK = "list_sso_permission_assignment"
EXPLORER_REPORT = "sso-permissions-explorer.html"
VIEWER_DIR = Path(__file__).parent / "_sso_viewer"


def run(
    *, context: ProcessorRunContext, output: str | None, metadata: dict[str, object]
) -> dict[str, object]:
    """Write the Permissions Explorer and its JSON export.

    The explorer groups by the Identity Center owner's AWS account ID and
    uses its AWS Organizations account name as the label by default.
    Set ``organization_name`` in the inventory task's metadata to customize it.
    Older results without an owner ID fall back to the configured target name.

    Args:
        context: Completed run context provided by the Anvil processor runner.
        output: Optional explorer path. Defaults to
            ``reports/sso-permissions-explorer.html`` under the run directory.
        metadata: Unused; the processor has no options.

    Returns:
        The report paths, organizations, and collection error count.

    Raises:
        RuntimeError: If no ``list_sso_permission_assignment`` results are present.
    """
    results, errors = collect_task_results(context.target_results, [TASK])
    if not results and not errors:
        raise RuntimeError(
            "sso_permissions_report requires 'list_sso_permission_assignment' task results in the run"
        )

    data = build_data(results)
    for error in errors:
        __LOGGER__.warning(
            f"SSO collection error for {error['org']} {error['account']}: {error['error']}"
        )

    explorer_path = (
        Path(output) if output else context.run_dir / "reports" / EXPLORER_REPORT
    )
    json_path = explorer_path.with_suffix(".json")
    if json_path == explorer_path:
        raise RuntimeError(
            "sso_permissions_report output must be a path for the HTML page"
        )
    with report_files(explorer_path, with_json=True) as (report, companion):
        report.write(render_explorer(data))
        json.dump({"data": data, "collection_errors": errors}, companion, indent=2)
        explorer_path = Path(report.name)
        json_path = Path(companion.name)
    __LOGGER__.info(
        f"Wrote the Permissions Explorer for {len(data)} target(s) to {explorer_path}"
    )
    return {
        "report": str(explorer_path),
        "json": str(json_path),
        "organizations": sorted(data),
        "collection_error_count": len(errors),
    }


def build_data(results: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Convert assignment results into account data grouped by instance owner."""
    now = datetime.now(UTC).isoformat()
    organizations: dict[tuple[str, str], dict[str, Any]] = {}
    for result in results:
        payload = result["result"]
        instance = payload.get("sso_instance")
        if not isinstance(instance, dict):
            continue  # no Identity Center in this org
        owner_id = text(instance.get("owner_account_id"))
        owner_name = text(instance.get("owner_account_name"))
        source_accounts = dicts(payload.get("accounts"))
        if owner_id and not owner_name:
            owner_name = next(
                (
                    text(account.get("account_name"))
                    for account in source_accounts
                    if account.get("account_id") == owner_id
                ),
                "",
            )
        key = ("owner", owner_id) if owner_id else ("target", result["org"])
        target = organizations.setdefault(
            key,
            {"owner_name": "", "custom_name": "", "generated_at": now, "accounts": {}},
        )
        if owner_name:
            target["owner_name"] = owner_name
        if custom_name := text(payload.get("organization_name")):
            target["custom_name"] = custom_name
        accounts: list[dict[str, Any]] = [
            {
                "account_number": text(account.get("account_id")),
                "account_alias": text(account.get("account_name")),
                "permission_sets": [
                    {
                        "permission_set": text(permission_set.get("permission_set")),
                        "arn": text(permission_set.get("arn")),
                        "assigned_to_groups": list(
                            permission_set.get("assigned_to_groups") or []
                        ),
                        "assigned_to_users": list(
                            permission_set.get("assigned_to_users") or []
                        ),
                    }
                    for permission_set in dicts(account.get("permission_sets"))
                ],
            }
            for account in source_accounts
        ]
        target["accounts"].update(
            (account["account_number"], account) for account in accounts
        )
    data: dict[str, dict[str, Any]] = {}
    for (kind, identifier), target in organizations.items():
        name = target["custom_name"] or target["owner_name"]
        label = (
            f"{name} ({identifier})" if name and kind == "owner" else name or identifier
        )
        data[label] = {
            "generated_at": target["generated_at"],
            "accounts": sorted(
                target["accounts"].values(),
                key=lambda account: account["account_alias"].casefold(),
            ),
        }
    return data


def render_explorer(data: dict[str, Any]) -> str:
    """Return the Permissions Explorer with its data inlined."""
    page = (VIEWER_DIR / "explorer.html").read_text(encoding="utf-8")
    script = f"<script>window.__SSO_DATA__ = {json_for_script(data)};</script>"
    return page.replace("<body>", f"<body>\n{script}", 1)
