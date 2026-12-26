"""Provider installation coordination and opt-in behavior."""

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier

import pytest
from packaging.requirements import Requirement

from anvil import _dependencies as dependencies


def test_dependency_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("ANVIL_DEPENDENCIES", raising=False)
    monkeypatch.delenv("ANVIL_DEPENDENCY_DIR", raising=False)
    assert dependencies.dependency_mode(None) == "check"
    monkeypatch.setenv("ANVIL_DEPENDENCY_DIR", str(tmp_path))
    assert dependencies.dependency_mode(None) == "auto"
    monkeypatch.setenv("ANVIL_DEPENDENCIES", "invalid")
    with pytest.raises(ValueError, match="ANVIL_DEPENDENCIES"):
        dependencies.dependency_mode(None)
    assert dependencies.prepare({"aws"}, "off", False) is None
    assert not list(tmp_path.iterdir())


def test_workflow_cannot_supply_install_specs() -> None:
    assert dependencies._requirements({"all", "extra-package>=1", "--index-url"}) == []


def test_unmarked_environment_is_never_adopted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    requirements = [Requirement("fixture-sdk==1")]
    monkeypatch.setenv("ANVIL_DEPENDENCY_DIR", str(tmp_path))
    monkeypatch.setattr(dependencies, "_requirements", lambda providers: requirements)
    directory = tmp_path / dependencies._key(requirements)
    directory.mkdir()
    (directory / "pyvenv.cfg").touch()
    for mode in ("check", "auto"):
        with pytest.raises(RuntimeError, match="Invalid provider cache marker"):
            dependencies.prepare({"fixture"}, mode, False)
    assert not (directory / dependencies._MARKER).exists()
    assert (directory / "pyvenv.cfg").exists()


def test_concurrent_preparation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ANVIL_DEPENDENCY_DIR", str(tmp_path))
    monkeypatch.setattr(
        dependencies, "_requirements", lambda providers: [Requirement("fixture-sdk==1")]
    )
    monkeypatch.setattr(dependencies.shutil, "which", lambda name: None)
    monkeypatch.setenv("ANVIL_UV_DOWNLOADS", "never")
    with pytest.raises(RuntimeError, match="uv on PATH"):
        dependencies.prepare({"fixture"}, "auto", False)
    with pytest.raises(RuntimeError, match="fixture-sdk"):
        dependencies.prepare({"fixture"}, "check", False)
    installs = []
    barrier = Barrier(2)

    def install(requirements, destination, update, *, refresh):
        assert not refresh
        installs.append(destination)
        time.sleep(0.15)
        interpreter = dependencies._interpreter(destination)
        interpreter.parent.mkdir(parents=True)
        interpreter.touch()
        (destination / "pyvenv.cfg").touch()
        info = dependencies._packages(destination) / "fixture_sdk-1.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(
            "Name: fixture-sdk\nVersion: 1\n", encoding="utf-8"
        )

    def prepare():
        barrier.wait(timeout=5)
        return dependencies.prepare({"fixture"}, "auto", False)

    monkeypatch.setattr(dependencies, "_install", install)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(prepare) for _ in range(2)]
        directories = [future.result(timeout=10) for future in futures]
    assert len(installs) == 1
    assert (
        directories[0]
        == directories[1]
        == dependencies.prepare({"fixture"}, "check", False)
    )
    assert directories[0] is not None


def test_cache_maintenance_skips_active_and_unowned_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ANVIL_DEPENDENCY_DIR", str(tmp_path))
    requirements = [Requirement("fixture-sdk==1")]
    entry = tmp_path / dependencies._key(requirements)
    entry.mkdir()
    dependencies._record(entry, {"fixture"}, requirements, {os.getpid()})
    unrelated = tmp_path / ("a" * 64)
    unrelated.mkdir()
    (unrelated / "keep.txt").touch()
    invalid = tmp_path / ("b" * 64)
    invalid.mkdir()
    (invalid / dependencies._MARKER).write_text("{}", encoding="utf-8")
    os.utime(entry / dependencies._MARKER, (1, 1))
    for operation in ("clean", "refresh", "gc"):
        assert dependencies.manage_cache(operation, dry_run=False) == 0
        assert entry.is_dir()
    dependencies._record(entry, {"fixture"}, requirements, set())
    # Cache metadata cannot introduce package requirements into uv.
    monkeypatch.setattr(dependencies, "_requirements", lambda providers: [])
    assert dependencies.manage_cache("refresh", dry_run=False) == 0
    assert entry.exists()
    assert dependencies.manage_cache("clean", dry_run=False) == 0
    assert not entry.exists()
    assert (unrelated / "keep.txt").exists() and invalid.is_dir()


def test_gc_retention_and_preview(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ANVIL_DEPENDENCY_DIR", str(tmp_path))
    now = 1800000000
    monkeypatch.setattr(dependencies.time, "time", lambda: now)
    entries = {}
    for age in (31, 30, 29, 7, 1, -1):
        requirements = [Requirement(f"fixture-sdk=={age + 2}")]
        directory = tmp_path / dependencies._key(requirements)
        directory.mkdir()
        dependencies._record(directory, {"fixture"}, requirements, set())
        timestamp = now - age * 86400
        os.utime(directory / dependencies._MARKER, (timestamp, timestamp))
        entries[age] = directory
    tools = tmp_path / ".tools"
    tools.mkdir()
    assert dependencies.manage_cache("gc", dry_run=True) == 0
    preview = capsys.readouterr().out
    assert "2 selected, 4 skipped" in preview
    assert "Would remove" in preview
    assert all(directory.exists() for directory in entries.values())
    assert not (tmp_path / "install.lock").exists()
    assert dependencies.manage_cache("gc", dry_run=False) == 0
    assert {age for age, directory in entries.items() if directory.exists()} == {
        29,
        7,
        1,
        -1,
    }
    assert dependencies.manage_cache("gc", days=7, dry_run=False) == 0
    assert {age for age, directory in entries.items() if directory.exists()} == {1, -1}
    assert tools.is_dir()


def test_cache_missing_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "unused"
    monkeypatch.setenv("ANVIL_DEPENDENCY_DIR", str(root))
    for operation in ("clean", "refresh", "gc"):
        assert dependencies.manage_cache(operation, dry_run=False) == 0
    assert not root.exists()


def test_worker_environment_is_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from anvil import cli
    from anvil._rust_engine import provider_worker

    monkeypatch.setenv("PYTHONPATH", "previous")
    packages = dependencies._packages(tmp_path)
    packages.mkdir(parents=True)
    (tmp_path / "pyvenv.cfg").touch()
    monkeypatch.setattr(dependencies, "prepare", lambda *args: tmp_path)
    with ExitStack() as scope:
        cli._prepare_dependencies(argparse.Namespace(dependency_scope=scope), {"aws"})
        assert sys.path[0] == str(packages)
        assert provider_worker.get() == dependencies._interpreter(tmp_path)
        assert os.environ["PYTHONPATH"].split(os.pathsep)[0] == str(packages)
    assert provider_worker.get() is None
    assert str(packages) not in sys.path
    assert os.environ["PYTHONPATH"] == "previous"


def test_offline_check_rejects_stale_cache_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never adopt a cache whose recorded requirements differ from the plan."""
    import json

    requirements = [Requirement("fixture-sdk==1")]
    monkeypatch.setenv("ANVIL_DEPENDENCY_DIR", str(tmp_path))
    monkeypatch.setattr(dependencies, "_requirements", lambda providers: requirements)
    directory = tmp_path / dependencies._key(requirements)
    directory.mkdir()
    dependencies._record(directory, {"fixture"}, requirements, set())
    marker = directory / dependencies._MARKER
    data = json.loads(marker.read_bytes())
    data["requirements"] = ["fixture-sdk==2"]
    marker.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(RuntimeError, match="cache requirements"):
        dependencies.prepare({"fixture"}, "check", False)
    dependencies._record(directory, {"fixture"}, requirements, set())
    with pytest.raises(RuntimeError, match="Incomplete cached"):
        dependencies.prepare({"fixture"}, "check", False)
