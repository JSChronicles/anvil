"""Exercise the standalone profile resolver without live credentials."""

import json
import os
from pathlib import Path

import pytest
from test_aws_workflow import standalone_cli
from test_standalone_cloud import cloud_config


def profile_environment() -> dict[str, str]:
    """Isolate profile tests from user settings and credentials."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("DD_", "FIXTURE_", "ANVIL_CONFIG"))
    }


@pytest.mark.parametrize("profile", ["example", "default"])
def test_profile_precedence(tmp_path: Path, profile: str) -> None:
    """A missing-key response identifies the selected profile without network access."""
    config = cloud_config(tmp_path, "datadog", "organization", "list_user")
    doc = json.loads(config.read_bytes())
    options = doc["targets"][0]["provider"]["options"]
    if profile != "default":
        options["profile"] = " example "
    config.write_text(json.dumps(doc), encoding="utf-8")
    env = profile_environment()
    home = tmp_path / "home"
    env.update(HOME=str(home), USERPROFILE=str(home))
    for label, path in [
        ("USER", home / ".anvil/anvil.toml"),
        ("HIDDEN", tmp_path / ".anvil/anvil.toml"),
        ("LOCAL", tmp_path / "anvil.toml"),
        ("PROJECT", tmp_path / "pyproject.toml"),
        ("OVERRIDE", tmp_path / "other.toml"),
    ]:
        path.parent.mkdir(parents=True, exist_ok=True)
        prefix = "tool.anvil." if label == "PROJECT" else ""
        path.write_text(
            f'[{prefix}providers.datadog.{profile}]\nsite = "datadoghq.eu"\n'
            f'api_key_env = " FIXTURE_{label}_KEY "\napp_key_env = "FIXTURE_APP_KEY"\n',
            encoding="utf-8",
        )
        if label == "OVERRIDE":
            env["ANVIL_CONFIG"] = str(path)
        result = standalone_cli(
            config, env, "validate", "--config-file", config.name, "--auth"
        )
        assert result.returncode == 1, result.stderr
        message = json.loads(result.stdout)["auth"][0]["message"]
        assert f"FIXTURE_{label}_KEY" in message and "FIXTURE_APP_KEY" in message


def test_profile_errors_and_inline_options(tmp_path: Path) -> None:
    """Reject ambiguous or malformed profiles and never echo credential values."""
    config = cloud_config(tmp_path, "datadog", "organization", "list_user")
    doc = json.loads(config.read_bytes())
    env = profile_environment()
    path = tmp_path / "anvil.toml"

    def validate(**options: str):
        doc["targets"][0]["provider"]["options"] = options
        config.write_text(json.dumps(doc), encoding="utf-8")
        return standalone_cli(config, env, "validate", "--config-file", config.name)

    for source in [
        "[providers.datadog.other]",
        '[providers.datadog.prod]\napi_key="secret-value"',
        "[providers.datadog.prod]\nsite=42",
        '[providers.datadog.prod]\nsite="secret-value',
    ]:
        path.write_text(source, encoding="utf-8")
        result = validate(profile="prod")
        assert result.returncode == 1
        assert "secret-value" not in result.stderr + result.stdout
    assert validate(site="datadoghq.com").returncode == 0
    assert "cannot be combined" in validate(profile="prod", site="datadoghq.com").stderr
