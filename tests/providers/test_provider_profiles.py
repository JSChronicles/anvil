from __future__ import annotations

from pathlib import Path

import pytest

from anvil.provider_profiles import (
    ANVIL_CONFIG_ENV,
    ANVIL_CONFIG_PATH,
    ProviderProfileConfig,
    ProviderProfileResolver,
)


def test_provider_profile_config_uses_anvil_config_environment_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "profiles.toml"
    config_path.write_text(
        '[providers.github.work]\ntoken_env = "OVERRIDE_TOKEN"\n', encoding="utf-8"
    )
    (tmp_path / "pyproject.toml").write_text(
        '[tool.anvil.providers.github.work]\ntoken_env = "PROJECT_TOKEN"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(ANVIL_CONFIG_ENV, str(config_path))

    assert ProviderProfileConfig().path == config_path
    assert ProviderProfileConfig().load(provider_name="github") == {
        "work": {"token_env": "OVERRIDE_TOKEN"}
    }


def test_provider_profile_config_defaults_to_anvil_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.delenv(ANVIL_CONFIG_ENV, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    assert ProviderProfileConfig().path == tmp_path / ".anvil" / "anvil.toml"


def test_provider_profile_config_discovers_project_then_user_profiles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.delenv(ANVIL_CONFIG_ENV, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    root_config = project / "anvil.toml"
    project_config = project / ANVIL_CONFIG_PATH
    user_config = tmp_path / ANVIL_CONFIG_PATH
    for path, token_env in (
        (root_config, "ROOT_TOKEN"),
        (project_config, "PROJECT_TOKEN"),
        (user_config, "USER_TOKEN"),
    ):
        path.parent.mkdir(exist_ok=True)
        path.write_text(
            f'[providers.github.work]\ntoken_env = "{token_env}"\n', encoding="utf-8"
        )
    pyproject = project / "pyproject.toml"
    pyproject.write_text(
        '[tool.anvil.providers.github.work]\ntoken_env = "PYPROJECT_TOKEN"\n',
        encoding="utf-8",
    )
    config = ProviderProfileConfig()

    assert config.path == pyproject
    assert config.load(provider_name="github") == {
        "work": {"token_env": "PYPROJECT_TOKEN"}
    }

    pyproject.write_text('[project]\nname = "example"\n', encoding="utf-8")
    assert config.path == root_config
    assert config.load(provider_name="github") == {"work": {"token_env": "ROOT_TOKEN"}}

    root_config.unlink()
    assert config.path == project_config
    assert config.load(provider_name="github") == {
        "work": {"token_env": "PROJECT_TOKEN"}
    }

    child = project / "child"
    child.mkdir()
    monkeypatch.chdir(child)
    assert config.path == user_config
    assert config.load(provider_name="github") == {"work": {"token_env": "USER_TOKEN"}}


def test_provider_profile_config_ignores_legacy_default_filename(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.delenv(ANVIL_CONFIG_ENV, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    for directory in (project, tmp_path):
        legacy_path = directory / ".anvil" / "config.toml"
        legacy_path.parent.mkdir()
        legacy_path.write_text(
            '[providers.github.work]\ntoken_env = "OLD_TOKEN"\n', encoding="utf-8"
        )

    assert ProviderProfileConfig().load(provider_name="github") == {}


def test_provider_profile_config_loads_only_requested_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(ANVIL_CONFIG_ENV, raising=False)
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[providers.github.work]\ntoken_env = " GITHUB_WORK_TOKEN "\n'
        '[providers.gitlab.work]\ntoken_env = "GITLAB_WORK_TOKEN"\n',
        encoding="utf-8",
    )

    profiles = ProviderProfileConfig(path=config_path).load(
        provider_name="github", supported_options={"token_env"}
    )

    assert profiles == {"work": {"token_env": "GITHUB_WORK_TOKEN"}}


def test_provider_profile_config_returns_empty_for_missing_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(ANVIL_CONFIG_ENV, raising=False)

    profiles = ProviderProfileConfig(path=tmp_path / "missing.toml").load(
        provider_name="github"
    )

    assert profiles == {}


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        ("providers = []\n", "key 'providers' must be a table"),
        ('[providers]\ngithub = "invalid"\n', "Provider 'github'.*must be a table"),
        ('[providers.github]\nwork = "invalid"\n', "profile 'work'.*must be a table"),
        (
            '[providers.github.work]\ntoken_env = "TOKEN"\nunknown = "value"\n',
            "unsupported option 'unknown'",
        ),
        ('[providers.github.work]\ntoken_env = "  "\n', "must be a non-empty string"),
        ("[providers.github.work]\napp_id = 123\n", "must be a non-empty string"),
    ],
)
def test_provider_profile_config_rejects_invalid_schema(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, contents: str, message: str
) -> None:
    monkeypatch.delenv(ANVIL_CONFIG_ENV, raising=False)
    config_path = tmp_path / "config.toml"
    config_path.write_text(contents, encoding="utf-8")

    with pytest.raises(RuntimeError, match=message):
        ProviderProfileConfig(path=config_path).load(
            provider_name="github", supported_options={"token_env", "app_id"}
        )


def test_provider_profile_resolver_expands_named_profile_and_passthrough(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[providers.cloudflare.work]\napi_token_env = "WORK_TOKEN"\n', encoding="utf-8"
    )
    resolver = ProviderProfileResolver(
        provider_name="cloudflare",
        profile_options={"api_token_env", "base_url"},
        config=ProviderProfileConfig(path=config_path),
    )

    options = resolver.resolve({"profile": "work", "account_id": "account"})

    assert options == {"api_token_env": "WORK_TOKEN", "account_id": "account"}


def test_provider_profile_resolver_uses_default_without_inline_profile_options(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[providers.datadog.default]\nsite = "datadoghq.eu"\n', encoding="utf-8"
    )
    resolver = ProviderProfileResolver(
        provider_name="datadog",
        profile_options={"site"},
        config=ProviderProfileConfig(path=config_path),
    )

    assert resolver.resolve({}) == {"site": "datadoghq.eu"}
    assert resolver.resolve({"site": "datadoghq.com"}) == {"site": "datadoghq.com"}


def test_provider_profile_resolver_rejects_missing_or_mixed_profile(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[providers.gitlab.work]\ntoken_env = "GITLAB_TOKEN"\n', encoding="utf-8"
    )
    resolver = ProviderProfileResolver(
        provider_name="gitlab",
        profile_options={"token_env"},
        config=ProviderProfileConfig(path=config_path),
    )

    with pytest.raises(RuntimeError, match="profile 'missing' was not found"):
        resolver.resolve({"profile": "missing"})
    with pytest.raises(ValueError, match="cannot be combined.*token_env"):
        resolver.resolve({"profile": "work", "token_env": "OTHER_TOKEN"})
