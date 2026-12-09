"""Exercise 1Password through the stock provider and task loaders."""

import builtins
import sys
from types import SimpleNamespace

import pytest

from anvil.descriptors import TargetDescriptor
from anvil.provider_loader import load_provider
from anvil.results import ExecutionStatus
from anvil.runner import run_multiple_targets


def test_list_vaults_through_stock_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run async SDK calls, report vault metadata, and release each client."""
    calls: list[str] = []

    class FakeVaults:
        async def list(self) -> builtins.list[SimpleNamespace]:
            calls.append("list")
            return [
                SimpleNamespace(id="vault-id", title="Example", description="private")
            ]

    class FakeClient:
        def __init__(self) -> None:
            self.vaults = FakeVaults()

        @classmethod
        async def authenticate(
            cls, *, auth: str, integration_name: str, integration_version: str
        ) -> "FakeClient":
            assert auth == "test-token"
            assert integration_name == "Anvil"
            assert integration_version
            calls.append("authenticate")
            return cls()

        def _finalizer(self) -> None:
            calls.append("release")

    monkeypatch.setitem(
        sys.modules, "onepassword.client", SimpleNamespace(Client=FakeClient)
    )
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "test-token")
    target = TargetDescriptor(
        name="vaults",
        provider="1password",
        mode="account",
        tasks=[{"name": "list_vault"}],
        dry_run=True,
    )

    engine = run_multiple_targets(
        targets=[target],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
    )

    task = engine.target_results[0].entities[0].tasks[0]
    assert task.status is ExecutionStatus.SUCCESS
    assert task.result == {
        "vault_count": 1,
        "vaults": [{"id": "vault-id", "title": "Example"}],
    }
    assert calls == ["authenticate", "release", "authenticate", "list", "release"]


def test_auth_redacts_sdk_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the token out of errors returned by the authentication check."""
    token = "sensitive-token"

    async def reject_token(**kwargs: object) -> None:
        raise ValueError(f"Invalid credential {kwargs['auth']}")

    monkeypatch.setitem(
        sys.modules,
        "onepassword.client",
        SimpleNamespace(Client=SimpleNamespace(authenticate=reject_token)),
    )
    monkeypatch.setenv("CUSTOM_OP_TOKEN", token)
    target = TargetDescriptor(
        name="vaults",
        provider="1password",
        mode="account",
        provider_options={"token_env": "CUSTOM_OP_TOKEN"},
    )
    provider = load_provider(target.provider)

    result = provider.auth_check(target)

    assert result.status is ExecutionStatus.ERROR
    assert result.source == "env:CUSTOM_OP_TOKEN"
    assert result.message is not None and "authentication failed" in result.message
    assert token not in result.message
    assert token not in repr(provider.auth_cache_key(target))
