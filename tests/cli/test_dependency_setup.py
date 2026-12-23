"""Provider installation coordination and opt-in behavior."""

import time
from concurrent.futures import ThreadPoolExecutor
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


def test_concurrent_preparation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ANVIL_DEPENDENCY_DIR", str(tmp_path))
    monkeypatch.setattr(
        dependencies, "_requirements", lambda providers: [Requirement("fixture-sdk==1")]
    )
    monkeypatch.setattr(dependencies.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="uv on PATH"):
        dependencies.prepare({"fixture"}, "auto", False)
    with pytest.raises(RuntimeError, match="fixture-sdk"):
        dependencies.prepare({"fixture"}, "check", False)
    installs = []
    barrier = Barrier(2)

    def install(requirements, destination, update):
        installs.append(destination)
        time.sleep(0.15)
        info = destination / "fixture_sdk-1.dist-info"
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
