"""Replay the 28 Python releases without replacing the working tree."""

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
import tomllib
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from statistics import median

REGIONS = (
    "us-east-1 us-east-2 us-west-1 us-west-2 ca-central-1 "
    "eu-west-1 eu-west-2 eu-west-3 eu-central-1 eu-north-1 "
    "ap-south-1 ap-northeast-1 ap-northeast-2 ap-northeast-3 "
    "ap-southeast-1 ap-southeast-2 sa-east-1"
).split()
IAM = "get_aws_inline_policies"
TASKS = ("noop", "count_vpc", IAM)

# Only run reviewed, immutable commits under the benchmark role.
RELEASES = {
    "v0.30.0": "426867e6d3916ffb099a8d04fbbcb32f91eb2eb7",
    "v0.30.1": "4120fb4e4b70bfd46efb4b12abf07275319d0e50",
    "v0.31.0": "d8f9336f9947f5f48d19347b77a62a23e29eef3d",
    "v0.32.0": "1842d3e84883f3e303505a466e532d16a46a30ac",
    "v0.33.0": "16bddcf9f34e2581bd5982ff54f737dff3b5eb78",
    "v0.33.1": "b731c7b28211bf5aeb0f5e1cbddda14a02217d44",
    "v0.33.2": "04bbf6672d7cc0e020a62eaa21108c7f1848003e",
    "v0.33.3": "cb4000ce97f21538544b620fd64ca6f75ffec09e",
    "v0.33.4": "b6d5978d96febe16ec929492915559877c6569fe",
    "v0.34.0": "72e6489d6707de13b8f9892db08dc397baf867ee",
    "v0.35.0": "89f68081a0d1b8f9fa9773d9ceffb72fe627d395",
    "v0.35.1": "ddb4be722bdf59b1a9023db27409ef1984d5c34f",
    "v0.36.0": "ec6289e219080b0848f7e391b0e158b5d53440ac",
    "v0.36.1": "479972448a35b69d3b0524e88a3cf4ba522f5493",
    "v0.37.0": "69153c17c9a125e6e86690e84f854eb79f3f2cfa",
    "v0.37.1": "807ae97955976e1db9f9ffde7cb9cc29b9f30993",
    "v0.38.0": "e877b638d24dbfab2bf4a427be907566cd6f5c3e",
    "v0.38.1": "b1554b6b5cf9345916acfbc65913db267110c554",
    "v0.39.0": "dc792874fc3881cb4d1282e0d4ade337924038e4",
    "v0.39.1": "b0206bb775ace1c4ea4a2c1baf873f0ebadd81ba",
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
    project = tomllib.loads((directory / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    extras = (
        ["--extra", "aws"] if "aws" in project.get("optional-dependencies", {}) else []
    )
    subprocess.run(
        ["uv", "sync", "--locked", "--no-dev", *extras, "--python", "3.14"],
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


def config(account: str, task: str) -> dict:
    return {
        "schema_version": 2,
        "targets": [
            {
                "name": "benchmark",
                "provider": {
                    "name": "aws",
                    "mode": "accounts",
                    "options": {
                        "role_name": os.getenv("BENCHMARK_ROLE_NAME")
                        or "AnvilBenchmarkRole"
                    },
                },
                "include": [account],
                "regions": REGIONS if task != IAM else ["us-east-1"],
                "dry_run": True,
                # Earlier versions also attempted Organizations and SSO by default.
                "metadata": {"types": ["user", "role", "group"]} if task == IAM else {},
                "tasks": [{"name": task}],
            }
        ],
    }


def checked_results(target: dict, account: str, task: str) -> dict:
    if not target["dry_run"] or target.get("error"):
        raise ValueError("Execution failure or non-dry run")
    (entity,) = target["entities"]
    if entity["id"] != account or entity["status"] != "success":
        raise ValueError("Unexpected AWS account or unsuccessful entity")
    results = {}
    for row in entity["tasks"]:
        if row["status"] != "success":
            raise ValueError("Failed task")
        key = "account" if task == IAM else row["region"]
        if key in results or row.get("task_name", row.get("task")) != task:
            raise ValueError("Duplicate scope or unexpected task name")
        value = row["result"]
        if task == "count_vpc":
            value["vpc_ids"].sort()
        if task == IAM:
            for policies in value["policies"].values():
                policies.sort(key=lambda policy: json.dumps(policy, sort_keys=True))
        results[key] = value
    if set(results) != ({"account"} if task == IAM else set(REGIONS)):
        raise ValueError("Incomplete task coverage")
    return results


def measure(account: str, task: str, python: Path) -> tuple[dict, float]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "bench.yaml").write_text(
            json.dumps(config(account, task)), encoding="utf-8"
        )
        args = [
            str(python),
            "-I",
            "-m",
            "anvil.cli",
            "run",
            "--config-file",
            "bench.yaml",
        ]
        # Older releases do not support --progress. Output is redirected for every tag.
        start = time.perf_counter()
        result = subprocess.run(
            args,
            cwd=root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=300,
        )
        seconds = time.perf_counter() - start
        if result.returncode:
            raise RuntimeError(f"{task} exited with status {result.returncode}")
        (path,) = (root / "results/bench").glob("*/targets/benchmark.json")
        return checked_results(
            json.loads(path.read_text(encoding="utf-8")), account, task
        ), seconds


def replay(python: Path, account: str) -> dict:
    timings = {}
    for task in TASKS:
        reference, _ = measure(account, task, python)
        samples = []
        for _ in range(5):
            results, elapsed = measure(account, task, python)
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
        print(args.operation, version, flush=True)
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
