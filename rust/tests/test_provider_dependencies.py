"""Exercise the public CLI with a local provider extra, a real uv and no index."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from zipfile import ZipFile

import pytest
import test_aws_workflow as aws

aws_environment = aws.aws_environment
workflow_config = aws.workflow_config


def offline_plugin(root: Path) -> Path:
    """Provide an installed plugin with a provider extra available only as a local wheel."""
    package = root / "fixture_tasks"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "check_sdk.py").write_text(
        "from anvil.providers.tasks.noop import run as noop\n"
        "from functools import wraps\n"
        "@wraps(noop)\n"
        "def run(**kwargs):\n"
        "    from anvil_fixture_sdk import installed\n"
        "    import sys\n"
        "    return {'installed': installed, 'prefix': sys.prefix}\n",
        encoding="utf-8",
    )
    info = root / "fixture_tasks-1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: fixture-tasks\nVersion: 1\nProvides-Extra: aws\n"
        "Requires-Dist: anvil-fixture-sdk==1.0 ; extra == 'aws'\n",
        encoding="utf-8",
    )
    (info / "entry_points.txt").write_text(
        "[anvil.providers.aws.tasks]\nfixture = fixture_tasks\n", encoding="utf-8"
    )
    wheel = root / "anvil_fixture_sdk-1.0-py3-none-any.whl"
    with ZipFile(wheel, "w") as archive:
        archive.writestr("anvil_fixture_sdk/__init__.py", "installed = True\n")
        details = "anvil_fixture_sdk-1.0.dist-info/"
        archive.writestr(
            details + "METADATA",
            "Metadata-Version: 2.1\nName: anvil-fixture-sdk\nVersion: 1.0\n",
        )
        archive.writestr(
            details + "WHEEL",
            "Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(
            details + "RECORD",
            "\n".join(
                f"{name},," for name in [*archive.namelist(), details + "RECORD"]
            ),
        )
    return wheel


@pytest.mark.skipif(not shutil.which("uv"), reason="requires uv")
def test_offline_setup_and_reuse(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """A failed preflight must not start work. Share one SDK between Python and Rust."""
    root = workflow_config.parent
    wheel = offline_plugin(root)
    cache = root / "providers"
    environment = {
        **aws_environment,
        "ANVIL_PYTHON": sys.executable,
        "PYTHONPATH": os.pathsep.join([str(root), str(aws.ROOT / "src")]),
        "ANVIL_DEPENDENCY_DIR": str(cache),
        "UV_NO_INDEX": "1",
        "UV_OFFLINE": "1",
        "UV_FIND_LINKS": root.as_uri(),
        "UV_CACHE_DIR": str(root / "uv-cache"),
        "PYTHONUTF8": "1",
    }
    aws.configure_aws(
        workflow_config, regions=["us-east-1"], tasks=[{"name": "check_sdk"}]
    )

    def run(
        engine: str, mode: str, progress: str = "off"
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                aws.BINARY.with_name("anvil" + aws.BINARY.suffix),
                "run",
                "--config-file",
                workflow_config.name,
                "--benchmark",
                "--dry-run",
                "--engine",
                engine,
                "--dependencies",
                mode,
                "--progress",
                progress,
            ],
            env=environment,
            cwd=root,
            encoding="utf-8",
            capture_output=True,
            timeout=60,
        )

    def validate() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                aws.BINARY.with_name("anvil" + aws.BINARY.suffix),
                "validate",
                "--config-file",
                workflow_config.name,
                "--dependencies",
                "check",
            ],
            env=environment,
            cwd=root,
            text=True,
            capture_output=True,
            timeout=60,
        )

    missing = validate()
    assert missing.returncode == 1 and "anvil-fixture-sdk" in missing.stderr
    assert not cache.exists()
    for engine in ("rust", "python"):
        failed = run(engine, "check")
        assert failed.returncode and "anvil-fixture-sdk" in failed.stderr, failed.stderr
        assert not (root / "results").exists() and not cache.exists()
    first = run("rust", "auto", "bar")
    assert first.returncode == 0, first.stderr
    assert "Dependencies ready" in first.stderr
    ready = validate()
    assert ready.returncode == 0, ready.stderr
    (first_target,) = (root / "results/mixed").glob("*/targets/*.json")
    prefix = json.loads(first_target.read_bytes())["entities"][0]["tasks"][0]["result"][
        "prefix"
    ]
    assert Path(prefix).parent.samefile(cache)
    assert (Path(prefix) / "pyvenv.cfg").is_file()
    assert len(list(cache.rglob("anvil_fixture_sdk"))) == 1

    def manage(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [aws.BINARY.with_name("anvil" + aws.BINARY.suffix), "cache", *args],
            env=environment,
            cwd=root,
            encoding="utf-8",
            capture_output=True,
            timeout=60,
        )

    (sdk,) = cache.rglob("anvil_fixture_sdk")
    sentinel = sdk / "old.txt"
    sentinel.touch()
    for operation in ("clean", "refresh"):
        preview = manage(operation, "--dry-run")
        assert preview.returncode == 0 and "1 selected" in preview.stdout, preview
        assert sentinel.exists()
    refreshed = manage("refresh")
    assert refreshed.returncode == 0, refreshed.stderr
    assert not sentinel.exists()
    # Exercise uv --refresh with only the local wheel available.
    environment.pop("UV_OFFLINE")
    sentinel.touch()
    refreshed = manage("refresh")
    assert refreshed.returncode == 0, refreshed.stderr
    assert not sentinel.exists()
    wheel.unlink()
    environment["PATH"] = str(root)
    failed_refresh = manage("refresh")
    assert failed_refresh.returncode and "uv on PATH" in failed_refresh.stderr
    (marker,) = cache.glob("*/.anvil-provider-cache.json")
    for engine in ("python", "rust"):
        old = time.time() - 40 * 86400
        os.utime(marker, (old, old))
        preview = manage("gc", "--dry-run")
        assert preview.returncode == 0 and "1 selected" in preview.stdout, preview
        result = run(engine, "check")
        assert result.returncode == 0, result.stderr
        assert "Dependencies ready" not in result.stderr
        recent = manage("gc", "--days", "1")
        assert recent.returncode == 0 and "0 selected" in recent.stdout, recent
        assert sdk.is_dir()
    old = time.time() - 10 * 86400
    os.utime(marker, (old, old))
    collected = manage("gc", "--days", "7")
    assert collected.returncode == 0 and "1 selected" in collected.stdout, collected
    assert not sdk.exists()
    cleaned = manage("clean")
    assert cleaned.returncode == 0 and "0 selected" in cleaned.stdout, cleaned
    assert not list(cache.glob("*/pyvenv.cfg"))
    assert (root / "uv-cache").is_dir()
    summaries = list((root / "results/mixed").glob("*/summary.json"))
    assert len(summaries) == 3
    for path in summaries:
        summary = json.loads(path.read_bytes())
        assert summary["benchmark"]["dependency_preparation_seconds"] > 0
        (target,) = list((path.parent / "targets").glob("*.json"))
        assert (
            json.loads(target.read_bytes())["entities"][0]["tasks"][0]["result"][
                "installed"
            ]
            is True
        )


def test_native_bypass(workflow_config: Path, aws_environment: dict[str, str]) -> None:
    aws.configure_aws(workflow_config, regions=["us-east-1"], tasks=[{"name": "noop"}])
    root = workflow_config.parent
    result = aws.standalone_cli(
        workflow_config,
        {**aws_environment, "ANVIL_DEPENDENCY_DIR": str(root / "packages")},
        "run",
        "--config-file",
        workflow_config.name,
        "--dependencies",
        "auto",
        "--benchmark",
        "--progress",
        "bar",
    )
    assert result.returncode == 0, result.stderr
    assert "native providers" in result.stderr
    assert not (root / "packages").exists()
    (path,) = (root / "results/mixed").glob("*/summary.json")
    assert (
        json.loads(path.read_bytes())["benchmark"]["dependency_preparation_seconds"]
        == 0
    )
