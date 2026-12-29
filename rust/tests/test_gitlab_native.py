"""Exercise native GitLab discovery and all tasks against a local API fixture."""

import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from parity_artifacts import assert_provider_logs, compare_logs
from test_aws_workflow import BINARY

CLI = BINARY.with_name("anvil" + BINARY.suffix)


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("compare_sdk", [False, True])
def test_gitlab_workflow(
    record_property, tmp_path: Path, dry_run: bool, compare_sdk: bool
) -> None:
    """Run all native tasks, including pagination and partial member removal."""
    if compare_sdk:
        pytest.importorskip("gitlab")
    project = {
        "id": 42,
        "path_with_namespace": "acme/app",
        "namespace": {"id": 3, "full_path": "acme"},
    }
    branch = {"name": "main", "allow_force_push": False}
    requests: list[str] = []
    deletes: list[str] = []

    class Fixture(BaseHTTPRequestHandler):
        def respond(
            self,
            body: object,
            status: int = 200,
            next_page: str = "",
            next_link: str = "",
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Next-Page", next_page)
            if status == 429:
                self.send_header("Retry-After", "0")
            if next_page and python_running:
                next_link = f"http://127.0.0.1:{server.server_port}{urlsplit(self.path).path}?page={next_page}"
            if next_link:
                self.send_header("Link", f'<{next_link}>; rel="next"')
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            path = unquote(url.path).removeprefix("/gitlab/api/v4/")
            query = parse_qs(url.query)
            requests.append(path)
            if path.startswith("groups"):
                assert self.headers["Authorization"] == "Bearer fixture-oauth"
            elif path != "user":
                assert self.headers["PRIVATE-TOKEN"] == "fixture-private"
            if path == "user":
                self.respond({"id": 1}, 503 if requests.count(path) == 1 else 200)
            elif path == "groups":
                assert query["all_available"][0].lower() == "false"
                if query.get("page") == ["2"]:
                    self.respond([{"id": 9, "full_path": "excluded"}])
                else:
                    self.respond(
                        [{"id": 3, "full_path": "acme"}],
                        next_link=f"{base}/api/v4/groups?all_available=false&page=2",
                    )
            elif path in ("projects/acme/app", "projects/42"):
                self.respond(project)
            elif path == "groups/3":
                self.respond({"id": 3, "full_path": "acme"})
            elif path == "groups/3/members/all":
                page = query.get("page", ["1"])[0]
                memberships = [{"id": int(page), "username": f"user{page}"}]
                if page == "2":
                    memberships.append({"id": 1, "username": "updated-user1"})
                self.respond(memberships, next_page="2" if page == "1" else "")
            elif path == "projects/42/protected_branches":
                self.respond([branch], 429 if requests.count(path) == 1 else 200)
            elif path == "projects/42/approval_rules":
                self.respond([{"id": 7, "approvals_required": 2}])
            elif path == "projects/42/push_rule":
                if dry_run:
                    self.respond(None)
                else:
                    self.respond({}, 404)
            elif path == "projects/42/search":
                assert query["scope"] == ["blobs"]
                assert query["search"] == ["hello world"]
                self.respond([{"path": "README.md", "data": "hello world"}])
            elif path == "projects/42/vulnerabilities":
                page = query.get("page", ["1"])[0]
                report_types = ["sast", "dependency_scanning", "secret_detection"]
                self.respond(
                    [
                        {
                            "id": index,
                            "report_type": report,
                            "state": "detected",
                            "severity": "low" if page == "1" else "high",
                        }
                        for index, report in enumerate(report_types, 1)
                    ],
                    next_page="2" if page == "1" else "",
                )
            else:
                raise AssertionError(self.path)

        def do_DELETE(self) -> None:
            assert self.headers["Authorization"] == "Bearer fixture-oauth"
            deletes.append(self.path)
            if self.path.endswith("/2"):
                # A transient write failure must never trigger native read retries.
                self.respond({}, 403 if compare_sdk else 503)
            else:
                self.respond({})

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        base = f"http://127.0.0.1:{server.server_port}/gitlab"
        (tmp_path / "anvil.toml").write_text(
            f'[providers.gitlab.default]\nurl="{base}"\ntoken_env="GITLAB_FIXTURE_PRIVATE"\n',
            encoding="utf-8",
        )
        tasks = [
            {"name": "audit_branch_protection"},
            {"name": "audit_rulesets"},
            {"name": "audit_repo_security_settings"},
            {
                "name": "search_code",
                "metadata": {"query": " hello world ", "max_results": 1},
            },
            *(
                {
                    "name": f"list_{kind}_alert",
                    "metadata": {
                        "state": "detected",
                        "severity": "high",
                        "max_results": 1,
                    },
                }
                for kind in ("code_scanning", "dependabot", "secret_scanning")
            ),
        ]
        targets = [
            {
                "name": "project",
                "provider": {"name": "gitlab", "mode": "projects"},
                "include": ["acme/app"],
                "tasks": tasks,
            },
            {
                "name": "group",
                "provider": {
                    "name": "gitlab",
                    "mode": "groups",
                    "options": {
                        "url": base,
                        "auth_type": "oauth",
                        "token_env": "GITLAB_FIXTURE_OAUTH",
                    },
                },
                "exclude": ["excluded"],
                "tasks": [
                    {
                        "name": "list_member",
                        "metadata": {"members": ["2", "1", "missing", "01"]},
                    },
                    {
                        "name": "remove_member",
                        "depends_on": ["list_member"],
                        "metadata": {"members": ["1", "1", "2"]},
                    },
                ],
            },
        ]
        (tmp_path / "gitlab.yaml").write_text(
            json.dumps({"schema_version": 2, "targets": targets}), encoding="utf-8"
        )
        environment = {
            **os.environ,
            "ANVIL_PYTHON": str(tmp_path / "missing"),
            "ANVIL_CONFIG": str(tmp_path / "anvil.toml"),
            "GITLAB_FIXTURE_PRIVATE": "fixture-private",
            "GITLAB_FIXTURE_OAUTH": "fixture-oauth",
            "NO_PROXY": "127.0.0.1",
        }
        thread = Thread(target=server.serve_forever, daemon=True)
        python_running = False
        thread.start()
        try:
            run = subprocess.run(
                [
                    CLI,
                    "run",
                    "--config-file",
                    "gitlab.yaml",
                    *(["--dry-run"] if dry_run else []),
                ],
                cwd=tmp_path,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
            )
            before_invalid = list(deletes)
            invalid = {
                **targets[1],
                "tasks": [
                    {"name": "remove_member", "metadata": {"members": ["1", "invalid"]}}
                ],
            }
            (tmp_path / "invalid.yaml").write_text(
                json.dumps({"schema_version": 2, "targets": [invalid]}),
                encoding="utf-8",
            )
            rejected = subprocess.run(
                [CLI, "run", "--config-file", "invalid.yaml"],
                cwd=tmp_path,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert rejected.returncode == 1
            assert deletes == before_invalid
            assert requests.count("projects/42/vulnerabilities") == 6
            assert requests.count("projects/42/protected_branches") == 3
            assert "groups/9/members/all" not in requests
            if compare_sdk:
                python_running = True
                deletes.clear()
                (tmp_path / "gitlab-python.yaml").write_bytes(
                    (tmp_path / "gitlab.yaml").read_bytes()
                )
                python_run = subprocess.run(
                    [
                        CLI,
                        "run",
                        "--config-file",
                        "gitlab-python.yaml",
                        "--engine",
                        "python",
                        *(["--dry-run"] if dry_run else []),
                    ],
                    cwd=tmp_path,
                    env={**environment, "ANVIL_PYTHON": sys.executable},
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                assert python_run.returncode == (0 if dry_run else 1), (
                    python_run.stdout + python_run.stderr
                )
                assert deletes == before_invalid
        finally:
            server.shutdown()
            thread.join()

    assert run.returncode == (0 if dry_run else 1), run.stderr
    assert "fixture-private" not in run.stderr and "fixture-oauth" not in run.stderr
    assert deletes == (
        [] if dry_run else [f"/gitlab/api/v4/groups/3/members/{id}" for id in (1, 2)]
    )
    results = next((tmp_path / "results/gitlab").iterdir()) / "targets"
    records = {}
    native_entities = {}
    for file in results.glob("*.json"):
        payload = json.loads(file.read_bytes())
        assert payload["provider_engine"] == "rust"
        assert len(payload["entities"]) == 1
        entity = payload["entities"][0]
        assert entity["id"] in {"3", "42"}
        native_entities[entity["id"]] = entity
        for task in entity["tasks"]:
            assert task["task_engine"] == "rust"
            records[task["task_name"]] = task
    assert records["audit_branch_protection"]["result"] == {
        "protected_branch_count": 1,
        "protected_branches": [branch],
    }
    assert records["audit_rulesets"]["result"] == {
        "push_rule": None,
        "approval_rules": [{"id": 7, "approvals_required": 2}],
        "protected_branches": [branch],
    }
    assert records["audit_repo_security_settings"]["result"] == {"settings": project}
    assert records["search_code"]["result"]["query"] == "hello world"
    for name in (
        "list_code_scanning_alert",
        "list_dependabot_alert",
        "list_secret_scanning_alert",
    ):
        assert records[name]["result"]["alert_count"] == 1
        assert records[name]["result"]["alerts"][0]["severity"] == "high"
    assert records["list_member"]["result"] == {
        "member_count": 2,
        "members": [
            {"id": 2, "username": "user2"},
            {"id": 1, "username": "updated-user1"},
        ],
        "unmatched_members": ["missing", "01"],
    }
    removal = records["remove_member"]["result"]
    assert removal["planned_count"] == (2 if dry_run else 0)
    assert removal["removed_count"] == removal["failed_count"] == (0 if dry_run else 1)
    if compare_sdk:
        for output in (run.stderr, python_run.stderr):
            assert_provider_logs(output, "gitlab", "project", 1)
            assert_provider_logs(output, "gitlab", "group", 1, candidates=2)
        compare_logs(
            run.stderr,
            python_run.stderr,
            "GitLab protected branch rule(s)",
            "Audited GitLab project rules",
            "Audited GitLab project security settings",
            "GitLab code match(es)",
            "GitLab member(s)",
            "GitLab dependency alert(s)",
            "GitLab code-scanning alert(s)",
            "GitLab secret-scanning alert(s)",
            "Would remove GitLab member" if dry_run else "Removed GitLab member",
        )
        compared = set()
        python_results = (
            next((tmp_path / "results/gitlab-python").iterdir()) / "targets"
        )
        for file in python_results.glob("*.json"):
            payload = json.loads(file.read_bytes())
            assert payload["provider_engine"] == "python"
            for entity in payload["entities"]:
                native_entity = native_entities[entity["id"]]
                for key in ("name", "type", "metadata"):
                    assert entity[key] == native_entity[key]
                for task in entity["tasks"]:
                    assert task["task_engine"] == "python"
                    native = records[task["task_name"]]
                    compared.add(task["task_name"])
                    for key in ("status", "result", "actions", "error"):
                        assert task.get(key) == native.get(key), (
                            task["task_name"],
                            key,
                        )
        assert compared == set(records)
        for name in compared:
            record_property("native_comparison", f"task/gitlab/{name}")
