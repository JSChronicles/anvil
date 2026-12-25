"""Opt-in dry-run pilot using real schedulers and loopback STS."""

import json
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import test_aws_workflow as aws

from benchmarks.metrics import profile
from benchmarks.run import config

aws_environment = aws.aws_environment


@pytest.fixture(autouse=True)
def fixture_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set the socket backlog before the loopback server starts listening."""
    monkeypatch.setattr(ThreadingHTTPServer, "request_queue_size", 128)


@pytest.mark.parametrize("count", [1, 100, 1000])
@pytest.mark.parametrize("iteration", range(4))
def test_scale(
    count: int, iteration: int, tmp_path: Path, aws_environment: dict[str, str]
) -> None:
    """Check every account and region, including the on-disk journal rows."""
    assert aws_environment["AWS_ENDPOINT_URL"].startswith("http://127.0.0.1:")
    accounts = [str(100000000000 + index) for index in range(count)]
    workflow = config(accounts[0], "noop", "rust")
    target = workflow["targets"][0]
    target["provider"]["options"] = {"profile": "fixture", "role_name": "PilotRole"}
    target.update(
        include=accounts,
        regions=list(aws.REGIONS),
        max_workers=8,
        max_parallel_regions=4,
    )
    engines = ("rust", "python")
    for engine in reversed(engines) if iteration % 2 else engines:
        root = tmp_path / engine
        root.mkdir()
        (root / "pilot.yaml").write_text(json.dumps(workflow), encoding="utf-8")
        aws.AwsResponses.role_requests.clear()
        metrics = profile(
            [
                sys.executable,
                "-m",
                "anvil.cli",
                "run",
                "--config-file",
                "pilot.yaml",
                "--engine",
                engine,
                "--dry-run",
                "--benchmark",
                "--progress",
                "off",
            ],
            root,
            {**aws_environment, "ANVIL_RUST_ENGINE": str(aws.BINARY)},
        )
        (run,) = (root / "results/pilot").iterdir()
        assert (
            json.loads((run / "summary.json").read_bytes())["state"]
            == "completed_success"
        )
        assert (
            sorted(
                req["RoleArn"][0].split(":")[4]
                for req in aws.AwsResponses.role_requests
            )
            == accounts
        )
        report = json.loads((run / "targets/benchmark.json").read_bytes())
        assert report["provider_engine"] == engine and report["dry_run"]
        assert sorted(entity["id"] for entity in report["entities"]) == accounts
        for entity in report["entities"]:
            assert entity["status"] == "success"
            assert [task["region"] for task in entity["tasks"]] == list(aws.REGIONS)
            for task in entity["tasks"]:
                assert task["task_engine"] == engine and task["status"] == "success"
                assert task["actions"] == []
                assert task["result"] == {
                    "message": "noop",
                    "execution_target_id": entity["id"],
                    "dry_run": True,
                }
        with (run / "results.jsonl").open(encoding="utf-8") as stream:
            coordinates = [
                (row["entity_id"], row["region"])
                for row in map(json.loads, stream)
                if row["record_type"] == "task"
            ]
        assert sorted(coordinates) == sorted(
            (account, region) for account in accounts for region in aws.REGIONS
        )
        print(
            f"{engine} accounts={count} tasks={len(coordinates)} wall={metrics['seconds']:.3f}s peak={metrics['peak_rss_mib']:.1f} MiB",
            flush=True,
        )
