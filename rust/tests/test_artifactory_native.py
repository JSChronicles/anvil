"""Check the native Artifactory plan without connecting to a server."""

import json
import os
import subprocess
from pathlib import Path

from parity_artifacts import assert_provider_logs

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "rust/target/release" / ("anvil.exe" if os.name == "nt" else "anvil")


def test_instance_validation(tmp_path: Path) -> None:
    """Validate profile resolution, target filters and credential handling."""
    (tmp_path / ".git").mkdir()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("ANVIL_", "VIRTUAL_ENV", "JFROG_"))
    }
    env.update(PATH=str(tmp_path), HOME=str(tmp_path), USERPROFILE=str(tmp_path))

    def validate(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [CLI, "validate", "--config-file", "service.yaml", *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

    config = tmp_path / "service.yaml"
    config.write_bytes(next((ROOT / "examples").glob("33-*.yaml")).read_bytes())
    assert validate().returncode == 0
    target = {
        "name": "fixture",
        "provider": {
            "name": "jfrogartifactory",
            "mode": "instance",
            "options": {"profile": "fixture"},
        },
        "include": ["public"],
        "tasks": [
            {"name": name}
            for name in (
                "list_artifact",
                "list_build",
                "list_permission",
                "list_repository",
            )
        ],
    }
    config.write_text(
        json.dumps({"schema_version": 2, "targets": [target]}), encoding="utf-8"
    )
    profile = tmp_path / "anvil.toml"
    profile.write_text(
        '[providers.jfrogartifactory.fixture]\nurl="https://example.invalid/custom"\ntoken_env="JFROG_FIXTURE"\n',
        encoding="utf-8",
    )
    assert validate().returncode == 0
    missing = validate("--auth")
    assert missing.returncode == 1
    assert_provider_logs(missing.stderr, "jfrogartifactory", "fixture", auth="failed")
    env["JFROG_FIXTURE"] = "fixture-secret"
    result = validate("--auth", "--include", "public")
    assert (
        result.returncode == 0 and "fixture-secret" not in result.stdout + result.stderr
    )
    assert_provider_logs(result.stderr, "jfrogartifactory", "fixture")
    assert validate("--auth", "--exclude", "public").returncode == 1
    profile.write_text(
        '[providers.jfrogartifactory.fixture]\nurl="https://user:fixture-secret@example.invalid"\n',
        encoding="utf-8",
    )
    invalid = validate()
    assert invalid.returncode == 1 and "fixture-secret" not in invalid.stderr
