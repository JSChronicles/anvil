"""1Password execution for a service account."""

from __future__ import annotations

import asyncio
from importlib.metadata import version
from typing import TYPE_CHECKING

from anvil.providers._global_token import (
    ClientSession,
    GlobalTokenProvider,
    TokenSettings,
)
from anvil.providers.base import ProviderMetadata

if TYPE_CHECKING:
    from onepassword.client import Client


class OnePasswordProvider(GlobalTokenProvider):
    """Run 1Password tasks with the vault access of a service account."""

    metadata = ProviderMetadata(
        name="1password",
        display_name="1Password",
        description="1Password service account and vault provider",
        default_regions=("global",),
        supported_task_scopes=frozenset({"region", "target"}),
    )
    mode = "account"
    default_token_env = "OP_SERVICE_ACCOUNT_TOKEN"
    auth_success_message = "1Password service account SDK authentication succeeded."

    def _create_session(self, settings: TokenSettings) -> ClientSession[Client]:
        try:
            from onepassword.client import Client
        except ImportError, OSError:
            raise RuntimeError(
                "1Password requires onepassword-sdk. "
                "Install with 'uv sync --extra 1password' or "
                "'uv pip install \"anvil[1password]\"'."
            ) from None

        try:
            client = asyncio.run(
                Client.authenticate(
                    auth=settings.token,
                    integration_name="Anvil",
                    integration_version=version("anvil"),
                )
            )
        except Exception as error:
            raise RuntimeError(
                f"1Password SDK authentication failed ({type(error).__name__}). "
                f"Verify the service account token in {settings.token_env}."
            ) from None

        def close() -> None:
            try:
                # SDK 0.5 exposes native client release through this finalizer.
                # It registers against the Client class, so releasing our
                # reference alone would leave the native client alive.
                release = getattr(client, "_finalizer")
                release()
            except Exception as error:
                raise RuntimeError(
                    f"1Password SDK client cleanup failed ({type(error).__name__})"
                ) from None

        return ClientSession(client, close)


def create_provider_instance() -> OnePasswordProvider:
    """Create the first-party 1Password provider."""
    return OnePasswordProvider()
