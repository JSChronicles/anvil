"""Offline workflow parity, failure containment and explicit engine rollback."""

import json
import subprocess
import sys
from pathlib import Path
from threading import Barrier

import pytest
import test_aws_workflow as aws
import yaml

aws_environment = aws.aws_environment
workflow_config = aws.workflow_config


def execute(
    config: Path, env: dict[str, str], engine: str, *, failed: bool = False
) -> Path:
    """Require a single fresh dry run on the selected backend."""
    assert env["AWS_ENDPOINT_URL"].startswith("http://127.0.0.1:")
    root = config.parent / "results/mixed"
    previous = set(root.glob("*"))
    run = aws.run_anvil_cli(config, env, engine=engine)
    assert run.returncode == int(failed), run.stderr
    (directory,) = set(root.iterdir()) - previous
    summary = json.loads((directory / "summary.json").read_bytes())
    assert summary["state"] == (
        "completed_with_failures" if failed else "completed_success"
    )
    targets = list((directory / "targets").glob("*.json"))
    assert len(targets) == len(summary["targets"]) > 0
    for path in targets:
        target = json.loads(path.read_bytes())
        assert target["dry_run"] and target["provider_engine"] == engine
    return directory


def tasks(directory: Path) -> list[dict]:
    """Read saved task records in execution order."""
    with (directory / "results.jsonl").open(encoding="utf-8") as stream:
        return [row for row in map(json.loads, stream) if row["record_type"] == "task"]


def snapshot(directory: Path) -> dict[Path, bytes]:
    """Capture the original artifacts so rollback cannot silently replace them."""
    return {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def test_worker_crash_and_explicit_rollback(
    workflow_config: Path, aws_environment: dict[str, str], tmp_path: Path
) -> None:
    """Lose a running worker, then switch engines explicitly and compare fresh runs."""
    aws.install_python_tasks(tmp_path, aws_environment)
    aws_environment.pop("PILOT_CRASH", None)
    (tmp_path / "fixture_tasks/custom_noop.py").write_text(
        """import os
from pathlib import Path

def run(**kwargs):
    with Path("invocations").open("a") as stream:
        stream.write("called\\n")
    if os.environ.get("PILOT_CRASH") == "1":
        os._exit(23)
    count = kwargs["dependency_data"]["count"]
    return {"sarif_findings": [{"rule": {"id": "pilot.vpcs"},
            "message": f"Found {count} VPCs", "locations": [{"uri": "pilot.yaml"}]}]}
""",
        encoding="utf-8",
    )
    aws.configure_aws(
        workflow_config,
        regions=[aws.REGIONS[1]],
        tasks=[
            {"name": "count_vpc"},
            {
                "name": "custom_noop",
                "depends_on": ["count_vpc"],
                "dependency_data": {
                    "count": {"task_id": "count_vpc", "path": "result.vpc_count"}
                },
            },
            {"id": "next", "name": "noop", "depends_on": ["custom_noop"]},
            {
                "id": "cleanup",
                "name": "noop",
                "depends_on": ["next"],
                "always_run": True,
            },
        ],
        post_run=[{"processor": "sarif_report", "output": "pilot.sarif"}],
    )
    failed = execute(
        workflow_config, {**aws_environment, "PILOT_CRASH": "1"}, "rust", failed=True
    )
    original = snapshot(failed)
    rows = tasks(failed)
    assert [(row["task_id"], row["status"]) for row in rows] == [
        ("count_vpc", "success"),
        ("custom_noop", "error"),
        ("next", "skipped"),
        ("cleanup", "success"),
    ]
    assert rows[1]["error"] and rows[1]["task_engine"] == "python"
    assert rows[2]["skip_reason"] == "dependency_unsuccessful"
    assert (tmp_path / "invocations").read_text().splitlines() == ["called"]
    outputs = []
    for engine in ("python", "rust"):
        directory = execute(workflow_config, aws_environment, engine)
        records = tasks(directory)
        assert [row["task_engine"] for row in records] == [
            engine,
            "python",
            engine,
            engine,
        ]
        assert all(row["status"] == "success" and row["dry_run"] for row in records)
        report = json.loads(
            (directory / "reports/rust-aws-mixed-pilot.sarif").read_bytes()
        )
        (finding,) = report["runs"][0]["results"]
        assert finding["message"]["text"] == "Found 1 VPCs"
        outputs.append(
            (
                [
                    (row["task_id"], row["region"], row["result"], row["actions"])
                    for row in records
                ],
                report,
            )
        )
    assert outputs[0] == outputs[1]
    assert snapshot(failed) == original
    assert (tmp_path / "invocations").read_text().splitlines() == ["called"] * 3
    assert aws.AwsResponses.ec2_accounts == [(aws.ACCOUNT, aws.REGIONS[1])] * 3


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_expired_credentials_during_run(
    workflow_config: Path,
    aws_environment: dict[str, str],
    engine: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the completed region when the next region rejects the session."""
    original = aws.AwsResponses.respond

    def respond(
        server: aws.AwsResponses, body: str, content_type: str, *, status: int = 200
    ) -> None:
        if (
            body.startswith("<DescribeVpcsResponse")
            and len(aws.AwsResponses.ec2_accounts) == 2
        ):
            body = "<Response><Errors><Error><Code>ExpiredToken</Code><Message>Session expired</Message></Error></Errors></Response>"
            status = 403
        original(server, body, content_type, status=status)

    monkeypatch.setattr(aws.AwsResponses, "respond", respond)
    aws.AwsResponses.member_accounts = True
    aws.configure_aws(
        workflow_config,
        include=[aws.MEMBER],
        regions=list(aws.REGIONS[1:3]),
        max_parallel_regions=1,
        tasks=[{"name": "count_vpc"}, {"name": "noop", "depends_on": ["count_vpc"]}],
    )
    failed = execute(workflow_config, aws_environment, engine, failed=True)
    rows = tasks(failed)
    assert [row["status"] for row in rows] == ["success", "success", "error", "skipped"]
    assert "ExpiredToken" in rows[2]["error"]
    assert rows[3]["skip_reason"] == "dependency_unsuccessful"
    assert aws.AwsResponses.ec2_accounts == [
        (aws.MEMBER, region) for region in aws.REGIONS[1:3]
    ]
    original_files = snapshot(failed)
    retry = subprocess.run(
        [
            sys.executable,
            "-m",
            "anvil.cli",
            "results",
            "--results-file",
            str(failed / "results.jsonl"),
            "--rerun",
            "--dry-run",
        ],
        cwd=workflow_config.parent,
        env={**aws_environment, "ANVIL_RUST_ENGINE": str(aws.BINARY)},
        text=True,
        capture_output=True,
        timeout=40,
    )
    assert retry.returncode == 0, retry.stderr
    (recovered,) = set(failed.parent.iterdir()) - {failed}
    retried = tasks(recovered)
    assert retried and all(
        row["engine"] == engine
        and row["dry_run"]
        and row["status"] == "success"
        and row["entity_id"] == aws.MEMBER
        and row["region"] == aws.REGIONS[2]
        for row in retried
    )
    assert aws.AwsResponses.ec2_accounts[2:] == [(aws.MEMBER, aws.REGIONS[2])]
    assert snapshot(failed) == original_files


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_two_organizations_overlap_without_mixing_results(
    workflow_config: Path,
    aws_environment: dict[str, str],
    engine: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Require both independent organizations to reach EC2 before either can finish."""
    aws.AwsResponses.member_accounts = True
    aws.AwsResponses.organization_ids.extend(["o-first", "o-second"])
    aws.AwsResponses.ec2_delay = 0.01
    overlap = Barrier(2, timeout=10)

    def synchronize(server: aws.AwsResponses, account: str) -> None:
        overlap.wait()

    monkeypatch.setattr(aws.AwsResponses, "observe_parallel_request", synchronize)
    payload = yaml.safe_load(workflow_config.read_text(encoding="utf-8"))
    (base,) = payload["targets"]
    selections = [
        ("first", aws.ACCOUNT, "us-east-2"),
        ("second", aws.MEMBER, "us-west-2"),
    ]
    payload["max_parallel_targets"] = 2
    payload["targets"] = [
        {
            **base,
            "name": name,
            "include": [account],
            "regions": [region],
            "tasks": [{"name": "count_vpc"}],
        }
        for name, account, region in selections
    ]
    workflow_config.write_text(yaml.safe_dump(payload), encoding="utf-8")
    records = tasks(execute(workflow_config, aws_environment, engine))
    assert (
        sorted((row["target"], row["entity_id"], row["region"]) for row in records)
        == selections
    )
    assert sorted(aws.AwsResponses.ec2_accounts) == sorted(
        (account, region) for _, account, region in selections
    )
    assert aws.AwsResponses.calls.count(("ListAccounts", "")) == 2
