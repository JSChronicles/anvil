"""Compare the native public parser with the portable Python command."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from anvil._cli_launcher import _find_frontend, package_version


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--help"],
        ["--version"],
        ["--vers"],
        ["missing"],
        ["cache", "--help"],
        ["cache", "unknown"],
        ["cache", "clean", "--invalid"],
        ["cache", "gc", "--days", "0"],
        ["cache", "gc", "--days=-5"],
        ["cache", "gc", "--days", "invalid"],
        ["cache", "clean", "--days", "30"],
        ["cache", "refresh", "--days", "30"],
        ["--unknown"],
        ["--unknown", "--help"],
        ["run", "-h"],
        ["run", "--engine", "invalid"],
        ["run", "--config-file", "example.yaml", "--dependencies", "invalid"],
        ["results", "--dependencies", "auto"],
        ["validate", "--dependencies", "auto"],
        ["run", "--unknown"],
        ["run", "--config-file"],
        ["run", "--config-file", "first path.yaml", "second.yaml", "--unknown"],
        [
            "run",
            "--config-file=example.yaml",
            "--inc",
            "one",
            "two",
            "--eng",
            "invalid",
        ],
        [
            "run",
            "--config-file",
            "example.yaml",
            "--include",
            "one",
            "--exclude",
            "two",
        ],
        ["list", "--help"],
        ["list", "--providers=false"],
        ["list", "--tasks", "--processors"],
        ["list", "--tasks", "one", "two", "--detail"],
        ["list", "--tasks", "noopener"],
        ["validate", "--help"],
        ["validate", "--auth"],
        ["results", "--help"],
        ["results", "--limit", "-1_000"],
        ["results", "--limit", "no"],
        ["results", "--limit=٠"],
        ["results", "--json", "--jsonl"],
        ["results", "--rerun", "--fields", "target", "--limit", "3"],
        ["results", "--processor", "report"],
        [
            "results",
            "--processor",
            "report",
            "--results-dir",
            "a path",
            "--region",
            "west",
        ],
        ["results", "--results-dir", "a path"],
        ["results", "--output", "unused"],
        ["results", "--res"],
    ],
)
def test_native_cli_args_match_python(args: list[str], tmp_path: Path) -> None:
    frontend = _find_frontend()
    if frontend is None:
        pytest.skip("build the Rust CLI in release mode first")
    environment = {
        **os.environ,
        "COLUMNS": "80",
        "PYTHON_COLORS": "0",
        "ANVIL_CLI_PY_MINOR": str(sys.version_info.minor),
        "ANVIL_CLI_PY_MICRO": str(sys.version_info.micro),
    }
    expected = subprocess.run(
        [sys.executable, "-P", "-m", "anvil.cli", *args],
        env=environment,
        capture_output=True,
        timeout=20,
    )
    # Help and diagnostics must work even when the interpreter cannot be run.
    actual = subprocess.run(
        [
            str(frontend),
            "--python-bridge",
            str(tmp_path / "absent-python"),
            package_version("anvil"),
            *args,
        ],
        env=environment,
        capture_output=True,
        timeout=20,
    )
    assert (actual.returncode, actual.stdout, actual.stderr) == (
        expected.returncode,
        expected.stdout,
        expected.stderr,
    )


def test_native_parser_dispatches_typed_arguments_without_argparse(
    tmp_path: Path,
) -> None:
    frontend = _find_frontend()
    if frontend is None:
        pytest.skip("build the Rust CLI in release mode first")
    (tmp_path / "sitecustomize.py").write_text(
        "import argparse\n"
        "def unexpected_parse(*args, **kwargs):\n"
        "    raise AssertionError('Python should receive already parsed arguments')\n"
        "argparse.ArgumentParser.parse_args = unexpected_parse\n",
        encoding="utf-8",
    )
    path = tmp_path / "results with spaces.jsonl"
    path.write_text('{"status":"success"}\n{"status":"error"}\n', encoding="utf-8")
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(tmp_path), environment.get("PYTHONPATH")))
    )
    result = subprocess.run(
        [
            str(frontend),
            "--python-bridge",
            sys.executable,
            package_version("anvil"),
            "results",
            "--results-file",
            str(path),
            "--limit=١",
            "--jsonl",
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert (result.returncode, result.stdout, result.stderr) == (
        0,
        '{"status":"success"}\n',
        "",
    )
