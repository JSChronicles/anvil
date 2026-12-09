"""JFrog Artifactory execution against one service instance."""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

from anvil.providers._artifactory_session import ArtifactorySession
from anvil.providers._global_token import GlobalTokenProvider, TokenSettings
from anvil.providers.base import ProviderMetadata


class ArtifactoryProvider(GlobalTokenProvider):
    """Run Artifactory tasks once per configured service instance."""

    metadata = ProviderMetadata(
        name="jfrog-artifactory",
        display_name="JFrog Artifactory",
        description="JFrog Artifactory repository provider",
        default_regions=("global",),
        supported_task_scopes=frozenset({"region", "target"}),
    )
    mode = "instance"
    allows_target_filters = True
    default_token_env = "JFROG_ACCESS_TOKEN"
    auth_success_message = (
        "Artifactory token is configured and the SDK client initialized. "
        "Artifactory verifies token permissions when tasks make API requests."
    )
    profile_options = frozenset({"url", "token_env"})

    def _endpoint(self, options: dict[str, object]) -> str:
        value = options.get("url")
        if not isinstance(value, str):
            raise ValueError("JFrog Artifactory requires provider.options.url")
        value = value.strip()
        message = (
            "provider.options.url must be an HTTPS Artifactory service URL "
            "without credentials, query, or fragment"
        )
        if any(character.isspace() for character in value) or any(
            character in value for character in "?#\\"
        ):
            raise ValueError(message)
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError:
            raise ValueError(message) from None
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
        ):
            raise ValueError(message)
        authority = parsed.netloc.lower()
        if port == 443:
            authority = authority.rsplit(":", 1)[0]
        return urlunsplit(("https", authority, parsed.path.rstrip("/"), "", ""))

    def _create_session(self, settings: TokenSettings) -> ArtifactorySession:
        try:
            from pyartifactory import Artifactory
        except ImportError:
            raise RuntimeError(
                "JFrog Artifactory requires pyartifactory2. "
                "Install with 'uv sync --extra jfrog-artifactory' or "
                "'uv pip install \"anvil[jfrog-artifactory]\"'."
            ) from None

        if settings.endpoint is None:
            raise RuntimeError("JFrog Artifactory requires a service URL")
        client = Artifactory(
            url=settings.endpoint, access_token=settings.token, timeout=30
        )
        return ArtifactorySession(
            client, include=settings.include, exclude=settings.exclude
        )


def create_provider_instance() -> ArtifactoryProvider:
    """Create the first-party JFrog Artifactory provider."""
    return ArtifactoryProvider()
