"""Task-facing 1Password session and vault selection."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from anvil.providers._global_token import ClientSession
from anvil.providers.tasks._task_helpers import metadata_string_array

if TYPE_CHECKING:
    from onepassword.client import Client
    from onepassword.types import ItemListFilter, ItemOverview

type VaultSelection = tuple[tuple[str, str | None], ...]


class OnePasswordSession(ClientSession["Client"]):
    """Hold the client and any vault selection for the execution target."""

    def __init__(
        self,
        client: Client,
        close: Callable[[], None],
        *,
        vaults: VaultSelection | None = None,
    ) -> None:
        super().__init__(client, close)
        self.vaults = vaults

    def select_vaults(
        self, *, task_name: str, metadata: dict[str, object], vault_id: str | None
    ) -> list[str]:
        """Use the current vault or narrow the account target's selection."""
        if vault_id is not None:
            if "vaults" in metadata:
                raise RuntimeError(
                    f"{task_name} in vaults mode selects vaults through include or exclude"
                )
            return [vault_id]
        if self.vaults is None:
            return metadata_string_array(
                task_name=task_name, metadata=metadata, key="vaults", required=True
            )
        selected_ids = [selected_id for selected_id, _ in self.vaults]
        vault_ids = metadata_string_array(
            task_name=task_name, metadata=metadata, key="vaults"
        )
        if vault_ids is None:
            return selected_ids
        if set(vault_ids).difference(selected_ids):
            raise RuntimeError(
                f"{task_name} metadata.vaults contains IDs outside the target selection"
            )
        return vault_ids

    async def list_items(
        self, vault_id: str, *filters: ItemListFilter
    ) -> list[ItemOverview]:
        """Request item overviews while keeping SDK error details out of results."""
        try:
            return await self.client.items.list(vault_id, *filters)
        except Exception as error:
            raise RuntimeError(
                f"1Password item listing failed for vault {vault_id!r} ({type(error).__name__})"
            ) from None
