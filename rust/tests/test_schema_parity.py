"""Compare the native schema checker with Anvil's Python validator."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from anvil import validators
from anvil._cli_launcher import _find_frontend

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def native_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    if _find_frontend() is None:
        pytest.skip("build the Rust CLI in release mode first")
    monkeypatch.setenv("ANVIL_CLI_NATIVE", "1")


def _native_accepts(config: dict) -> bool:
    return validators._rust_accepts_config(
        config=config,
        schema=validators._load_targets_schema(),
        registry=validators._build_schema_registry(),
    )


def test_rust_accepts_shipped_config(
    native_schema: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = yaml.safe_load((ROOT / "yaml" / "noop.yaml").read_text(encoding="utf-8"))

    def unexpected_python_validation(*args: object, **kwargs: object) -> None:
        pytest.fail("Rust should accept the shipped noop config directly")

    monkeypatch.setattr(
        validators, "Draft202012Validator", unexpected_python_validation
    )
    validators.validate_config_schema(config=config)


def test_rust_accepts_checked_in_yaml_examples(native_schema: None) -> None:
    config_paths = sorted(
        path
        for directory in (ROOT / "yaml", ROOT / "examples")
        for path in directory.iterdir()
        if path.suffix in {".yaml", ".yml"}
    )
    assert config_paths
    for path in config_paths:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert _native_accepts(config), path


@pytest.mark.parametrize(
    "changes",
    [
        {"max_parallel_regions": 9},
        {"max_workers": True},
        {"include": ["example", "example"]},
        {
            "tasks": [
                {
                    "name": "noop",
                    "dependency_data": {"output": {"task_id": "x", "path": "bogus"}},
                }
            ]
        },
    ],
)
def test_rust_rejects_invalid_config_with_same_diagnostics(
    native_schema: None, monkeypatch: pytest.MonkeyPatch, changes: dict
) -> None:
    config = yaml.safe_load((ROOT / "yaml" / "noop.yaml").read_text(encoding="utf-8"))
    config["targets"][0].update(changes)

    assert not _native_accepts(config)
    with pytest.raises(ValueError) as native:
        validators.validate_config_schema(config=config)
    monkeypatch.delenv("ANVIL_CLI_NATIVE")
    with pytest.raises(ValueError) as python:
        validators.validate_config_schema(config=config)
    assert str(native.value) == str(python.value)


@pytest.mark.parametrize("metadata", [{42: "non-string key"}, {"threshold": 0.5}])
def test_nonportable_yaml_values_use_python_schema_validator(
    native_schema: None, metadata: dict
) -> None:
    config = yaml.safe_load((ROOT / "yaml" / "noop.yaml").read_text(encoding="utf-8"))
    config["targets"][0]["metadata"] = metadata

    assert not _native_accepts(config)
    validators.validate_config_schema(config=config)


def test_offline_batch_validation(tmp_path: Path) -> None:
    """Reject the entire batch before starting any task or creating results."""
    import os
    import subprocess

    frontend = _find_frontend()
    if frontend is None:
        pytest.skip("build the Rust CLI in release mode first")
    (tmp_path / ".git").mkdir()
    env = dict(os.environ, PATH=str(tmp_path), ANVIL_PYTHON="", VIRTUAL_ENV="")
    env.pop("ANVIL_RUST_ENGINE", None)

    def invoke(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [frontend, *args],
            cwd=tmp_path,
            env=env,
            text=True,
            capture_output=True,
            timeout=30,
        )

    valid = """schema_version: 2
targets:
  - name: sample
    provider: {name: aws, mode: organization}
    metadata: {threshold: 0.5}
    tasks: [{name: noop}]
"""
    (tmp_path / "first.yaml").write_text(valid, encoding="utf-8")
    last = tmp_path / "last.yaml"
    files = ("--config-file", "first.yaml", "last.yaml")
    last.write_text(valid, encoding="utf-8")
    result = invoke("validate", "--log-level", "DEBUG", *files)
    assert result.returncode == 0, result.stderr
    assert "no worker needed" in result.stderr
    assert result.stdout.count("passed configuration validation") == 2
    last.write_text("targets: [", encoding="utf-8")
    result = invoke("validate", *files)
    assert result.returncode == 1 and "last.yaml: invalid YAML" in result.stderr
    last.write_text(
        valid.replace("schema_version: 2", "schema_version: secret-value"),
        encoding="utf-8",
    )
    result = invoke("validate", *files)
    assert result.returncode == 1 and "/schema_version" in result.stderr
    assert "secret-value" not in result.stderr
    last.write_text(
        valid.replace(
            "[{name: noop}]",
            "[{name: noop, id: a, depends_on: [b]}, {name: noop, id: b, depends_on: [a]}]",
        ),
        encoding="utf-8",
    )
    for command in (("validate",), ("run", "--dry-run", "--engine", "rust")):
        result = invoke(*command, *files)
        assert result.returncode == 1
        assert "last.yaml" in result.stderr and "cycle" in result.stderr
    assert not (tmp_path / "results").exists()
    quiet = invoke("validate", "--quiet", *files)
    assert quiet.returncode == 1 and not quiet.stdout and not quiet.stderr
