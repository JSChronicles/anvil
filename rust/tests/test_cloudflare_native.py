"""Exercise Cloudflare plans and tasks against only a loopback server."""

import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from test_aws_workflow import BINARY, ROOT
from parity_artifacts import assert_provider_logs, compare_logs, compare_runs

CLI = BINARY.with_name("anvil" + BINARY.suffix)
ACCOUNT = "a" * 32
ZONE = "b" * 32


@pytest.mark.parametrize("dry_run", [True, False])
def test_cloudflare_workflow(record_property, tmp_path: Path, dry_run: bool) -> None:
    """Test filtered discovery, both credential types and partial failures."""
    deletes = []
    requests = []

    class Fixture(BaseHTTPRequestHandler):
        def respond(self, body: dict, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            page = int(query.get("page", ["1"])[0])
            requests.append((url.path, page))
            if (
                url.path in ("/v4/zones", f"/v4/zones/{ZONE}/dns_records")
                and self.headers.get("X-Auth-Key")
                or url.path.startswith(f"/v4/zones/{ZONE}/rulesets/")
            ):
                assert self.headers.get("X-Auth-Key")
                assert self.headers["X-Auth-Key"] == "fixture-key"
                assert self.headers["X-Auth-Email"] == "fixture@example.org"
            else:
                assert self.headers["Authorization"] == "Bearer fixture-token"
            pages = 1
            if "/rulesets/phases/" in url.path:
                if "http_request_firewall_managed" in url.path:
                    self.respond(
                        {
                            "success": True,
                            "result": {
                                "id": "waf",
                                "name": "managed",
                                "kind": "root",
                                "rules": [{"enabled": False}, {}, {"enabled": True}],
                            },
                        }
                    )
                else:
                    self.respond({"success": False}, 404)
                return
            if url.path == "/v4/accounts":
                result = [{"id": ACCOUNT}, {"id": "c" * 32}]
            elif url.path == "/v4/zones":
                assert query["account.id"] == [ACCOUNT]
                result = [
                    {
                        "id": ZONE,
                        "name": "example.org",
                        "status": "active",
                        "account": {"id": ACCOUNT, "name": "Fixture"},
                    }
                ]
            elif url.path == f"/v4/accounts/{ACCOUNT}/members":
                pages = 2
                result = [{"id": f"user{page}"}]
            elif url.path == f"/v4/zones/{ZONE}/dns_records":
                result = [{"id": "one"}, {"id": "two"}]
            else:
                raise AssertionError(self.path)
            self.respond(
                {
                    "success": True,
                    "result": result if page <= pages else [],
                    "result_info": {"page": page, "total_pages": pages},
                }
            )

        def do_DELETE(self) -> None:
            assert self.headers["Authorization"] == "Bearer fixture-token"
            deletes.append(self.path)
            if self.path.endswith("/user2"):
                self.respond({"success": False, "error": "fixture-token"}, 403)
            else:
                self.respond({"success": True, "result": {"id": "user1"}})

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        base = f"http://127.0.0.1:{server.server_port}/v4"
        (tmp_path / "anvil.toml").write_text(
            f'[providers.cloudflare.default]\napi_token_env="TEST_CF_TOKEN"\nbase_url="{base}"\n',
            encoding="utf-8",
        )
        targets = [
            {
                "name": "accounts",
                "provider": {"name": "cloudflare", "mode": "accounts"},
                "exclude": ["c" * 32],
                "tasks": [
                    {"name": "list_zone"},
                    {"name": "list_account_waf_ruleset"},
                    {
                        "name": "list_account_member",
                        "metadata": {"members": ["user2", "unknown"]},
                    },
                    {
                        "name": "remove_account_member",
                        "metadata": {"members": ["user1", "user1", "user2"]},
                    },
                ],
            },
            {
                "name": "zones",
                "provider": {
                    "name": "cloudflare",
                    "mode": "zones",
                    "options": {
                        "account_id": ACCOUNT,
                        "base_url": base,
                        "api_email_env": "TEST_CF_EMAIL",
                        "api_key_env": "TEST_CF_KEY",
                    },
                },
                "tasks": [
                    {"name": "list_dns_record", "metadata": {"max_results": 1}},
                    {"name": "list_zone_waf_ruleset"},
                ],
            },
        ]
        (tmp_path / "cf.yaml").write_text(
            json.dumps({"schema_version": 2, "targets": targets}), encoding="utf-8"
        )
        env = {
            **os.environ,
            "ANVIL_CONFIG": str(tmp_path / "anvil.toml"),
            "ANVIL_PYTHON": str(tmp_path / "missing"),
            "TEST_CF_TOKEN": "fixture-token",
            "TEST_CF_KEY": "fixture-key",
            "TEST_CF_EMAIL": "fixture@example.org",
            "NO_PROXY": "127.0.0.1",
        }
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            run = subprocess.run(
                [
                    CLI,
                    "run",
                    "--config-file",
                    "cf.yaml",
                    *(["--dry-run"] if dry_run else []),
                ],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=25,
            )
            if dry_run:
                (tmp_path / "comparison.yaml").write_bytes(
                    (tmp_path / "cf.yaml").read_bytes()
                )
                python = subprocess.run(
                    [
                        CLI,
                        "run",
                        "--config-file",
                        "comparison.yaml",
                        "--engine",
                        "python",
                        "--dry-run",
                    ],
                    cwd=tmp_path,
                    env={
                        **env,
                        "ANVIL_PYTHON": sys.executable,
                        "PYTHONPATH": str(ROOT / "src"),
                    },
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                assert python.returncode == 0, python.stderr
                for output in (run.stderr, python.stderr):
                    assert_provider_logs(
                        output, "cloudflare", "accounts", 1, candidates=2
                    )
                    assert_provider_logs(output, "cloudflare", "zones", 1, candidates=1)
                compare_logs(
                    run.stderr,
                    python.stderr,
                    "Cloudflare zone(s)",
                    "Cloudflare DNS record(s)",
                    "Cloudflare account member(s)",
                    "Would remove Cloudflare account member",
                )
                compare_runs(
                    next((tmp_path / "results/cf").iterdir()),
                    next((tmp_path / "results/comparison").iterdir()),
                    record_property,
                )
        finally:
            server.shutdown()
            thread.join()
    assert run.returncode == (0 if dry_run else 1), run.stderr
    assert "fixture-token" not in run.stderr
    assert deletes == (
        []
        if dry_run
        else [
            f"/v4/accounts/{ACCOUNT}/members/user{user_index}" for user_index in [1, 2]
        ]
    )
    assert (f"/v4/accounts/{ACCOUNT}/members", 2) in requests
    results = next((tmp_path / "results/cf").iterdir()) / "targets"
    tasks = {}
    for file in results.glob("*.json"):
        assert "fixture-token" not in file.read_text(encoding="utf-8")
        entities = json.loads(file.read_bytes())["entities"]
        assert len(entities) == 1
        if entities[0]["type"] == "zone":
            assert list(entities[0]["metadata"]) == [
                "zone_id",
                "account_id",
                "account_name",
                "zone_status",
            ]
        for task in entities[0]["tasks"]:
            tasks[task["task_name"]] = task["result"]
    assert tasks["list_zone"]["zone_count"] == 1
    for name in ("list_account_waf_ruleset", "list_zone_waf_ruleset"):
        assert tasks[name] == {
            "ruleset_count": 1,
            "rulesets": [
                {
                    "id": "waf",
                    "name": "managed",
                    "phase": "http_request_firewall_managed",
                    "kind": "root",
                    "rule_count": 3,
                    "enabled_rule_count": 2,
                }
            ],
        }
    assert tasks["list_dns_record"]["records"] == [{"id": "one"}]
    assert tasks["list_account_member"] == {
        "member_count": 1,
        "members": [{"id": "user2"}],
        "unmatched_members": ["unknown"],
    }
    removal = tasks["remove_account_member"]
    assert removal["planned_count"] == (2 if dry_run else 0)
    assert removal["removed_count"] == removal["failed_count"] == (0 if dry_run else 1)


@pytest.mark.parametrize(
    ("options", "task", "message"),
    [
        (
            {"api_token_env": "CF", "api_key_env": "KEY", "api_email_env": "MAIL"},
            {"name": "noop"},
            "paired",
        ),
        ({"account_id": ACCOUNT}, {"name": "noop"}, "zones mode"),
        ({}, {"name": "list_dns_record"}, "zones mode"),
        ({}, {"name": "list_zone", "metadata": {"max_results": 0}}, "max_results"),
        ({}, {"name": "remove_account_member"}, "members"),
        (
            {},
            {
                "name": "remove_account_member",
                "metadata": {"members": ["user1", "../other"]},
            },
            "member ID",
        ),
        ({"base_url": "http://example.org"}, {"name": "noop"}, "HTTPS"),
    ],
)
def test_invalid_plan(tmp_path: Path, options: dict, task: dict, message: str) -> None:
    """Reject invalid operations before any requests or reports."""
    target = {
        "name": "accounts",
        "provider": {"name": "cloudflare", "mode": "accounts", "options": options},
        "include": [ACCOUNT],
        "tasks": [task],
    }
    (tmp_path / "invalid.yaml").write_text(
        json.dumps({"schema_version": 2, "targets": [target]}), encoding="utf-8"
    )
    result = subprocess.run(
        [CLI, "validate", "--config-file", "invalid.yaml"],
        cwd=tmp_path,
        env={
            **os.environ,
            "ANVIL_CONFIG": str(tmp_path / "absent.toml"),
            "ANVIL_PYTHON": str(tmp_path / "missing"),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert message in result.stderr, result.stderr
    assert not (tmp_path / "results").exists()
