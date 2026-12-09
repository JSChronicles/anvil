"""List vaults visible to a 1Password service account."""

from __future__ import annotations

import asyncio
import logging

from anvil.actions import ActionRecorder
from anvil.providers._onepassword_session import OnePasswordSession
from anvil.providers.tasks._task_helpers import require_provider, require_target_type

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "target"


async def _list_vaults(session: OnePasswordSession) -> list[dict[str, str]]:
    """Use discovered titles or fetch overviews for explicitly selected vaults."""
    if session.vaults is None:
        vaults = await session.client.vaults.list()
        return [{"id": vault.id, "title": vault.title} for vault in vaults]
    summaries = []
    for vault_id, title in session.vaults:
        if title is None:
            title = (await session.client.vaults.get_overview(vault_id)).title
        summaries.append({"id": vault_id, "title": title})
    return summaries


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
    """List vaults selected by the account target's include or exclude filter.

    Without a target filter, list every vault visible to the service account.

    Args:
        session: SDK session for the configured 1Password service account.
        metadata: This task requires no metadata.
        actions: Recorder for the vault count.

    Returns:
        Vault count and each vault's ID and title.

    Raises:
        RuntimeError: If the provider is incorrect or the SDK request fails.
    """
    require_provider(task_name="list_vault", provider=provider, expected="1password")
    require_target_type(
        task_name="list_vault",
        execution_target_type=execution_target_type,
        expected="account",
    )
    try:
        summaries = asyncio.run(_list_vaults(session))
    except Exception as error:
        raise RuntimeError(
            f"1Password vault listing failed ({type(error).__name__})"
        ) from None
    __LOGGER__.info(
        f"Listed {len(summaries)} 1Password vaults for {execution_target_name}"
    )
    actions.record(f"Listed {len(summaries)} 1Password vaults")
    return {"vault_count": len(summaries), "vaults": summaries}
