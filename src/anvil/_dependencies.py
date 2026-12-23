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
    requirements: list[Requirement],
    destination: Path,
    update: Callable[[str], None],
    *,
    refresh: bool = False,
) -> None:
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError(
            "Automatic provider setup requires uv on PATH. Install uv or install the provider extras manually."
        )
    # Resolve missing requirements together. Never pass provider names or
    # configuration fields to the installer as package specifications.
    update("Resolving dependencies")
    enabled = {"1", "true", "yes", "on"}
    offline = os.getenv("UV_OFFLINE", "").lower() in enabled
    no_index = os.getenv("UV_NO_INDEX", "").lower() in enabled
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
        *(["--no-index"] if no_index else []),
        *(["--refresh"] if refresh and not offline else []),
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


def _cache_root() -> Path:
    return (
        Path(
            os.environ.get("ANVIL_DEPENDENCY_DIR")
            or Path.home() / ".cache" / "anvil" / "dependencies"
        )
        .expanduser()
        .resolve()
    )


def _key(requirements: list[Requirement]) -> str:
    identity = [
        sys.implementation.cache_tag,
        sys.platform,
        sys.executable,
        metadata.version("anvil"),
        *map(str, requirements),
    ]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _running(pid: int) -> bool:
    """Treat an inaccessible process as active. Never send signals on Windows."""
    if sys.platform == "win32":
        import _winapi

        try:
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
        except OSError as error:
            return error.winerror != 87  # ERROR_INVALID_PARAMETER for an exited PID
        try:
            return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
        finally:
            _winapi.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


_MARKER = ".anvil-provider-cache.json"


def _record(
    directory: Path,
    providers: set[str],
    requirements: list[Requirement],
    users: set[int],
) -> None:
    """Publish ownership and active CLI PIDs atomically under the install lock."""
    data = {
        "format": 1,
        "key": _key(requirements),
        "providers": sorted(providers),
        "requirements": list(map(str, requirements)),
        "users": sorted(users),
    }
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temporary:
        temporary.write(json.dumps(data).encode())
    Path(temporary.name).replace(directory / _MARKER)


def _entry(directory: Path) -> tuple[set[str], list[str], set[int]] | None:
    marker = directory / _MARKER
    if not marker.is_file() or marker.is_symlink():
        return None
    try:
        data = json.loads(marker.read_bytes())
        if (
            not isinstance(data, dict)
            or data.get("format") != 1
            or data.get("key") != directory.name
        ):
            return None
        for field in ("providers", "requirements"):
            values = data.get(field)
            if (
                not isinstance(values, list)
                or not values
                or not all(isinstance(value, str) for value in values)
            ):
                return None
        users = data.get("users")
        if not isinstance(users, list) or not all(
            type(pid) is int and 0 < pid <= 2**31 - 1 for pid in users
        ):
            return None
    except ValueError, OSError:
        return None
    return (
        set(data["providers"]),
        data["requirements"],
        {pid for pid in users if _running(pid)},
    )


def _replace_entry(
    directory: Path,
    providers: set[str],
    requirements: list[Requirement],
    users: set[int],
    update: Callable[[str], None],
    *,
    refresh: bool = False,
) -> None:
    with tempfile.TemporaryDirectory(dir=directory.parent) as temp:
        staging = Path(temp) / "packages"
        _install(requirements, staging, update, refresh=refresh)
        _record(staging, providers, requirements, users)
        if not directory.exists():
            staging.rename(directory)
            return
        # Keep the previous installation outside the temporary directory until
        # publication succeeds, including when rollback itself fails.
        backup = Path(temp).with_suffix(".previous")
        directory.rename(backup)
        try:
            staging.rename(directory)
        except BaseException:
            backup.rename(directory)
            raise
        shutil.rmtree(backup)


def manage_cache(operation: str, *, dry_run: bool) -> int:
    """Manage only marked, inactive Anvil SDK directories."""
    if operation not in {"clean", "refresh"}:
        raise ValueError("Unknown cache operation")
    root = _cache_root()
    count = skipped = 0
    print(f"Anvil provider cache: {root}")
    if root.is_dir():
        with contextlib.nullcontext() if dry_run else _install_lock(root):
            for directory in sorted(root.iterdir()):
                if len(directory.name) != 64 or any(
                    char not in "0123456789abcdef" for char in directory.name
                ):
                    continue
                if (
                    directory.is_symlink()
                    or directory.is_junction()
                    or not directory.is_dir()
                ):
                    continue
                entry = _entry(directory)
                if entry is None:
                    print(f"Skipped {directory.name[:12]} (unrecognized)")
                    skipped += 1
                    continue
                providers, specs, users = entry
                label = f"{directory.name[:12]} ({', '.join(sorted(providers))})"
                if users:
                    print(f"Skipped {label} (in use)")
                    skipped += 1
                    continue
                if operation == "refresh":
                    # Never feed cache metadata to uv as installation arguments.
                    requirements = [
                        item for item in _requirements(providers) if str(item) in specs
                    ]
                    if (
                        list(map(str, requirements)) != specs
                        or _key(requirements) != directory.name
                    ):
                        print(f"Skipped {label} (different runtime or requirements)")
                        skipped += 1
                        continue
                    if not dry_run:
                        _replace_entry(
                            directory,
                            providers,
                            requirements,
                            set(),
                            print,
                            refresh=True,
                        )
                elif not dry_run:
                    shutil.rmtree(directory)
                print(f"{'Would ' if dry_run else ''}{operation} {label}")
                count += 1
    print(f"{count} selected, {skipped} skipped")
    return 0


def _resolve(
    providers: set[str], mode: str, update: Callable[[str], None], owner: int
) -> Path | None:
    requirements = _requirements(providers)
    missing = _missing(requirements)
    if not missing:
        return None
    requirements = [
        requirement for requirement in requirements if str(requirement) in missing
    ]
    root = _cache_root()
    directory = root / _key(requirements)
    if mode == "check" and not directory.is_dir():
        raise RuntimeError(
            "Missing Python provider dependencies: "
            + ", ".join(missing)
            + ". Use --dependencies auto to install in Anvil's private cache."
        )
    with _install_lock(root):
        if directory.is_symlink() or directory.is_junction():
            raise RuntimeError("Refusing a linked provider cache entry")
        if directory.is_dir():
            entry = _entry(directory)
            if entry is None and (directory / _MARKER).exists():
                raise RuntimeError("Invalid provider cache marker")
            users = entry[2] if entry else set()
            if not _missing(requirements, directory):
                _record(directory, providers, requirements, users | {owner})
                return directory
            if users or entry is None:
                raise RuntimeError(
                    "Incomplete provider cache is in use or unrecognized"
                )
        if mode == "check":
            raise RuntimeError(
                "Missing Python provider dependencies: " + ", ".join(missing)
            )
        update("Preparing dependencies")
        _replace_entry(directory, providers, requirements, {owner}, update)
    return directory


def prepare(
    providers: set[str],
    requested: str | None,
    progress: bool,
    *,
    owner: int | None = None,
) -> Path | None:
    """Return the directory to add to Python's search path for this invocation."""
    if not providers:
        return None
    mode = dependency_mode(requested)
    if mode == "off":
        return None
    if not progress:
        return _resolve(providers, mode, lambda stage: None, owner or os.getpid())
    console = Console(stderr=True, force_terminal=True, markup=False, highlight=False)
    started = time.perf_counter()
    names = ", ".join(sorted(providers))
    with console.status(f"Validating dependencies · {names}") as status:
        directory = _resolve(providers, mode, status.update, owner or os.getpid())
    console.print(
        f"Dependencies ready · {names} · {time.perf_counter() - started:.2f}s"
    )
    return directory


def main() -> None:
    """Rust invokes this once for the Python providers in the complete plan."""
    request = json.load(sys.stdin)
    try:
        directory = prepare(
            set(request["providers"]),
            request["mode"],
            request["progress"],
            owner=request.get("owner", os.getppid()),
        )
    except (OSError, RuntimeError, ValueError, metadata.PackageNotFoundError) as error:
        print(f"Anvil dependency preparation failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(str(directory) if directory else None))


if __name__ == "__main__":
    main()
