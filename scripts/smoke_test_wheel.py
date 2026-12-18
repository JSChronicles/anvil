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
from anvil._cli_launcher import _find_frontend
from anvil._rust_engine import _find_executable
from anvil.processors import (
    html_report,
    inactive_account_html_report,
    non_org_cloudtrail_html_report,
)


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
    assert "<title>Smoke</title>" in html_report._build_html(
        title="Smoke", records=[], summary={}
    )
    assert "<title>Smoke</title>" in inactive_account_html_report._build_html(
        title="Smoke", rows=[], generated_at=""
    )
    assert "<title>Smoke</title>" in non_org_cloudtrail_html_report._build_html(
        title="Smoke", rows=[], generated_at="", summary={}
    )
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel_kind", choices=("portable", "native"))
    args = parser.parse_args()
    scripts = Path(sysconfig.get_path("scripts"))
    if args.wheel_kind == "native":
        native = _find_frontend()
        assert native is not None
        scripts = native.parent
    executable = scripts / ("anvil.exe" if os.name == "nt" else "anvil")
    installed_cli = Path(cli.__file__).resolve()
    wheel_cli = Path(str(distribution("anvil").locate_file("anvil/cli.py")))
    assert installed_cli == wheel_cli.resolve(), installed_cli
    bundled_directory = installed_cli.with_name("_bin")
    from anvil.providers.gcp.provider import GcpSessionFactory

    environment = {
        name: value
        for name, value in os.environ.items()
        if name.upper() not in {"ANVIL_CLI_NATIVE", "ANVIL_RUST_ENGINE", "PYTHONPATH"}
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
        python_config = workspace / "python config.yaml"
        python_config.write_text(document, encoding="utf-8")
        invalid_config = workspace / "invalid config.yaml"
        invalid_config.write_text("schema_version: 2\ntargets: []\n", encoding="utf-8")
        query_file = workspace / "query results.jsonl"
        query_file.write_text(
            '{"record_type":"task","status":"error","task_name":"first",'
            '"result":{"z":1e-7,"a":[false,"caf\\u00e9"]}}\n'
            '{"record_type":"task","status":"interrupted","task_name":"second"}\n',
            encoding="utf-8",
        )
        query_args = ["results", "--results-file", str(query_file)]
        frontend = _find_frontend()
        if args.wheel_kind == "native":
            assert frontend == executable
        else:
            assert frontend is None

        for cli_args, expected_status in (
            (["--version"], 0),
            (["--help"], 0),
            (["run", "--help"], 0),
            (["run", "--engine", "invalid"], 2),
            (["list", "--tasks"], 0),
            (["list", "--tasks", "noop", "--detail"], 0),
            (["validate", "--quiet", "--tasks", "noop"], 0),
            (["validate", "--quiet", "--tasks", "missing-wheel-smoke-task"], 1),
            (["validate", "--quiet"], 0),
            (["validate", "--quiet", "--config-file", str(python_config)], 0),
            (["validate", "--quiet", "--config-file", str(invalid_config)], 1),
            (["validate", "--auth"], 2),
            ([*query_args, "--status", "FAILED", "--limit", "1", "--jsonl"], 0),
            ([*query_args, "--json"], 0),
            ([*query_args, "--fields", "task_name,status", "--json"], 0),
            ([*query_args, "--fields", "task_name,result,status"], 0),
            (["results", "--output", "unused"], 2),
        ):
            baseline = subprocess.run(
                [sys.executable, "-P", "-m", "anvil.cli", *cli_args],
                capture_output=True,
                timeout=60,
            )
            installed = subprocess.run(
                [str(executable), *cli_args], capture_output=True, timeout=60
            )
            assert baseline.returncode == expected_status, baseline
            assert (installed.returncode, installed.stdout, installed.stderr) == (
                baseline.returncode,
                baseline.stdout,
                baseline.stderr,
            ), installed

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
            assert engine.parent == scripts, engine
            rust_config = workspace / "rust.yaml"
            rust_config.write_text(document, encoding="utf-8")
            native_run = subprocess.run(
                [
                    str(executable),
                    "run",
                    "--config-file",
                    str(rust_config),
                    "--progress",
                    "bar",
                    "--dry-run",
                ],
                capture_output=True,
                env={
                    **os.environ,
                    "TERM": "xterm-256color",
                    "COLUMNS": "96",
                    "LINES": "24",
                    "NO_COLOR": "1",
                },
                check=True,
                timeout=60,
            )
            assert (
                b"PROGRESS" in native_run.stderr
                and "✓ complete".encode() in native_run.stderr
            )
            assert not native_run.stdout and b"anvil-progress " not in native_run.stderr
            _run_result(workspace, rust_config, engine="rust")

            (run,) = (workspace / "results" / rust_config.stem).iterdir()
            records = [
                json.loads(line)
                for line in (run / "results.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            rerun_config = workspace / "rerun config.yaml"
            rerun_config.write_text(document, encoding="utf-8")
            failure_file = workspace / "failures.jsonl"
            for record in records:
                record["config_file_resolved"] = str(rerun_config)
                if record["record_type"] == "task":
                    record["status"] = "interrupted"
            failure_file.write_text(
                "\n".join(map(json.dumps, records)), encoding="utf-8"
            )
            subprocess.run(
                [
                    str(executable),
                    "results",
                    "--rerun",
                    "--results-file",
                    str(failure_file),
                ],
                check=True,
                timeout=60,
            )
            _run_result(workspace, rerun_config, engine="rust")
        else:
            assert not bundled_directory.exists(), bundled_directory


if __name__ == "__main__":
    main()
