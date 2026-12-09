"""Exercise JFrog Artifactory discovery, execution, and credential handling."""

import builtins
import sys
from types import SimpleNamespace

import pytest

from anvil.descriptors import TargetDescriptor
from anvil.provider_loader import load_provider
from anvil.results import ExecutionStatus
from anvil.runner import run_multiple_targets


def test_list_repositories_through_stock_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise a read-only dry run and close the client after its tasks settle."""
    calls: list[str] = []

    class FakeArtifactory:
        def __init__(self, *, url: str, access_token: str, timeout: int) -> None:
            assert url == "https://example.jfrog.io/artifactory"
            assert access_token == "test-token"
            assert timeout == 30
            calls.append("create")
            self.repositories = self

        def list(self) -> builtins.list[SimpleNamespace]:
            calls.append("list")
            return [SimpleNamespace(key="libs", type="LOCAL", package_type="Maven")]

        def close(self) -> None:
            calls.append("close")

    monkeypatch.setitem(
        sys.modules, "pyartifactory", SimpleNamespace(Artifactory=FakeArtifactory)
    )
    monkeypatch.setenv("CUSTOM_JFROG_TOKEN", "test-token")
    target = TargetDescriptor(
        name="artifacts",
        provider="jfrog-artifactory",
        mode="instance",
        provider_options={
            "url": "https://EXAMPLE.jfrog.io:443/artifactory/",
            "token_env": "CUSTOM_JFROG_TOKEN",
        },
        tasks=[
            {"name": "list_repository", "id": "first"},
            {"name": "list_repository", "id": "second", "depends_on": ["first"]},
        ],
        dry_run=True,
    )

    engine = run_multiple_targets(
        targets=[target],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
    )

    tasks = engine.target_results[0].entities[0].tasks
    assert len(tasks) == 2
    for task in tasks:
        assert task.status is ExecutionStatus.SUCCESS
        assert task.result == {
            "repository_count": 1,
            "repositories": [{"key": "libs", "type": "LOCAL", "package_type": "Maven"}],
        }
    assert calls == ["create", "close", "create", "list", "list", "close"]


def test_auth_requires_environment_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report a missing token without importing the SDK."""
    monkeypatch.delenv("JFROG_ACCESS_TOKEN", raising=False)
    monkeypatch.setitem(sys.modules, "pyartifactory", None)
    target = TargetDescriptor(
        name="artifacts",
        provider="jfrog-artifactory",
        mode="instance",
        provider_options={"url": "https://example.jfrog.io/artifactory"},
    )

    result = load_provider(target.provider).auth_check(target)

    assert result.status is ExecutionStatus.ERROR
    assert result.message is not None and "JFROG_ACCESS_TOKEN" in result.message
