"""Smoke-test an installed Anvil wheel from an isolated working directory."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import sysconfig
from contextlib import chdir
from importlib.metadata import distribution
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from anvil import cli
from anvil._rust_engine import _find_executable


def _run_result(workspace: Path, config: Path, *, engine: str | None) -> None:
    """Verify the artifacts and provenance written by the selected engine."""
    (run,) = (workspace / "results" / config.stem).iterdir()
    summary = json.loads((run / "summary.json").read_text(encoding="utf-8"))
    assert summary["state"] == "completed_success", summary
    assert summary.get("engine") == engine, summary
    (target_summary,) = summary["targets"]
    assert target_summary["total_tasks"] == 1, target_summary
    target = json.loads((run / "targets" / "smoke.json").read_text(encoding="utf-8"))
    (entity,) = target["entities"]
    (task,) = entity["tasks"]
    assert task["result"] == {
        "message": "noop",
        "execution_target_id": "wheel-fixture",
        "dry_run": True,
    }, task
    rows = [
        json.loads(line)
        for line in (run / "results.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [row["record_type"] for row in rows] == ["entity", "task"], rows
    assert all(row.get("engine") == engine for row in rows), rows


def main() -> None:
    """Verify the default Python path and, when present, the bundled Rust engine."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel_kind", choices=("portable", "native"))
    args = parser.parse_args()
    scripts = Path(sysconfig.get_path("scripts"))
    executable = scripts / ("anvil.exe" if os.name == "nt" else "anvil")
    installed_cli = Path(cli.__file__).resolve()
    wheel_cli = Path(str(distribution("anvil").locate_file("anvil/cli.py")))
    assert installed_cli == wheel_cli.resolve(), installed_cli
    bundled_directory = installed_cli.with_name("_bin")
    from anvil.providers.gcp.provider import GcpSessionFactory

    environment = {
        name: value
        for name, value in os.environ.items()
        if name.upper() not in {"ANVIL_RUST_ENGINE", "PYTHONPATH"}
    }
    environment["PATH"] = str(scripts)
    with (
        TemporaryDirectory() as directory,
        chdir(directory),
        patch.dict(os.environ, environment, clear=True),
    ):
        workspace = Path(directory)
        credentials = workspace / "fixture-adc.json"
        credentials.write_text(
            json.dumps(
                {
                    "type": "authorized_user",
                    "client_id": "wheel-fixture",
                    "client_secret": "wheel-fixture",
                    "refresh_token": "wheel-fixture",
                }
            ),
            encoding="utf-8",
        )
        document = json.dumps(
            {
                "schema_version": 2,
                "targets": [
                    {
                        "name": "smoke",
                        "provider": {
                            "name": "gcp",
                            "mode": "projects",
                            "options": {"credentials_path": str(credentials)},
                        },
                        "include": ["wheel-fixture"],
                        "regions": ["us-central1"],
                        "tasks": [{"name": "noop"}],
                    }
                ],
            }
        )
        subprocess.run([str(executable), "--version"], check=True, timeout=60)
        subprocess.run([str(executable), "validate", "--quiet"], check=True, timeout=60)
        python_config = workspace / "python.yaml"
        python_config.write_text(document, encoding="utf-8")
        with (
            patch.object(
                GcpSessionFactory, "_build_credentials", return_value=object()
            ),
            patch.object(
                sys,
                "argv",
                ["anvil", "run", "--config-file", str(python_config), "--dry-run"],
            ),
        ):
            try:
                cli.main()
            except SystemExit as error:
                assert error.code == 0, error
        _run_result(workspace, python_config, engine=None)

        if args.wheel_kind == "native":
            engine = Path(_find_executable())
            assert engine.parent == bundled_directory, engine
            rust_config = workspace / "rust.yaml"
            rust_config.write_text(document, encoding="utf-8")
            subprocess.run(
                [
                    str(executable),
                    "run",
                    "--config-file",
                    str(rust_config),
                    "--engine",
                    "rust",
                    "--dry-run",
                ],
                check=True,
                timeout=60,
            )
            _run_result(workspace, rust_config, engine="rust")
        else:
            assert not bundled_directory.exists(), bundled_directory


if __name__ == "__main__":
    main()
