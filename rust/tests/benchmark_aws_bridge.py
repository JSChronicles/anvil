"""Opt-in local benchmark for the Python CLI launching the Rust scheduler."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter

import pytest
import test_aws_workflow as aws
from test_remaining_aws_tasks import remaining_api  # noqa: F401

aws_environment = aws.aws_environment
workflow_config = aws.workflow_config


@pytest.mark.parametrize("case", ["mixed", "inventory", "failure"])
def test_aws_bridge_timing(
    case: str,
    workflow_config: Path,
    aws_environment: dict[str, str],
    request: pytest.FixtureRequest,
) -> None:
    """Report five fresh CLI launches after warmup against the loopback SDK fixture."""
    assert aws_environment["AWS_ENDPOINT_URL"].startswith("http://127.0.0.1:")
    if case == "inventory":
        request.getfixturevalue("remaining_api")
        names = ["list_iam_role", "list_iam_user"]
    elif case == "failure":
        names = ["noop_fail"]
    else:
        names = ["count_vpc", "noop"] * len(aws.REGIONS)
    if case != "mixed":
        aws.configure_aws(
            workflow_config,
            regions=["us-east-1"],
            tasks=[{"name": name} for name in names],
        )
    parent = workflow_config.parent / "results/mixed"
    wall = []
    engine = []
    for _ in range(6):
        before = set(parent.glob("*"))
        start = perf_counter()
        run = aws.run_anvil_cli(workflow_config, aws_environment)
        wall.append((perf_counter() - start) * 1000)
        assert run.returncode == int(case == "failure"), run.stderr
        (directory,) = set(parent.glob("*")) - before
        summary = json.loads((directory / "summary.json").read_bytes())
        engine.append(summary["benchmark"]["rust_subprocess_seconds"] * 1000)
        with (directory / "results.jsonl").open(encoding="utf-8") as stream:
            tasks = [
                row for row in map(json.loads, stream) if row["record_type"] == "task"
            ]
        assert [row["task_name"] for row in tasks] == names
        for row in tasks:
            assert row["task_engine"] == "rust"
            assert row["status"] == ("error" if case == "failure" else "success")
            if case == "failure":
                assert row["error"] == "Intentional noop failure for testing"
        backends = {row["task_name"]: row["task_engine"] for row in tasks}
    print(
        f"{case} wall={median(wall[1:]):.2f} ms "
        f"engine={median(engine[1:]):.2f} ms {backends}"
    )


@pytest.mark.parametrize("slots", [1, 2, 4])
def test_delayed_regional_reads(
    workflow_config: Path, aws_environment: dict[str, str], slots: int
) -> None:
    """Compare identical independent regional reads, alternating the first engine."""
    assert aws_environment["AWS_ENDPOINT_URL"].startswith("http://127.0.0.1:")
    aws.AwsResponses.ec2_delay = 0.025
    aws.configure_aws(
        workflow_config,
        max_workers=1,
        max_parallel_regions=slots,
        regions=list(aws.REGIONS),
        tasks=[{"name": "count_vpc"}],
    )
    parent = workflow_config.parent / "results/mixed"
    wall: dict[str, list[float]] = {"rust": [], "python": []}
    delays: dict[str, list[float]] = {"rust": [], "python": []}
    waits: dict[str, list[float]] = {"rust": [], "python": []}
    for repeat in range(6):
        outputs = {}
        for engine in reversed(wall) if repeat % 2 else wall:
            before = set(parent.glob("*"))
            aws.AwsResponses.ec2_accounts.clear()
            aws.AwsResponses.ec2_peak_regions.clear()
            start = perf_counter()
            run = aws.run_anvil_cli(workflow_config, aws_environment, engine=engine)
            elapsed = (perf_counter() - start) * 1000
            assert run.returncode == 0, run.stderr
            assert len(aws.AwsResponses.ec2_accounts) == len(aws.REGIONS) + 1
            assert aws.AwsResponses.ec2_peak_regions[aws.ACCOUNT] <= slots
            (directory,) = set(parent.glob("*")) - before
            target = json.loads(
                (directory / "targets/rust-aws-mixed.json").read_bytes()
            )
            (entity,) = target["entities"]
            regions = entity["benchmark"]["regions"]
            assert set(regions) == set(aws.REGIONS)
            queue = [regions[name]["queue_wait_seconds"] for name in aws.REGIONS]
            assert all(wait >= 0 for wait in queue)
            # Each occupied slot must wait for at least one delayed response.
            assert min(queue[slots:]) >= aws.AwsResponses.ec2_delay
            tasks = entity["tasks"]
            assert [task["region"] for task in tasks] == list(aws.REGIONS)
            assert all(
                task["task_engine"] == engine and task["status"] == "success"
                for task in tasks
            )
            outputs[engine] = [(task["result"], task["actions"]) for task in tasks]
            if repeat:
                wall[engine].append(elapsed)
                waits[engine].extend(wait * 1000 for wait in queue)
                origin = datetime.fromisoformat(entity["started_at"])
                for task in tasks:
                    offset = datetime.fromisoformat(task["started_at"]) - origin
                    delays[engine].append(offset.total_seconds() * 1000)
        assert outputs["rust"] == outputs["python"]
    for engine, samples in wall.items():
        p95 = quantiles(delays[engine], n=100, method="inclusive")[94]
        queue_p95 = quantiles(waits[engine], n=100, method="inclusive")[94]
        print(
            f"{engine} slots={slots} wall={median(samples):.2f} ms p95 start delay={p95:.2f} ms "
            f"regional queue p50={median(waits[engine]):.2f} ms p95={queue_p95:.2f} ms"
        )
