"""Prepare Python provider SDKs before running tasks, without mutating the interpreter."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator
from importlib import metadata
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from rich.console import Console


def dependency_mode(requested: str | None) -> str:
    """Use check-only mode for existing environments unless explicitly opted in."""
    mode = requested or os.getenv("ANVIL_DEPENDENCIES")
    if not mode:
        return "auto" if os.getenv("ANVIL_DEPENDENCY_DIR") else "check"
    if mode not in {"auto", "check", "off"}:
        raise ValueError("ANVIL_DEPENDENCIES must be auto, check or off")
    return mode


def _requirements(providers: set[str]) -> list[Requirement]:
    """Only installed Anvil and plugin metadata can supply requirements."""
    extras = {
        canonicalize_name(
            "jfrog-artifactory" if provider == "jfrogartifactory" else provider
        )
        for provider in providers
    } - {"all"}
    owners = {"anvil": metadata.distribution("anvil")}
    catalog = metadata.entry_points()
    for group in (
        "anvil.provider_packages",
        "anvil.providers.tasks",
        *(f"anvil.providers.{name}.tasks" for name in providers),
    ):
        for entry in catalog.select(group=group):
            if entry.dist is not None:
                owners[canonicalize_name(entry.dist.name)] = entry.dist
    requirements = {}
    for owner in owners.values():
        advertised = owner.metadata.get_all("Provides-Extra") or []
        selected = [extra for extra in advertised if canonicalize_name(extra) in extras]
        if not selected:
            continue
        for declaration in owner.requires or []:
            if "extra" not in declaration:
                continue
            requirement = Requirement(declaration)
            marker = requirement.marker
            if (
                not marker
                or marker.evaluate({"extra": ""})
                or not any(marker.evaluate({"extra": extra}) for extra in selected)
            ):
                continue
            if requirement.url or canonicalize_name(requirement.name) == "anvil":
                raise ValueError(
                    f"Unsupported provider dependency in {owner.name}: {requirement.name}"
                )
            requirement.marker = None
            requirements[str(requirement)] = requirement
    return [requirements[key] for key in sorted(requirements)]


def _missing(
    requirements: list[Requirement], directory: Path | None = None
) -> list[str]:
    installed = (
        None
        if directory is None
        else {
            canonicalize_name(package.name): package.version
            for package in metadata.distributions(path=[str(directory)])
        }
    )
    missing = []
    for requirement in requirements:
        if installed is None:
            try:
                version = metadata.version(requirement.name)
            except metadata.PackageNotFoundError:
                version = None
        else:
            version = installed.get(canonicalize_name(requirement.name))
        if not version or not requirement.specifier.contains(version, prereleases=True):
            missing.append(str(requirement))
    return missing


@contextlib.contextmanager
def _install_lock(root: Path) -> Generator[None]:
    """Let the OS release the lock on exit, including interrupted installations."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "install.lock").open("a+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            lock.seek(0)
            deadline = time.monotonic() + 300
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            "Timed out waiting for provider installation"
                        ) from None
                    time.sleep(0.1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _install(
    requirements: list[Requirement], destination: Path, update: Callable[[str], None]
) -> None:
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError(
            "Automatic provider setup requires uv on PATH. Install uv or install the provider extras manually."
        )
    # Resolve missing requirements together. Never pass provider names or
    # configuration fields to the installer as package specifications.
    update("Resolving dependencies")
    command = [
        uv,
        "pip",
        "install",
        "--no-config",
        "--no-progress",
        "--python",
        sys.executable,
        "--target",
        str(destination),
        *map(str, requirements),
    ]
    with subprocess.Popen(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
    ) as process:
        assert process.stderr is not None
        try:
            for line in process.stderr:
                if line.lstrip().startswith("Downloading "):
                    update("Downloading dependencies")
                elif line.lstrip().startswith(("Prepared ", "Installing ")):
                    update("Installing dependencies")
            status = process.wait()
        except BaseException:
            process.kill()
            raise
    if status:
        raise RuntimeError(
            f"uv failed to install provider dependencies (exit {status}). Check package availability, network and index settings."
        )
    update("Verifying dependencies")
    missing = _missing(requirements, destination)
    if missing:
        raise RuntimeError("Incomplete provider installation: " + ", ".join(missing))


def _resolve(
    providers: set[str], mode: str, update: Callable[[str], None]
) -> Path | None:
    requirements = _requirements(providers)
    missing = _missing(requirements)
    if not missing:
        return None
    requirements = [
        requirement for requirement in requirements if str(requirement) in missing
    ]
    root = (
        Path(
            os.environ.get("ANVIL_DEPENDENCY_DIR")
            or Path.home() / ".cache" / "anvil" / "dependencies"
        )
        .expanduser()
        .resolve()
    )
    identity = [
        sys.implementation.cache_tag,
        sys.platform,
        sys.executable,
        metadata.version("anvil"),
        *map(str, requirements),
    ]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    directory = root / key

    def ready() -> bool:
        return directory.is_dir() and not _missing(requirements, directory)

    if ready():
        return directory
    if mode == "check":
        raise RuntimeError(
            "Missing Python provider dependencies: "
            + ", ".join(missing)
            + ". Use --dependencies auto to install in Anvil's private cache."
        )
    update("Preparing dependencies")
    with _install_lock(root):
        if ready():
            return directory
        with tempfile.TemporaryDirectory(dir=root) as temp:
            staging = Path(temp) / "packages"
            _install(requirements, staging, update)
            if directory.exists():
                directory.rename(Path(temp) / "incomplete")
            staging.rename(directory)
    return directory


def prepare(providers: set[str], requested: str | None, progress: bool) -> Path | None:
    """Return the directory to add to Python's search path for this invocation."""
    if not providers:
        return None
    mode = dependency_mode(requested)
    if mode == "off":
        return None
    if not progress:
        return _resolve(providers, mode, lambda stage: None)
    console = Console(stderr=True, force_terminal=True, markup=False, highlight=False)
    started = time.perf_counter()
    names = ", ".join(sorted(providers))
    with console.status(f"Validating dependencies · {names}") as status:
        directory = _resolve(providers, mode, status.update)
    console.print(
        f"Dependencies ready · {names} · {time.perf_counter() - started:.2f}s"
    )
    return directory


def main() -> None:
    """Rust invokes this once for the Python providers in the complete plan."""
    request = json.load(sys.stdin)
    try:
        directory = prepare(
            set(request["providers"]), request["mode"], request["progress"]
        )
    except (OSError, RuntimeError, ValueError, metadata.PackageNotFoundError) as error:
        print(f"Anvil dependency preparation failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(str(directory) if directory else None))


if __name__ == "__main__":
    main()
