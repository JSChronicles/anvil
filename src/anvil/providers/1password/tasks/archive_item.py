"""Archive explicitly selected 1Password items in one vault."""

from __future__ import annotations

import asyncio
import logging

from anvil.actions import ActionRecorder
from anvil.providers._onepassword_session import OnePasswordSession
from anvil.providers.tasks._task_helpers import metadata_string_array, require_provider

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "target"


async def _archive(
    session: OnePasswordSession,
    *,
    vault_id: str,
    item_ids: list[str],
    dry_run: bool,
    actions: ActionRecorder,
) -> dict[str, object]:
    """Validate all item IDs in the vault before archiving any of them."""
    from onepassword.types import (
        ItemListFilterByState,
        ItemListFilterByStateInner,
        ItemState,
    )

    state_filter = ItemListFilterByState(
        content=ItemListFilterByStateInner(active=True, archived=True)
    )
    states = {
        item.id: item.state for item in await session.list_items(vault_id, state_filter)
    }
    unknown = set(item_ids).difference(states)
    if unknown:
        raise RuntimeError(
            f"archive_item could not find item IDs in vault {vault_id!r}: {', '.join(sorted(unknown))}"
        )

    results = []
    for item_id in item_ids:
        if states[item_id] == ItemState.ARCHIVED:
            status = "already_archived"
            message = (
                f"Item {item_id} in 1Password vault {vault_id} is already archived"
            )
        elif dry_run:
            status = "planned"
            message = (
                f"(dry-run) Would archive item {item_id} in 1Password vault {vault_id}"
            )
        else:
            try:
                await session.client.items.archive(vault_id, item_id)
            except Exception as error:
                raise RuntimeError(
                    f"1Password could not archive item {item_id!r} in vault {vault_id!r} "
                    f"({type(error).__name__})"
                ) from None
            status = "archived"
            message = f"Archived item {item_id} in 1Password vault {vault_id}"
        __LOGGER__.info(f"{message}")
        actions.record(message)
        results.append({"id": item_id, "status": status})
    return {"vault_id": vault_id, "items": results}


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
    """Archive the named item IDs within a single vault.

    Args:
        session: SDK session for the execution target.
        metadata: Requires ``items``, a non-empty array of item IDs. Use one
            explicit vault target in vaults mode. In account mode, select
            exactly one vault via the target filters or ``metadata.vaults``.
        dry_run: Preview archiving after checking the selected item IDs.
        actions: Recorder for individual item outcomes.

    Returns:
        Vault ID and each selected item's archive status.

    Raises:
        RuntimeError: If the selection is invalid or an SDK request fails.
    """
    task_name = "archive_item"
    require_provider(task_name=task_name, provider=provider, expected="1password")
    item_ids = metadata_string_array(
        task_name=task_name, metadata=metadata, key="items", required=True
    )
    vault_ids = session.select_vaults(
        task_name=task_name,
        metadata=metadata,
        vault_id=execution_target_id if execution_target_type == "vault" else None,
    )
    if len(vault_ids) != 1:
        raise RuntimeError("archive_item requires exactly one selected vault")
    return asyncio.run(
        _archive(
            session,
            vault_id=vault_ids[0],
            item_ids=item_ids,
            dry_run=dry_run,
            actions=actions,
        )
    )
