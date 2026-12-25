"""Check the installed interpreter search without connecting to any providers."""

import os
import subprocess
import sys
import venv
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "rust/target/release" / ("anvil.exe" if os.name == "nt" else "anvil")


@pytest.mark.parametrize("source", ["project", "active", "path", "explicit"])
def test_optional_interpreter(tmp_path: Path, source: str) -> None:
    """Use a real environment and record even a short interpreter probe."""
    root = tmp_path / (".venv" if source == "project" else "adapter")
    venv.EnvBuilder(with_pip=False).create(root)
    scripts = root / ("Scripts" if os.name == "nt" else "bin")
    environment = os.environ.copy()
    for key in ("ANVIL_PYTHON", "VIRTUAL_ENV", "ANVIL_RUST_ENGINE"):
        environment.pop(key, None)
    environment["PATH"] = str(scripts if source == "path" else tmp_path)
    if source == "active":
        environment["VIRTUAL_ENV"] = str(root)
    if source == "explicit":
        environment["ANVIL_PYTHON"] = str(
            scripts / ("python.exe" if os.name == "nt" else "python")
        )
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(tmp_path), str(ROOT / "src"), *filter(None, sys.path)]
    )
    (tmp_path / "sitecustomize.py").write_text(
        "from pathlib import Path\nPath(__file__).with_name('started').touch()\n",
        encoding="utf-8",
    )
    marker = tmp_path / "started"
    (tmp_path / "credentials.json").write_text(
        '{"type":"authorized_user","client_id":"fixture","client_secret":"fixture","refresh_token":"fixture"}',
        encoding="utf-8",
    )
    (tmp_path / "native.yaml").write_text(
        """schema_version: 2
targets:
  - name: native
    provider: {name: gcp, mode: projects, options: {credentials_path: credentials.json}}
    include: [wheel-fixture]
    regions: [us-central1]
    tasks: [{name: noop}]
""",
        encoding="utf-8",
    )

    def invoke(*args: str) -> str:
        result = subprocess.run(
            [CLI, *args],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    invoke("run", "--config-file", "native.yaml", "--dry-run")
    assert not marker.exists()
    listing = invoke("list", "--tasks")
    assert marker.exists()
    assert "get_organization_structure" in listing
    assert listing.count("count_vpc") == 1
    invoke("validate", "--providers", "aws")
