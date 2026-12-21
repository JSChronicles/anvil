"""Replay the eight pre-Rust releases without replacing the working tree."""

import argparse
import json
import os
import re
import subprocess
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from statistics import median

from benchmarks.run import REGIONS, TASKS, measure

# Only run reviewed, immutable commits under the benchmark role.
RELEASES = {
    "v0.40.0": "6c0ddc1138faac195820d2253cb7b99af29007a0",
    "v0.41.0": "8d275cebaf9a003035014c57d32a692a19e828f6",
    "v0.41.1": "733d664912d88eae7edf06609e158a04a1ec57a0",
    "v0.42.0": "3d1dcfb306cb67cbddf99683ecf42b64c196323a",
    "v0.43.0": "66d6d720a022cdb09b360dbb29ed0b4f28e982a5",
    "v0.44.0": "3349cf91411f4c9a90ac6afc23082af4f378bab4",
    "v0.44.1": "c21c6adfe9ffa5dc33e6b9d17ba597810cd6726f",
    "v0.45.0": "15113cfc288b04f44f83682d1d7636988be0e7b7",
}


def interpreter(directory: Path) -> Path:
    return (
        directory
        / ".venv"
        / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    )


def prepare(directory: Path, version: str, sha: str) -> None:
    directory.mkdir(parents=True)
    archive = directory / "source.zip"
    subprocess.run(
        [
            "git",
            "archive",
            "--format=zip",
            "-o",
            str(archive),
            sha,
            "src",
            "pyproject.toml",
            "uv.lock",
            "README.md",
            "LICENSE",
        ],
        check=True,
    )
    with zipfile.ZipFile(archive) as source:
        source.extractall(directory)
    env = os.environ.copy()
    env.pop("UV_PROJECT_ENVIRONMENT", None)
    env.pop("VIRTUAL_ENV", None)
    subprocess.run(
        ["uv", "sync", "--locked", "--no-dev", "--extra", "aws", "--python", "3.14"],
        cwd=directory,
        env=env,
        check=True,
    )
    installed = subprocess.check_output(
        [
            interpreter(directory),
            "-I",
            "-c",
            'from importlib.metadata import version; print(version("anvil"))',
        ],
        text=True,
    ).strip()
    if "v" + installed != version:
        raise ValueError(f"Unexpected package version for {version}")


def replay(python: Path, account: str) -> dict:
    timings = {}
    for task in TASKS:
        reference, _ = measure(account, task, "python", legacy_python=python)
        samples = []
        for _ in range(5):
            results, elapsed = measure(account, task, "python", legacy_python=python)
            if results != reference:
                raise ValueError(f"Results changed during {task}")
            samples.append(elapsed)
        timings[task] = {"python": round(median(samples), 6)}
    return timings


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("prepare", "measure"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    root = args.directory.resolve()
    account = os.environ.get("BENCHMARK_ACCOUNT_ID", "")
    if args.operation == "measure" and not re.fullmatch("[0-9]{12}", account):
        parser.error("Expected BENCHMARK_ACCOUNT_ID")
    for version, sha in RELEASES.items():
        directory = root / version
        if args.operation == "prepare":
            prepare(directory, version, sha)
            continue
        report = {
            "version": version,
            "sha": sha,
            "date": datetime.now(UTC).date().isoformat(),
            "regions": len(REGIONS),
            "repeats": 5,
            "seconds": replay(interpreter(directory), account),
        }
        output = root / "reports"
        output.mkdir(exist_ok=True)
        with (output / f"{version}.json").open("x", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2)
            stream.write("\n")
        print(version, report["seconds"], flush=True)


if __name__ == "__main__":
    main()
