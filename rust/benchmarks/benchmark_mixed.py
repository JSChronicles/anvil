"""Compare the full Python and mixed Rust/Python AWS workflows on Windows."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import cast

import yaml

from benchmark import measure
from benchmark_aws import PYTHON_RUNNER, TASK_FIELDS, VpcPayload

HERE = Path(__file__).resolve().parent
TASK_NAMES = {"count_vpc", "noop"}


def comparable_tasks(tasks: list[dict[str, object]]) -> list[dict[str, object]]:
    """Keep task outputs and actions while ignoring timing and VPC ID order."""
    normalized = []
    for task in tasks:
        result = {field: task[field] for field in ("target_id", *TASK_FIELDS)}
        if task["task_name"] == "count_vpc":
            payload = cast("VpcPayload", task["result"])
            result["result"] = {**payload, "vpc_ids": sorted(payload["vpc_ids"])}
        normalized.append(result)
    return normalized


def compare(config: Path, account: str, binary: Path) -> Path:
    """Run both implementations and save the metrics after result validation."""
    raw = yaml.safe_load(config.read_text(encoding="utf-8"))
    (target,) = raw["targets"]
    task_names = [task["name"] for task in target["tasks"]]
    if len(task_names) != 2 or set(task_names) != TASK_NAMES:
        raise ValueError("the mixed benchmark requires one count_vpc and one noop")
    regions = target["regions"]
    python = str(Path(sys.base_prefix) / "python.exe")
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))}
    scope = ["--config-file", str(config), "--include", account, "--dry-run"]

    rust_sample, actual = measure(
        [str(binary), "benchmark-workflow", *scope, "--python", python], environment
    )
    root = Path("results") / config.stem
    existing = set(root.glob("*/targets/*.json"))
    python_sample, _ = measure(
        [
            python,
            "-c",
            PYTHON_RUNNER,
            "run",
            *scope,
            "--progress",
            "off",
            "--log-level",
            "WARNING",
        ],
        environment,
    )
    results = set(root.glob("*/targets/*.json")) - existing
    if len(results) != 1:
        raise RuntimeError("expected one new Python target result")
    result_file = results.pop()
    result = json.loads(result_file.read_text(encoding="utf-8"))
    entities = result["entities"]
    if len(entities) != 1 or entities[0]["id"] != account or not result["dry_run"]:
        raise RuntimeError(
            "Python workflow did not report the requested account and dry-run scope"
        )
    expected = [{"target_id": account, **task} for task in entities[0]["tasks"]]
    expected_coordinates = {
        (region, task_name) for region in regions for task_name in task_names
    }
    if (
        len(expected) != len(expected_coordinates)
        or {(task["region"], task["task_name"]) for task in expected}
        != expected_coordinates
        or any(task["status"] != "success" for task in expected)
    ):
        raise RuntimeError("expected both successful tasks in each configured region")
    if comparable_tasks(actual) != comparable_tasks(expected):
        raise RuntimeError("the mixed Rust/Python and Python Anvil results differ")
    if python_sample.processes < 1 or rust_sample.processes < 2:
        raise RuntimeError(
            "expected the Windows job to track the Python baseline and both mixed runner processes; "
            f"tracked {python_sample.processes} and {rust_sample.processes} processes"
        )
    if rust_sample.worker_requests != len(regions):
        raise RuntimeError("expected one Python worker request per region")

    report = {
        "profile": target["provider"]["options"]["profile"],
        "regions": regions,
        "successful_tasks": len(actual),
        "dry_run": True,
        "memory_metric": "Windows job peak committed memory (MiB)",
        "python": asdict(python_sample),
        "rust_mixed": asdict(rust_sample),
    }
    report_path = result_file.parent.parent / "mixed-comparison.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report_path


def main() -> None:
    """Read the shared workflow scope from the command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config_file", type=Path)
    parser.add_argument("--include", required=True, help="One concrete AWS account ID")
    parser.add_argument(
        "--binary",
        type=Path,
        default=HERE.parent / "target/release/anvil-rust-engine.exe",
    )
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Windows job accounting is required")
    if (
        len(args.include) != 12
        or not args.include.isascii()
        or not args.include.isdecimal()
    ):
        parser.error("--include must be a 12-digit account ID")
    if not args.binary.is_file():
        parser.error(f"build the Rust AWS release binary first: {args.binary}")
    result = compare(args.config_file.resolve(), args.include, args.binary.resolve())
    print(result.resolve())
    print(result.read_text(encoding="utf-8").rstrip())


if __name__ == "__main__":
    main()
