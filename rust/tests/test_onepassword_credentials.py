"""Offline credential resolution through the release engine and Python adapter."""

import json
import os
import subprocess
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

from anvil.providers import _credentials
from anvil.providers.pagerduty.auth import resolve_auth_settings

BIN = Path(__file__).resolve().parents[1] / "target/release"
ENGINE = BIN / ("anvil-rust-engine.exe" if os.name == "nt" else "anvil-rust-engine")
CLI = BIN / ("anvil.exe" if os.name == "nt" else "anvil")
REFERENCE = "op://Private/Deployment/token"


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Never use a developer's real credentials or CLI."""
    for name in tuple(os.environ):
        if name.startswith(("OP_", "ANVIL_", "PAGERDUTY_")):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("ANVIL_RUST_ENGINE", str(ENGINE))
    monkeypatch.setenv("TEST_TOKEN", REFERENCE)
    adapter = _credentials._CredentialAdapter()
    monkeypatch.setattr(_credentials, "_adapter", adapter)
    try:
        yield
    finally:
        adapter.close()


@pytest.fixture
def connect(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Serve one vault and a two-field login on loopback."""
    requests: list[str] = []
    item = {"id": "i", "title": "Deployment", "category": "LOGIN"}
    payloads = {
        "/v1/vaults": [{"id": "v", "name": "Private"}],
        "/v1/vaults/v/items": [item],
        "/v1/vaults/v/items/i": {
            **item,
            "files": [{"id": "f", "name": "private.pem", "size": 11}],
            "fields": [
                {"id": "token", "type": "CONCEALED", "value": "fixture-value"},
                {"id": "app", "type": "CONCEALED", "value": "fixture-app"},
                {"id": "empty", "type": "STRING", "value": ""},
            ],
        },
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            if self.headers.get("Authorization") != "Bearer fixture-connect":
                self.send_error(401)
                return
            body = (
                b"fixture-pem"
                if self.path.endswith("/files/f/content")
                else json.dumps(payloads[self.path]).encode()
            )
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setenv("OP_CONNECT_HOST", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("OP_CONNECT_TOKEN", "fixture-connect")
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield requests
        finally:
            server.shutdown()
            thread.join()


def validate(*names: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [ENGINE, "validate-secrets", *names], capture_output=True, text=True, timeout=15
    )
    for sensitive in (REFERENCE, "fixture-connect", "fixture-value", "fixture-service"):
        assert sensitive not in result.stdout + result.stderr
    return result


def test_provider_reuse(connect: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAGERDUTY_API_TOKEN", "fallback")
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "fixture-service")
    monkeypatch.setenv("ANVIL_OP_BACKEND", "connect")
    options: dict[str, object] = {"token_env": "TEST_TOKEN"}
    settings = resolve_auth_settings(provider_options=options, require_token=False)
    assert not connect
    assert settings.require_token() == settings.require_token() == "fixture-value"
    assert len(connect) == 3
    assert os.environ["TEST_TOKEN"] == REFERENCE
    assert "fixture-value" not in repr(settings)


@pytest.mark.parametrize("named", [False, True])
def test_credential_pair(
    connect: list[str], monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    monkeypatch.setenv("APP", "op://v/i/app")
    assert _credentials.credential_pair("TEST_TOKEN", "APP", named=named) == (
        "fixture-value",
        "fixture-app",
    )
    assert _credentials.credential_env("APP") == "fixture-app"
    assert len(connect) == 3


def test_attachment(connect: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KEY", "op://v/i/private.pem?attr=content")
    assert _credentials.credential_env("KEY") == "fixture-pem"
    assert connect[-1].endswith("/files/f/content")


def test_validation(connect: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    assert validate("TEST_TOKEN").returncode == 0
    monkeypatch.setenv("EMPTY", "op://v/i/empty")
    monkeypatch.setenv("MISSING", "op://v/i/missing")
    result = validate("TEST_TOKEN", "EMPTY", "MISSING")
    assert result.returncode != 0
    assert "credential 2" in result.stderr and "credential 3" in result.stderr
    assert len(connect) == 6


def test_selection(connect: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "fixture-service")
    assert validate("TEST_TOKEN").returncode != 0
    monkeypatch.setenv("ANVIL_OP_BACKEND", "service-account")
    assert "CLI unavailable" in validate("TEST_TOKEN").stderr
    assert not connect
    monkeypatch.setenv("ANVIL_OP_BACKEND", "connect")
    assert validate("TEST_TOKEN").returncode == 0


def test_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    assert validate("TEST_TOKEN").returncode != 0
    monkeypatch.setenv("OP_CONNECT_TOKEN", "fixture-connect")
    assert validate("TEST_TOKEN").returncode != 0
    monkeypatch.setenv("OP_CONNECT_HOST", "http://example.invalid")
    assert validate("TEST_TOKEN").returncode != 0
    monkeypatch.setenv("ANVIL_OP_BACKEND", "invalid")
    assert validate("TEST_TOKEN").returncode != 0
    monkeypatch.setenv("ANVIL_OP_BACKEND", "service-account")
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "invalid token")
    assert validate("TEST_TOKEN").returncode != 0


def test_native_provider(connect: list[str], tmp_path: Path) -> None:
    target = {
        "name": "demo",
        "provider": {
            "name": "pagerduty",
            "mode": "account",
            "options": {"token_env": "TEST_TOKEN"},
        },
        "tasks": [{"name": "list_user"}],
    }
    (tmp_path / "example.yaml").write_text(
        json.dumps({"schema_version": 2, "targets": [target]}), encoding="utf-8"
    )
    for flags in ([], ["--auth"]):
        result = subprocess.run(
            [CLI, "validate", *flags, "--config-file", "example.yaml"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert len(connect) == (3 if flags else 0)
        assert REFERENCE not in result.stdout + result.stderr
        assert "fixture-value" not in result.stdout + result.stderr


def test_error_redaction(connect: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OP_CONNECT_TOKEN", "wrong-token")
    with pytest.raises(RuntimeError, match="401") as error:
        _credentials.credential_env("TEST_TOKEN")
    assert REFERENCE not in str(error.value)
    assert "wrong-token" not in str(error.value)


@pytest.mark.skipif(os.name == "nt", reason="POSIX op fixture")
def test_service_account_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = tmp_path / "op"
    cli.write_text(
        "#!/bin/sh\n"
        '[ "$OP_SERVICE_ACCOUNT_TOKEN" = "fixture-service" ] || exit 1\n'
        '[ "$1" = read ] && [ "$2" = --no-newline ] || exit 1\n'
        '[ "$3" = op://Private/Deployment/token ] || exit 1\n'
        "printf fixture-value\n",
        encoding="utf-8",
    )
    cli.chmod(0o700)
    monkeypatch.setenv("OP_SERVICE_ACCOUNT_TOKEN", "fixture-service")
    assert _credentials.credential_env("TEST_TOKEN") == "fixture-value"


def test_literal_without_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANVIL_RUST_ENGINE", "nonexistent")
    monkeypatch.setenv("PAGERDUTY_API_TOKEN", "literal")
    settings = resolve_auth_settings(provider_options={})
    assert settings.require_token() == "literal"
