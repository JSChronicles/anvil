"""Exercise the mixed AWS runner with local SDK responses and the real worker."""

from __future__ import annotations

import json
import os
import re
import signal
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from threading import Event, Lock, Thread
from time import sleep
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import parse_qs, quote

import pytest
import yaml
from parity_artifacts import assert_provider_logs

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).resolve().parents[2]
RUST = ROOT / "rust"
EXAMPLES = RUST / "examples"
RELEASE = RUST / "target/release"
BINARY = RELEASE / ("anvil-rust-engine.exe" if os.name == "nt" else "anvil-rust-engine")
PLUGIN = RELEASE / ("anvil-noop-plugin.exe" if os.name == "nt" else "anvil-noop-plugin")
ACCOUNT = "123456789012"
MEMBER = "210987654321"
SUSPENDED = "345678901234"
EXTRA = "321098765432"
REGIONS = (
    "us-east-1",
    "us-east-2",
    "us-west-1",
    "us-west-2",
    "ca-central-1",
    "eu-west-1",
    "eu-west-2",
    "eu-central-1",
)


class AwsResponses(BaseHTTPRequestHandler):
    """Return only the read-only SDK operations used in the workflow."""

    calls: ClassVar[list[tuple[str, str]]] = []
    fail_region: ClassVar[str | None] = None
    throttle_vpc_requests: ClassVar[int] = 0
    member_accounts: ClassVar[bool] = False
    organization_ids: ClassVar[list[str]] = []
    extra_account: ClassVar[bool] = False
    denied_account: ClassVar[str | None] = None
    deny_base_identity: ClassVar[bool] = False
    assumed_identity: ClassVar[str | None] = None
    role_requests: ClassVar[list[dict[str, list[str]]]] = []
    ec2_accounts: ClassVar[list[tuple[str, str]]] = []
    subnet_accounts: ClassVar[list[tuple[str, str]]] = []
    ec2_delay: ClassVar[float] = 0
    ec2_lock: ClassVar[Lock] = Lock()
    ec2_active: ClassVar[dict[str, int]] = {}
    ec2_peak_regions: ClassVar[dict[str, int]] = {}
    ec2_peak_accounts: ClassVar[int] = 0
    synchronize_failure: ClassVar[bool] = False
    parallel_request_started: ClassVar[Event] = Event()

    def do_POST(self) -> None:
        """Select a canned response based on the signed SDK request."""
        body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
        target = self.headers.get("X-Amz-Target", "").split(".")[-1]
        if target == "DescribeOrganization":
            self.calls.append((target, ""))
            organization_id = (
                self.organization_ids.pop() if self.organization_ids else "o-fixture"
            )
            self.respond_json(
                {"Organization": {"Id": organization_id, "MasterAccountId": ACCOUNT}}
            )
            return
        if target == "ListRoots":
            self.calls.append((target, ""))
            self.respond_json({"Roots": [{"Id": "r-fixture"}]})
            return
        if target in {"ListOrganizationalUnitsForParent", "ListAccountsForParent"}:
            self.calls.append((target, ""))
            key = (
                "Accounts"
                if target == "ListAccountsForParent"
                else "OrganizationalUnits"
            )
            self.respond_json({key: []})
            return
        if target == "ListAccounts":
            self.calls.append((target, ""))
            accounts = [
                {
                    "Id": ACCOUNT,
                    "Name": "Fixture",
                    "State": "ACTIVE",
                    "Status": "ACTIVE",
                }
            ]
            if self.member_accounts:
                accounts.extend(
                    [
                        {
                            "Id": MEMBER,
                            "Name": "Member",
                            "State": "ACTIVE",
                            "Status": "ACTIVE",
                        },
                        {
                            "Id": SUSPENDED,
                            "Name": "Suspended",
                            "State": "SUSPENDED",
                            "Status": "SUSPENDED",
                        },
                    ]
                )
            if self.extra_account:
                accounts.append(
                    {
                        "Id": EXTRA,
                        "Name": "Extra",
                        "State": "ACTIVE",
                        "Status": "ACTIVE",
                    }
                )
            self.respond_json({"Accounts": accounts})
            return
        if self.path == "/listRegions":
            self.calls.append(("ListRegions", ""))
            self.respond_json(
                {
                    "Regions": [
                        {"RegionName": region, "RegionOptStatus": "ENABLED_BY_DEFAULT"}
                        for region in REGIONS
                    ]
                    + [{"RegionName": "us-disabled-9", "RegionOptStatus": "DISABLED"}]
                }
            )
            return

        query = parse_qs(body)
        action = query.get("Action", [""])[0]
        authorization = self.headers.get("Authorization", "")
        credential = authorization.partition("Credential=")[2].split("/", 1)[0]
        caller = (
            credential.removeprefix("ASIA")
            if credential.startswith("ASIA")
            else ACCOUNT
        )
        if action == "GetCallerIdentity":
            if credential.startswith("ASIA") and self.assumed_identity is not None:
                caller = self.assumed_identity
            self.calls.append((action, ""))
            if self.deny_base_identity:
                self.respond(
                    '<ErrorResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">'
                    "<Error><Type>Sender</Type><Code>AccessDenied</Code>"
                    "<Message>Fixture credentials denied</Message></Error>"
                    "<RequestId>fixture</RequestId></ErrorResponse>",
                    "text/xml",
                    status=403,
                )
                return
            self.respond(
                f'<GetCallerIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">'
                f"<GetCallerIdentityResult><Account>{caller}</Account><UserId>fixture</UserId>"
                f"<Arn>arn:aws:iam::{caller}:user/fixture</Arn></GetCallerIdentityResult>"
                "</GetCallerIdentityResponse>",
                "text/xml",
            )
            return
        if action == "AssumeRole":
            self.role_requests.append(query)
            role = query["RoleArn"][0]
            account = role.split(":")[4]
            if account == self.denied_account:
                self.respond(
                    '<ErrorResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">'
                    "<Error><Type>Sender</Type><Code>RegionDisabledException</Code>"
                    "<Message>STS is not activated in this region.</Message></Error>"
                    "<RequestId>fixture-private-request-id</RequestId></ErrorResponse>",
                    "text/xml",
                    status=403,
                )
                return
            expiration = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
            self.respond(
                '<AssumeRoleResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">'
                "<AssumeRoleResult><Credentials>"
                f"<AccessKeyId>ASIA{account}</AccessKeyId>"
                "<SecretAccessKey>fixture-secret</SecretAccessKey><SessionToken>fixture-token</SessionToken>"
                f"<Expiration>{expiration}</Expiration>"
                "</Credentials></AssumeRoleResult></AssumeRoleResponse>",
                "text/xml",
            )
            return
        if action == "ListUsers":
            self.calls.append((action, caller))
            self.respond(
                '<ListUsersResponse xmlns="https://iam.amazonaws.com/doc/2010-05-08/">'
                "<ListUsersResult><Users/><IsTruncated>false</IsTruncated>"
                "</ListUsersResult></ListUsersResponse>",
                "text/xml",
            )
            return
        if action in {
            "DescribeInstances",
            "DescribeVolumes",
            "DescribeDBInstances",
            "DescribeLoadBalancers",
        }:
            self.calls.append((action, caller))
            if action == "DescribeInstances":
                self.respond(
                    "<DescribeInstancesResponse><reservationSet><item><instancesSet>"
                    "<item><instanceId>i-example</instanceId></item>"
                    "</instancesSet></item></reservationSet></DescribeInstancesResponse>",
                    "text/xml",
                )
            else:
                self.respond(
                    f"<{action}Response><{action}Result/></{action}Response>",
                    "text/xml",
                )
            return
        if action == "DescribeSubnets":
            region = authorization.split(",")[0].split("/")[-3]
            self.calls.append((action, region))
            self.subnet_accounts.append((caller, region))
            self.respond(
                '<DescribeSubnetsResponse xmlns="http://ec2.amazonaws.com/doc/2016-11-15/">'
                f"<subnetSet><item><subnetId>subnet-{region}</subnetId>"
                f"<vpcId>vpc-{region}</vpcId></item></subnetSet></DescribeSubnetsResponse>",
                "text/xml",
            )
            return
        if action == "DescribeVpcs":
            region = authorization.split(",")[0].split("/")[-3]
            self.calls.append((action, region))
            self.ec2_accounts.append((caller, region))
            if self.throttle_vpc_requests:
                type(self).throttle_vpc_requests -= 1
                self.respond(
                    "<Response><Errors><Error><Code>RequestLimitExceeded</Code>"
                    "<Message>Fixture rate limit</Message></Error></Errors>"
                    "<RequestID>fixture</RequestID></Response>",
                    "text/xml",
                    status=503,
                )
                return
            if self.synchronize_failure:
                if region == self.fail_region:
                    if not self.parallel_request_started.wait(timeout=5):
                        self.send_error(
                            500, "Fixture did not receive an overlapping request"
                        )
                        return
                else:
                    self.parallel_request_started.set()
                    sleep(0.3)
            if self.ec2_delay:
                self.observe_parallel_request(caller)
            if region == self.fail_region:
                self.send_error(403, "Fixture EC2 error")
                return
            if query.get("NextToken") == ["second"]:
                identifier, token = "vpc-second", ""
            else:
                identifier = f"vpc-{region}"
                token = "<nextToken>second</nextToken>" if region == REGIONS[0] else ""
            self.respond(
                '<DescribeVpcsResponse xmlns="http://ec2.amazonaws.com/doc/2016-11-15/">'
                f"{token}<vpcSet><item><vpcId>{identifier}</vpcId></item></vpcSet></DescribeVpcsResponse>",
                "text/xml",
            )
            return
        self.send_error(400, "Unexpected AWS request")

    def observe_parallel_request(self, account: str) -> None:
        """Hold fixture requests open and record account and region overlap."""
        fixture = type(self)
        with fixture.ec2_lock:
            active = fixture.ec2_active.get(account, 0) + 1
            fixture.ec2_active[account] = active
            fixture.ec2_peak_regions[account] = max(
                active, fixture.ec2_peak_regions.get(account, 0)
            )
            fixture.ec2_peak_accounts = max(
                fixture.ec2_peak_accounts, len(fixture.ec2_active)
            )
        try:
            sleep(fixture.ec2_delay)
        finally:
            with fixture.ec2_lock:
                fixture.ec2_active[account] -= 1
                if not fixture.ec2_active[account]:
                    del fixture.ec2_active[account]

    def respond_json(self, payload: dict[str, object]) -> None:
        """Send a successful AWS JSON response."""
        self.respond(json.dumps(payload), "application/x-amz-json-1.1")

    def respond(self, body: str, content_type: str, *, status: int = 200) -> None:
        """Write one complete AWS response."""
        encoded = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: object) -> None:
        """Keep normal fixture traffic quiet."""


@pytest.fixture
def aws_environment(tmp_path: Path) -> Iterator[dict[str, str]]:
    """Isolate the SDK from the real AWS profile and use a loopback endpoint."""
    AwsResponses.calls.clear()
    AwsResponses.organization_ids.clear()
    AwsResponses.fail_region = None
    AwsResponses.throttle_vpc_requests = 0
    AwsResponses.member_accounts = False
    AwsResponses.extra_account = False
    AwsResponses.denied_account = None
    AwsResponses.deny_base_identity = False
    AwsResponses.role_requests.clear()
    AwsResponses.ec2_accounts.clear()
    AwsResponses.subnet_accounts.clear()
    AwsResponses.ec2_delay = 0
    AwsResponses.ec2_active.clear()
    AwsResponses.ec2_peak_regions.clear()
    AwsResponses.ec2_peak_accounts = 0
    AwsResponses.synchronize_failure = False
    AwsResponses.parallel_request_started.clear()
    config = tmp_path / "config"
    config.write_text("[profile fixture]\nregion = us-east-1\n", encoding="utf-8")
    credentials = tmp_path / "credentials"
    credentials.write_text(
        "[fixture]\naws_access_key_id = fixture\naws_secret_access_key = fixture\n",
        encoding="utf-8",
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), AwsResponses) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {
                **{
                    name: value
                    for name, value in os.environ.items()
                    if not name.upper().startswith("AWS_")
                },
                "AWS_CONFIG_FILE": str(config),
                "AWS_SHARED_CREDENTIALS_FILE": str(credentials),
                "AWS_ENDPOINT_URL": f"http://127.0.0.1:{server.server_port}",
                "AWS_EC2_METADATA_DISABLED": "true",
                "AWS_MAX_ATTEMPTS": "1",
                "NO_PROXY": "127.0.0.1,localhost",
            }
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def workflow_config(tmp_path: Path) -> Path:
    """Use the documented YAML with a local profile name."""
    path = tmp_path / "mixed.yaml"
    mixed = (EXAMPLES / "mixed-workflow.yaml").read_text(encoding="utf-8")
    path.write_text(
        mixed.replace("profile: chronicles", "profile: fixture"), encoding="utf-8"
    )
    return path


def run_workflow(
    config: Path, environment: dict[str, str], *args: str, include: str | None = ACCOUNT
) -> subprocess.CompletedProcess[str]:
    """Run the actual workflow CLI and capture its target result."""
    assert BINARY.is_file(), f"build {BINARY.name} in release mode first"
    return subprocess.run(
        [
            str(BINARY),
            "run",
            "--config-file",
            str(config),
            *(("--include", include) if include is not None else ()),
            *args,
        ],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )


def test_mixed_workflow_uses_rust_sdk_and_python_worker(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Expect a native VPC count and an original Python noop per region."""
    result = run_workflow(workflow_config, aws_environment, "--python", sys.executable)
    assert result.returncode == 0, result.stderr
    target = json.loads(result.stdout)
    assert target["dry_run"] and target["total_entities"] == 1
    (entity,) = target["entities"]
    assert entity["id"] == ACCOUNT and entity["status"] == "success"
    assert [(task["region"], task["task_name"]) for task in entity["tasks"]] == [
        (region, task) for region in REGIONS for task in ("count_vpc", "noop")
    ]
    for count, noop in zip(entity["tasks"][::2], entity["tasks"][1::2], strict=True):
        assert count["status"] == noop["status"] == "success"
        region = count["region"]
        ids = [f"vpc-{region}"]
        if region == REGIONS[0]:
            ids.append("vpc-second")
        assert count["result"] == {
            "region": region,
            "vpc_count": len(ids),
            "vpc_ids": ids,
        }
        assert count["actions"] == [
            f"Counted {len(ids)} VPC(s) in account {ACCOUNT} region {region}"
        ]
        assert noop["result"] == {
            "message": "noop",
            "execution_target_id": ACCOUNT,
            "dry_run": True,
        }
        assert noop["actions"] == []
    assert [
        region
        for operation, region in AwsResponses.calls
        if operation == "DescribeVpcs"
    ] == [REGIONS[0], *REGIONS]
    assert AwsResponses.calls.count(("DescribeOrganization", "")) == 1


def test_python_worker_advertises_only_selected_tasks() -> None:
    """The worker must not add implicit names or require AWS for universal tasks."""
    invocation = {
        "provider": "aws",
        "task_name": "noop_fail",
        "task_id": "failure",
        "execution_target_id": ACCOUNT,
        "execution_target_name": "fixture",
        "execution_target_type": "account",
        "region": REGIONS[0],
        "dry_run": True,
        "metadata": {},
        "dependency_data": {},
    }
    requests = [{"type": "run", "invocations": [invocation]}, {"type": "stop"}]
    process = subprocess.run(
        [sys.executable, "-m", "anvil._rust_task_worker", invocation["task_name"]],
        input="".join(json.dumps(message) + "\n" for message in requests),
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    header, reply = map(json.loads, process.stdout.splitlines())
    assert header["task_names"] == [invocation["task_name"]]
    assert reply["results"][0]["error"] == "Intentional noop failure for testing"


def test_missing_python_is_rejected_before_aws(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Catch a configuration error before starting provider discovery."""
    set_tasks(workflow_config, [{"name": "python_only"}])
    result = run_workflow(
        workflow_config, aws_environment, "--python-task", "python_only"
    )
    assert result.returncode != 0
    assert "require --python" in result.stderr
    assert AwsResponses.calls == []


def test_rust_only_needs_no_python(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """The same CLI can run the native task with no Python interpreter."""
    set_tasks(workflow_config, [{"name": "count_vpc"}])
    result = run_workflow(workflow_config, aws_environment)
    assert result.returncode == 0, result.stderr
    (entity,) = json.loads(result.stdout)["entities"]
    assert [task["task_name"] for task in entity["tasks"]] == ["count_vpc"] * len(
        REGIONS
    )
    assert entity["status"] == "success"


def test_worker_failure_keeps_native_results(
    workflow_config: Path, aws_environment: dict[str, str], tmp_path: Path
) -> None:
    """Keep all native results and report every Python invocation as failed."""
    result = run_workflow(
        workflow_config, aws_environment, "--python", str(tmp_path / "missing-python")
    )
    assert result.returncode != 0
    (entity,) = json.loads(result.stdout)["entities"]
    assert entity["status"] == "error"
    assert len(entity["tasks"]) == 2 * len(REGIONS)
    assert all(task["status"] == "success" for task in entity["tasks"][::2])
    assert all(
        task["status"] == "error" and task["error"] for task in entity["tasks"][1::2]
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job accounting")
def test_benchmark_compares_both_workflows(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Check parity and process-tree accounting on the offline AWS fixture."""
    benchmark = RUST / "benchmarks/benchmark_mixed.py"
    run = subprocess.run(
        [sys.executable, str(benchmark), str(workflow_config), "--include", ACCOUNT],
        env=aws_environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    report = json.loads(run.stdout.split("\n", 1)[1])
    assert report["successful_tasks"] == 2 * len(REGIONS)
    assert report["python"]["processes"] >= 1
    assert report["rust_mixed"]["processes"] >= 2
    assert report["rust_mixed"]["worker_requests"] == len(REGIONS)
    assert report["python"]["peak_mib"] > 0
    assert report["rust_mixed"]["peak_mib"] > 0


def set_tasks(config: Path, tasks: list[dict[str, object]]) -> None:
    """Write task cases while preserving the fixture account and regions."""
    value = yaml.safe_load(config.read_text(encoding="utf-8"))
    value["targets"][0]["tasks"] = tasks
    config.write_text(yaml.safe_dump(value), encoding="utf-8")


def test_dependency_payload_crosses_into_python(
    workflow_config: Path, aws_environment: dict[str, str], tmp_path: Path
) -> None:
    """Check a dotted value and a complete TaskResult from the Rust producer."""
    configure_aws(
        workflow_config,
        metadata={
            "settings": {"inherited": True, "overridden": "target"},
            "nullable": 42,
        },
    )
    set_tasks(
        workflow_config,
        [
            {
                "name": "noop",
                "metadata": {"settings": {"overridden": "task"}, "nullable": None},
                "depends_on": ["inventory"],
                "dependency_data": {
                    "count": {"task_id": "inventory", "path": "result.vpc_count"},
                    "producer": {"task_id": "inventory"},
                },
            },
            {"id": "inventory", "name": "count_vpc"},
        ],
    )
    (tmp_path / "sitecustomize.py").write_text(
        """from anvil.providers.tasks import noop
from anvil.results import TaskResult

original = noop.run
def verify(**kwargs):
    assert kwargs["metadata"] == {"settings": {"inherited": True, "overridden": "task"}, "nullable": None}
    inputs = kwargs["dependency_data"]
    producer = inputs["producer"]
    assert isinstance(producer, TaskResult)
    assert producer.region == kwargs["region"] and producer.task_id == "inventory"
    assert producer.status.value == "success"
    assert inputs["count"] == producer.result["vpc_count"]
    kwargs["actions"].record(f"Received {inputs['count']} expected VPCs")
    return original(**kwargs)
noop.run = verify
""",
        encoding="utf-8",
    )
    environment = {
        **aws_environment,
        "PYTHONPATH": os.pathsep.join(
            filter(None, (str(tmp_path), aws_environment.get("PYTHONPATH")))
        ),
    }
    run = run_workflow(workflow_config, environment, "--python", sys.executable)
    assert run.returncode == 0, run.stderr
    (entity,) = json.loads(run.stdout)["entities"]
    assert [task["task_id"] for task in entity["tasks"]] == ["inventory", "noop"] * len(
        REGIONS
    )
    assert entity["tasks"][1]["actions"] == ["Received 2 expected VPCs"]
    assert entity["tasks"][3]["actions"] == ["Received 1 expected VPCs"]


def test_failed_dependency_skips_consumer_but_runs_finalizer(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Settle the failed region and continue working in the other regions."""
    set_tasks(
        workflow_config,
        [
            {"name": "count_vpc"},
            {"id": "consumer", "name": "noop", "depends_on": ["count_vpc"]},
            {
                "id": "finalizer",
                "name": "noop",
                "depends_on": ["consumer"],
                "always_run": True,
            },
        ],
    )
    AwsResponses.fail_region = REGIONS[0]
    run = run_workflow(workflow_config, aws_environment, "--python", sys.executable)
    assert run.returncode != 0
    (entity,) = json.loads(run.stdout)["entities"]
    failed, skipped, finalizer, *rest = entity["tasks"]
    assert failed["status"] == "error"
    assert (
        skipped["status"] == "skipped"
        and skipped["skip_reason"] == "dependency_unsuccessful"
    )
    assert finalizer["status"] == "success"
    assert len(rest) == (len(REGIONS) - 1) * 3
    assert all(task["status"] == "success" for task in rest)


def test_fail_fast_skips_queued_accounts_and_preserves_activated_finalizers(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Stop ordinary work while retaining finalizers for work that started."""
    AwsResponses.member_accounts = True
    AwsResponses.fail_region = REGIONS[0]
    configure_aws(
        workflow_config,
        fail_fast=True,
        max_workers=1,
        regions=list(REGIONS[:2]),
        tasks=[
            {"name": "count_vpc"},
            {"id": "pending", "name": "noop"},
            {"id": "consumer", "name": "noop", "depends_on": ["count_vpc"]},
            {
                "id": "finalizer",
                "name": "noop",
                "depends_on": ["consumer"],
                "always_run": True,
            },
            {
                "id": "inactive_finalizer",
                "name": "noop",
                "depends_on": ["pending"],
                "always_run": True,
            },
        ],
    )
    result = run_workflow(
        workflow_config, aws_environment, "--python", sys.executable, include=None
    )
    assert result.returncode != 0
    (failed,) = json.loads(result.stdout)["entities"]
    assert failed["id"] == ACCOUNT
    first_region = {
        task["task_id"]: task
        for task in failed["tasks"]
        if task["region"] == REGIONS[0]
    }
    assert first_region["count_vpc"]["status"] == "error"
    assert first_region["finalizer"]["status"] == "success"
    assert all(
        first_region[task]["status"] == "skipped"
        and first_region[task]["skip_reason"] == "fail_fast"
        for task in ("pending", "consumer", "inactive_finalizer")
    )
    never_started = [task for task in failed["tasks"] if task["region"] == REGIONS[1]]
    assert all(
        task["status"] == "skipped" and task["skip_reason"] == "fail_fast"
        for task in never_started
    )
    assert len(never_started) == 5
    assert all(task["task_engine"] is None for task in never_started)
    assert AwsResponses.ec2_accounts == [(ACCOUNT, REGIONS[0])]
    assert AwsResponses.role_requests == []


def test_fail_fast_lets_overlapping_calls_settle(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Keep a live request's outcome and skip the next region."""
    AwsResponses.fail_region = REGIONS[0]
    AwsResponses.synchronize_failure = True
    configure_aws(
        workflow_config,
        fail_fast=True,
        max_parallel_regions=2,
        regions=list(REGIONS[:3]),
    )
    result = run_workflow(workflow_config, aws_environment, "--python", sys.executable)
    assert result.returncode != 0
    (entity,) = json.loads(result.stdout)["entities"]
    assert [(task["region"], task["status"]) for task in entity["tasks"]] == [
        (REGIONS[0], "error"),
        (REGIONS[0], "skipped"),
        (REGIONS[1], "success"),
        (REGIONS[1], "skipped"),
        (REGIONS[2], "skipped"),
        (REGIONS[2], "skipped"),
    ]
    assert all(
        task["skip_reason"] == "fail_fast"
        for task in entity["tasks"]
        if task["status"] == "skipped"
    )
    assert sorted(AwsResponses.ec2_accounts) == [
        (ACCOUNT, region) for region in REGIONS[:2]
    ]


def test_fail_fast_role_failure_prevents_next_role_assumption(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Treat account preparation failure as a trigger for the same target."""
    AwsResponses.member_accounts = True
    AwsResponses.extra_account = True
    AwsResponses.denied_account = MEMBER
    configure_aws(
        workflow_config,
        fail_fast=True,
        max_workers=1,
        regions=["us-east-2"],
        tasks=[{"name": "count_vpc"}],
    )
    result = run_workflow(workflow_config, aws_environment, include=None)
    assert result.returncode != 0
    direct, denied = json.loads(result.stdout)["entities"]
    assert direct["status"] == "success" and denied["status"] == "error"
    assert [direct["id"], denied["id"]] == [ACCOUNT, MEMBER]
    assert [request["RoleArn"] for request in AwsResponses.role_requests] == [
        [f"arn:aws:iam::{MEMBER}:role/OrganizationAccountAccessRole"]
    ]


def test_fail_fast_is_scoped_to_one_configured_target(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """A failure does not stop a separate target in the same organization."""
    AwsResponses.fail_region = REGIONS[0]
    configure_aws(
        workflow_config,
        fail_fast=True,
        regions=[REGIONS[0]],
        tasks=[{"name": "count_vpc"}],
    )
    config = yaml.safe_load(workflow_config.read_text(encoding="utf-8"))
    (failing,) = config["targets"]
    config["max_parallel_targets"] = 2
    config["targets"].append(
        {**failing, "name": "independent", "regions": [REGIONS[1]]}
    )
    workflow_config.write_text(yaml.safe_dump(config), encoding="utf-8")
    result = run_workflow(workflow_config, aws_environment)
    assert result.returncode != 0
    first, second = json.loads(result.stdout)["targets"]
    assert first["entities"][0]["tasks"][0]["status"] == "error"
    assert second["entities"][0]["tasks"][0]["status"] == "success"


def test_missing_dependency_value_fails_before_worker(
    workflow_config: Path, aws_environment: dict[str, str], tmp_path: Path
) -> None:
    """Reject a missing dotted value before calling the Python task."""
    set_tasks(
        workflow_config,
        [
            {"name": "count_vpc"},
            {
                "name": "noop",
                "depends_on": ["count_vpc"],
                "dependency_data": {
                    "count": {"task_id": "count_vpc", "path": "result.missing"}
                },
            },
        ],
    )
    run = run_workflow(
        workflow_config, aws_environment, "--python", str(tmp_path / "missing-python")
    )
    assert run.returncode != 0
    (entity,) = json.loads(run.stdout)["entities"]
    assert all(task["status"] == "success" for task in entity["tasks"][::2])
    assert all(
        task["status"] == "error"
        and "path 'result.missing' does not exist" in task["error"]
        for task in entity["tasks"][1::2]
    )


@pytest.mark.parametrize(
    ("tasks", "error"),
    [
        ([{"name": "noop", "depends_on": ["unknown"]}], "unknown task ID"),
        (
            [
                {"name": "noop", "depends_on": ["count_vpc"]},
                {"name": "count_vpc", "depends_on": ["noop"]},
            ],
            "cycle detected",
        ),
        (
            [
                {"name": "count_vpc"},
                {
                    "name": "noop",
                    "dependency_data": {
                        "count": {"task_id": "count_vpc", "path": "result.vpc_count"}
                    },
                },
            ],
            "direct dependency",
        ),
    ],
)
def test_invalid_dependencies_fail_before_aws(
    workflow_config: Path,
    aws_environment: dict[str, str],
    tasks: list[dict[str, object]],
    error: str,
) -> None:
    """Reject a bad task graph before starting provider discovery."""
    set_tasks(workflow_config, tasks)
    run = run_workflow(workflow_config, aws_environment, "--python", sys.executable)
    assert run.returncode != 0 and error in run.stderr
    assert AwsResponses.calls == []


def test_one_workflow_with_all_three_task_backends(
    tmp_path: Path, aws_environment: dict[str, str]
) -> None:
    """Discover a deployed executable and reject a duplicate universal task."""
    config = tmp_path / "plugin.yaml"
    example = (EXAMPLES / "mixed-plugin-workflow.yaml").read_text(encoding="utf-8")
    config.write_text(
        example.replace("profile: chronicles", "profile: fixture"), encoding="utf-8"
    )
    assert PLUGIN.is_file(), f"build {PLUGIN.name} in release mode first"
    environment = dict(aws_environment)
    root = tmp_path / "components"
    tasks = root / "providers/aws/tasks"
    tasks.mkdir(parents=True)
    installed = tasks / f"report_vpc_count{PLUGIN.suffix}"
    shutil.copy2(PLUGIN, installed)
    environment["ANVIL_COMPONENT_ROOT"] = str(root)
    cli = BINARY.with_name("anvil" + BINARY.suffix)
    listing = subprocess.run(
        [cli, "list", "--tasks"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert listing.returncode == 0 and "report_vpc_count" in listing.stdout
    universal = root / "providers/tasks"
    universal.mkdir()
    duplicate = universal / installed.name
    shutil.copy2(installed, duplicate)
    collision = subprocess.run(
        [cli, "list", "--tasks"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert collision.returncode != 0 and "duplicate task" in collision.stderr
    duplicate.unlink()
    assert AwsResponses.calls == []
    run = run_workflow(
        config,
        environment,
        "--python",
        sys.executable,
        "--task-component",
        f"report_vpc_count={installed}",
    )
    assert run.returncode == 0, run.stderr
    assert run.stderr.count("Running report_vpc_count for") == len(REGIONS)
    (entity,) = json.loads(run.stdout)["entities"]
    tasks = entity["tasks"]
    assert [task["task_id"] for task in tasks] == ["count_vpc", "report", "noop"] * len(
        REGIONS
    )
    assert all(task["status"] == "success" for task in tasks)
    for count, report, noop in zip(tasks[::3], tasks[1::3], tasks[2::3], strict=True):
        assert report["result"] == {
            "region": count["region"],
            "vpc_count": count["result"]["vpc_count"],
        }
        assert noop["result"]["message"] == "noop"


def test_unregistered_task_fails_before_aws(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Report an unknown task without starting AWS discovery."""
    set_tasks(workflow_config, [{"name": "report_vpc_count"}])
    result = run_workflow(workflow_config, aws_environment)
    assert result.returncode != 0
    assert "unknown task" in result.stderr and "folder task" in result.stderr
    assert AwsResponses.calls == []


def test_unknown_executable_mapping_fails_before_aws(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """A misspelled task ID fails before access to the account."""
    run = run_workflow(
        workflow_config,
        aws_environment,
        "--python",
        sys.executable,
        "--task-executable",
        f"typo={PLUGIN}",
    )
    assert run.returncode != 0
    assert "executable mapping references unknown task ID" in run.stderr
    assert AwsResponses.calls == []


def test_external_worker_checks_advertised_task_name(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Keep independent native results if an executable lacks a task."""
    set_tasks(workflow_config, [{"name": "count_vpc"}, {"name": "unadvertised"}])
    assert PLUGIN.is_file(), f"build {PLUGIN.name} in release mode first"
    run = run_workflow(
        workflow_config, aws_environment, "--task-executable", f"unadvertised={PLUGIN}"
    )
    assert run.returncode != 0
    (entity,) = json.loads(run.stdout)["entities"]
    assert all(task["status"] == "success" for task in entity["tasks"][::2])
    assert all(
        task["status"] == "error" and "does not provide unadvertised" in task["error"]
        for task in entity["tasks"][1::2]
    )


def configure_aws(
    config: Path, *, mode: str = "organization", **target_fields: object
) -> None:
    """Set account-discovery controls on an existing workflow."""
    payload = yaml.safe_load(config.read_text(encoding="utf-8"))
    target = payload["targets"][0]
    target["provider"]["mode"] = mode
    target.update(target_fields)
    config.write_text(yaml.safe_dump(payload), encoding="utf-8")


def test_organization_discovers_active_accounts_and_uses_their_credentials(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Discover members with no filter and scope every EC2 call to its account."""
    AwsResponses.member_accounts = True
    configure_aws(workflow_config, regions=["us-east-*", "us-disabled-9"])
    run = run_workflow(
        workflow_config, aws_environment, "--python", sys.executable, include=None
    )
    assert run.returncode == 0, run.stderr
    entities = json.loads(run.stdout)["entities"]
    assert [entity["id"] for entity in entities] == [ACCOUNT, MEMBER]
    assert [entity["metadata"]["access_strategy"] for entity in entities] == [
        "base_session",
        "assume_role",
    ]
    (role,) = AwsResponses.role_requests
    assert role["RoleArn"] == [
        f"arn:aws:iam::{MEMBER}:role/OrganizationAccountAccessRole"
    ]
    assert role["RoleSessionName"] == ["org-account-access-role"]
    for entity in entities:
        assert [(task["region"], task["task_name"]) for task in entity["tasks"]] == [
            (region, task) for region in REGIONS[:2] for task in ("count_vpc", "noop")
        ]
    for account in (ACCOUNT, MEMBER):
        assert [
            region for caller, region in AwsResponses.ec2_accounts if caller == account
        ] == ["us-east-1", "us-east-1", "us-east-2"]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (("--include", "PaYeR"), [ACCOUNT]),
        (("--exclude", "management"), [MEMBER]),
        (("--include", ACCOUNT, MEMBER), [ACCOUNT, MEMBER]),
        (("--include", "999999999999"), []),
    ],
)
def test_organization_filters(
    workflow_config: Path,
    aws_environment: dict[str, str],
    arguments: tuple[str, ...],
    expected: list[str],
) -> None:
    """Apply account IDs and management aliases to the discovered set."""
    AwsResponses.member_accounts = True
    configure_aws(workflow_config, regions=["us-east-2"], tasks=[{"name": "count_vpc"}])
    run = run_workflow(workflow_config, aws_environment, *arguments, include=None)
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    assert_provider_logs(
        run.stderr, "aws", "rust-aws-mixed", len(expected), candidates=2
    )
    assert [entity["id"] for entity in result["entities"]] == expected
    assert sorted(account for account, _ in AwsResponses.ec2_accounts) == sorted(
        expected
    )


def test_accounts_mode_uses_explicit_profile_without_organizations(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Run an explicit account using direct credentials and default region."""
    configure_aws(
        workflow_config,
        mode="accounts",
        include=[ACCOUNT],
        tasks=[{"name": "count_vpc"}],
    )
    payload = yaml.safe_load(workflow_config.read_text(encoding="utf-8"))
    del payload["targets"][0]["regions"]
    workflow_config.write_text(yaml.safe_dump(payload), encoding="utf-8")
    run = run_workflow(workflow_config, aws_environment, include=None)
    assert run.returncode == 0, run.stderr
    (entity,) = json.loads(run.stdout)["entities"]
    assert entity["metadata"]["access_strategy"] == "direct_profile"
    assert all(task["region"] == "us-east-1" for task in entity["tasks"])
    assert not {"DescribeOrganization", "ListAccounts", "ListRegions"}.intersection(
        operation for operation, _ in AwsResponses.calls
    )


def test_accounts_mode_narrows_and_passes_role_options(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Use the configured role only on the intersection with the CLI filter."""
    configure_aws(
        workflow_config,
        mode="accounts",
        include=[ACCOUNT, MEMBER],
        regions=["us-east-2"],
        tasks=[{"name": "count_vpc"}],
        provider={
            "name": "aws",
            "mode": "accounts",
            "options": {
                "profile": "fixture",
                "role_name": "CustomAccess",
                "role_session_name": "test-run",
                "external_id": "fixture-external",
            },
        },
    )
    run = run_workflow(
        workflow_config, aws_environment, "--include", MEMBER, SUSPENDED, include=None
    )
    assert run.returncode == 0, run.stderr
    (entity,) = json.loads(run.stdout)["entities"]
    assert entity["id"] == MEMBER
    (role,) = AwsResponses.role_requests
    assert role["RoleArn"] == [f"arn:aws:iam::{MEMBER}:role/CustomAccess"]
    assert role["RoleSessionName"] == ["test-run"]
    assert role["ExternalId"] == ["fixture-external"]
    assert AwsResponses.ec2_accounts == [(MEMBER, "us-east-2")]


def test_temporary_profile_credentials_reused_across_roles(
    workflow_config: Path, aws_environment: dict[str, str], tmp_path: Path
) -> None:
    """Load one temporary source identity while keeping member roles separate."""
    profile = Path(aws_environment["AWS_CONFIG_FILE"])
    Path(aws_environment["AWS_SHARED_CREDENTIALS_FILE"]).write_text(
        "", encoding="utf-8"
    )
    credentials = {
        "Version": 1,
        "AccessKeyId": "fixture",
        "SecretAccessKey": "fixture-secret",
        "SessionToken": "fixture-token",
        "Expiration": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    helper = tmp_path / "credentials.py"
    helper.write_text(
        "from pathlib import Path\n"
        "with Path(__file__).with_suffix('.log').open('a') as log:\n"
        "    log.write('load\\n')\n"
        f"print({json.dumps(credentials)!r})\n",
        encoding="utf-8",
    )
    profile.write_text(
        "[profile fixture]\nregion = us-east-1\n"
        f'credential_process = "{Path(sys.executable).as_posix()}" "{helper.as_posix()}"\n',
        encoding="utf-8",
    )
    AwsResponses.member_accounts = True
    AwsResponses.extra_account = True
    configure_aws(workflow_config, regions=["us-east-2"], tasks=[{"name": "count_vpc"}])
    run = run_workflow(workflow_config, aws_environment, include=None)
    assert run.returncode == 0, run.stderr
    assert helper.with_suffix(".log").read_text(encoding="utf-8").splitlines() == [
        "load"
    ]
    assert len(AwsResponses.role_requests) == 2
    assert sorted(AwsResponses.ec2_accounts) == sorted(
        (account, "us-east-2") for account in (ACCOUNT, MEMBER, EXTRA)
    )


def test_wrong_assumed_identity_stops_before_tasks(
    workflow_config: Path,
    aws_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject credentials that resolve to a different account after AssumeRole."""
    AwsResponses.member_accounts = True
    monkeypatch.setattr(AwsResponses, "assumed_identity", ACCOUNT)
    configure_aws(workflow_config, regions=["us-east-2"], tasks=[{"name": "count_vpc"}])
    run = run_workflow(
        workflow_config, aws_environment, "--include", MEMBER, include=None
    )
    assert run.returncode != 0
    (failed,) = json.loads(run.stdout)["entities"]
    assert failed["id"] == MEMBER and failed["status"] == "error"
    assert "credentials do not match selected account" in failed["error"]
    assert failed["tasks"] == []
    assert len(AwsResponses.role_requests) == 1
    assert AwsResponses.ec2_accounts == []


def test_role_failure_preserves_other_account_results(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Record denied member access separately from successful native work."""
    AwsResponses.member_accounts = True
    AwsResponses.denied_account = MEMBER
    configure_aws(workflow_config, regions=["us-east-2"], tasks=[{"name": "count_vpc"}])
    run = run_workflow(workflow_config, aws_environment, include=None)
    assert run.returncode != 0
    success, failed = json.loads(run.stdout)["entities"]
    assert success["id"] == ACCOUNT and success["status"] == "success"
    assert failed["id"] == MEMBER and failed["status"] == "error" and failed["error"]
    assert failed["tasks"] == []
    assert AwsResponses.ec2_accounts == [(ACCOUNT, "us-east-2")]


def test_organization_all_regions_excludes_disabled_regions(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Expand the all selector in a deterministic order."""
    configure_aws(workflow_config, regions=["all"], tasks=[{"name": "count_vpc"}])
    run = run_workflow(workflow_config, aws_environment, include=None)
    assert run.returncode == 0, run.stderr
    (entity,) = json.loads(run.stdout)["entities"]
    assert [task["region"] for task in entity["tasks"]] == sorted(REGIONS)


def test_parallel_limits_bound_accounts_and_regions(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Exercise concurrent requests while checking limits and result order."""
    AwsResponses.member_accounts = True
    AwsResponses.extra_account = True
    AwsResponses.ec2_delay = 0.25
    regions = list(REGIONS[:3])
    configure_aws(
        workflow_config,
        max_workers=2,
        max_parallel_regions=2,
        regions=regions,
        tasks=[{"name": "count_vpc"}],
    )
    run = run_workflow(workflow_config, aws_environment, include=None)
    assert run.returncode == 0, run.stderr
    entities = json.loads(run.stdout)["entities"]
    assert [entity["id"] for entity in entities] == [ACCOUNT, MEMBER, EXTRA]
    assert all("benchmark" not in entity for entity in entities)
    assert all(
        [task["region"] for task in entity["tasks"]] == regions for entity in entities
    )
    assert AwsResponses.ec2_peak_accounts == 2
    assert AwsResponses.ec2_peak_regions == {ACCOUNT: 2, MEMBER: 2, EXTRA: 2}


@pytest.mark.parametrize(("limit", "scoped"), [(None, False), (1, False), (1, True)])
def test_parallel_regions_reuse_python_workers(
    workflow_config: Path,
    aws_environment: dict[str, str],
    tmp_path: Path,
    limit: int | None,
    scoped: bool,
) -> None:
    """Share the Python budget without changing regional result order."""
    AwsResponses.member_accounts = limit is not None
    tasks = [{"name": "noop"}]
    if scoped:
        tasks.insert(0, {"name": "count_vpc"})
    configure_aws(
        workflow_config, max_parallel_regions=2, regions=list(REGIONS[:4]), tasks=tasks
    )
    (tmp_path / "sitecustomize.py").write_text(
        """import os
from time import sleep
from anvil.providers.tasks import noop

original = noop.run
def record_process(**kwargs):
    sleep(0.25)
    kwargs["actions"].record(str(os.getpid()))
    return original(**kwargs)
noop.run = record_process
""",
        encoding="utf-8",
    )
    environment = {
        **aws_environment,
        "PYTHONPATH": os.pathsep.join(
            filter(None, (str(tmp_path), aws_environment.get("PYTHONPATH")))
        ),
    }
    environment.pop("ANVIL_MAX_PYTHON_WORKERS", None)
    if limit is not None:
        environment["ANVIL_MAX_PYTHON_WORKERS"] = str(limit)
    args = ["--task-scope", "count_vpc=target"] if scoped else []
    run = run_workflow(
        workflow_config, environment, "--python", sys.executable, *args, include=None
    )
    assert run.returncode == 0, run.stderr
    entities = json.loads(run.stdout)["entities"]
    expected = [ACCOUNT, MEMBER] if limit is not None else [ACCOUNT]
    assert [entity["id"] for entity in entities] == expected
    workers = set()
    for entity in entities:
        rows = [row for row in entity["tasks"] if row["task_name"] == "noop"]
        assert [task["region"] for task in rows] == list(REGIONS[:4])
        workers.update(task["actions"][0] for task in rows)
    assert len(workers) == (limit or 2)


@pytest.mark.parametrize("stop", ["cancel", "fail_fast"])
def test_waiting_python_tasks_recheck_eligibility(
    workflow_config: Path, aws_environment: dict[str, str], tmp_path: Path, stop: str
) -> None:
    """A queued call must not start after a stop, but activated cleanup still runs."""
    configure_aws(
        workflow_config,
        max_parallel_regions=4,
        fail_fast=True,
        regions=list(REGIONS[:4]),
        tasks=[
            {"id": "work", "name": "noop"},
            {
                "id": "cleanup",
                "name": "noop",
                "depends_on": ["work"],
                "always_run": True,
            },
        ],
    )
    (tmp_path / "sitecustomize.py").write_text(
        """import os
from pathlib import Path
from anvil.providers.tasks import noop
original = noop.run
started = False
def stop_once(**kwargs):
    global started
    if not started:
        started = True
        if os.environ["TEST_STOP"] == "cancel":
            Path(os.environ["ANVIL_CANCEL_FILE"]).touch()
        else:
            raise RuntimeError("first call failed")
    return original(**kwargs)
noop.run = stop_once
""",
        encoding="utf-8",
    )
    env = {
        **aws_environment,
        "ANVIL_MAX_PYTHON_WORKERS": "1",
        "ANVIL_CANCEL_FILE": str(tmp_path / "cancel"),
        "TEST_STOP": stop,
        "PYTHONPATH": os.pathsep.join([str(tmp_path), str(ROOT / "src")]),
    }
    run = run_workflow(workflow_config, env, "--python", sys.executable)
    assert run.returncode == (130 if stop == "cancel" else 1), run.stderr
    (entity,) = json.loads(run.stdout)["entities"]
    first, cleanup, *waiting = entity["tasks"]
    assert first["status"] == ("success" if stop == "cancel" else "error")
    assert cleanup["task_id"] == "cleanup" and cleanup["status"] == "success"
    assert len(waiting) == 6
    reason = "cancelled_before_start" if stop == "cancel" else "fail_fast"
    assert all(row["skip_reason"] == reason for row in waiting)


def test_python_limit_only_applies_to_python_tasks(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    configure_aws(workflow_config, regions=[REGIONS[0]], tasks=[{"name": "noop"}])
    env = {**aws_environment, "ANVIL_MAX_PYTHON_WORKERS": "0"}
    invalid = run_workflow(workflow_config, env, "--python", sys.executable)
    assert invalid.returncode != 0 and "ANVIL_MAX_PYTHON_WORKERS" in invalid.stderr
    native = run_workflow(workflow_config, env)
    assert native.returncode == 0, native.stderr


@pytest.mark.parametrize(
    ("max_workers", "max_parallel_regions", "message"),
    [
        (0, 1, "max_workers must be at least 1"),
        (1, 9, "max_parallel_regions must be between 1 and 8"),
    ],
)
def test_invalid_parallel_limits_rejected_before_aws(
    workflow_config: Path,
    aws_environment: dict[str, str],
    max_workers: int,
    max_parallel_regions: int,
    message: str,
) -> None:
    """Reject values outside Anvil's execution limits."""
    configure_aws(
        workflow_config,
        max_workers=max_workers,
        max_parallel_regions=max_parallel_regions,
    )
    run = run_workflow(workflow_config, aws_environment, "--python", sys.executable)
    assert run.returncode != 0 and message in run.stderr
    assert AwsResponses.calls == []


@pytest.mark.parametrize(("mode", "peak"), [("accounts", 2), ("organization", 1)])
def test_configured_target_limit_and_organization_exclusivity(
    workflow_config: Path,
    aws_environment: dict[str, str],
    tmp_path: Path,
    mode: str,
    peak: int,
) -> None:
    """Run independent targets in parallel and serialize targets in the same organization."""
    AwsResponses.ec2_delay = 0.25
    configure_aws(
        workflow_config,
        mode=mode,
        include=[ACCOUNT],
        regions=["us-east-2"],
        tasks=[{"name": "count_vpc"}],
    )
    payload = yaml.safe_load(workflow_config.read_text(encoding="utf-8"))
    (target,) = payload["targets"]
    names = ["first", "second", "third"]
    payload["targets"] = [{**target, "name": name} for name in names]
    payload["max_parallel_targets"] = 2
    workflow_config.write_text(yaml.safe_dump(payload), encoding="utf-8")
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "anvil.cli",
            "run",
            "--engine",
            "rust",
            "--config-file",
            str(workflow_config),
        ],
        env={**aws_environment, "ANVIL_RUST_ENGINE": str(BINARY)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    (result_dir,) = (tmp_path / "results/mixed").iterdir()
    targets = list((result_dir / "targets").glob("*.json"))
    assert {target_file.stem for target_file in targets} == set(names)
    records = [
        json.loads(line)
        for line in (result_dir / "results.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert sorted(
        record["target"] for record in records if record["record_type"] == "task"
    ) == sorted(names)
    summary = json.loads((result_dir / "summary.json").read_bytes())
    assert [entry["target"] for entry in summary["targets"]] == names
    assert AwsResponses.ec2_peak_regions == {ACCOUNT: peak}
    if mode == "organization":
        assert AwsResponses.calls.count(("ListAccounts", "")) == 1
        assert AwsResponses.calls.count(("ListRegions", "")) == 1


def run_anvil_cli(
    config: Path, environment: dict[str, str], *args: str, engine: str = "rust"
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "anvil.cli",
            "run",
            "--engine",
            engine,
            "--config-file",
            str(config),
            "--dry-run",
            "--benchmark",
            *args,
        ],
        env={
            "ANVIL_RUST_ENGINE": str(BINARY),
            **environment,
            "PYTHONIOENCODING": "utf-8",
        },
        cwd=config.parent,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize("engine", ["python", "rust"])
@pytest.mark.parametrize("organizations", [1, 2])
def test_organization_cache_shares_discovery_but_not_filters(
    workflow_config: Path,
    aws_environment: dict[str, str],
    engine: str,
    organizations: int,
) -> None:
    """Discover once per organization and apply account and region filters per target."""
    AwsResponses.member_accounts = True
    if organizations == 2:
        AwsResponses.organization_ids.extend(["o-first", "o-second"])
    configure_aws(workflow_config, tasks=[{"name": "noop"}])
    payload = yaml.safe_load(workflow_config.read_text(encoding="utf-8"))
    (base,) = payload["targets"]
    selections = [("payer", ACCOUNT, "us-east-2"), ("member", MEMBER, "us-west-2")]
    payload["max_parallel_targets"] = 2
    payload["targets"] = [
        {**base, "name": name, "include": [account], "regions": [region]}
        for name, account, region in selections
    ]
    workflow_config.write_text(yaml.safe_dump(payload), encoding="utf-8")
    run = run_anvil_cli(workflow_config, aws_environment, engine=engine)
    assert run.returncode == 0, run.stderr
    assert AwsResponses.calls.count(("ListAccounts", "")) == organizations
    assert AwsResponses.calls.count(("ListRegions", "")) == organizations
    (results,) = (workflow_config.parent / "results/mixed").glob("*/results.jsonl")
    rows = [json.loads(line) for line in results.read_bytes().splitlines()]
    assert sorted(
        (row["target"], row["entity_id"], row["region"])
        for row in rows
        if row["record_type"] == "task"
    ) == sorted(selections)


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_assume_role_failure_is_concise_in_saved_results(
    workflow_config: Path, aws_environment: dict[str, str], engine: str
) -> None:
    """Preserve the AWS operation, code and message without serializing the SDK response."""
    AwsResponses.member_accounts = True
    AwsResponses.denied_account = MEMBER
    configure_aws(
        workflow_config,
        include=[MEMBER],
        regions=["us-east-2"],
        tasks=[{"name": "noop"}],
    )
    run = run_anvil_cli(workflow_config, aws_environment, engine=engine)
    assert run.returncode == 1, run.stderr
    (directory,) = (workflow_config.parent / "results/mixed").iterdir()
    (record,) = (directory / "results.jsonl").read_bytes().splitlines()
    (target,) = (directory / "targets").glob("*.json")
    (entity,) = json.loads(target.read_bytes())["entities"]
    message = entity["error"]
    assert message == json.loads(record)["error"]
    if engine == "python":
        message = message.replace(" (reached max retries: 0)", "")
    assert message == (
        "An error occurred (RegionDisabledException) when calling the AssumeRole operation: "
        "STS is not activated in this region."
    )


@pytest.mark.parametrize("engine", ["rust", "python"])
@pytest.mark.parametrize("throttled", [1, 2])
def test_throttled_read_respects_attempt_limit(
    workflow_config: Path, aws_environment: dict[str, str], engine: str, throttled: int
) -> None:
    """Retry a transient throttle and stop at the SDK limit without replaying tasks."""
    aws_environment.update(AWS_MAX_ATTEMPTS="2", AWS_RETRY_MODE="standard")
    AwsResponses.throttle_vpc_requests = throttled
    configure_aws(
        workflow_config,
        regions=[REGIONS[1]],
        tasks=[{"name": "count_vpc"}, {"name": "noop", "depends_on": ["count_vpc"]}],
    )
    run = run_anvil_cli(workflow_config, aws_environment, engine=engine)
    assert run.returncode == int(throttled == 2), run.stderr
    assert AwsResponses.ec2_accounts == [(ACCOUNT, REGIONS[1])] * 2
    (results,) = (workflow_config.parent / "results/mixed").glob("*/results.jsonl")
    with results.open(encoding="utf-8") as stream:
        read, dependent = (
            row for row in map(json.loads, stream) if row["record_type"] == "task"
        )
    assert read["task_engine"] == engine
    if throttled == 1:
        assert read["status"] == dependent["status"] == "success"
        assert dependent["task_engine"] == engine
    else:
        assert read["status"] == "error"
        assert dependent["status"] == "skipped"
        assert dependent["skip_reason"] == "dependency_unsuccessful"


def install_python_tasks(tmp_path: Path, aws_environment: dict[str, str]) -> None:
    """Expose two stock callables under extension names for worker tests."""
    package = tmp_path / "fixture_tasks"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "custom_noop.py").write_text(
        "from anvil.providers.tasks.noop import run as run\n", encoding="utf-8"
    )
    (package / "custom_read.py").write_text(
        "from anvil.providers.aws.tasks.count_vpc import run as run\n", encoding="utf-8"
    )
    plugin = tmp_path / "fixture_tasks-1.dist-info"
    plugin.mkdir()
    (plugin / "METADATA").write_text(
        "Name: fixture-tasks\nVersion: 1\n", encoding="utf-8"
    )
    (plugin / "entry_points.txt").write_text(
        "[anvil.providers.aws.tasks]\nfixture = fixture_tasks\n", encoding="utf-8"
    )
    aws_environment["PYTHONPATH"] = os.pathsep.join([str(tmp_path), str(ROOT / "src")])


def test_python_extension_alongside_native_task(
    workflow_config: Path, aws_environment: dict[str, str], tmp_path: Path
) -> None:
    """Resolve a Python extension while leaving the stock dependency in Rust."""
    install_python_tasks(tmp_path, aws_environment)
    configure_aws(
        workflow_config,
        regions=[REGIONS[0]],
        tasks=[{"name": "noop"}, {"name": "custom_noop", "depends_on": ["noop"]}],
    )
    run = run_anvil_cli(workflow_config, aws_environment)
    assert run.returncode == 0, run.stderr
    (results,) = (tmp_path / "results/mixed").glob("*/results.jsonl")
    with results.open(encoding="utf-8") as stream:
        rows = [row for row in map(json.loads, stream) if row["record_type"] == "task"]
    assert [(row["task_name"], row["task_engine"]) for row in rows] == [
        ("noop", "rust"),
        ("custom_noop", "python"),
    ]


@pytest.mark.parametrize("mode", ["python", "rust", "mixed", "standalone", "scoped"])
@pytest.mark.parametrize(
    ("interrupt", "fail"),
    [(False, False), (True, False), (True, True)]
    + ([("term", False)] if os.name == "posix" else []),
)
def test_graceful_cancellation(
    workflow_config: Path,
    aws_environment: dict[str, str],
    tmp_path: Path,
    mode: str,
    interrupt: bool | str,
    fail: bool,
) -> None:
    """Cancel during a read, drain it and finalize only its activated chain."""
    if mode == "mixed":
        install_python_tasks(tmp_path, aws_environment)
    configure_aws(
        workflow_config,
        regions=[REGIONS[1]],
        tasks=[
            {"id": "read", "name": "custom_read" if mode == "mixed" else "count_vpc"},
            {
                "id": "queued",
                "name": "get_aws_inline_policies",
                "metadata": {"types": ["user"]},
                "depends_on": ["read"],
            }
            if mode == "scoped"
            else {"id": "queued", "name": "count_vpc", "depends_on": ["read"]},
            {
                "id": "cleanup",
                "name": "noop",
                "depends_on": ["queued"],
                "always_run": True,
            },
            {"id": "idle", "name": "count_vpc"},
            {
                "id": "unused",
                "name": "noop",
                "depends_on": ["idle"],
                "always_run": True,
            },
        ],
    )
    AwsResponses.ec2_delay = 0.5
    if fail:
        AwsResponses.fail_region = REGIONS[1]
    later = workflow_config.with_name("later.yaml")
    later.write_bytes(workflow_config.read_bytes())
    command = (
        [str(BINARY.with_name("anvil" + BINARY.suffix)), "run"]
        if mode == "standalone"
        else [
            sys.executable,
            "-m",
            "anvil.cli",
            "run",
            "--engine",
            "python" if mode == "python" else "rust",
        ]
    )
    if interrupt == "term":
        command = ["bash", "-c", 'exec "$@"', "anvil-step", *command]
    with subprocess.Popen(
        [
            *command,
            "--config-file",
            workflow_config.name,
            later.name,
            "--progress",
            "off",
        ],
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
        if sys.platform == "win32"
        else 0,
        cwd=tmp_path,
        env=aws_environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            for _ in range(1000):
                if AwsResponses.ec2_accounts or process.poll() is not None:
                    break
                sleep(0.01)
            (directory,) = (tmp_path / "results/mixed").iterdir()
            if not interrupt:
                (directory / "cancel.request").touch()
            elif sys.platform == "win32":
                process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                process.send_signal(
                    signal.SIGTERM if interrupt == "term" else signal.SIGINT
                )
            _, stderr = process.communicate(timeout=20)
        finally:
            if process.poll() is None:
                process.kill()
    assert process.returncode == 130, stderr
    assert AwsResponses.ec2_accounts == [(ACCOUNT, REGIONS[1])]
    summary = json.loads((directory / "summary.json").read_bytes())
    assert not (tmp_path / "results/later").exists()
    assert summary["state"] == ("completed_with_failures" if fail else "cancelled")
    assert summary["total_interrupted_entities"] == int(not fail)
    assert summary["total_failed_tasks"] == int(fail)
    with (directory / "results.jsonl").open(encoding="utf-8") as stream:
        tasks = [row for row in map(json.loads, stream) if row["record_type"] == "task"]
    assert len(tasks) == 5
    rows = {row["task_id"]: row for row in tasks}
    assert rows["read"]["status"] == ("error" if fail else "success")
    assert rows["cleanup"]["status"] == "success"
    assert rows["read"]["task_engine"] == (
        "python" if mode in {"python", "mixed"} else "rust"
    )
    assert rows["cleanup"]["task_engine"] == ("python" if mode == "python" else "rust")
    for name in ("queued", "idle", "unused"):
        assert rows[name]["skip_reason"] == "cancelled_before_start"
        assert rows[name]["status"] == "skipped"


def test_native_inventory_needs_no_python_tasks(workflow_config: Path) -> None:
    """Plan account, regional and configured tasks using the engine catalog."""
    from anvil._rust_engine import plan_workflow

    names = [
        "list_iam_role",
        "list_iam_user",
        "list_waf_regional_resource",
        "list_sso_permission_assignment",
        "noop",
        "noop_fail",
    ]
    set_tasks(workflow_config, [{"name": name} for name in names])
    plan = plan_workflow(workflow_config)
    assert plan.compatibility_reason is None
    assert plan.python_tasks == ()


@pytest.mark.parametrize("failed", [False, True])
def test_native_dependency_join(
    workflow_config: Path, aws_environment: dict[str, str], failed: bool
) -> None:
    """Verify both branches settle before the join, including a failed sibling."""
    configure_aws(
        workflow_config,
        regions=[REGIONS[0]],
        fail_fast=False,
        tasks=[
            {"id": "root", "name": "count_vpc"},
            {
                "id": "left",
                "name": "noop_fail" if failed else "noop",
                "depends_on": ["root"],
            },
            {"id": "right", "name": "noop", "depends_on": ["root"]},
            {"id": "join", "name": "noop", "depends_on": ["left", "right"]},
        ],
    )
    parent = workflow_config.parent / "results/mixed"
    for engine in ("python", "rust"):
        before = set(parent.glob("*"))
        run = run_anvil_cli(workflow_config, aws_environment, engine=engine)
        assert run.returncode == int(failed), run.stderr
        (directory,) = set(parent.glob("*")) - before
        with (directory / "results.jsonl").open(encoding="utf-8") as stream:
            rows = [
                row for row in map(json.loads, stream) if row["record_type"] == "task"
            ]
        assert len(rows) == 4
        assert rows[0]["task_id"] == "root"
        assert rows[-1]["task_id"] == "join"
        assert {row["task_id"]: row["status"] for row in rows} == {
            "root": "success",
            "left": "error" if failed else "success",
            "right": "success",
            "join": "skipped" if failed else "success",
        }
        for row in rows:
            if row["status"] == "skipped":
                assert row["skip_reason"] == "dependency_unsuccessful"
                assert row["task_engine"] is None
            else:
                assert row["task_engine"] == engine


def test_aws_fail_fast_records_match_python(
    workflow_config: Path, aws_environment: dict[str, str], tmp_path: Path
) -> None:
    """Omit accounts still in the queue and retain finalizer results in both engines."""
    AwsResponses.member_accounts = True
    configure_aws(
        workflow_config,
        fail_fast=True,
        max_workers=1,
        regions=[REGIONS[0]],
        tasks=[
            {"name": "noop_fail"},
            {"id": "ordinary", "name": "noop"},
            {
                "id": "finalize",
                "name": "noop",
                "depends_on": ["noop_fail"],
                "always_run": True,
            },
        ],
    )
    results_dir = tmp_path / "results/mixed"
    previous_runs: set[Path] = set()
    outcomes = {}
    for engine in ("python", "rust"):
        run = run_anvil_cli(workflow_config, aws_environment, engine=engine)
        assert run.returncode == 1, run.stderr
        runs = set(results_dir.iterdir())
        (current_run,) = runs - previous_runs
        previous_runs = runs
        records = [
            json.loads(line)
            for line in (current_run / "results.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        outcomes[engine] = [
            (
                row["entity_id"],
                row.get("task_id"),
                row["status"],
                row.get("skip_reason"),
            )
            for row in records
        ]
    assert (
        outcomes["rust"]
        == outcomes["python"]
        == [
            (ACCOUNT, None, "error", None),
            (ACCOUNT, "noop_fail", "error", None),
            (ACCOUNT, "ordinary", "skipped", "fail_fast"),
            (ACCOUNT, "finalize", "success", None),
        ]
    )


@pytest.mark.parametrize("failed", [False, True])
def test_anvil_cli_writes_rust_run_artifacts(
    workflow_config: Path, aws_environment: dict[str, str], tmp_path: Path, failed: bool
) -> None:
    """Use the normal Anvil entry point and inspect its standard result files."""
    if failed:
        AwsResponses.fail_region = REGIONS[0]
    else:
        AwsResponses.member_accounts = True
    run = run_anvil_cli(workflow_config, aws_environment)
    assert run.returncode == int(failed), run.stderr
    (result_dir,) = (tmp_path / "results/mixed").iterdir()
    summary = json.loads((result_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["state"] == (
        "completed_with_failures" if failed else "completed_success"
    )
    assert summary["benchmark"]["rust_subprocess_seconds"] > 0
    assert [auth["status"] for auth in summary["auth"]] == ["success"]
    target = json.loads(
        (result_dir / "targets/rust-aws-mixed.json").read_text(encoding="utf-8")
    )
    assert target["dry_run"] is True
    metrics = target["benchmark"]
    assert metrics["completed_entity_count"] == target["total_entities"]
    assert metrics["assume_role_refresh_count"] == 0
    assert metrics["worker_utilization"] > 0
    assert (
        metrics["entity_region_limit"]
        == metrics["max_workers"] * metrics["max_parallel_regions"]
    )
    assert 0 < metrics["peak_active_coordinates"] <= metrics["entity_region_limit"]
    assert metrics["prepare_target_seconds"] >= metrics["resolve_tasks_seconds"] > 0
    assert metrics["resolve_execution_targets_seconds"] > 0
    assert metrics["entity_execution_seconds"] > 0
    assert target["total_entities"] == (1 if failed else 2)
    for entity in target["entities"]:
        regions = entity["benchmark"]["regions"]
        assert set(regions) == set(REGIONS)
        assert all(row["queue_wait_seconds"] >= 0 for row in regions.values())
    assert len(target["entities"][0]["tasks"]) == 16
    results_file = result_dir / "results.jsonl"
    query = subprocess.run(
        [
            sys.executable,
            "-m",
            "anvil.cli",
            "results",
            "--results-file",
            str(results_file),
        ],
        env=aws_environment,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert query.returncode == 0, query.stderr
    assert "count_vpc" in query.stdout and "noop" in query.stdout
    if failed:
        AwsResponses.fail_region = None
        AwsResponses.ec2_accounts.clear()
        rerun = subprocess.run(
            [
                sys.executable,
                "-m",
                "anvil.cli",
                "results",
                "--results-file",
                str(results_file),
                "--rerun",
            ],
            env={**aws_environment, "ANVIL_RUST_ENGINE": str(BINARY)},
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert rerun.returncode == 0, rerun.stderr
        (rerun_dir,) = [
            path for path in result_dir.parent.iterdir() if path != result_dir
        ]
        records = [
            json.loads(line)
            for line in (rerun_dir / "results.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert {record["engine"] for record in records} == {"rust"}
        assert all(record["dry_run"] for record in records)
        assert [
            record["task_id"] for record in records if record["record_type"] == "task"
        ] == ["count_vpc"]
        assert set(AwsResponses.ec2_accounts) == {(ACCOUNT, REGIONS[0])}


def test_anvil_cli_runs_native_subnets_and_postprocessor(
    workflow_config: Path, aws_environment: dict[str, str], tmp_path: Path
) -> None:
    """Run native inventories against both direct and assumed AWS accounts."""
    AwsResponses.member_accounts = True
    set_tasks(
        workflow_config, [{"name": "count_vpc"}, {"name": "count_subnets_with_timings"}]
    )
    configure_aws(
        workflow_config,
        regions=list(REGIONS[:2]),
        post_run=[{"processor": "sarif_report", "output": "inventory.sarif"}],
    )
    run = run_anvil_cli(workflow_config, aws_environment)
    assert run.returncode == 0, run.stderr
    (result_dir,) = (tmp_path / "results/mixed").iterdir()
    summary = json.loads((result_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["benchmark"]["rust_subprocess_seconds"] > 0
    target = json.loads(
        (result_dir / "targets/rust-aws-mixed.json").read_text(encoding="utf-8")
    )
    for entity in target["entities"]:
        assert len(entity["tasks"]) == 4
        for count, subnet in zip(
            entity["tasks"][::2], entity["tasks"][1::2], strict=True
        ):
            assert count["status"] == subnet["status"] == "success"
            assert subnet["task_engine"] == "rust"
            assert subnet["result"]["summary"]["total_subnets"] == 1
            assert subnet["actions"] == [
                f"Counted 1 subnet(s) in account {entity['id']} region {subnet['region']}"
            ]
    assert sorted(AwsResponses.subnet_accounts) == [
        (account, region) for account in (ACCOUNT, MEMBER) for region in REGIONS[:2]
    ]
    report = result_dir / "reports/rust-aws-mixed-inventory.sarif"
    assert json.loads(report.read_text(encoding="utf-8"))["version"] == "2.1.0"


def test_anvil_cli_preserves_account_scoped_tasks(
    workflow_config: Path, aws_environment: dict[str, str], tmp_path: Path
) -> None:
    """Run an account-scoped task once through Rust across two regions."""
    set_tasks(
        workflow_config,
        [
            {"name": "count_vpc"},
            {
                "name": "get_aws_inline_policies",
                "depends_on": ["count_vpc"],
                "dependency_data": {"regions": {"task_id": "count_vpc"}},
            },
        ],
    )
    configure_aws(
        workflow_config,
        mode="accounts",
        include=[ACCOUNT],
        regions=list(REGIONS[:2]),
        metadata={"types": ["user"]},
    )
    run = run_anvil_cli(workflow_config, aws_environment, "--progress", "bar")
    assert run.returncode == 0, run.stderr
    (result_dir,) = (tmp_path / "results/mixed").iterdir()
    summary = json.loads((result_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["benchmark"]["rust_subprocess_seconds"] > 0
    target = json.loads(
        (result_dir / "targets/rust-aws-mixed.json").read_text(encoding="utf-8")
    )
    (entity,) = target["entities"]
    assert [(task["task_name"], task["status"]) for task in entity["tasks"]] == [
        ("count_vpc", "success"),
        ("count_vpc", "success"),
        ("get_aws_inline_policies", "success"),
    ]
    assert entity["tasks"][-1]["task_engine"] == "rust"
    assert [call for call in AwsResponses.calls if call[0] == "ListUsers"] == [
        ("ListUsers", ACCOUNT)
    ]


def test_inline_policy_uses_each_accounts_credentials(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """IAM must use each account's session only once across all regions."""
    AwsResponses.member_accounts = True
    configure_aws(
        workflow_config,
        regions=["all"],
        tasks=[{"name": "get_aws_inline_policies", "metadata": {"types": ["user"]}}],
    )
    run = run_workflow(workflow_config, aws_environment, include=None)
    assert run.returncode == 0, run.stderr
    assert sorted(
        caller for action, caller in AwsResponses.calls if action == "ListUsers"
    ) == sorted([ACCOUNT, MEMBER])
    for entity in json.loads(run.stdout)["entities"]:
        (task,) = entity["tasks"]
        assert task["task_engine"] == "rust"
        assert task["result"] == {
            "policies": {"User": []},
            "policy_count": 0,
            "error_count": 0,
            "errors": [],
        }


@pytest.mark.parametrize("partial", [False, True])
def test_native_inline_policy_parity(
    record_property,
    workflow_config: Path,
    aws_environment: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    partial: bool,
) -> None:
    """Compare both SDKs with pagination, escaped JSON and partial IAM failures."""
    # A single allowed attempt makes botocore append a retry note even for AccessDenied.
    aws_environment["AWS_MAX_ATTEMPTS"] = "2"
    original = AwsResponses.do_POST
    document = {"Version": "2012-10-17", "Statement": [], "Id": "literal+%20"}
    encoded = quote(json.dumps(document), safe="")

    def handle(self: AwsResponses) -> None:
        if "/iam/aws4_request" not in self.headers.get("Authorization", ""):
            original(self)
            return
        params = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        action = params["Action"][0]
        kind = next(item for item in ("User", "Group", "Role") if item in action)
        next_page = "Marker" in params
        if partial and (
            action == "ListGroups"
            or params.get("PolicyName") == ["z"]
            or params.get("UserName") == ["second"]
        ):
            self.respond(
                '<ErrorResponse xmlns="https://iam.amazonaws.com/doc/2010-05-08/"><Error><Type>Sender</Type><Code>AccessDenied</Code><Message>fixture denied</Message></Error></ErrorResponse>',
                "text/xml",
                status=403,
            )
            return
        if action == f"List{kind}s":
            name = "second" if next_page else "first"
            body = (
                f"<{kind}s><member><Path>/</Path><{kind}Name>{name}</{kind}Name>"
                f"<{kind}Id>fixture</{kind}Id><Arn>arn:aws:iam::{ACCOUNT}:{kind.lower()}/{name}</Arn>"
                f"<CreateDate>2025-01-01T00:00:00Z</CreateDate></member></{kind}s>"
            )
        elif action.startswith("List"):
            body = f"<PolicyNames><member>{'a' if next_page else 'z'}</member></PolicyNames>"
        else:
            body = (
                f"<{kind}Name>{params[kind + 'Name'][0]}</{kind}Name>"
                f"<PolicyName>{params['PolicyName'][0]}</PolicyName><PolicyDocument>{encoded}</PolicyDocument>"
            )
        if action.startswith("List"):
            body += (
                "<IsTruncated>false</IsTruncated>"
                if next_page
                else "<IsTruncated>true</IsTruncated><Marker>next</Marker>"
            )
        self.respond(
            f'<{action}Response xmlns="https://iam.amazonaws.com/doc/2010-05-08/"><{action}Result>{body}</{action}Result></{action}Response>',
            "text/xml",
        )

    monkeypatch.setattr(AwsResponses, "do_POST", handle)
    configure_aws(
        workflow_config,
        mode="accounts",
        include=[ACCOUNT],
        regions=list(REGIONS[:2]),
        tasks=[
            {
                "name": "get_aws_inline_policies",
                "metadata": {}
                if partial
                else {"types": [" USER ", "role", "user", "group"]},
            }
        ],
    )
    results = []
    parent = tmp_path / "results/mixed"
    for engine in ("python", "rust"):
        before = set(parent.glob("*"))
        run = (
            run_anvil_cli(workflow_config, aws_environment, engine="python")
            if engine == "python"
            else standalone_cli(
                workflow_config,
                aws_environment,
                "run",
                "--config-file",
                workflow_config.name,
            )
        )
        assert (run.returncode != 0) == partial, run.stderr
        (directory,) = set(parent.glob("*")) - before
        (entity,) = json.loads(
            (directory / "targets/rust-aws-mixed.json").read_bytes()
        )["entities"]
        (task,) = entity["tasks"]
        assert task["task_engine"] == engine
        assert task["result"]["policy_count"] == (3 if partial else 12)
        assert task["result"]["error_count"] == (5 if partial else 0)
        assert task["result"]["policies"]["User"][0]["PolicyDocument"] == document
        results.append(
            {
                key: task[key]
                for key in ("status", "result", "actions", "error", "region")
            }
        )
    assert results[0] == results[1]
    record_property("native_comparison", "task/aws/" + task["task_name"])


@pytest.mark.parametrize("types", [[], "user", [""], [1], ["unsupported"]])
def test_inline_policy_invalid_types(
    workflow_config: Path, aws_environment: dict[str, str], types: object
) -> None:
    """Reject bad metadata before making any IAM requests."""
    configure_aws(
        workflow_config,
        regions=list(REGIONS[:2]),
        tasks=[{"name": "get_aws_inline_policies", "metadata": {"types": types}}],
    )
    run = run_workflow(workflow_config, aws_environment)
    assert run.returncode != 0
    (task,) = json.loads(run.stdout)["entities"][0]["tasks"]
    assert task["status"] == "error" and task["task_engine"] == "rust"
    assert (
        "metadata.types" in task["error"]
        or "Unsupported IAM policy type" in task["error"]
    )
    assert not any(action == "ListUsers" for action, _ in AwsResponses.calls)


def test_anvil_cli_records_aws_authentication_failure(
    workflow_config: Path, aws_environment: dict[str, str], tmp_path: Path
) -> None:
    AwsResponses.deny_base_identity = True
    run = run_anvil_cli(workflow_config, aws_environment)
    assert run.returncode == 1
    (result_dir,) = (tmp_path / "results/mixed").iterdir()
    summary = json.loads((result_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["state"] == "auth_failed"
    (auth,) = summary["auth"]
    assert auth["status"] == "error"
    assert auth["message"] == "Access denied when calling AWS."
    assert auth["remediation"] == "Verify IAM permissions."
    assert summary["targets"] == []
    assert list((result_dir / "targets").iterdir()) == []
    assert AwsResponses.calls == [("GetCallerIdentity", "")]


@pytest.mark.parametrize("failed", [False, True])
def test_anvil_cli_preserves_organization_task_and_regional_dependency(
    workflow_config: Path, aws_environment: dict[str, str], tmp_path: Path, failed: bool
) -> None:
    """Use the management identity for both setup and a regional fan-in finalizer."""
    AwsResponses.member_accounts = True
    if failed:
        AwsResponses.fail_region = REGIONS[0]
    set_tasks(
        workflow_config,
        [
            {"name": "get_organization_structure", "id": "org"},
            {
                "name": "count_subnets_with_timings",
                "depends_on": ["org"],
                "dependency_data": {
                    "organization_id": {
                        "task_id": "org",
                        "path": "result.organization_id",
                    }
                },
            },
            {"name": "count_vpc", "depends_on": ["count_subnets_with_timings"]},
            {
                "name": "get_organization_structure",
                "id": "after-regions",
                "depends_on": ["count_vpc"],
                "always_run": True,
                "dependency_data": {"vpc_results": {"task_id": "count_vpc"}},
            },
        ],
    )
    configure_aws(
        workflow_config, include=[MEMBER], regions=list(REGIONS[:2]), fail_fast=True
    )
    run = run_anvil_cli(workflow_config, aws_environment)
    assert run.returncode == int(failed), run.stderr
    assert AwsResponses.calls.count(("ListRoots", "")) == 2
    assert sorted(AwsResponses.subnet_accounts) == [
        (MEMBER, region) for region in REGIONS[: 1 if failed else 2]
    ]
    (result_dir,) = (tmp_path / "results/mixed").iterdir()
    summary = json.loads((result_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["benchmark"]["rust_subprocess_seconds"] > 0
    document = json.loads(
        (result_dir / "targets/rust-aws-mixed.json").read_text(encoding="utf-8")
    )
    assert [task["task_id"] for task in document["tasks"]] == ["org", "after-regions"]
    assert all(task["task_engine"] == "rust" for task in document["tasks"])
    assert all(
        task["result"]["organization_id"] == "o-fixture" for task in document["tasks"]
    )
    if failed:
        (entity,) = document["entities"]
        assert [task["status"] for task in entity["tasks"]] == [
            "success",
            "error",
            "skipped",
            "skipped",
        ]


def standalone_cli(
    config: Path, environment: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    """Run the public Rust executable with no configured or discoverable Python."""
    env = {**environment, "PATH": str(config.parent)}
    for key in (
        "ANVIL_PYTHON",
        "ANVIL_CLI_NATIVE",
        "ANVIL_RUST_ENGINE",
        "PYTHONPATH",
        "VIRTUAL_ENV",
    ):
        env.pop(key, None)
    return subprocess.run(
        [str(BINARY.with_name("anvil" + BINARY.suffix)), *args],
        env=env,
        cwd=config.parent,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )


def test_standalone_account_failure_commands_and_report_order(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Show the actual JSONL path for account failures, including failed retries."""
    AwsResponses.member_accounts = True
    AwsResponses.extra_account = True
    AwsResponses.denied_account = MEMBER
    config = workflow_config.rename(workflow_config.with_name("account check.yaml"))
    configure_aws(config, regions=["us-east-2"], tasks=[{"name": "noop"}])
    failed = standalone_cli(
        config, aws_environment, "run", "--config-file", config.name
    )
    assert failed.returncode == 1, failed.stderr
    root = config.parent / "results" / config.stem
    (first,) = root.iterdir()
    target = json.loads((first / "targets" / "rust-aws-mixed.json").read_bytes())
    assert [entity["id"] for entity in target["entities"]] == [EXTRA, ACCOUNT, MEMBER]
    records = [
        json.loads(line) for line in (first / "results.jsonl").read_bytes().splitlines()
    ]
    # JSONL follows completion order, while the target above stays sorted.
    assert sorted(
        row["entity_id"] for row in records if row["record_type"] == "entity"
    ) == sorted([EXTRA, ACCOUNT, MEMBER])
    assert not (first / "execution.jsonl").exists()
    path = f"./results/{config.stem}/{first.name}/results.jsonl"
    assert (
        f"anvil results --status failed --results-file '{path}' --rerun"
        in failed.stdout
    )
    retry = standalone_cli(
        config,
        aws_environment,
        "results",
        "--status",
        "failed",
        "--results-file",
        path,
        "--rerun",
    )
    assert retry.returncode == 1, retry.stderr
    (second,) = set(root.iterdir()) - {first}
    assert f"./results/{config.stem}/{second.name}/results.jsonl" in retry.stdout
    assert path not in retry.stdout


def test_standalone_auth_failure_has_no_query_commands(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """An auth failure has no entity or task rows to query."""
    AwsResponses.deny_base_identity = True
    set_tasks(workflow_config, [{"name": "noop"}])
    run = standalone_cli(
        workflow_config, aws_environment, "run", "--config-file", workflow_config.name
    )
    assert run.returncode == 1
    assert "jsonl_records=0" in run.stderr
    assert "anvil results" not in run.stdout


def test_standalone_run_query_and_rerun(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Retain scope and dry-run through a failed region and a successful retry."""
    set_tasks(workflow_config, [{"name": "count_vpc", "id": "inventory"}])
    original = workflow_config.read_bytes()

    def cli(*args: str) -> subprocess.CompletedProcess[str]:
        return standalone_cli(workflow_config, aws_environment, *args)

    config = ("--config-file", workflow_config.name)
    validated = cli("validate", *config)
    assert validated.returncode == 0, validated.stderr
    AwsResponses.fail_region = REGIONS[1]
    failed = cli("run", *config, "--include", ACCOUNT, "--progress", "bar")
    assert failed.returncode == 1, failed.stderr
    assert "✗ failed · " in failed.stderr
    assert "anvil-progress " not in failed.stderr
    root = workflow_config.parent / "results" / workflow_config.stem
    assert root.is_dir(), failed.stderr
    (first,) = root.iterdir()
    results_path = f"./results/{workflow_config.stem}/{first.name}/results.jsonl"
    command = f"anvil results --status failed --results-file {results_path}"
    assert failed.stdout.strip() == (
        f"View failures:\n  {command}\n\nRerun failed entities:\n  {command} --rerun"
    )
    assert "see target JSON on stdout" not in failed.stderr
    assert "summary=" in failed.stderr and "jsonl_records=" in failed.stderr
    summary = json.loads((first / "summary.json").read_bytes())
    assert summary["state"] == "completed_with_failures"
    assert summary["total_failed_tasks"] == 1
    assert summary["total_failed_entities"] == 1
    assert (first / "targets" / "rust-aws-mixed.json").is_file()
    query = cli(*command.split()[1:], "--type", "task", "--jsonl")
    assert query.returncode == 0, query.stderr
    record = json.loads(query.stdout)
    assert record["engine"] == "rust" and record["task_id"] == "inventory"
    assert record["entity_id"] == ACCOUNT and record["region"] == REGIONS[1]
    assert record["dry_run"] is True
    AwsResponses.fail_region = None
    AwsResponses.calls.clear()
    retry = cli(
        "results",
        "--rerun",
        "--results-file",
        str(first / "results.jsonl"),
        "--progress",
        "bar",
    )
    assert retry.returncode == 0, retry.stderr
    assert "View failures:" not in retry.stdout
    assert "✓ complete · " in retry.stderr
    assert [region for op, region in AwsResponses.calls if op == "DescribeVpcs"] == [
        REGIONS[1]
    ]
    (second,) = set(root.iterdir()) - {first}
    assert (
        json.loads((second / "summary.json").read_bytes())["state"]
        == "completed_success"
    )
    projected = cli(
        "results",
        "--results-file",
        str(second / "results.jsonl"),
        "--json",
        "--fields",
        "entity_id,dry_run,status",
        "--limit",
        "1",
    )
    assert projected.returncode == 0, projected.stderr
    assert json.loads(projected.stdout) == [
        {"entity_id": ACCOUNT, "dry_run": True, "status": "success"}
    ]
    assert workflow_config.read_bytes() == original


def test_standalone_progress_matches_rich(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Compare real CLI frames to the same execution counts rendered by Rich."""
    from rich.console import Console

    from anvil.progress import ProgressEvent, ProgressPhase, ProgressTarget
    from anvil.terminal import TerminalProgress

    set_tasks(workflow_config, [{"name": "count_vpc"}])
    env = {
        **aws_environment,
        "CI": "true",
        "TERM": "xterm-256color",
        "COLUMNS": "96",
        "LINES": "24",
    }
    env.pop("NO_COLOR", None)
    args = ("run", "--config-file", workflow_config.name, "--include", ACCOUNT)
    for mode in ("auto", "off"):
        run = standalone_cli(workflow_config, env, *args, "--progress", mode)
        assert run.returncode == 0, run.stderr
        assert "PROGRESS" not in run.stderr and "\x1b" not in run.stderr
    run = standalone_cli(workflow_config, env, *args, "--progress", "bar")
    assert run.returncode == 0, run.stderr
    assert not run.stdout and "anvil-progress " not in run.stderr
    assert "\x1b[2;36mPROVIDER" in run.stderr and "\x1b[32m✓ complete" in run.stderr
    assert "preparing…" in run.stderr and "resolving…" in run.stderr
    plain = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", run.stderr)
    duration = re.search(r"✓ complete · ([0-9.]+)s", plain)
    assert duration
    target = ProgressTarget(0, "rust-aws-mixed", "aws", "AWS", "organization", True)
    stream = StringIO()
    console = Console(file=stream, width=96, color_system=None)
    rich = TerminalProgress(console=console)
    for event in [
        ProgressEvent(target, ProgressPhase.QUEUED),
        ProgressEvent(target, ProgressPhase.EXECUTING, 0, 1),
        ProgressEvent(target, ProgressPhase.EXECUTING, 1, 1),
        ProgressEvent(target, ProgressPhase.COMPLETED, 1, 1, float(duration[1])),
    ]:
        rich.handle(event)
        console.print(rich._render())
    for line in stream.getvalue().splitlines():
        if line.strip():
            assert line.rstrip() in plain


def test_native_default_and_failure(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Use the universal default with no interpreter and retain failure artifacts."""
    config = yaml.safe_load(workflow_config.read_text(encoding="utf-8"))
    del config["targets"][0]["tasks"]
    workflow_config.write_text(yaml.safe_dump(config), encoding="utf-8")
    args = ("run", "--config-file", workflow_config.name, "--include", ACCOUNT)
    result = standalone_cli(workflow_config, aws_environment, *args)
    assert result.returncode == 0, result.stderr
    root = workflow_config.parent / "results" / workflow_config.stem
    (first,) = root.iterdir()
    rows = [
        json.loads(line) for line in (first / "results.jsonl").read_bytes().splitlines()
    ]
    assert rows[1]["result"] == {
        "message": "noop",
        "execution_target_id": ACCOUNT,
        "dry_run": True,
    }
    assert not any(op == "DescribeVpcs" for op, _ in AwsResponses.calls)
    set_tasks(workflow_config, [{"name": "noop_fail"}])
    result = standalone_cli(workflow_config, aws_environment, *args)
    assert result.returncode == 1
    (second,) = set(root.iterdir()) - {first}
    assert b"Intentional noop failure" in (second / "results.jsonl").read_bytes()


def test_native_validation_and_auth(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Validate offline before authenticating and never execute workflow tasks."""
    set_tasks(workflow_config, [{"name": "count_vpc"}])

    def cli(*args: str) -> subprocess.CompletedProcess[str]:
        return standalone_cli(
            workflow_config,
            aws_environment,
            "validate",
            "--config-file",
            workflow_config.name,
            *args,
        )

    assert cli().returncode == 0
    assert not AwsResponses.calls
    result = cli("--auth")
    assert result.returncode == 0, result.stderr
    assert_provider_logs(result.stderr, "aws", "rust-aws-mixed")
    assert json.loads(result.stdout)["auth"][0]["status"] == "success"
    assert AwsResponses.calls == [("GetCallerIdentity", "")]
    AwsResponses.deny_base_identity = True
    denied = cli("--auth", "--quiet")
    assert (denied.returncode, denied.stdout, denied.stderr) == (1, "", "")
    AwsResponses.calls.clear()
    set_tasks(workflow_config, [{"name": "count_vpc", "depends_on": ["missing"]}])
    invalid = cli("--auth")
    assert invalid.returncode == 1 and "unknown task ID" in invalid.stderr
    assert not AwsResponses.calls and not (workflow_config.parent / "results").exists()


@pytest.mark.parametrize("wheel", [False, True])
def test_native_plan_skips_configured_python(
    workflow_config: Path, aws_environment: dict[str, str], wheel: bool
) -> None:
    """Native plans must work even when the configured interpreter is unavailable."""
    set_tasks(workflow_config, [{"name": "count_vpc"}])
    root = workflow_config.parent
    missing = str(root / "missing-python")
    command = [str(BINARY.with_name("anvil" + BINARY.suffix))]
    if wheel:
        command.extend(["--python-bridge", missing, "test"])
    command.extend(["run", "--config-file", workflow_config.name, "--include", ACCOUNT])
    env = {**aws_environment, "ANVIL_PYTHON": missing, "PATH": str(root)}
    for override in ([], ["--engine", "rust"], ["--engine", "python"]):
        run = subprocess.run(
            [*command, *override], cwd=root, env=env, capture_output=True, timeout=30
        )
        if override == ["--engine", "python"]:
            assert run.returncode == 1 and b"Python runtime" in run.stderr
        else:
            assert run.returncode == 0, run.stderr
    summaries = list((root / "results").glob("*/*/summary.json"))
    assert len(summaries) == 2
    assert all(json.loads(file.read_bytes())["engine"] == "rust" for file in summaries)


def test_standalone_checks_all_configs_before_aws(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Reject Python tasks before launching an earlier native workflow."""
    native = workflow_config.with_name("native.yaml")
    native.write_bytes(workflow_config.read_bytes())
    set_tasks(native, [{"name": "count_vpc"}])
    set_tasks(workflow_config, [{"name": "python_only"}])
    result = standalone_cli(
        workflow_config,
        aws_environment,
        "run",
        "--config-file",
        native.name,
        workflow_config.name,
    )
    assert result.returncode == 1
    assert "ANVIL_PYTHON" in result.stderr
    assert not AwsResponses.calls


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(("workers", "parallel_regions"), [(1, 4), (8, 8)])
def test_native_phase_metrics_are_opt_in(
    workflow_config: Path,
    aws_environment: dict[str, str],
    enabled: bool,
    workers: int,
    parallel_regions: int,
) -> None:
    """Record the execution window without requiring progress events or Python."""
    AwsResponses.member_accounts = True
    configure_aws(
        workflow_config,
        regions=list(REGIONS[:parallel_regions]),
        tasks=[{"name": "noop"}],
        max_workers=workers,
        max_parallel_regions=parallel_regions,
    )
    command = ["run", "--config-file", workflow_config.name, "--dry-run"]
    if enabled:
        command.append("--benchmark")
    run = standalone_cli(workflow_config, aws_environment, *command)
    assert run.returncode == 0, run.stderr
    (directory,) = (workflow_config.parent / "results/mixed").iterdir()
    summary = json.loads((directory / "summary.json").read_bytes())
    target = json.loads((directory / "targets/rust-aws-mixed.json").read_bytes())
    if not enabled:
        assert "benchmark" not in summary and "benchmark" not in target
        return
    metrics = target["benchmark"]
    assert summary["benchmark"]["target_count"] == 1
    assert metrics["resolved_execution_target_count"] == 2
    assert metrics["submitted_entity_count"] == metrics["completed_entity_count"] == 2
    assert metrics["max_workers"] == workers
    assert metrics["max_parallel_regions"] == parallel_regions
    assert metrics["entity_region_limit"] == workers * parallel_regions
    assert metrics["assume_role_refresh_count"] == 0
    assert metrics["sum_entity_duration_seconds"] == pytest.approx(
        sum(entity["duration_seconds"] for entity in target["entities"])
    )
    assert metrics["worker_utilization"] == pytest.approx(
        metrics["sum_entity_duration_seconds"]
        / (workers * metrics["entity_execution_window_seconds"])
    )


@pytest.mark.parametrize("engine", ["rust", "python"])
@pytest.mark.parametrize("deadline", [False, True])
def test_crash_recovers_only_unfinished_accounts(
    workflow_config: Path, aws_environment: dict[str, str], engine: str, deadline: bool
) -> None:
    """Interrupt the CLI while the second account is waiting for a local response."""
    AwsResponses.member_accounts = True
    AwsResponses.extra_account = True
    accounts = [ACCOUNT, MEMBER, EXTRA]
    configure_aws(
        workflow_config,
        mode="organization",
        include=accounts,
        regions=["us-east-2"],
        tasks=[{"name": "count_vpc"}],
        max_workers=1,
        dry_run=False,
    )
    AwsResponses.ec2_delay = 0.4
    executable = (
        [str(BINARY.with_name("anvil" + BINARY.suffix)), "run"]
        if engine == "rust"
        else [sys.executable, "-m", "anvil.cli", "run", "--engine", "python"]
    )
    root = workflow_config.parent / "results/mixed"
    if deadline:
        aws_environment["ANVIL_CANCEL_TIMEOUT_MS"] = "100"
    with subprocess.Popen(
        [*executable, "--config-file", workflow_config.name],
        cwd=workflow_config.parent,
        env=aws_environment,
        stdout=subprocess.DEVNULL,
    ) as process:
        try:
            for _ in range(600):
                if len(AwsResponses.ec2_accounts) >= 2 or process.poll() is not None:
                    break
                sleep(0.02)
            assert process.poll() is None and len(AwsResponses.ec2_accounts) == 2
            if deadline:
                (active,) = root.iterdir()
                (active / "cancel.request").touch()
                assert process.wait(timeout=5) == 130
                assert (active / "cancel.timeout").exists()
                assert not (active / "summary.json").exists()
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)
    (run,) = root.iterdir()
    path = run / "results.jsonl"
    assert (run / "execution.jsonl").exists()
    original = path.read_bytes()
    assert len(original.splitlines()) == 2
    complete = json.loads(original.splitlines()[0])["entity_id"]
    args = ["results", "--status", "failed", "--results-file", str(path)]
    query = standalone_cli(workflow_config, aws_environment, *args, "--jsonl")
    assert query.returncode == 0, query.stderr
    rows = [json.loads(line) for line in query.stdout.splitlines()]
    assert {row["entity_id"] for row in rows} == set(accounts) - {complete}
    assert {row["recovery_state"] for row in rows} == {"unconfirmed", "not_started"}
    from anvil.recovery import recover

    assert rows == [
        row for row in recover(path, rerun=True) if row["status"] == "interrupted"
    ]
    denied = standalone_cli(workflow_config, aws_environment, *args, "--rerun")
    assert denied.returncode != 0 and "may have changed" in denied.stderr
    AwsResponses.ec2_delay = 0
    if engine == "rust":
        retry = standalone_cli(
            workflow_config, aws_environment, *args, "--rerun", "--dry-run"
        )
    else:
        retry = subprocess.run(
            [sys.executable, "-m", "anvil.cli", *args, "--rerun", "--dry-run"],
            env=aws_environment,
            cwd=workflow_config.parent,
            capture_output=True,
            text=True,
            timeout=30,
        )
    assert retry.returncode == 0, retry.stderr
    (second,) = set(root.iterdir()) - {run}
    assert not (second / "execution.jsonl").exists()
    assert {
        json.loads(line)["entity_id"]
        for line in (second / "results.jsonl").read_bytes().splitlines()
    } == set(accounts) - {complete}
    assert path.read_bytes() == original

    with workflow_config.open("a", encoding="utf-8") as config:
        config.write("\n# Different config\n")
    with pytest.raises(ValueError, match="Configuration changed"):
        list(recover(path, rerun=True))
    changed = standalone_cli(
        workflow_config, aws_environment, *args, "--rerun", "--dry-run"
    )
    assert changed.returncode != 0 and "Configuration changed" in changed.stderr


@pytest.mark.parametrize("engine", ["rust", "python"])
def test_fail_fast_preserves_unstarted_accounts(
    workflow_config: Path, aws_environment: dict[str, str], engine: str
) -> None:
    AwsResponses.member_accounts = True
    AwsResponses.extra_account = True
    AwsResponses.fail_region = "us-east-2"
    configure_aws(
        workflow_config,
        regions=["us-east-2"],
        tasks=[{"name": "count_vpc"}],
        max_workers=1,
        fail_fast=True,
    )
    result = (
        standalone_cli(
            workflow_config,
            aws_environment,
            "run",
            "--config-file",
            workflow_config.name,
        )
        if engine == "rust"
        else run_anvil_cli(workflow_config, aws_environment, engine="python")
    )
    assert result.returncode != 0
    (run,) = (workflow_config.parent / "results/mixed").iterdir()
    summary = json.loads((run / "summary.json").read_bytes())
    assert summary["total_unfinished_entities"] == 2
    query = standalone_cli(
        workflow_config,
        aws_environment,
        "results",
        "--status",
        "failed",
        "--results-file",
        str(run / "results.jsonl"),
        "--jsonl",
    )
    assert query.returncode == 0, query.stderr
    rows = [json.loads(line) for line in query.stdout.splitlines()]
    assert {row["entity_id"] for row in rows} == {ACCOUNT, MEMBER, EXTRA}
    assert sum(row.get("recovery_state") == "not_started" for row in rows) == 2
