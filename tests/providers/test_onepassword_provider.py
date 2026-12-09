"""Exercise 1Password through the stock provider and task loaders."""

import builtins
import sys
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from anvil.descriptors import TargetDescriptor
from anvil.provider_loader import load_provider
from anvil.results import ExecutionStatus
from anvil.runner import run_multiple_targets


@pytest.fixture
def sdk_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Provide an SDK double with one populated vault and one empty vault."""
    calls: list[str] = []

    class FakeVaults:
        async def list(self) -> builtins.list[SimpleNamespace]:
            calls.append("list")
            return [
                SimpleNamespace(id="vault-id", title="Example", description="private"),
                SimpleNamespace(id="empty-vault", title="Empty", description="private"),
            ]

        async def get_overview(self, vault_id: str) -> SimpleNamespace:
            calls.append(f"get vault {vault_id}")
            assert vault_id == "vault-id"
            return SimpleNamespace(id=vault_id, title="Example")

    class FakeItems:
        async def list(
            self, vault_id: str, *filters: object
        ) -> builtins.list[SimpleNamespace]:
            calls.append(f"list items in {vault_id}")
            if vault_id == "empty-vault":
                return []
            items = [
                SimpleNamespace(
                    id="item-id",
                    vault_id=vault_id,
                    title="Example login",
                    category=SimpleNamespace(value="Login"),
                    state=SimpleNamespace(value="Active"),
                    tags=["example"],
                    created_at=datetime(2025, 1, 1, tzinfo=UTC),
                    updated_at=datetime(2025, 2, 1, tzinfo=UTC),
                    fields=[{"value": "secret"}],
                    websites=[{"url": "https://example.com/?token=secret"}],
                )
            ]
            if filters:
                assert filters[0].content.active and filters[0].content.archived
                items[0].state = "active"
                items.append(SimpleNamespace(id="archived", state="archived"))
            return items

        async def archive(self, vault_id: str, item_id: str) -> None:
            calls.append(f"archive {vault_id}/{item_id}")

    class FakeClient:
        def __init__(self) -> None:
            self.vaults = FakeVaults()
            self.items = FakeItems()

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
    monkeypatch.setitem(
        sys.modules,
        "onepassword.types",
        SimpleNamespace(
            ItemListFilterByState=SimpleNamespace,
            ItemListFilterByStateInner=SimpleNamespace,
            ItemState=SimpleNamespace(ARCHIVED="archived"),
        ),
    )
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "test-token")
    return calls


def test_inventory_through_stock_provider(sdk_calls: list[str]) -> None:
    """Run async SDK calls, report inventory metadata, and release each client."""
    target = TargetDescriptor(
        name="vaults",
        provider="1password",
        mode="account",
        tasks=[
            {"name": "list_vault"},
            {
                "name": "list_item",
                "depends_on": ["list_vault"],
                "metadata": {"vaults": [" vault-id ", "empty-vault", "vault-id"]},
            },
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

    vault_task, item_task = engine.target_results[0].entities[0].tasks
    assert vault_task.status is ExecutionStatus.SUCCESS
    assert vault_task.result == {
        "vault_count": 2,
        "vaults": [
            {"id": "vault-id", "title": "Example"},
            {"id": "empty-vault", "title": "Empty"},
        ],
    }
    assert item_task.status is ExecutionStatus.SUCCESS
    assert item_task.result == {
        "vault_ids": ["vault-id", "empty-vault"],
        "item_count": 1,
        "items": [
            {
                "id": "item-id",
                "vault_id": "vault-id",
                "title": "Example login",
                "category": "Login",
                "state": "Active",
                "tags": ["example"],
                "created_at": "2025-01-01T00:00:00+00:00",
                "updated_at": "2025-02-01T00:00:00+00:00",
            }
        ],
    }
    assert sdk_calls == [
        "authenticate",
        "release",
        "authenticate",
        "list",
        "list items in vault-id",
        "list items in empty-vault",
        "release",
    ]


@pytest.mark.parametrize(
    ("include", "exclude", "cli_include", "expected", "discover"),
    [
        (["vault-id"], None, None, ["vault-id"], False),
        (["empty-vault", "vault-id"], None, ["vault-id"], ["vault-id"], False),
        (None, ["empty-vault"], None, ["vault-id"], True),
        (None, None, None, ["empty-vault", "vault-id"], True),
    ],
)
def test_vault_targets_filter_item_inventory(
    sdk_calls: list[str],
    include: list[str] | None,
    exclude: list[str] | None,
    cli_include: list[str] | None,
    expected: list[str],
    discover: bool,
) -> None:
    """Resolve vault selections and run item inventory for each selected vault."""
    target = TargetDescriptor(
        name="inventory",
        provider="1password",
        mode="vaults",
        include=include,
        exclude=exclude,
        tasks=[{"name": "list_item"}],
    )
    engine = run_multiple_targets(
        targets=[target],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=cli_include,
        cli_exclude=None,
    )

    entities = engine.target_results[0].entities
    assert [entity.id for entity in entities] == expected
    for entity in entities:
        task = entity.tasks[0]
        assert task.status is ExecutionStatus.SUCCESS
        assert task.result is not None and task.result["vault_ids"] == [entity.id]
    assert sdk_calls.count("list") == int(discover)
    assert sorted(call for call in sdk_calls if call.startswith("list items")) == [
        f"list items in {vault_id}" for vault_id in expected
    ]
    assert (
        sdk_calls.count("authenticate")
        == sdk_calls.count("release")
        == (1 + int(discover) + len(expected))
    )


@pytest.mark.parametrize(
    ("include", "exclude", "cli_exclude", "vault_lookup"),
    [
        (["vault-id"], None, None, "get vault vault-id"),
        (None, ["empty-vault"], None, "list"),
        (None, None, ["empty-vault"], "list"),
    ],
)
def test_account_filters_limit_vault_and_item_checks(
    sdk_calls: list[str],
    include: list[str] | None,
    exclude: list[str] | None,
    cli_exclude: list[str] | None,
    vault_lookup: str,
) -> None:
    """Apply the same vault selection to both stock account inventory tasks."""
    target = TargetDescriptor(
        name="inventory",
        provider="1password",
        mode="account",
        include=include,
        exclude=exclude,
        tasks=[{"name": "list_vault"}, {"name": "list_item"}],
    )
    engine = run_multiple_targets(
        targets=[target],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=cli_exclude,
    )

    (entity,) = engine.target_results[0].entities
    assert entity.id == "inventory"
    vault_task, item_task = entity.tasks
    assert vault_task.result == {
        "vault_count": 1,
        "vaults": [{"id": "vault-id", "title": "Example"}],
    }
    assert item_task.result is not None and item_task.result["vault_ids"] == [
        "vault-id"
    ]
    assert [call for call in sdk_calls if call.startswith(("list", "get"))] == [
        vault_lookup,
        "list items in vault-id",
    ]


def test_item_metadata_cannot_expand_account_filter(sdk_calls: list[str]) -> None:
    """Reject a task that asks for a vault outside the account target selection."""
    target = TargetDescriptor(
        name="inventory",
        provider="1password",
        mode="account",
        include=["vault-id"],
        tasks=[{"name": "list_item", "metadata": {"vaults": ["empty-vault"]}}],
    )
    engine = run_multiple_targets(
        targets=[target],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
    )

    task = engine.target_results[0].entities[0].tasks[0]
    assert task.status is ExecutionStatus.ERROR
    assert "outside the target selection" in str(task.error)
    assert sdk_calls == ["authenticate", "release", "authenticate", "release"]


@pytest.mark.parametrize(
    ("filters", "expected_count"),
    [
        (
            {
                "items": ["item-id", "other"],
                "titles": ["Example login"],
                "categories": ["LOGIN"],
                "tags": ["example"],
            },
            1,
        ),
        ({"items": ["other"]}, 0),
        ({"titles": ["example login"]}, 0),
        ({"categories": ["Password"]}, 0),
        ({"tags": ["example", "missing"]}, 0),
        ({"tags": "example"}, None),
    ],
)
def test_list_item_metadata_filters(
    sdk_calls: list[str], filters: dict[str, object], expected_count: int | None
) -> None:
    """Apply item filters within the selected vault and reject malformed metadata."""
    target = TargetDescriptor(
        name="vault-inventory",
        provider="1password",
        mode="vaults",
        include=["vault-id"],
        tasks=[{"name": "list_item", "metadata": filters}],
    )
    engine = run_multiple_targets(
        targets=[target],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
    )

    task = engine.target_results[0].entities[0].tasks[0]
    if expected_count is None:
        assert task.status is ExecutionStatus.ERROR
        assert "metadata.tags" in str(task.error)
        assert "list items in vault-id" not in sdk_calls
        return
    assert task.status is ExecutionStatus.SUCCESS
    assert task.result["item_count"] == expected_count
    assert [item["id"] for item in task.result["items"]] == ["item-id"] * expected_count


def test_detect_stale_item_filters_and_emits_sarif(sdk_calls: list[str]) -> None:
    """Find stale active items in the selected vault and honor tag filters."""
    target = TargetDescriptor(
        name="vault-audit",
        provider="1password",
        mode="vaults",
        include=["vault-id"],
        tasks=[
            {
                "name": "detect_stale_item",
                "id": "matching",
                "metadata": {
                    "max_age_days": 1,
                    "categories": ["LOGIN"],
                    "tags": ["example"],
                },
            },
            {
                "name": "detect_stale_item",
                "id": "filtered",
                "metadata": {"max_age_days": 1, "tags": ["other"]},
            },
        ],
    )
    engine = run_multiple_targets(
        targets=[target],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
    )

    matching, filtered = engine.target_results[0].entities[0].tasks
    assert matching.status is filtered.status is ExecutionStatus.SUCCESS
    assert matching.result["checked_count"] == matching.result["finding_count"] == 1
    (finding,) = matching.result["sarif_findings"]
    assert finding["rule"]["id"] == "1password.item.stale"
    assert finding["properties"]["item_id"] == "item-id"
    assert "secret" not in repr(finding)
    assert filtered.result == {
        "checked_count": 0,
        "finding_count": 0,
        "sarif_findings": [],
    }
    assert sdk_calls.count("list items in vault-id") == 2


@pytest.mark.parametrize(
    ("dry_run", "items"),
    [
        (True, ["item-id", "archived"]),
        (False, ["item-id", "archived"]),
        (False, ["item-id", "missing"]),
    ],
)
def test_archive_item_guards_sdk_mutation(
    sdk_calls: list[str], dry_run: bool, items: list[str]
) -> None:
    """Preview archives and validate every item ID before mutating the vault."""
    target = TargetDescriptor(
        name="vault-maintenance",
        provider="1password",
        mode="account",
        include=["vault-id"],
        dry_run=dry_run,
        tasks=[{"name": "archive_item", "metadata": {"items": items}}],
    )
    engine = run_multiple_targets(
        targets=[target],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
    )

    task = engine.target_results[0].entities[0].tasks[0]
    archive_calls = [call for call in sdk_calls if call.startswith("archive ")]
    if "missing" in items:
        assert task.status is ExecutionStatus.ERROR
        assert "missing" in str(task.error)
        assert archive_calls == []
        return

    assert task.status is ExecutionStatus.SUCCESS
    assert task.result == {
        "vault_id": "vault-id",
        "items": [
            {"id": "item-id", "status": "planned" if dry_run else "archived"},
            {"id": "archived", "status": "already_archived"},
        ],
    }
    assert archive_calls == ([] if dry_run else ["archive vault-id/item-id"])
    if dry_run:
        assert task.actions[0].startswith("(dry-run)")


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
