"""List vaults visible to a 1Password service account."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from anvil.actions import ActionRecorder
from anvil.providers._global_token import ClientSession
from anvil.providers.tasks._task_helpers import require_provider

if TYPE_CHECKING:
    from onepassword.client import Client

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "target"


def run(
    *,
    provider: str,
    execution_target_id: str,
    execution_target_name: str,
    execution_target_type: str,
    region: str,
    session: ClientSession[Client],
    dry_run: bool,
    metadata: dict[str, object],
    dependency_data: dict[str, object],
    actions: ActionRecorder,
) -> dict[str, object]:
    """List vaults visible to the configured 1Password service account.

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
    try:
        vaults = asyncio.run(session.client.vaults.list())
    except Exception as error:
        raise RuntimeError(
            f"1Password vault listing failed ({type(error).__name__})"
        ) from None
    summaries = [{"id": vault.id, "title": vault.title} for vault in vaults]
    __LOGGER__.info(
        f"Listed {len(summaries)} 1Password vaults for {execution_target_name}"
    )
    actions.record(f"Listed {len(summaries)} 1Password vaults")
    return {"vault_count": len(summaries), "vaults": summaries}
