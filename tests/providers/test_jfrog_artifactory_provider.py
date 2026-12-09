"""Exercise JFrog Artifactory discovery, execution, and credential handling."""

import builtins
import json
import sys
from types import SimpleNamespace

import pytest

from anvil.descriptors import TargetDescriptor
from anvil.provider_loader import load_provider
from anvil.results import ExecutionStatus
from anvil.runner import run_multiple_targets


@pytest.mark.parametrize(
    ("selection", "cli_include", "cli_exclude", "expected_keys"),
    [
        ({}, None, None, ["libs", "snapshots"]),
        ({"include": ["libs"]}, None, None, ["libs"]),
        ({"exclude": ["snapshots"]}, None, None, ["libs"]),
        ({}, None, ["snapshots"], ["libs"]),
        ({"include": ["libs", "snapshots"]}, ["libs"], None, ["libs"]),
        ({"include": ["libs"]}, ["snapshots"], None, []),
        ({"include": ["missing"]}, None, None, None),
        ({"exclude": ["missing"]}, None, None, None),
    ],
)
def test_list_repositories_through_stock_provider(
    monkeypatch: pytest.MonkeyPatch,
    selection: dict[str, list[str]],
    cli_include: list[str] | None,
    cli_exclude: list[str] | None,
    expected_keys: list[str] | None,
) -> None:
    """Apply target filters in a read-only dry run and verify client cleanup."""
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
            return [
                SimpleNamespace(key="libs", type="LOCAL", package_type="Maven"),
                SimpleNamespace(key="snapshots", type="LOCAL", package_type="Maven"),
            ]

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
        **selection,
    )

    engine = run_multiple_targets(
        targets=[target],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=cli_include,
        cli_exclude=cli_exclude,
    )

    tasks = engine.target_results[0].entities[0].tasks
    assert len(tasks) == 2
    if expected_keys is None:
        assert tasks[0].status is ExecutionStatus.ERROR
        assert "Unknown or inaccessible Artifactory repository keys: missing" in str(
            tasks[0].error
        )
        assert calls == ["create", "close", "create", "list", "close"]
        return

    for task in tasks:
        assert task.status is ExecutionStatus.SUCCESS
        assert task.result == {
            "repository_count": len(expected_keys),
            "repositories": [
                {"key": key, "type": "LOCAL", "package_type": "Maven"}
                for key in expected_keys
            ],
        }
    queries = ["list", "list"] if expected_keys else []
    assert calls == ["create", "close", "create", *queries, "close"]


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


def test_artifact_build_and_permission_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify query scoping, build-name filtering, and repository permission grants."""
    artifact = {
        "repo": "releases",
        "path": "org/app",
        "name": "app.jar",
        "size": 123,
        "modified": "2025-02-01",
    }
    permission_requests: list[str] = []

    def search(query: str) -> SimpleNamespace:
        criteria = query.removeprefix("items.find(").split(").include(", 1)[0]
        assert json.loads(criteria) == {
            "$and": [
                {"type": "file"},
                {"$or": [{"repo": "releases"}]},
                {"$or": [{"path": "org/app"}, {"path": {"$match": "org/app/*"}}]},
            ]
        }
        assert query.endswith(".limit(1)")
        return SimpleNamespace(results=[{**artifact, "unused": "omit me"}])

    def get_permission(name: str) -> SimpleNamespace:
        permission_requests.append(name)
        selectors = ["ANY LOCAL", "snapshots"]
        resource = SimpleNamespace(
            targets={
                key: SimpleNamespace(
                    model_dump=lambda **vars: {"include_patterns": ["**"]}
                )
                for key in selectors
            },
            actions=SimpleNamespace(
                model_dump=lambda **vars: {"users": {}, "groups": {"ci": ["READ"]}}
            ),
        )
        return SimpleNamespace(name=name, resources=SimpleNamespace(artifact=resource))

    def client(**options: object) -> SimpleNamespace:
        return SimpleNamespace(
            close=lambda: None,
            repositories=SimpleNamespace(
                list=lambda: [
                    SimpleNamespace(key="releases", type="LOCAL"),
                    SimpleNamespace(key="snapshots", type="LOCAL"),
                ]
            ),
            search=SimpleNamespace(aql=search),
            builds=SimpleNamespace(
                list=lambda: SimpleNamespace(
                    builds=[
                        SimpleNamespace(
                            uri="/release%20build", last_started="2025-02-01"
                        ),
                        SimpleNamespace(uri="/snapshot", last_started="2025-02-02"),
                    ]
                )
            ),
            permissions=SimpleNamespace(get=get_permission),
        )

    monkeypatch.setitem(
        sys.modules, "pyartifactory", SimpleNamespace(Artifactory=client)
    )
    monkeypatch.setenv("JFROG_ACCESS_TOKEN", "test-token")
    target = TargetDescriptor(
        name="inventory",
        provider="jfrog-artifactory",
        mode="instance",
        provider_options={"url": "https://example.jfrog.io/artifactory"},
        exclude=["snapshots"],
        dry_run=True,
        tasks=[
            {
                "name": "list_artifact",
                "id": "release-artifacts",
                "metadata": {
                    "repositories": ["releases"],
                    "path_prefix": "org/app/",
                    "max_results": 1,
                },
            },
            {"name": "list_build", "metadata": {"builds": ["release build"]}},
            {
                "name": "list_permission",
                "metadata": {"repositories": ["releases"], "permissions": ["ci-read"]},
            },
            {
                "name": "list_artifact",
                "id": "excluded",
                "metadata": {"repositories": ["snapshots"]},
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

    artifact_task, build_task, permission_task, excluded_task = (
        engine.target_results[0].entities[0].tasks
    )
    assert artifact_task.result == {"artifact_count": 1, "artifacts": [artifact]}
    assert build_task.result == {
        "build_count": 1,
        "builds": [{"name": "release build", "last_started": "2025-02-01"}],
    }
    assert permission_task.result == {
        "permission_count": 1,
        "permissions": [
            {
                "name": "ci-read",
                "targets": {"ANY LOCAL": {"include_patterns": ["**"]}},
                "actions": {"users": {}, "groups": {"ci": ["READ"]}},
            }
        ],
    }
    assert permission_requests == ["ci-read"]
    assert excluded_task.status is ExecutionStatus.ERROR
    assert "outside the repository selection" in str(excluded_task.error)
