"""Resolve provider credentials through the bundled Rust engine on demand."""

from __future__ import annotations

import atexit
import json
import os
import subprocess
import threading


class _CredentialAdapter:
    """Share one private pipe across synchronous provider calls in this process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None

    def _start(self) -> subprocess.Popen[str]:
        from anvil._rust_engine import _find_executable

        try:
            return subprocess.Popen(
                [_find_executable(), "credential-adapter"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                encoding="utf-8",
            )
        except OSError:
            raise RuntimeError(
                "1Password references require the bundled anvil-rust-engine"
            ) from None

    def resolve(self, operation: str, references: str | list[str]) -> list[str]:
        with self._lock:
            if self._process is None:
                self._process = self._start()
            process = self._process
            assert process.stdin is not None and process.stdout is not None
            try:
                process.stdin.write(json.dumps({operation: references}) + "\n")
                process.stdin.flush()
                response = json.loads(process.stdout.readline())
            except OSError, ValueError:
                raise RuntimeError("1Password credential adapter failed") from None
            if isinstance(response, dict):
                value = response.get("Ok")
                if (
                    isinstance(value, list)
                    and len(value) == (1 if operation == "Field" else 2)
                    and all(isinstance(item, str) for item in value)
                ):
                    return value
                if isinstance(error := response.get("Err"), str):
                    raise RuntimeError(
                        f"1Password credential resolution failed ({error})"
                    )
            raise RuntimeError("Invalid 1Password credential adapter response")

    def close(self) -> None:
        with self._lock:
            if self._process is not None:
                with self._process as process:
                    self._process = None
                    assert process.stdin is not None
                    process.stdin.close()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()


_adapter = _CredentialAdapter()
atexit.register(_adapter.close)


def resolve_credential(value: str) -> str:
    """Leave literal values intact and resolve references only at use time."""
    if value.strip().startswith("op://"):
        return _adapter.resolve("Field", value.strip())[0]
    return value


def credential_env(
    name: str, *, error_type: type[RuntimeError] = RuntimeError
) -> str | None:
    """Read a provider-selected environment variable without changing it."""
    value = os.environ.get(name)
    try:
        return resolve_credential(value) if value is not None else None
    except RuntimeError as error:
        raise error_type(str(error)) from None


def credential_pair(
    first: str,
    second: str,
    *,
    named: bool = False,
    error_type: type[RuntimeError] = RuntimeError,
) -> tuple[str | None, str | None]:
    """Batch paired references and preserve mixed or missing literal inputs."""
    a, b = os.environ.get(first), os.environ.get(second)
    if a and b and a.strip().startswith("op://") and b.strip().startswith("op://"):
        try:
            left, right = _adapter.resolve(
                "Config" if named else "Pair", [a.strip(), b.strip()]
            )
        except RuntimeError as error:
            raise error_type(str(error)) from None
        return left, right
    return credential_env(first, error_type=error_type), credential_env(
        second, error_type=error_type
    )
