"""Task-facing Artifactory session for one instance and its repository filters."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from anvil.providers._global_token import ClientSession

if TYPE_CHECKING:
    from pyartifactory import Artifactory


class ArtifactorySession(ClientSession["Artifactory"]):
    """Own the SDK client and expose the instance's repository selection."""

    def __init__(
        self,
        client: Artifactory,
        *,
        include: tuple[str, ...] | None,
        exclude: tuple[str, ...],
    ) -> None:
        super().__init__(client, client.close)
        self.include = include
        self.exclude = exclude

    def select_repository_keys(self, visible_keys: Iterable[str]) -> set[str]:
        """Validate target filters against visible repositories and apply them."""
        visible = set(visible_keys)
        included = set(self.include) if self.include is not None else visible
        excluded = set(self.exclude)
        unknown = (included | excluded) - visible
        if unknown:
            raise RuntimeError(
                f"Unknown or inaccessible Artifactory repository keys: {', '.join(sorted(unknown))}"
            )
        return included - excluded

    def repository_types(self, requested: list[str] | None) -> dict[str, str]:
        """Discover selected repository keys and types, optionally narrowing by metadata."""
        try:
            repositories = [] if self.include == () else self.client.repositories.list()
        except Exception as error:
            raise RuntimeError(
                f"Artifactory repository listing failed ({type(error).__name__})"
            ) from None
        selected = self.select_repository_keys(
            repository.key for repository in repositories
        )
        if requested is not None:
            unknown = set(requested) - selected
            if unknown:
                raise RuntimeError(
                    f"metadata.repositories contains keys outside the repository selection: {', '.join(sorted(unknown))}"
                )
            selected = set(requested)
        return {
            repository.key: repository.type
            for repository in repositories
            if repository.key in selected
        }
