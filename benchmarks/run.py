"""Measure real CLI invocations. Only aggregate measurements leave the temporary directory."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "rust/target/release" / ("anvil.exe" if os.name == "nt" else "anvil")
REGIONS = (
    "us-east-1 us-east-2 us-west-1 us-west-2 ca-central-1 "
    "eu-west-1 eu-west-2 eu-west-3 eu-central-1 eu-north-1 "
    "ap-south-1 ap-northeast-1 ap-northeast-2 ap-northeast-3 "
    "ap-southeast-1 ap-southeast-2 sa-east-1"
).split()
IAM = "get_aws_inline_policies"
TASKS = ("noop", "count_vpc", IAM)
MODES = ("python", "rust", "mixed")
VERSION = r"v[0-9]+\.[0-9]+\.[0-9]+"


def task_name(task: str, mode: str) -> str:
    return f"python_{task}" if mode == "mixed" else task


def config(account: str, task: str, mode: str) -> dict:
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
                        or "AnvilBenchmarkRole",
                        "role_session_name": "anvil-benchmark",
                    },
                },
                "include": [account],
                "regions": REGIONS if task != IAM else ["us-east-1"],
                "dry_run": True,
                "tasks": [{"name": task_name(task, mode)}],
            }
        ],
    }


def checked_results(
    target: dict, account: str, task: str, mode: str, *, legacy: bool = False
) -> dict:
    # The pinned Python-only releases predate engine provenance fields.
    fallback = "python" if legacy and mode == "python" else None
    provider = "python" if mode == "python" else "rust"
    implementation = "rust" if mode == "rust" else "python"
    if (
        target.get("provider_engine", fallback) != provider
        or not target["dry_run"]
        or target.get("error")
    ):
        raise ValueError("Unexpected provider engine, execution failure or non-dry run")
    (entity,) = target["entities"]
    if entity["id"] != account or entity["status"] != "success":
        raise ValueError("Unexpected AWS account or unsuccessful entity")
    results = {}
    for row in entity["tasks"]:
        if (
            row["status"] != "success"
            or row.get("task_engine", fallback) != implementation
        ):
            raise ValueError("Failed task or unexpected task engine")
        key = "account" if task == IAM else row["region"]
        if key in results or row["task_name"] != task_name(task, mode):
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


def measure(
    account: str, task: str, mode: str, *, legacy_python: Path | None = None
) -> tuple[dict, float]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "bench.yaml").write_text(
            json.dumps(config(account, task, mode)), encoding="utf-8"
        )
        common = ["run", "--config-file", "bench.yaml", "--progress", "off"]
        env = os.environ.copy()
        if legacy_python:
            args = [str(legacy_python), "-I", "-m", "anvil.cli", *common]
        else:
            args = [
                str(CLI),
                *common,
                "--engine",
                "python" if mode == "python" else "rust",
            ]
            env["ANVIL_PYTHON"] = sys.executable
        start = time.perf_counter()
        result = subprocess.run(
            args,
            cwd=root,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=300,
        )
        seconds = time.perf_counter() - start
        if result.returncode:
            raise RuntimeError(f"{task}/{mode} exited with status {result.returncode}")
        (path,) = (root / "results/bench").glob("*/targets/benchmark.json")
        return checked_results(
            json.loads(path.read_text(encoding="utf-8")),
            account,
            task,
            mode,
            legacy=legacy_python is not None,
        ), seconds


def benchmark(account: str, repeats: int = 5) -> dict:
    timings = {}
    for task in TASKS:
        samples: dict[str, list[float]] = {mode: [] for mode in MODES}
        baseline = None
        for iteration in range(repeats + 1):
            offset = iteration % len(MODES)
            for mode in MODES[offset:] + MODES[:offset]:
                results, seconds = measure(account, task, mode)
                if baseline is None:
                    baseline = results
                elif results != baseline:
                    raise ValueError(
                        f"Results changed during {task}/{mode}. Discarding measurements."
                    )
                if iteration:
                    samples[mode].append(seconds)
        timings[task] = {
            mode: round(median(values), 6) for mode, values in samples.items()
        }
        print(task, timings[task], flush=True)
    return timings


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    account = os.environ.get("BENCHMARK_ACCOUNT_ID", "")
    if not re.fullmatch("[0-9]{12}", account) or not re.fullmatch(
        VERSION, args.version
    ):
        parser.error("Expected BENCHMARK_ACCOUNT_ID and vMAJOR.MINOR.PATCH")
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    report = {
        "version": args.version,
        "sha": sha,
        "date": datetime.now(UTC).date().isoformat(),
        "repeats": 5,
        "regions": len(REGIONS),
        "seconds": benchmark(account),
    }
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(report, out, indent=2)
        out.write("\n")


if __name__ == "__main__":
    main()
