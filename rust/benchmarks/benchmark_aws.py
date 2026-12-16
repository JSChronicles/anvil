"""Compare live AWS noop or count_vpc runs on one account."""

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict, cast

from benchmark import measure

HERE = Path(__file__).resolve().parent
TASK_FIELDS = (
    "region",
    "task_id",
    "task_name",
    "status",
    "result",
    "actions",
    "error",
    "skip_reason",
)


class VpcPayload(TypedDict):
    """The fields returned by both count_vpc implementations."""

    region: str
    vpc_count: int
    vpc_ids: list[str]


PYTHON_RUNNER = """
from contextlib import redirect_stdout
import json
import sys
from time import perf_counter

if sys.stdin.readline().strip() != "prepare":
    raise RuntimeError("Expected preparation command")
print("ready", flush=True)
if sys.stdin.readline().strip() != "run":
    raise RuntimeError("Expected run command")
started = perf_counter()
with redirect_stdout(sys.stderr):
    from anvil.cli import main
    try:
        main()
    except SystemExit as exc:
        if exc.code not in (0, None):
            raise
print(json.dumps({"execution_seconds": perf_counter() - started, "tasks": []}))
"""


def measure_python_count_vpc(profile: str, account: str, regions: list[str]) -> Path:
    """Replay the account and regions with Anvil's existing Python task."""
    python = str(Path(sys.base_prefix) / "python.exe")
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))}
    root = Path("results/count-vpc-poc")
    previous = set(root.glob("*/targets/smoke.json"))
    with TemporaryDirectory() as directory:
        config = Path(directory) / "count-vpc-poc.yaml"
        # JSON is valid YAML and keeps profile names quoted.
        config.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "targets": [
                        {
                            "name": "smoke",
                            "provider": {
                                "name": "aws",
                                "mode": "organization",
                                "options": {"profile": profile},
                            },
                            "regions": regions,
                            "tasks": [{"name": "count_vpc"}],
                            "dry_run": True,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        sample, _ = measure(
            [
                python,
                "-c",
                PYTHON_RUNNER,
                "run",
                "--config-file",
                str(config),
                "--include",
                account,
                "--dry-run",
                "--benchmark",
                "--progress",
                "off",
                "--log-level",
                "WARNING",
            ],
            environment,
        )
    written = set(root.glob("*/targets/smoke.json")) - previous
    if len(written) != 1:
        raise RuntimeError("expected one new Python count_vpc run")
    result_path = written.pop()
    result = json.loads(result_path.read_text(encoding="utf-8"))
    entities = result["entities"]
    if not result["dry_run"] or len(entities) != 1 or entities[0]["id"] != account:
        raise RuntimeError("Python count_vpc ran outside the requested account scope")
    tasks = entities[0]["tasks"]
    if [task["region"] for task in tasks] != regions or any(
        task["task_name"] != "count_vpc" or task["status"] != "success"
        for task in tasks
    ):
        raise RuntimeError("Python count_vpc did not succeed in every requested region")
    measurement = result_path.parent.parent / "memory.json"
    measurement.write_text(
        json.dumps(
            {
                "profile": profile,
                "mode": "organization",
                "account_count": 1,
                "task_name": "count_vpc",
                "regions": regions,
                "successful_tasks": len(tasks),
                "dry_run": True,
                "memory_metric": "Windows job peak committed memory (MiB)",
                **asdict(sample),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return measurement


def main() -> None:
    """Replay the Python run's confirmed AWS account and region set."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "python_measurement", type=Path, help="Prior Python run's memory.json"
    )
    parser.add_argument(
        "--count-vpc",
        action="store_true",
        help="Measure Python count_vpc on the prior run's scope first",
    )
    parser.add_argument(
        "--binary",
        type=Path,
        default=HERE.parent / "target/release/anvil-rust-engine.exe",
    )
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Windows job accounting is required")
    if not args.binary.is_file():
        parser.error(f"build the Rust AWS release binary first: {args.binary}")

    prior_path = args.python_measurement.resolve()
    baseline = json.loads(prior_path.read_text(encoding="utf-8"))
    prior_result = json.loads(
        (prior_path.parent / "targets/smoke.json").read_text(encoding="utf-8")
    )
    if (
        baseline["mode"] != "organization"
        or baseline["account_count"] != 1
        or not baseline["dry_run"]
        or prior_result["provider"] != "aws"
        or not prior_result["dry_run"]
        or len(prior_result["entities"]) != 1
    ):
        parser.error("expected an AWS organization dry run scoped to one account")

    entity = prior_result["entities"][0]
    account = entity["id"]
    if len(account) != 12 or not account.isascii() or not account.isdecimal():
        parser.error("expected one concrete AWS account ID")
    tasks = entity["tasks"]
    regions = [task["region"] for task in tasks]
    task_name = baseline.get("task_name", "noop")
    if (
        not regions
        or len(regions) != len(set(regions))
        or sorted(regions) != sorted(baseline["regions"])
        or any(
            task["task_name"] != task_name or task["status"] != "success"
            for task in tasks
        )
    ):
        parser.error(
            "expected one successful task per region in the Python measurement"
        )
    if args.count_vpc:
        prior_path = measure_python_count_vpc(baseline["profile"], account, regions)
        baseline = json.loads(prior_path.read_text(encoding="utf-8"))
        prior_result = json.loads(
            (prior_path.parent / "targets/smoke.json").read_text(encoding="utf-8")
        )
        tasks = prior_result["entities"][0]["tasks"]
        task_name = "count_vpc"
    expected = [
        {"target_id": account, **{field: task[field] for field in TASK_FIELDS}}
        for task in tasks
    ]

    sample, actual = measure(
        [
            str(args.binary.resolve()),
            "--task",
            task_name,
            baseline["profile"],
            account,
            *regions,
        ],
        dict(os.environ),
    )
    if task_name == "count_vpc":
        # EC2 can return VPCs in a different order on successive requests.
        for result in [*expected, *actual]:
            cast("VpcPayload", result["result"])["vpc_ids"].sort()
    if actual != expected:
        raise RuntimeError("Rust AWS task results differ from the Python run")

    metrics = {
        "profile": baseline["profile"],
        "mode": "organization",
        "account_count": 1,
        "task_name": task_name,
        "regions": regions,
        "successful_tasks": len(actual),
        "dry_run": True,
        "memory_metric": baseline["memory_metric"],
        "python_peak_mib": baseline["peak_mib"],
        "python_cpu_seconds": baseline["cpu_seconds"],
        "python_wall_seconds": baseline["wall_seconds"],
        **asdict(sample),
    }
    if task_name == "count_vpc":
        metrics["vpcs_by_region"] = {
            cast("str", result["region"]): cast("VpcPayload", result["result"])[
                "vpc_count"
            ]
            for result in actual
        }
    measurement = prior_path.with_name("rust-memory.json")
    measurement.write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({**metrics, "measurement_path": str(measurement)}, indent=2))


if __name__ == "__main__":
    main()
