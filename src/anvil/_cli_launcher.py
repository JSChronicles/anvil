"""Launch the Rust front end with the Python environment that installed Anvil."""

from __future__ import annotations

import os
import subprocess
import sys
from importlib import metadata
from pathlib import Path


def package_version(distribution_name: str) -> str:
    """Read the installed version for both command-line entry points."""
    try:
        return metadata.version(distribution_name)
    except metadata.PackageNotFoundError:
        return "unknown"


def _find_frontend() -> Path | None:
    """Find the bundled front end or a release build in a source checkout."""
    if native_operations_enabled() and (
        frontend := os.environ.get("ANVIL_CLI_FRONTEND")
    ):
        return Path(frontend)
    name = "anvil-rust-cli.exe" if os.name == "nt" else "anvil-rust-cli"
    source = Path(__file__).resolve()
    bundled = source.with_name("_bin") / name
    if bundled.is_file():
        return bundled
    local = (
        source.parents[2]
        / "rust"
        / "target"
        / "release"
        / ("anvil.exe" if os.name == "nt" else "anvil")
    )
    if local.is_file():
        return local
    return installed_binary("anvil")


def installed_binary(name: str) -> Path | None:
    """Locate a wheel script, including in layered uv environments."""
    try:
        files = metadata.distribution("anvil").files or ()
    except metadata.PackageNotFoundError:
        return None
    suffix = ".exe" if os.name == "nt" else ""
    # A portable wheel has a generated console script but no native engine.
    if not any(item.name == f"anvil-rust-engine{suffix}" for item in files):
        return None
    for item in files:
        if item.name == name + suffix:
            path = Path(str(item.locate())).resolve()
            if path.is_file():
                return path
    return None


def native_operations_enabled() -> bool:
    """Check whether the Rust front end launched this Python process."""
    return os.environ.get("ANVIL_CLI_NATIVE") == "1"


def run_native_operation(operation: str, payload: bytes) -> bytes | None:
    """Call an internal Rust CLI operation when launched by the front end."""
    if not native_operations_enabled():
        return None
    frontend = _find_frontend()
    if frontend is None:
        return None

    try:
        result = subprocess.run(
            [str(frontend), operation], input=payload, capture_output=True, timeout=10
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    return result.stdout if result.returncode == 0 else None


def main() -> None:
    """Run the Rust front end when available, preserving the CLI exit status."""
    frontend = _find_frontend()
    if frontend is None:
        from anvil.cli import main as python_main

        python_main()
        return

    command = [
        str(frontend),
        "--python-bridge",
        sys.executable,
        package_version("anvil"),
        *sys.argv[1:],
    ]
    environment = {
        **os.environ,
        "ANVIL_CLI_PY_MINOR": str(sys.version_info.minor),
        "ANVIL_CLI_PY_MICRO": str(sys.version_info.micro),
    }
    try:
        if os.name == "posix":
            os.execve(frontend, command, environment)
        # The Windows console also notifies the front end. Let it drain workers
        # and publish its journal instead of killing it on KeyboardInterrupt.
        with subprocess.Popen(command, env=environment) as child:
            try:
                raise SystemExit(child.wait())
            except KeyboardInterrupt:
                raise SystemExit(child.wait()) from None
    except OSError as error:
        print(f"anvil: could not start the Rust CLI: {error}", file=sys.stderr)
        raise SystemExit(1) from error
