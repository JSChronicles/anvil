"""Flag active 1Password items that have gone unchanged."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from urllib.parse import quote

from anvil.actions import ActionRecorder
from anvil.providers._onepassword_session import OnePasswordSession
from anvil.providers.tasks._task_helpers import (
    metadata_int,
    metadata_string_array,
    require_provider,
)

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "target"
RULE = {
    "id": "1password.item.stale",
    "name": "Stale 1Password item",
    "short_description": "An active 1Password item has gone unchanged beyond the age threshold.",
    "full_description": "Item age is measured from the last modification timestamp.",
    "help_markdown": "Review whether the item is still in use and whether its credentials need rotation.",
    "level": "warning",
    "precision": "high",
    "tags": ["1password", "inventory"],
}


async def _detect(
    session: OnePasswordSession,
    vault_ids: list[str],
    *,
    max_age_days: int,
    categories: set[str],
    tags: set[str],
) -> dict[str, object]:
    """Compare selected active item summaries against one run timestamp."""
    now = datetime.now(UTC)
    checked_count = 0
    findings = []
    for vault_id in vault_ids:
        for item in await session.list_items(vault_id):
            if categories and item.category.value.casefold() not in categories:
                continue
            if not tags.issubset(item.tags):
                continue
            checked_count += 1
            age_days = (now - item.updated_at).days
            if age_days <= max_age_days:
                continue
            properties = {
                "vault_id": vault_id,
                "item_id": item.id,
                "updated_at": item.updated_at.isoformat(),
                "age_days": age_days,
                "max_age_days": max_age_days,
            }
            uri = f"anvil/1password/{quote(vault_id, safe='')}/items/{quote(item.id, safe='')}.json"
            findings.append(
                {
                    "rule": RULE,
                    "message": f"Item {item.id} in vault {vault_id} has gone unchanged for {age_days} days.",
                    "locations": [{"uri": uri, "properties": properties}],
                    "fingerprint": f"{RULE['id']}:{uri}",
                    "properties": properties,
                }
            )
    return {
        "checked_count": checked_count,
        "finding_count": len(findings),
        "sarif_findings": findings,
    }


def run(
    *,
    provider: str,
    execution_target_id: str,
    execution_target_name: str,
    execution_target_type: str,
    region: str,
    session: OnePasswordSession,
    dry_run: bool,
    metadata: dict[str, object],
    dependency_data: dict[str, object],
    actions: ActionRecorder,
) -> dict[str, object]:
    """Report active items that exceed the configured age in whole days.

    Args:
        session: SDK session for the execution target.
        metadata: Optional ``max_age_days`` defaults to 90. Optional
            ``categories`` matches any category and ``tags`` requires all
            listed tags. In account mode, ``vaults`` selects vault IDs
            within target filters and is required without target filters.
        actions: Recorder for the finding count.

    Returns:
        Checked item count, finding count, and SARIF-compatible findings.

    Raises:
        RuntimeError: If a filter is invalid or an SDK request fails.
    """
    task_name = "detect_stale_item"
    require_provider(task_name=task_name, provider=provider, expected="1password")
    vault_ids = session.select_vaults(
        task_name=task_name,
        metadata=metadata,
        vault_id=execution_target_id if execution_target_type == "vault" else None,
    )
    max_age_days = metadata_int(
        task_name=task_name, metadata=metadata, key="max_age_days", default=90
    )
    categories = (
        metadata_string_array(task_name=task_name, metadata=metadata, key="categories")
        or []
    )
    tags = (
        metadata_string_array(task_name=task_name, metadata=metadata, key="tags") or []
    )
    result = asyncio.run(
        _detect(
            session,
            vault_ids,
            max_age_days=max_age_days,
            categories={category.casefold() for category in categories},
            tags=set(tags),
        )
    )
    message = f"Detected {result['finding_count']} stale 1Password items"
    __LOGGER__.info(f"{message} for {execution_target_name}")
    actions.record(message)
    return result
