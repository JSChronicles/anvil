"""List 1Password item summaries for selected vaults."""

from __future__ import annotations

import asyncio
import logging

from anvil.actions import ActionRecorder
from anvil.providers._onepassword_session import OnePasswordSession
from anvil.providers.tasks._task_helpers import metadata_string_array, require_provider

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "target"


async def _list_items(
    session: OnePasswordSession,
    vault_ids: list[str],
    *,
    item_ids: set[str],
    titles: set[str],
    categories: set[str],
    tags: set[str],
) -> list[dict[str, object]]:
    """Collect matching inventory fields from the SDK's per-vault item summaries."""
    items: list[dict[str, object]] = []
    for vault_id in vault_ids:
        summaries = await session.list_items(vault_id)
        items.extend(
            {
                "id": item.id,
                "vault_id": item.vault_id,
                "title": item.title,
                "category": item.category.value,
                "state": item.state.value,
                "tags": item.tags,
                "created_at": item.created_at.isoformat(),
                "updated_at": item.updated_at.isoformat(),
            }
            for item in summaries
            if (not item_ids or item.id in item_ids)
            and (not titles or item.title in titles)
            and (not categories or item.category.value.casefold() in categories)
            and tags.issubset(item.tags)
        )
    return items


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
    """Inventory active items in selected vaults using the service account's read access.

    Args:
        session: SDK session for the configured 1Password service account.
        metadata: In account mode, ``vaults`` can narrow a target's include
            or exclude selection. Without target filters, ``vaults`` is
            required. In vaults mode, the task uses the current vault target.
            Optional ``items`` and ``titles`` match exact item IDs and titles.
            ``categories`` matches any listed category case-insensitively.
            ``tags`` requires all listed tags. Items must match every supplied
            filter.
        actions: Recorder for the item and vault counts.

    Returns:
        Vault IDs, item count, and item summaries containing IDs, titles,
        categories, states, tags, and creation and modification timestamps.

    Raises:
        RuntimeError: If a filter is invalid or an SDK request fails.
    """
    task_name = "list_item"
    require_provider(task_name=task_name, provider=provider, expected="1password")
    vault_ids = session.select_vaults(
        task_name=task_name,
        metadata=metadata,
        vault_id=execution_target_id if execution_target_type == "vault" else None,
    )
    filters = {
        key: set(
            metadata_string_array(task_name=task_name, metadata=metadata, key=key) or []
        )
        for key in ("items", "titles", "categories", "tags")
    }
    items = asyncio.run(
        _list_items(
            session,
            vault_ids,
            item_ids=filters["items"],
            titles=filters["titles"],
            categories={category.casefold() for category in filters["categories"]},
            tags=filters["tags"],
        )
    )
    message = f"Listed {len(items)} 1Password items across {len(vault_ids)} vaults"
    __LOGGER__.info(f"{message} for {execution_target_name}")
    actions.record(message)
    return {"vault_ids": vault_ids, "item_count": len(items), "items": items}
