"""Build an IAM user and access key report across every organization in a run."""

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

DEFAULT_TITLE = "IAM Users Audit"
DEFAULT_REPORT = "iam-users.html"
DEFAULT_OLD_KEY_DAYS = 75
TASK = "list_iam_user"

COLUMNS = [
    {"key": "org", "label": "Org"},
    {"key": "account", "label": "Account"},
    {"key": "account_id", "label": "Account ID"},
    {"key": "user", "label": "User"},
    {"key": "activity", "label": "Activity"},
    {"key": "last_used", "label": "Last recorded use"},
    {"key": "inactive_days", "label": "Days inactive", "kind": "num"},
    {"key": "console", "label": "Console"},
    {"key": "last_sign_in", "label": "Last sign-in"},
    {"key": "password_inactive_days", "label": "Password inactive days", "kind": "num"},
    {"key": "active_keys", "label": "Active keys", "kind": "num"},
    {"key": "unused_active_keys", "label": "Unused active keys", "kind": "num"},
    {"key": "oldest_active_days", "label": "Oldest active key (days)", "kind": "num"},
    {"key": "keys", "label": "Access keys"},
    {"key": "tags", "label": "Tags"},
]


def run(
    *, context: ProcessorRunContext, output: str | None, metadata: dict[str, object]
) -> dict[str, object]:
    """Write ``iam-users.html`` and ``iam-users.json`` from ``list_iam_user`` results.

    One row per IAM user across every organization and account in the run, with
    filters for inactive users, users without console passwords or active
    access keys, console access, access-key age, and unused credentials.
    The user and credential inactivity findings use the threshold set on
    the inventory task.

    Metadata:
        title: Optional report title. Defaults to ``IAM Users Audit``.
        old_key_days: Age in days at which an active key is flagged. Default 75.

    Args:
        context: Completed run context provided by the Anvil processor runner.
        output: Optional HTML path. Defaults to ``reports/iam-users.html`` under
            the run directory; ``iam-users.json`` is written next to it.
        metadata: Processor metadata with the optional settings above.

    Returns:
        A payload with the written paths and summary counts.

    Raises:
        RuntimeError: If no ``list_iam_user`` results are present or
            ``old_key_days`` is invalid.
    """
    title = title_from(metadata, DEFAULT_TITLE)
    old_days = int_option(metadata, "old_key_days", DEFAULT_OLD_KEY_DAYS)
    results, errors = collect_task_results(context.target_results, [TASK])
    if not results and not errors:
        raise RuntimeError(
            "iam_users_report requires 'list_iam_user' task results in the run"
        )

    rows = build_rows(results, old_days=old_days)
    summary = summarize(rows)
    generated_at = datetime.now(UTC).isoformat()
    cards = [
        {"label": "Users", "agg": "count"},
        {"label": "Accounts", "agg": "distinct", "key": "account_id"},
        {
            "label": "Inactive users",
            "agg": "true",
            "key": "f_inactive",
            "tone": "warn",
            "filter": "f_inactive",
        },
        {
            "label": "No console or active keys",
            "agg": "true",
            "key": "f_no_console_or_active_keys",
            "filter": "f_no_console_or_active_keys",
        },
        {
            "label": "Console access",
            "agg": "true",
            "key": "f_console",
            "tone": "warn",
            "filter": "f_console",
        },
        {
            "label": "Active keys",
            "agg": "sum",
            "key": "active_keys",
            "filter": "f_active",
        },
        {
            "label": "Unused active keys",
            "agg": "sum",
            "key": "unused_active_keys",
            "tone": "warn",
            "filter": "f_unused_active_key",
        },
        {
            "label": "Unused console passwords",
            "agg": "true",
            "key": "f_unused_console_password",
            "tone": "warn",
            "filter": "f_unused_console_password",
        },
        {
            "label": f"Active keys ≥ {old_days} days",
            "agg": "true",
            "key": "f_old",
            "tone": "bad",
            "filter": "f_old",
        },
    ]
    page = render_report(
        title=title,
        subtitle=(
            "Unused credentials use the inventory inactivity threshold. "
            f"The key age finding flags active keys at {old_days} days old."
        ),
        generated_at=generated_at,
        cards=cards,
        columns=COLUMNS,
        rows=rows,
        filters=[
            {"key": "f_inactive", "label": "Inactive users"},
            {
                "key": "f_no_console_or_active_keys",
                "label": "No console or active keys",
            },
            {"key": "f_console", "label": "Console access"},
            {"key": "f_active", "label": "Has active key"},
            {"key": "f_unused_active_key", "label": "Unused active keys"},
            {"key": "f_unused_console_password", "label": "Unused console passwords"},
            {"key": "f_old", "label": f"Active key ≥ {old_days} days"},
        ],
        facets=[{"key": "org", "label": "Organization"}],
        charts=[
            {"title": "Users by organization", "group": "org"},
            {"title": "Users by account", "group": "account", "limit": 12},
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
            "old_key_days": old_days,
            "summary": summary,
            "rows": rows,
            "collection_errors": errors,
        },
    )
    __LOGGER__.info(f"Wrote IAM users report for {len(rows)} user(s) to {path}")
    return {
        "report": str(path),
        "user_count": len(rows),
        "summary": summary,
        "collection_error_count": len(errors),
    }


def build_rows(results: list[dict[str, Any]], *, old_days: int) -> list[dict[str, Any]]:
    """Return one row per IAM user, with filter flags for the report."""
    rows: list[dict[str, Any]] = []
    for result in results:
        payload = result["result"]
        inactive_days = payload.get("inactive_days")
        for user in dicts(payload.get("users")):
            keys = dicts(user.get("access_keys"))
            active = [key for key in keys if key.get("status") == "Active"]
            unused_key_ids = [
                key["access_key_id"]
                for key in active
                if isinstance(inactive_days, int)
                and isinstance(key.get("inactive_days"), int)
                and key["inactive_days"] >= inactive_days
            ]
            password_inactive_days = user.get("password_inactive_days")
            unused_password = (
                user.get("console_access") is True
                and isinstance(inactive_days, int)
                and isinstance(password_inactive_days, int)
                and password_inactive_days >= inactive_days
            )
            ages = [int(key.get("age_days") or 0) for key in active]
            oldest = max(ages) if ages else ""
            is_old = bool(ages) and max(ages) >= old_days
            inactive = user.get("inactive")
            activity = "Not evaluated"
            if isinstance(inactive, bool):
                activity = "Inactive" if inactive else "Below threshold"
            no_console_or_active_keys = user.get("no_console_or_active_keys")
            if not isinstance(no_console_or_active_keys, bool):
                no_console_or_active_keys = (
                    user.get("console_access") is False
                    and isinstance(user.get("access_keys"), list)
                    and not active
                )
            rows.append(
                {
                    "org": result["org"],
                    "account": result["account"],
                    "account_id": result["account_id"],
                    "user": text(user.get("user_name")),
                    "activity": activity,
                    "last_used": text(user.get("last_used_at"))[:10],
                    "inactive_days": user.get("inactive_days", ""),
                    "console": "Yes" if user.get("console_access") else "No",
                    "last_sign_in": text(user.get("password_last_used"))[:10],
                    "password_inactive_days": password_inactive_days,
                    "active_keys": len(active),
                    "unused_active_keys": len(unused_key_ids)
                    if unused_key_ids
                    or (
                        isinstance(inactive_days, int)
                        and all(
                            isinstance(key.get("inactive_days"), int) for key in active
                        )
                    )
                    else None,
                    "unused_active_key_ids": unused_key_ids,
                    "oldest_active_days": oldest,
                    "keys": "; ".join(
                        _key_text(
                            key, unused=key.get("access_key_id") in unused_key_ids
                        )
                        for key in keys
                    )
                    or "None",
                    "tags": ", ".join(
                        f"{text(tag.get('key'))}={text(tag.get('value'))}"
                        for tag in dicts(user.get("tags"))
                    )
                    or "No tags",
                    "f_console": bool(user.get("console_access")),
                    "f_active": bool(active),
                    "f_unused_active_key": bool(unused_key_ids),
                    "f_unused_console_password": unused_password,
                    "f_old": is_old,
                    "f_inactive": inactive is True,
                    "f_no_console_or_active_keys": no_console_or_active_keys,
                    "flagged": is_old
                    or inactive is True
                    or bool(unused_key_ids)
                    or unused_password,
                }
            )
    rows.sort(key=lambda row: (row["org"], row["account"].lower(), row["user"].lower()))
    return rows


def _key_text(key: dict[str, Any], *, unused: bool) -> str:
    """Return a one-line description of an access key for the table."""
    used = text(key.get("last_used"))[:10] or "never used"
    finding = f", unused for {key['inactive_days']}d" if unused else ""
    return (
        f"{text(key.get('access_key_id'))} {text(key.get('status')).lower()}, "
        f"{key.get('age_days')}d old, last used {used}{finding}"
    )


def summarize(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Return headline counts for the report cards."""
    return {
        "users": len(rows),
        "accounts": len({(row["org"], row["account_id"]) for row in rows}),
        "console": sum(row["f_console"] for row in rows),
        "active_keys": sum(int(row["active_keys"]) for row in rows),
        "unused_active_keys": sum(row["unused_active_keys"] or 0 for row in rows),
        "unused_console_passwords": sum(
            row["f_unused_console_password"] for row in rows
        ),
        "old_active_keys": sum(row["f_old"] for row in rows),
        "inactive_users": sum(row["f_inactive"] for row in rows),
        "users_without_console_or_active_keys": sum(
            row["f_no_console_or_active_keys"] for row in rows
        ),
    }
