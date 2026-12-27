"""Runtime support for providers with one global, token-authenticated target."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Protocol

from anvil.descriptors import TargetDescriptor
from anvil.execution_context import ExecutionContext
from anvil.provider_profiles import ProviderProfileConfig, ProviderProfileResolver
from anvil.providers._credentials import credential_env
from anvil.providers.base import (
    ExecutionTarget,
    ProviderAuthResult,
    ProviderExecutionPlan,
    ProviderExecutionRuntime,
    ProviderMetadata,
    ProviderPreparation,
    ProviderPreparationCache,
    ProviderRegion,
    narrow_include,
    secret_fingerprint,
    validate_string_options,
)
from anvil.results import ExecutionStatus


@dataclass(frozen=True, slots=True)
class TokenSettings:
    """Resolved credentials and optional service endpoint for one target."""

    token_env: str
    token: str = field(repr=False)
    endpoint: str | None = None
    include: tuple[str, ...] | None = None
    exclude: tuple[str, ...] = ()


class _Session(Protocol):
    def close(self) -> None: ...


class ClientSession[Client]:
    """Own an SDK client and release it once when the coordinate settles."""

    def __init__(self, client: Client, close: Callable[[], None]) -> None:
        self._client: Client | None = client
        self._close: Callable[[], None] | None = close

    @property
    def client(self) -> Client:
        """Return the SDK client while the coordinate is active."""
        if self._client is None:
            raise RuntimeError("Provider session is closed")
        return self._client

    def close(self) -> None:
        """Detach the client and invoke its cleanup callback at most once."""
        self._client = None
        close, self._close = self._close, None
        if close is not None:
            close()


class GlobalRuntime:
    """Own one global session and support cleanup in either engine path."""

    def __init__(self, create_session: Callable[[], _Session]) -> None:
        self._create_session: Callable[[], _Session] | None = create_session
        self._session: _Session | None = None

    def build_session(self, *, region: str) -> _Session:
        """Create or reuse the session for the global coordinate."""
        if region != "global":
            raise ValueError("Execution requires region 'global'")
        if self._create_session is None:
            raise RuntimeError("Provider runtime is closed")
        if self._session is None:
            self._session = self._create_session()
        return self._session

    def record_region_outcome(
        self, *, region: str, duration_seconds: float, failed: bool, interrupted: bool
    ) -> None:
        """Global sessions have no adaptive runtime state."""

    def close(self) -> None:
        """Release the session and credentials, including on the legacy path."""
        self._create_session = None
        session, self._session = self._session, None
        if session is not None:
            session.close()


class GlobalTokenProvider(ABC):
    """Provider contract for a single target using an environment token."""

    metadata: ProviderMetadata
    mode: str
    default_token_env: str
    auth_success_message: str
    profile_options: frozenset[str] = frozenset({"token_env"})
    allows_target_filters: bool = False

    def __init__(self, *, profile_config: ProviderProfileConfig | None = None) -> None:
        self._profiles = ProviderProfileResolver(
            provider_name=self.metadata.name,
            profile_options=self.profile_options,
            config=profile_config,
        )

    def _target_options(self, target: TargetDescriptor) -> dict[str, object]:
        if target.provider != self.metadata.name or target.mode != self.mode:
            raise ValueError(
                f"Expected provider '{self.metadata.name}' with mode '{self.mode}'"
            )
        if target.regions is not None and target.regions != ["global"]:
            raise ValueError(f"{self.metadata.display_name} requires regions: [global]")
        self._validate_filters(target.include, target.exclude)
        validate_string_options(
            target=target, allowed_options=self.profile_options | {"profile"}
        )
        return self._profiles.resolve(target.provider_options)

    def _validate_filters(
        self, include: list[str] | None, exclude: list[str] | None
    ) -> None:
        if not self.allows_target_filters and (
            include is not None or exclude is not None
        ):
            raise ValueError(
                f"{self.metadata.display_name} does not support target filters"
            )
        if include is not None and exclude is not None:
            raise ValueError("include and exclude cannot both be set")

    def _endpoint(self, options: dict[str, object]) -> str | None:
        return None

    def _token_env(self, options: dict[str, object]) -> str:
        value = options.get("token_env")
        if not isinstance(value, str):
            return self.default_token_env
        value = value.strip()
        if "=" in value or "\0" in value:
            raise ValueError(
                "provider.options.token_env must name an environment variable"
            )
        return value

    def _settings(self, target: TargetDescriptor) -> TokenSettings:
        options = self._target_options(target)
        endpoint = self._endpoint(options)
        token_env = self._token_env(options)
        token = (credential_env(token_env) or "").strip()
        if not token:
            raise RuntimeError(
                f"Set {token_env} to a {self.metadata.display_name} token"
            )
        return TokenSettings(token_env=token_env, token=token, endpoint=endpoint)

    def validate_target(self, target: TargetDescriptor) -> None:
        """Validate configuration without loading credentials or the SDK."""
        options = self._target_options(target)
        self._endpoint(options)
        self._token_env(options)

    def resolve_target_filters(
        self,
        *,
        target: TargetDescriptor,
        include_override: list[str] | None,
        exclude_override: list[str] | None,
    ) -> tuple[list[str] | None, list[str] | None]:
        """Resolve instance filters, including CLI narrowing of explicit includes."""
        if target.include is not None and exclude_override is not None:
            raise ValueError(
                f"{self.metadata.display_name} targets with configured include do not allow --exclude"
            )
        include = narrow_include(configured=target.include, override=include_override)
        exclude = exclude_override if exclude_override is not None else target.exclude
        effective = replace(target, include=include, exclude=exclude)
        self.validate_target(effective)
        return effective.include, effective.exclude

    def auth_cache_key(self, target: TargetDescriptor) -> object | None:
        """Identify duplicate authentication checks without retaining raw tokens."""
        try:
            settings = self._settings(target)
        except RuntimeError, ValueError:
            return None
        return (
            self.metadata.name,
            settings.endpoint,
            settings.token_env,
            secret_fingerprint(settings.token),
        )

    def auth_check(self, target: TargetDescriptor) -> ProviderAuthResult:
        """Check configured credentials and SDK initialization."""
        self.validate_target(target)
        source = self.metadata.name
        try:
            settings = self._settings(target)
            source = f"env:{settings.token_env}"
            self._create_session(settings).close()
        except RuntimeError as error:
            return ProviderAuthResult(
                status=ExecutionStatus.ERROR, source=source, message=str(error)
            )
        return ProviderAuthResult(
            status=ExecutionStatus.SUCCESS,
            source=source,
            message=self.auth_success_message,
        )

    def discover_regions(self, target: TargetDescriptor) -> list[ProviderRegion]:
        """Return the single global coordinate."""
        self.validate_target(target)
        return [ProviderRegion(name="global", status="configured")]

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
        """Resolve settings and reserve the service or credential identity."""
        self._validate_filters(include, exclude)
        settings = self._settings(target)
        identity = settings.endpoint or secret_fingerprint(settings.token)
        return ProviderPreparation(
            data=settings, exclusive_execution_keys=((self.metadata.name, identity),)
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
        """Build the execution target for the configured service boundary."""
        self.validate_target(target)
        self._validate_filters(include, exclude)
        if regions != ["global"]:
            raise ValueError("Execution requires the single 'global' region")
        if preparation is None:
            preparation = self._settings(target)
        if not isinstance(preparation, TokenSettings):
            raise TypeError("Provider preparation is missing token settings")
        return ProviderExecutionPlan(
            execution_targets=[
                ExecutionTarget(
                    id=target.name,
                    name=target.name,
                    type=self.mode,
                    provider=self.metadata.name,
                    regions=["global"],
                    provider_data=replace(
                        preparation,
                        include=None if include is None else tuple(include),
                        exclude=tuple(exclude or ()),
                    ),
                )
            ]
        )

    def prepare_execution_runtime(
        self,
        *,
        target: TargetDescriptor,
        execution_target: ExecutionTarget,
        context: ExecutionContext,
    ) -> ProviderExecutionRuntime:
        """Create a runtime for the single global coordinate."""
        settings = execution_target.provider_data
        if execution_target.provider != self.metadata.name or not isinstance(
            settings, TokenSettings
        ):
            raise TypeError(
                f"Invalid execution target for {self.metadata.display_name}"
            )
        return GlobalRuntime(lambda: self._create_session(settings))

    @abstractmethod
    def _create_session(self, settings: TokenSettings) -> _Session:
        """Construct a session, translating expected SDK failures to RuntimeError."""
