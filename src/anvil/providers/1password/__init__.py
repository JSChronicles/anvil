"""1Password execution for a service account."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from importlib.metadata import version
from typing import cast

from anvil.descriptors import TargetDescriptor
from anvil.execution_context import ExecutionContext
from anvil.providers._global_token import (
    GlobalRuntime,
    GlobalTokenProvider,
    TokenSettings,
)
from anvil.providers._onepassword_session import OnePasswordSession, VaultSelection
from anvil.providers.base import (
    ExecutionTarget,
    ProviderExecutionPlan,
    ProviderExecutionRuntime,
    ProviderMetadata,
    ProviderPreparation,
    ProviderPreparationCache,
    log_discovery_candidates,
    narrow_include,
    secret_fingerprint,
)


@dataclass(frozen=True, slots=True)
class _VaultPreparation:
    settings: TokenSettings
    vaults: VaultSelection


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

    def _target_options(self, target: TargetDescriptor) -> dict[str, object]:
        if target.mode in {self.mode, "vaults"}:
            target = replace(target, mode=self.mode, include=None, exclude=None)
        return super()._target_options(target)

    def resolve_target_filters(
        self,
        *,
        target: TargetDescriptor,
        include_override: list[str] | None,
        exclude_override: list[str] | None,
    ) -> tuple[list[str] | None, list[str] | None]:
        """Apply vault filters using the standard explicit or discovered target rules."""
        if target.include is not None and exclude_override is not None:
            raise ValueError(
                "1Password vaults with configured include do not allow --exclude"
            )
        include = narrow_include(configured=target.include, override=include_override)
        exclude = exclude_override if exclude_override is not None else target.exclude
        effective = replace(target, include=include, exclude=exclude)
        self.validate_target(effective)
        return effective.include, effective.exclude

    def prepare_target(
        self,
        *,
        target: TargetDescriptor,
        context: ExecutionContext,
        include: list[str] | None,
        exclude: list[str] | None,
        cache: ProviderPreparationCache,
        benchmark: dict[str, object] | None,
    ) -> ProviderPreparation:
        """Resolve vaults before reserving their execution identities."""
        if target.mode == self.mode and include is None and exclude is None:
            return super().prepare_target(
                target=target,
                context=context,
                include=include,
                exclude=exclude,
                cache=cache,
                benchmark=benchmark,
            )
        settings = self._settings(target)
        selection = self._select_vaults(
            settings, target=target, include=include, exclude=exclude, cache=cache
        )
        return ProviderPreparation(
            data=_VaultPreparation(settings=settings, vaults=selection),
            exclusive_execution_keys=(
                (self.metadata.name, secret_fingerprint(settings.token)),
                *((self.metadata.name, "vault", vault_id) for vault_id, _ in selection),
            ),
        )

    def resolve_execution_targets(
        self,
        *,
        target: TargetDescriptor,
        regions: list[str],
        include: list[str] | None,
        exclude: list[str] | None,
        preparation: object | None = None,
    ) -> ProviderExecutionPlan:
        """Resolve an account target or one target per selected vault."""
        if target.mode == self.mode and include is None and exclude is None:
            return super().resolve_execution_targets(
                target=target,
                regions=regions,
                include=include,
                exclude=exclude,
                preparation=preparation,
            )
        self.validate_target(target)
        if regions != ["global"]:
            raise ValueError("1Password execution requires the single 'global' region")
        if preparation is None:
            settings = self._settings(target)
            preparation = _VaultPreparation(
                settings=settings,
                vaults=self._select_vaults(
                    settings, target=target, include=include, exclude=exclude
                ),
            )
        if not isinstance(preparation, _VaultPreparation):
            raise TypeError(
                "1Password vault preparation is missing the vault selection"
            )
        if target.mode == self.mode:
            return ProviderExecutionPlan(
                execution_targets=[
                    ExecutionTarget(
                        id=target.name,
                        name=target.name,
                        type=self.mode,
                        provider=self.metadata.name,
                        regions=["global"],
                        provider_data=preparation,
                    )
                ]
            )
        return ProviderExecutionPlan(
            execution_targets=[
                ExecutionTarget(
                    id=vault_id,
                    name=title or vault_id,
                    type="vault",
                    provider=self.metadata.name,
                    regions=["global"],
                    provider_data=preparation.settings,
                )
                for vault_id, title in preparation.vaults
            ]
        )

    def _select_vaults(
        self,
        settings: TokenSettings,
        *,
        include: list[str] | None,
        exclude: list[str] | None,
        target: TargetDescriptor,
        cache: ProviderPreparationCache | None = None,
    ) -> VaultSelection:
        if include is not None:
            if exclude is not None:
                raise ValueError(
                    "1Password vault include and exclude cannot both be set"
                )
            return tuple((vault_id, None) for vault_id in include)
        if cache is None:
            vaults = self._discover_vaults(settings)
        else:
            cached, _, _ = cache.get_or_create(
                key=(self.metadata.name, "vaults", secret_fingerprint(settings.token)),
                create=lambda: self._discover_vaults(settings),
            )
            vaults = cast(tuple[tuple[str, str], ...], cached)
        if target.mode == "vaults":
            log_discovery_candidates(target, len(vaults))
        excluded_ids = set(exclude or ())
        unknown = excluded_ids - {vault_id for vault_id, _ in vaults}
        if unknown:
            raise ValueError(
                f"Unknown or inaccessible 1Password vault IDs: {', '.join(sorted(unknown))}"
            )
        return tuple(vault for vault in vaults if vault[0] not in excluded_ids)

    def _discover_vaults(self, settings: TokenSettings) -> tuple[tuple[str, str], ...]:
        session = self._create_session(settings)
        try:
            vaults = asyncio.run(session.client.vaults.list())
        except Exception as error:
            raise RuntimeError(
                f"1Password vault discovery failed ({type(error).__name__})"
            ) from None
        finally:
            session.close()
        return tuple(sorted({vault.id: vault.title for vault in vaults}.items()))

    def prepare_execution_runtime(
        self,
        *,
        target: TargetDescriptor,
        execution_target: ExecutionTarget,
        context: ExecutionContext,
    ) -> ProviderExecutionRuntime:
        """Pass the selected vaults into the account-level session."""
        data = execution_target.provider_data
        if (
            isinstance(data, _VaultPreparation)
            and execution_target.provider == self.metadata.name
        ):
            return GlobalRuntime(
                lambda: self._create_session(data.settings, vaults=data.vaults)
            )
        return super().prepare_execution_runtime(
            target=target, execution_target=execution_target, context=context
        )

    def _create_session(
        self, settings: TokenSettings, *, vaults: VaultSelection | None = None
    ) -> OnePasswordSession:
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

        return OnePasswordSession(client, close, vaults=vaults)


def create_provider_instance() -> OnePasswordProvider:
    """Create the first-party 1Password provider."""
    return OnePasswordProvider()
