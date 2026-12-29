"""Run GitHub workflows against an offline GitHub Enterprise fixture."""

import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from parity_artifacts import assert_provider_logs, compare_logs, compare_runs
from test_aws_workflow import BINARY, ROOT

CLI = BINARY.with_name("anvil" + BINARY.suffix)


def invoke(
    root: Path, *args: str, expected: int = 0, python: bool = False
) -> subprocess.CompletedProcess[str]:
    """Block unexpected adapter launches on native paths."""
    env = {
        **os.environ,
        "ANVIL_PYTHON": sys.executable if python else str(root / "missing-python"),
        "PYTHONPATH": str(ROOT / "src"),
        "ANVIL_CONFIG": str(root / "anvil.toml"),
        "GH_FIXTURE": "profile-token",
        "GITHUB_TOKEN": "fixture-token",
        "GH_TOKEN": "wrong-fallback",
    }
    result = subprocess.run(
        [CLI, *args], capture_output=True, text=True, cwd=root, env=env, timeout=25
    )
    assert "fixture-token" not in result.stdout + result.stderr
    assert "profile-token" not in result.stdout + result.stderr
    assert result.returncode == expected, result.stderr
    return result


@pytest.fixture
def github(tmp_path: Path) -> Iterator[list[str]]:
    """Serve only the registered API endpoints with a custom prefix."""
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def reply(self, data: object, status: int = 200) -> None:
            if isinstance(data, list):
                for item in data:
                    if "login" in item:
                        item.update(id=None, name=None, email=None)
                    if "slug" in item:
                        item.update(
                            name=None,
                            description=None,
                            privacy=None,
                            url=f"http://127.0.0.1:{server.server_port}/api/v3/orgs/example/teams/engineering",
                        )
            self.send_response(status)
            if (
                self.path.startswith("/api/v3/orgs/example/members")
                and "page=2" not in self.path
            ):
                self.send_header(
                    "Link",
                    f'<http://127.0.0.1:{server.server_port}/api/v3/orgs/example/members?page=2>; rel="next"',
                )
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def do_GET(self) -> None:
            request = urlsplit(self.path)
            query = parse_qs(request.query)
            path = request.path.removeprefix("/api/v3")
            requests.append(path)
            if (
                not request.path.startswith("/api/v3/")
                or self.headers.get("X-GitHub-Api-Version") != "2022-11-28"
                or self.headers.get("Authorization", "").split(" ")[-1]
                != (
                    "fixture-token"
                    if path == "/repos/example/direct"
                    else "profile-token"
                )
            ):
                self.reply({"message": "unrecognized credentials"}, 401)
                return
            if path == "/orgs/example":
                self.reply({"login": "example"})
            elif path == "/orgs/example/repos":
                self.reply([{"full_name": "example/project"}])
            elif path == "/repos/example/direct":
                self.reply({"full_name": "example/direct"})
            elif path == "/repos/example/project":
                self.reply(
                    {
                        "default_branch": "feature/test",
                        "visibility": "private",
                        "omit": True,
                    }
                )
            elif path in {
                "/repos/example/project/branches/feature%2Ftest/protection",
                "/repos/example/project/branches/feature/test/protection",
            }:
                self.reply({"message": "not protected"}, 404)
            elif path == "/repos/example/project/rulesets":
                assert query["includes_parents"] == ["false"]
                self.reply([{"id": 1}])
            elif path in [
                f"/repos/example/project/{kind}/alerts"
                for kind in ("code-scanning", "secret-scanning", "dependabot")
            ]:
                assert query["state"] == ["open"]
                assert query["per_page"] == ["2"]
                self.reply([{"number": 1}, {"number": 2}, {"number": 3}])
            elif path == "/orgs/example/teams":
                self.reply([{"id": 2, "slug": "engineering", "ignore": False}])
            elif path == "/orgs/example/members":
                page = int(query.get("page", ["1"])[0])
                self.reply(
                    [{"login": f"member{member_index}"} for member_index in range(100)]
                    if page == 1
                    else [{"login": "Alex"}]
                )
            elif path == "/orgs/example/teams/engineering/members":
                self.reply([{"login": "Alex", "ignore": True}])
            elif path == "/search/code":
                assert query["q"][0] in {
                    "needle org:example language:Python",
                    "needle repo:example/project language:Python",
                }
                assert "text-match" in self.headers["Accept"]
                self.reply(
                    {
                        "total_count": 1,
                        "incomplete_results": False,
                        "items": [
                            {
                                "repository": {"full_name": "example/project"},
                                "path": "app.py",
                                "name": "app.py",
                                "sha": "abc",
                                "url": "https://example.invalid",
                                "html_url": "https://example.invalid/app.py",
                                "score": 1.0,
                                "text_matches": [{"fragment": "needle"}],
                            }
                        ],
                    }
                )
            elif path == "/repos/example/project/branches/fail/protection":
                self.reply({"message": "profile-token"}, 403)
            else:
                self.reply({"message": "unexpected route"}, 400)

        def do_DELETE(self) -> None:
            path = urlsplit(self.path).path.removeprefix("/api/v3")
            requests.append(f"DELETE {path}")
            assert path in {
                "/orgs/example/members/Alex",
                "/orgs/example/teams/engineering",
                "/orgs/example/teams/engineering/memberships/Alex",
            }
            self.send_response(204)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        (tmp_path / "anvil.toml").write_text(
            f'[providers.github.work]\napi_url="http://127.0.0.1:{server.server_port}/api/v3"\ntoken_env="GH_FIXTURE"\n',
            encoding="utf-8",
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield requests
        finally:
            server.shutdown()
            thread.join()


def target(name: str, tasks: list[str], **metadata: object) -> dict:
    """Exercise both types of organization target with one profile."""
    return {
        "name": name,
        "provider": {
            "name": "github",
            "mode": "organizations",
            "options": {"profile": "work"},
        },
        "include": ["example"],
        "tasks": [{"name": task} for task in tasks],
        "metadata": metadata,
    }


def test_native_github(record_property, tmp_path: Path, github: list[str]) -> None:
    """Verify all native tasks, bounded pagination, and public result fields."""
    audits = [
        "audit_repo_security_settings",
        "audit_branch_protection",
        "audit_rulesets",
    ]
    alerts = [
        "list_code_scanning_alert",
        "list_secret_scanning_alert",
        "list_dependabot_alert",
    ]
    targets = [
        target(
            "organization",
            ["list_team", "list_member", "list_team_member"],
            teams=["2", "other"],
            members=["alex", "unknown"],
            max_results=101,
        ),
        target(
            "discovery",
            audits + alerts,
            includes_parents=False,
            state="open",
            max_results=2,
        ),
    ]
    (tmp_path / "example.yaml").write_text(
        json.dumps({"schema_version": 2, "targets": targets}), encoding="utf-8"
    )
    invoke(tmp_path, "validate", "--config-file", "example.yaml", "--auth")
    assert not github
    native = invoke(tmp_path, "run", "--config-file", "example.yaml", "--dry-run")
    results = next((tmp_path / "results/example").iterdir())
    assert json.loads((results / "summary.json").read_bytes())["engine"] == "rust"
    tasks = {}
    for file in (results / "targets").glob("*.json"):
        (entity,) = json.loads(file.read_bytes())["entities"]
        for task in entity["tasks"]:
            tasks[task["task_name"]] = task["result"]
    assert tasks["list_team"] == {
        "team_count": 1,
        "teams": [{"id": 2, "slug": "engineering"}],
        "unmatched_teams": ["other"],
    }
    assert tasks["list_member"] == {
        "member_count": 1,
        "members": [{"login": "Alex"}],
        "unmatched_members": ["unknown"],
    }
    assert github.count("/orgs/example/members") == 2
    (tmp_path / "comparison.yaml").write_bytes((tmp_path / "example.yaml").read_bytes())
    python = invoke(
        tmp_path,
        "run",
        "--config-file",
        "comparison.yaml",
        "--dry-run",
        "--engine",
        "python",
        python=True,
    )
    for output in (native.stderr, python.stderr):
        assert_provider_logs(output, "github", "organization", 1)
        assert_provider_logs(output, "github", "discovery", 1)
    compare_logs(
        native.stderr,
        python.stderr,
        "Discovering GitHub repositories",
        "Discovered ",
        "GitHub member(s)",
        "GitHub team(s)",
        "GitHub team membership(s)",
        "Audited GitHub branch protection",
        "Audited GitHub repository security settings",
        "GitHub ruleset(s)",
        "GitHub code scanning alert(s)",
        "GitHub secret scanning alert(s)",
        "GitHub Dependabot alert(s)",
    )
    compare_runs(
        results, next((tmp_path / "results/comparison").iterdir()), record_property
    )
    assert tasks["list_team_member"]["memberships"] == [
        {"team": {"id": 2, "slug": "engineering"}, "member": {"login": "Alex"}}
    ]
    assert tasks["list_team_member"]["unmatched_teams"] == ["other"]
    assert tasks["audit_branch_protection"] == {
        "branch": "feature/test",
        "protected": False,
        "protection": None,
    }
    assert list(tasks["audit_repo_security_settings"]["settings"]) == [
        "visibility",
        "default_branch",
    ]
    assert tasks["audit_repo_security_settings"] == {
        "settings": {"default_branch": "feature/test", "visibility": "private"}
    }
    assert tasks["audit_rulesets"] == {
        "rulesets": [{"id": 1}],
        "ruleset_count": 1,
        "includes_parents": False,
    }
    for name in alerts:
        assert tasks[name] == {
            "alerts": [{"number": 1}, {"number": 2}],
            "alert_count": 2,
            "filters": {"state": "open"},
        }


def test_rerun_discovered_repository(tmp_path: Path, github: list[str]) -> None:
    """Avoid rediscovering the organization and preserve denied access as a failure."""
    plan = target("discovery", ["audit_branch_protection"], branch="fail")
    (tmp_path / "failed.yaml").write_text(
        json.dumps({"schema_version": 2, "targets": [plan]}), encoding="utf-8"
    )
    invoke(tmp_path, "run", "--config-file", "failed.yaml", "--dry-run", expected=1)
    results = next((tmp_path / "results/failed").iterdir()) / "results.jsonl"
    text = results.read_text(encoding="utf-8")
    assert "403" in text and "profile-token" not in text
    github.clear()
    invoke(tmp_path, "results", "--rerun", "--results-file", str(results), expected=1)
    assert github == ["/repos/example/project/branches/fail/protection"]


@pytest.mark.parametrize(
    "example",
    sorted((ROOT / "examples").glob("*-github-*.yaml")),
    ids=lambda path: path.name,
)
def test_github_examples(tmp_path: Path, example: Path) -> None:
    """Validate existing workflows, including App settings, without fetching tokens."""
    invoke(
        tmp_path,
        "validate",
        "--config-file",
        str(example),
        python=example.name.startswith("15-"),
    )


@pytest.mark.parametrize(
    ("mode", "include", "task", "reason"),
    [
        ("repositories", ["example"], "noop", "owner/repository"),
        ("organizations", ["example/repo"], "noop", "owner/repository"),
        ("repositories", ["example/repo"], "list_member", "dedicated"),
        ("organizations", ["example"], "list_team", "dedicated"),
    ],
)
def test_invalid_boundaries(
    tmp_path: Path, mode: str, include: list[str], task: str, reason: str
) -> None:
    """Reject malformed identifiers and mixed target ownership before dispatch."""
    plan = target("invalid", [task, "audit_rulesets"])
    plan["provider"] = {"name": "github", "mode": mode}
    plan["include"] = include
    (tmp_path / "invalid.yaml").write_text(
        json.dumps({"schema_version": 2, "targets": [plan]}), encoding="utf-8"
    )
    result = invoke(tmp_path, "validate", "--config-file", "invalid.yaml", expected=1)
    assert reason in result.stderr


def test_python_auth_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check App credentials locally via the existing adapter without API calls."""
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "offline-fixture")
    path = ROOT / "examples/16-github-advanced.yaml"
    checked = invoke(
        tmp_path, "validate", "--auth", "--config-file", str(path), python=True
    )
    assert_provider_logs(checked.stderr, "github", "github-security-audit")


def test_direct_repository(tmp_path: Path, github: list[str]) -> None:
    """Native implicit token selection prefers GITHUB_TOKEN and honors narrowing."""
    with (tmp_path / "anvil.toml").open("rb") as stream:
        base = tomllib.load(stream)["providers"]["github"]["work"]["api_url"]
    plan = target("direct", ["audit_repo_security_settings"])
    plan["provider"] = {
        "name": "github",
        "mode": "repositories",
        "options": {"api_url": base},
    }
    plan["include"] = ["example/direct", "example/ignored"]
    (tmp_path / "direct.yaml").write_text(
        json.dumps({"schema_version": 2, "targets": [plan]}), encoding="utf-8"
    )
    invoke(
        tmp_path,
        "run",
        "--config-file",
        "direct.yaml",
        "--include",
        "example/direct",
        "--dry-run",
    )
    assert github == ["/repos/example/direct"]


@pytest.mark.parametrize("dry_run", [True, False])
def test_native_search_and_removal(
    record_property, tmp_path: Path, github: list[str], dry_run: bool
) -> None:
    """Exercise the remaining four native GitHub tasks against the fixture."""
    org = target(
        "organization",
        ["remove_member", "remove_team_member", "remove_team"],
        members=["alex", "missing"],
        teams=["2", "missing"],
    )
    search = target(
        "search", ["search_code"], query="needle", language="Python", highlight=True
    )
    repo = target(
        "repository-search",
        ["search_code"],
        query="needle",
        language="Python",
        highlight=True,
    )
    repo["provider"]["mode"] = "repositories"
    repo["include"] = ["example/project"]
    (tmp_path / "remaining.yaml").write_text(
        json.dumps({"schema_version": 2, "targets": [org, search, repo]}),
        encoding="utf-8",
    )
    native = invoke(
        tmp_path,
        "run",
        "--config-file",
        "remaining.yaml",
        *(["--dry-run"] if dry_run else []),
    )
    deletes = [path for path in github if path.startswith("DELETE")]
    assert len(deletes) == (0 if dry_run else 3)
    records = next((tmp_path / "results/remaining").iterdir()) / "targets"
    (tmp_path / "comparison.yaml").write_bytes(
        (tmp_path / "remaining.yaml").read_bytes()
    )
    python = invoke(
        tmp_path,
        "run",
        "--config-file",
        "comparison.yaml",
        "--engine",
        "python",
        *(["--dry-run"] if dry_run else []),
        python=True,
    )
    compare_logs(
        native.stderr,
        python.stderr,
        "Searched GitHub code",
        "Would remove GitHub" if dry_run else "Removed GitHub",
    )
    compare_runs(
        records.parent,
        next((tmp_path / "results/comparison").iterdir()),
        record_property,
    )
    for file in records.glob("*.json"):
        entity = json.loads(file.read_bytes())["entities"][0]
        for task in entity["tasks"]:
            assert task["task_engine"] == "rust"
            result = task["result"]
            if task["task_name"] == "search_code":
                assert result["returned_count"] == 1
                assert result["items"][0]["text_matches"] == [{"fragment": "needle"}]
                assert result["query"].endswith("language:Python")
            else:
                assert result["planned_count"] == int(dry_run)
                assert result["removed_count"] == int(not dry_run)
