"""Exercise the uv bootstrap without network access or executing fixture bytes."""

import hashlib
import io
import os
from pathlib import Path
from zipfile import ZipFile

import pytest

from anvil import _uv


@pytest.fixture
def no_uv(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("ANVIL_UV_DOWNLOADS", "UV_OFFLINE", "UV_NO_INDEX"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(_uv.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        _uv, "urlopen", lambda *args, **kwargs: pytest.fail("unexpected network access")
    )


@pytest.mark.usefixtures("no_uv")
@pytest.mark.parametrize(
    ("flag", "value"),
    [("UV_OFFLINE", "1"), ("UV_NO_INDEX", "true"), ("ANVIL_UV_DOWNLOADS", "never")],
)
def test_download_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str, value: str
) -> None:
    monkeypatch.setenv(flag, value)
    with pytest.raises(RuntimeError, match="downloads are disabled"):
        _uv.resolve(tmp_path, print)
    assert not list(tmp_path.iterdir())


@pytest.mark.usefixtures("no_uv")
def test_existing_uv_preferred(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    executable = tmp_path / "uv"
    monkeypatch.setattr(_uv.shutil, "which", lambda name: str(executable))
    monkeypatch.setattr(
        _uv.subprocess, "check_output", lambda *args, **kwargs: "uv 0.14.0"
    )
    assert _uv.resolve(tmp_path, print) == executable
    assert not list(tmp_path.iterdir())


@pytest.mark.usefixtures("no_uv")
def test_verified_download_and_offline_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "uv.exe" if os.name == "nt" else "uv"
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as package:
        package.writestr(f"uv-{_uv._VERSION}.data/scripts/{name}", b"fixture")
        package.writestr("../unexpected", b"other")
    payload = buffer.getvalue()
    monkeypatch.setattr(_uv, "platform_tags", lambda: iter(["sample"]))
    monkeypatch.setattr(
        _uv, "_WHEELS", {"sample": ("fixture", hashlib.sha256(payload).hexdigest())}
    )
    downloads = []

    def fetch(url: str, timeout: int) -> io.BytesIO:
        downloads.append(url)
        return io.BytesIO(payload)

    monkeypatch.setattr(_uv, "urlopen", fetch)
    monkeypatch.setattr(
        _uv.subprocess, "check_output", lambda *args, **kwargs: f"uv {_uv._VERSION}"
    )
    path = _uv.resolve(tmp_path, print)
    assert path.read_bytes() == b"fixture"
    assert not list(tmp_path.rglob("unexpected"))
    monkeypatch.setenv("UV_OFFLINE", "1")
    assert _uv.resolve(tmp_path, print) == path
    assert downloads == ["fixture"]


@pytest.mark.usefixtures("no_uv")
def test_corrupt_download_never_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_uv, "platform_tags", lambda: iter(["sample"]))
    monkeypatch.setattr(_uv, "_WHEELS", {"sample": ("fixture", "0" * 64)})
    monkeypatch.setattr(_uv, "urlopen", lambda *args, **kwargs: io.BytesIO(b"invalid"))
    monkeypatch.setattr(
        _uv, "_compatible", lambda *args, **kwargs: pytest.fail("unverified execution")
    )
    with pytest.raises(RuntimeError, match="checksum"):
        _uv.resolve(tmp_path, print)
    assert not any(path.is_file() for path in tmp_path.rglob("*"))
