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
        "from pathlib import Path\n"
        "with Path(__file__).with_name('started').open('a') as log: log.write('x')\n",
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
    assert marker.read_text() == "x"
    assert "get_organization_structure" in listing
    assert listing.splitlines().count("  - count_vpc") == 1
    invoke("validate", "--providers", "aws")
    assert marker.read_text() == "xx"


def test_native_inventory(tmp_path: Path) -> None:
    """Use an isolated project with no interpreter candidates."""
    (tmp_path / ".git").mkdir()
    env = dict(
        os.environ,
        PATH=str(tmp_path),
        VIRTUAL_ENV="",
        ANVIL_PYTHON="",
        ANVIL_DEV_ROOT=str(tmp_path),
        ANVIL_COMPONENT_ROOT="",
    )

    def invoke(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [CLI, *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    for kind, name in (
        ("--providers", "aws"),
        ("--tasks", "count_vpc"),
        ("--processors", "html_report"),
    ):
        listing = invoke("list", kind)
        assert listing.returncode == 0 and name in listing.stdout
        assert invoke("validate", kind).returncode == 0
        if kind != "--providers":
            assert (
                "Native execution:" not in invoke("list", kind, name, "--detail").stdout
            )
            detail = invoke("list", kind, name, "--detail", "--log-level", "DEBUG")
            assert "Native execution: yes" in detail.stdout
    tasks = tmp_path / "providers/aws/tasks"
    tasks.mkdir(parents=True)
    (tasks / "custom.rs").touch()
    assert "custom" in invoke("list", "--tasks").stdout
    (tasks / "count_vpc.rs").touch()
    duplicate = invoke("list", "--tasks")
    assert duplicate.returncode == 1 and "duplicate task" in duplicate.stderr


def test_catalog_plugin(tmp_path: Path) -> None:
    """An installed entry point is visible and cannot shadow a native task."""
    package = tmp_path / "fixture_tasks"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "demo.py").write_text("def run(**kwargs): pass\n", encoding="utf-8")
    info = tmp_path / "fixture-1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: fixture\nVersion: 1\n", encoding="utf-8")
    (info / "entry_points.txt").write_text(
        "[anvil.providers.tasks]\nfixture = fixture_tasks\n", encoding="utf-8"
    )
    env = dict(
        os.environ,
        ANVIL_PYTHON=sys.executable,
        PYTHONPATH=os.pathsep.join([str(tmp_path), str(ROOT / "src")]),
    )

    def detail(name: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [CLI, "list", "--tasks", name, "--detail", "--log-level", "DEBUG"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    assert "Native execution: no" in detail("demo").stdout
    assert "Native execution: yes" in detail("count_vpc").stdout
    (package / "count_vpc.py").touch()
    collision = detail("count_vpc")
    assert collision.returncode == 1 and "Ambiguous task" in collision.stderr


def test_batch_validates_every_python_target_before_execution(tmp_path: Path) -> None:
    """A failure in the last adapter prevents earlier targets from running."""
    env = dict(
        os.environ,
        ANVIL_PYTHON=sys.executable,
        PYTHONPATH=os.pathsep.join([str(tmp_path), str(ROOT / "src")]),
    )
    (tmp_path / "sitecustomize.py").write_text(
        "import sys\n"
        "if 'anvil._target_worker' in sys.orig_argv:\n"
        "    with open('workers','a') as file: file.write('x')\n",
        encoding="utf-8",
    )
    config = tmp_path / "mixed.yaml"
    config.write_text(
        """schema_version: 2
targets:
  - name: first
    provider: {name: pagerduty, mode: account, options: {api_url: 'https://one.invalid'}}
    tasks: [{name: noop}]
  - name: second
    provider: {name: pagerduty, mode: account, options: {api_url: 'https://two.invalid'}}
    tasks: [{name: missing_fixture_task}]
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            CLI,
            "run",
            "--engine",
            "rust",
            "--dry-run",
            "--dependencies",
            "off",
            "--config-file",
            config.name,
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 1 and "missing_fixture_task" in result.stderr
    assert (tmp_path / "workers").read_text() == "x"
    assert not (tmp_path / "results").exists()
