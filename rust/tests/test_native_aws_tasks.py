"""Run AWS tasks through both public backends against a local HTTP server."""

import json
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs

import pytest
import test_aws_workflow as aws

aws_environment = aws.aws_environment
workflow_config = aws.workflow_config
ACCOUNT = aws.ACCOUNT
INSTANCE = "arn:aws:sso:::instance/ssoins-1234567890123456"
SET = "arn:aws:sso:::permissionSet/ssoins-1234567890123456/ps-1234567890123456"
GROUP = "11111111-2222-3333-4444-555555555555"
USER = "22222222-2222-3333-4444-555555555555"
TOPIC = f"arn:aws:sns:us-east-1:{ACCOUNT}:trail"


class ApiCalls(list[str]):
    """Expose committed changes to subsequent reads only in lost-response tests."""

    lose_response: str | None = None
    drop_first_read: str | None = None

    def interrupt_read(self, server: aws.AwsResponses, operation: str) -> bool:
        """Drop the first read in one region and count any subsequent attempts."""
        if (
            self.drop_first_read != operation
            or server.headers["Authorization"].split("/")[2] != "us-east-1"
        ):
            return False
        key = f"{operation}:us-east-1"
        self.append(key)
        if self.count(key) != 1:
            return False
        server.close_connection = True
        return True

    def committed(self, operation: str) -> bool:
        return self.lose_response is not None and operation in self

    def record(self, server: aws.AwsResponses, operation: str) -> bool:
        """Apply the write, dropping every reply for the selected operation."""
        self.append(operation)
        if operation == self.lose_response:
            server.close_connection = True
            return False
        return True


def run_cli(
    config: Path, env: dict[str, str], engine: str, *options: str
) -> subprocess.CompletedProcess[str]:
    """Run either CLI route against the local AWS fixture."""
    assert env["AWS_ENDPOINT_URL"].startswith("http://127.0.0.1:")
    args = (
        "run",
        "--config-file",
        config.name,
        "--progress",
        "off",
        "--engine",
        engine,
        *options,
    )
    if engine == "rust":
        return aws.standalone_cli(config, env, *args)
    return subprocess.run(
        [aws.BINARY.with_name("anvil" + aws.BINARY.suffix), *args],
        env={
            **env,
            "ANVIL_PYTHON": sys.executable,
            "PYTHONPATH": str(aws.ROOT / "src"),
        },
        cwd=config.parent,
        capture_output=True,
        text=True,
        timeout=40,
    )


def invoke_target(
    config: Path,
    env: dict[str, str],
    engine: str,
    failed: bool = False,
    *,
    expected_logs: tuple[str, ...] = (),
) -> dict:
    """Exercise the standalone Rust CLI and its explicit Python fallback."""
    parent = config.parent / "results/mixed"
    before = set(parent.glob("*"))
    result = run_cli(config, env, engine)
    assert result.returncode == int(failed), result.stderr
    for message in expected_logs:
        assert any(
            "INFO" in line and message in line for line in result.stderr.splitlines()
        ), (engine, message, result.stderr)
    (directory,) = set(parent.glob("*")) - before
    target = json.loads((directory / "targets/rust-aws-mixed.json").read_bytes())
    assert target["engine"] == target["provider_engine"] == engine
    records = target["tasks"] + [
        task for entity in target["entities"] for task in entity["tasks"]
    ]
    assert records and all(task["task_engine"] == engine for task in records)
    return target


def invoke(
    config: Path,
    env: dict[str, str],
    engine: str,
    failed: bool = False,
    *,
    expected_logs: tuple[str, ...] = (),
) -> dict:
    """Extract comparable records from the single-region scenarios."""
    target = invoke_target(config, env, engine, failed, expected_logs=expected_logs)
    records = target["tasks"] + [
        task for entity in target["entities"] for task in entity["tasks"]
    ]
    return {
        task["task_name"]: {
            key: task[key] for key in ("result", "error", "actions", "status")
        }
        for task in records
    }


@pytest.fixture
def operations(monkeypatch: pytest.MonkeyPatch) -> ApiCalls:
    """Supply fixture-only AWS credentials and capture SDK calls including writes."""
    original = aws.AwsResponses.do_POST
    calls = ApiCalls()

    def get(server: aws.AwsResponses) -> None:
        assert server.path.startswith("/2015-03-31/functions")
        calls.append("ListFunctions")
        server.respond_json(
            {
                "Functions": [
                    {
                        "FunctionName": "old",
                        "FunctionArn": "arn:old",
                        "Runtime": "python3.8",
                        "CodeSize": 37,
                    },
                    {
                        "FunctionName": "new",
                        "FunctionArn": "arn:new",
                        "Runtime": "python3.11",
                    },
                    {
                        "FunctionName": "node",
                        "FunctionArn": "arn:node",
                        "Runtime": "nodejs18.x",
                    },
                    {"FunctionName": "image"},
                ]
            }
        )

    def post(server: aws.AwsResponses) -> None:
        action = server.headers.get("X-Amz-Target", "").split(".")[-1]
        service = server.headers.get("Authorization", "").split("/")[3]
        if service not in {
            "iam",
            "cloudformation",
            "autoscaling",
            "ecs",
            "cloudtrail",
            "identitystore",
            "sso",
            "sns",
        }:
            return original(server)
        raw = server.rfile.read(int(server.headers["Content-Length"])).decode()
        if action:
            data = json.loads(raw)
            if not calls.record(server, action):
                return
            if (
                action == "DescribeTrails"
                and data.get("includeShadowTrails")
                and calls.interrupt_read(server, action)
            ):
                return
            if (
                action == "DescribeTrails"
                and data.get("includeShadowTrails")
                and "fail_snapshot" in calls
            ):
                server.respond(
                    json.dumps(
                        {"__type": "AccessDeniedException", "Message": "denied"}
                    ),
                    "application/x-amz-json-1.1",
                    status=403,
                )
                return
            if action == "DescribeGroup" and "deny_group" in calls:
                server.respond(
                    json.dumps(
                        {"__type": "AccessDeniedException", "Message": "denied"}
                    ),
                    "application/x-amz-json-1.1",
                    status=403,
                )
                return
            if action == "DescribeGroup":
                assert data["GroupId"] == GROUP
                server.respond(
                    json.dumps(
                        {"__type": "ResourceNotFoundException", "Message": "missing"}
                    ),
                    "application/x-amz-json-1.1",
                    status=400,
                )
                return
            if action == "DeleteUser":
                assert data["UserId"] == USER
            if action == "DeleteAccountAssignment":
                assert data["PrincipalType"] == "GROUP" and data["PrincipalId"] == GROUP
            if action == "DeleteTrail":
                assert data["Name"] == "trail-a"
            replies: dict[str, dict[str, object]] = {
                "ListContainerInstances": {"containerInstanceArns": ["arn:one"]},
                "DescribeContainerInstances": {
                    "containerInstances": [
                        {"ec2InstanceId": "i-extra", "runningTasksCount": 0}
                    ]
                },
                "ListInstances": {
                    "Instances": [
                        {
                            "InstanceArn": INSTANCE,
                            "IdentityStoreId": "d-1234567890",
                            "OwnerAccountId": ACCOUNT,
                            "Status": "ACTIVE",
                        }
                    ]
                },
                "ListUsers": {
                    "Users": [
                        {
                            "UserName": "fixture",
                            "UserId": USER,
                            "UserStatus": "DISABLED",
                            "Emails": [{"Value": "Fixture@example.com"}],
                        },
                        {"UserName": "other", "UserId": GROUP, "UserStatus": "ENABLED"},
                    ]
                },
                "ListPermissionSets": {"PermissionSets": [SET]},
                "DescribePermissionSet": {"PermissionSet": {"Name": "fixture"}},
                "ListAccountsForProvisionedPermissionSet": {"AccountIds": [ACCOUNT]},
                "ListAccountAssignments": {
                    "AccountAssignments": [
                        {"PrincipalType": "GROUP", "PrincipalId": GROUP},
                        {"PrincipalType": "USER", "PrincipalId": USER},
                    ]
                },
                "DeleteAccountAssignment": {
                    "AccountAssignmentDeletionStatus": {"Status": "SUCCEEDED"}
                },
                "DeleteUser": {},
                "DescribeTrails": {
                    "trailList": [
                        {
                            "Name": "trail-a",
                            "HomeRegion": "us-east-1",
                            "IsOrganizationTrail": False,
                            "SnsTopicARN": TOPIC,
                        },
                        {
                            "Name": "protected",
                            "HomeRegion": "us-east-1",
                            "IsOrganizationTrail": True,
                            "SnsTopicARN": TOPIC,
                        },
                        {
                            "Name": "foreign",
                            "HomeRegion": "us-east-2",
                            "IsOrganizationTrail": False,
                        },
                    ]
                },
                "DeleteTrail": {},
            }
            if calls.committed("DeleteUser"):
                replies["ListUsers"] = {"Users": []}
            if calls.committed("DeleteAccountAssignment"):
                replies["ListAccountAssignments"] = {"AccountAssignments": []}
            if calls.committed("DeleteTrail"):
                replies["DescribeTrails"] = {"trailList": []}
            if action == "DescribeTrails" and "linked" in calls:
                server.respond_json(
                    {
                        "trailList": [
                            {
                                "Name": "trail-a",
                                "HomeRegion": "us-east-1",
                                "IsOrganizationTrail": False,
                                "SnsTopicARN": f"arn:aws:sns:us-east-1:{aws.MEMBER}:trail",
                                "CloudWatchLogsLogGroupArn": f"arn:aws:logs:us-east-1:{ACCOUNT}:log-group:fixture:*",
                                "CloudWatchLogsRoleArn": f"arn:aws:iam::{ACCOUNT}:role/fixture",
                                "KmsKeyId": f"arn:aws:kms:us-east-1:{aws.MEMBER}:key/foreign",
                                "S3BucketName": "fixture-bucket",
                            }
                        ]
                    }
                )
                return
            server.respond_json(replies[action])
            return
        query = parse_qs(raw)
        action = query["Action"][0]
        if not calls.record(server, action):
            return
        if action in {"GetUser", "GetRole", "GetLoginProfile"} and calls.committed(
            action.replace("Get", "Delete")
        ):
            server.respond(
                "<ErrorResponse><Error><Type>Sender</Type><Code>NoSuchEntity</Code>"
                "<Message>already deleted</Message></Error></ErrorResponse>",
                "text/xml",
                status=404,
            )
            return
        body = ""
        if action == "DescribeAutoScalingGroups":
            body = "<AutoScalingGroups><member><AutoScalingGroupName>demo-asg</AutoScalingGroupName><Instances><member><InstanceId>i-asg</InstanceId></member></Instances></member></AutoScalingGroups>"
        elif action == "DescribeStacks":
            status = "DELETE_COMPLETE" if "DeleteStack" in calls else "CREATE_COMPLETE"
            if query["StackName"] == ["retry"] and calls.count("DeleteStack") == 1:
                status = "DELETE_FAILED"
            body = f"<Stacks><member><StackName>fixture</StackName><StackStatus>{status}</StackStatus></member></Stacks>"
        elif action == "DescribeStackResources":
            body = "<StackResources><member><LogicalResourceId>keep</LogicalResourceId><ResourceStatus>DELETE_FAILED</ResourceStatus></member><member><LogicalResourceId>other</LogicalResourceId><ResourceStatus>DELETE_COMPLETE</ResourceStatus></member></StackResources>"
        elif action == "DeleteStack" and calls.count("DeleteStack") == 2:
            assert query["RetainResources.member.1"] == ["keep"]
        elif action in {"GetUser", "GetRole"}:
            if query.get("RoleName") == ["blocked"]:
                server.respond(
                    "<ErrorResponse><Error><Type>Sender</Type><Code>AccessDenied</Code><Message>fixture</Message></Error></ErrorResponse>",
                    "text/xml",
                    status=403,
                )
                return
            kind = action[3:]
            body = f"<{kind}><Path>/</Path><{kind}Name>fixture</{kind}Name><{kind}Id>fixture</{kind}Id><Arn>arn:fixture</Arn><CreateDate>2025-01-01T00:00:00Z</CreateDate></{kind}>"
        elif action == "GetLoginProfile":
            body = "<LoginProfile><UserName>fixture</UserName><CreateDate>2025-01-01T00:00:00Z</CreateDate></LoginProfile>"
        elif action in {"ListUserPolicies", "ListRolePolicies"}:
            body = "<PolicyNames><member>inline</member></PolicyNames>"
            if calls.committed(
                "DeleteUserPolicy"
                if action == "ListUserPolicies"
                else "DeleteRolePolicy"
            ):
                body = "<PolicyNames/>"
        elif action == "ListAccountAliases":
            body = (
                "<AccountAliases><member>fixture</member></AccountAliases>"
                if calls.committed("CreateAccountAlias")
                else "<AccountAliases/>"
            )
        elif action == "CreateAccountAlias":
            assert query["AccountAlias"] == ["fixture"]
        elif action == "ListGroupsForUser":
            body = "<Groups/>"
        elif action == "ListAccessKeys":
            body = "<AccessKeyMetadata/>"
        elif action == "ListMFADevices":
            body = "<MFADevices/>"
        elif action == "ListSSHPublicKeys":
            body = "<SSHPublicKeys/>"
        elif action == "ListSigningCertificates":
            body = "<Certificates/>"
        elif action == "ListInstanceProfilesForRole":
            body = "<InstanceProfiles/>"
        elif action.startswith("ListAttached"):
            body = "<AttachedPolicies/>"
        elif action.endswith("Tags"):
            body = "<Tags/>"
        server.respond(
            f"<{action}Response><{action}Result>{body}</{action}Result></{action}Response>",
            "text/xml",
        )

    def head(server: aws.AwsResponses) -> None:
        calls.append("HeadBucket")
        assert server.headers.get("x-amz-expected-bucket-owner") == ACCOUNT
        server.send_response(403)
        server.end_headers()

    monkeypatch.setattr(aws.AwsResponses, "do_HEAD", head, raising=False)
    monkeypatch.setattr(aws.AwsResponses, "do_GET", get, raising=False)
    monkeypatch.setattr(aws.AwsResponses, "do_POST", post)
    return calls


def test_inventories(
    record_property,
    workflow_config: Path,
    aws_environment: dict[str, str],
    operations: list[str],
) -> None:
    """Match inventory rows, versions, actions, and SARIF data."""
    rules = {
        "runtimes": ["< python3.10", "nodejs*"],
        "exclude_runtimes": ["==nodejs18.x"],
    }
    aws.configure_aws(
        workflow_config,
        regions=["us-east-1"],
        tasks=[
            {"name": "count_subnets_with_timings"},
            {"name": "list_lambdas_by_runtime", "metadata": rules},
            {"name": "detect_deprecated_lambda_runtimes", "metadata": rules},
            {
                "name": "compare_asg_to_cluster_instances",
                "metadata": {"clusters": ["demo"]},
            },
        ],
    )
    results = []
    for engine in ("python", "rust"):
        rows = invoke(
            workflow_config,
            aws_environment,
            engine,
            expected_logs=(
                "Running auth check for target=rust-aws-mixed",
                "Resolving organization accounts",
                "subnet(s) across",
                f"Timing account={ACCOUNT} region=us-east-1",
                "Scanning Lambda functions",
                "Found 1 matching Lambda function",
                "Detecting Lambda functions using deprecated runtimes",
                "EC2 Instance IDs in ECS but not in ASG",
            ),
        )
        timing = rows["count_subnets_with_timings"]["result"].pop("timing")
        assert timing["describe_subnets_retries"] == 0
        assert (
            rows["list_lambdas_by_runtime"]["result"]["summary"]["total_matched"] == 1
        )
        assert rows["detect_deprecated_lambda_runtimes"]["result"]["finding_count"] == 1
        assert (
            rows["compare_asg_to_cluster_instances"]["result"]["missing_from_asg_count"]
            == 1
        )
        results.append(rows)
    assert results[0] == results[1]
    for name in rows:
        record_property("native_comparison", f"task/aws/{name}")


CLEANUP_CASES = {
    "remove_iam_user": (
        {"users": ["fixture"]},
        ("DeleteUserPolicy", "DeleteLoginProfile", "DeleteUser"),
    ),
    "remove_iam_role": ({"roles": ["fixture"]}, ("DeleteRolePolicy", "DeleteRole")),
    "set_iam_account_alias": ({}, ("CreateAccountAlias",)),
    "remove_cloudformation_stack": (
        {"stack_ids_by_account": {ACCOUNT: ["fixture"]}},
        ("DeleteStack",),
    ),
    "remove_idc_user": (
        {"users": ["fixture@example.com"], "status": False},
        ("DeleteUser",),
    ),
    "remove_missing_group_assignments": ({}, ("DeleteAccountAssignment",)),
    "remove_non_org_cloudtrail": ({"trails": ["trail-a"]}, ("DeleteTrail",)),
}


@pytest.mark.parametrize("first,second", [("rust", "python"), ("python", "rust")])
@pytest.mark.parametrize("attempts", [1, 2])
@pytest.mark.parametrize(
    "name,operation",
    [(name, op) for name, (_, chain) in CLEANUP_CASES.items() for op in chain],
)
def test_lost_cleanup_response(
    workflow_config: Path,
    aws_environment: dict[str, str],
    operations: ApiCalls,
    name: str,
    operation: str,
    attempts: int,
    first: str,
    second: str,
) -> None:
    """After a lost reply, rediscover resources before continuing cleanup."""
    metadata, chain = CLEANUP_CASES[name]
    aws.configure_aws(
        workflow_config,
        regions=["us-east-1"],
        dry_run=False,
        tasks=[{"name": name, "metadata": metadata}],
    )
    aws_environment.update(AWS_MAX_ATTEMPTS=str(attempts), AWS_RETRY_MODE="standard")
    operations.lose_response = operation
    failed = invoke(workflow_config, aws_environment, first, failed=True)[name]
    assert failed["status"] == "error"
    index = chain.index(operation)
    assert [op for op in operations if op.startswith(("Delete", "Create"))] == [
        *chain[:index],
        *([operation] * attempts),
    ]
    boundary = len(operations)
    recovered = invoke(workflow_config, aws_environment, second)[name]
    assert recovered["status"] == "success"
    fresh = operations[boundary:]
    assert fresh and fresh[0].startswith(("Get", "List", "Describe"))
    assert [op for op in fresh if op.startswith(("Delete", "Create"))] == list(
        chain[index + 1 :]
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_cleanup(
    record_property,
    workflow_config: Path,
    aws_environment: dict[str, str],
    operations: list[str],
    dry_run: bool,
) -> None:
    """Only the local mock server may receive mutation calls."""
    aws.configure_aws(
        workflow_config,
        regions=["us-east-1"],
        dry_run=dry_run,
        tasks=[
            {"name": "remove_iam_user", "metadata": {"users": ["fixture", "fixture"]}},
            {"name": "remove_iam_role", "metadata": {"roles": ["fixture"]}},
            {"name": "set_iam_account_alias"},
            {
                "name": "remove_cloudformation_stack",
                "metadata": {"stack_ids_by_account": {aws.ACCOUNT: ["fixture"]}},
            },
            {
                "name": "remove_idc_user",
                "metadata": {
                    "users": ["fixture@example.com", "missing"],
                    "status": False,
                },
            },
            {"name": "remove_missing_group_assignments"},
            {
                "name": "remove_non_org_cloudtrail",
                "metadata": {
                    "trails": ["trail-a", "protected", "foreign"],
                    "delete_sns_topic": True,
                },
            },
        ],
    )
    results = []
    for engine in ("python", "rust"):
        operations.clear()
        rows = invoke(workflow_config, aws_environment, engine)
        writes = sorted(
            op
            for op in operations
            if op.startswith(
                (
                    "Create",
                    "Delete",
                    "Detach",
                    "Deactivate",
                    "Remove",
                    "Untag",
                    "Schedule",
                )
            )
        )
        assert writes == (
            []
            if dry_run
            else sorted(
                [
                    "CreateAccountAlias",
                    "DeleteRole",
                    "DeleteRolePolicy",
                    "DeleteUserPolicy",
                    "DeleteLoginProfile",
                    "DeleteUser",
                    "DeleteUser",
                    "DeleteAccountAssignment",
                    "DeleteStack",
                    "DeleteTrail",
                ]
            )
        )
        assert rows["remove_idc_user"]["result"]["unmatched_users"] == ["missing"]
        trail = rows["remove_non_org_cloudtrail"]["result"]
        assert trail["trails_not_matched"] == ["foreign", "protected"]
        assert (
            trail["trails_deleted"][0]["linked_resources"]["sns_topic"]["action"]
            == "skipped"
        )
        results.append(rows)
    assert results[0] == results[1]
    for name in rows:
        record_property("native_comparison", f"task/aws/{name}")


@pytest.mark.parametrize(
    ("task", "metadata"),
    [
        ("remove_iam_user", {"users": ["valid", " "]}),
        ("remove_iam_role", {"roles": []}),
        (
            "remove_cloudformation_stack",
            {"stack_ids_by_account": {ACCOUNT: ["valid", None]}},
        ),
        ("remove_idc_user", {}),
        (
            "remove_non_org_cloudtrail",
            {"trails": ["trail-a"], "all_non_org_trails": True},
        ),
        (
            "remove_non_org_cloudtrail",
            {"all_non_org_trails": True, "kms_deletion_window_days": 6},
        ),
        ("set_iam_account_alias", {"prefix": False}),
        ("detect_deprecated_lambda_runtimes", {"runtimes": ["python<3.9"]}),
        ("compare_asg_to_cluster_instances", {"clusters": ["one", None]}),
    ],
)
def test_rejects_invalid_selectors(
    workflow_config: Path,
    aws_environment: dict[str, str],
    operations: list[str],
    task: str,
    metadata: dict[str, object],
) -> None:
    """Validation must precede every mutation, including a valid first selector."""
    aws.configure_aws(
        workflow_config,
        dry_run=False,
        regions=["us-east-1"],
        tasks=[{"name": task, "metadata": metadata}],
    )
    result = invoke(workflow_config, aws_environment, "rust", failed=True)[task]
    assert "metadata." in result["error"]
    assert set(operations) <= {"ListAccountAliases"}


@pytest.mark.parametrize(
    ("mode", "task", "metadata"),
    [
        (
            "fail_snapshot",
            "remove_non_org_cloudtrail",
            {"all_non_org_trails": True, "delete_linked_resources": True},
        ),
        ("deny_group", "remove_missing_group_assignments", {}),
    ],
)
def test_unknown_ownership_fails_closed(
    workflow_config: Path,
    aws_environment: dict[str, str],
    operations: list[str],
    mode: str,
    task: str,
    metadata: dict[str, object],
) -> None:
    """A failed inventory must never be interpreted as an absent resource."""
    operations.append(mode)
    aws.configure_aws(
        workflow_config,
        dry_run=False,
        regions=["us-east-1"],
        tasks=[{"name": task, "metadata": metadata}],
    )
    row = invoke(workflow_config, aws_environment, "rust", failed=True)[task]
    assert row["status"] == "error"
    assert not any(op.startswith("Delete") for op in operations)
    if mode == "fail_snapshot":
        assert row["result"]["trails_kept"][0]["trail_name"] == "trail-a"


@pytest.mark.parametrize("engine", ["rust", "python"])
def test_cloudtrail_snapshot_retry_policy(
    workflow_config: Path,
    aws_environment: dict[str, str],
    operations: ApiCalls,
    engine: str,
) -> None:
    """The Python snapshot client overrides the default attempt limit for reads."""
    operations.drop_first_read = "DescribeTrails"
    aws_environment.update(AWS_MAX_ATTEMPTS="1", AWS_RETRY_MODE="standard")
    name = "remove_non_org_cloudtrail"
    aws.configure_aws(
        workflow_config,
        dry_run=True,
        regions=["us-east-1"],
        tasks=[
            {
                "name": name,
                "metadata": {"trails": ["trail-a"], "delete_sns_topic": True},
            }
        ],
    )
    row = invoke(workflow_config, aws_environment, engine, failed=engine == "rust")[
        name
    ]
    assert operations.count("DescribeTrails:us-east-1") == (
        1 if engine == "rust" else 2
    )
    assert row["status"] == ("error" if engine == "rust" else "success")
    assert not any(op.startswith("Delete") for op in operations)


def test_stack_recovery_and_partial_role_failure(
    workflow_config: Path, aws_environment: dict[str, str], operations: list[str]
) -> None:
    """Retain only failed logical IDs and preserve successful IAM work."""
    aws.configure_aws(
        workflow_config,
        dry_run=False,
        regions=["us-east-1"],
        tasks=[
            {
                "name": "remove_cloudformation_stack",
                "metadata": {
                    "stack_ids_by_account": {ACCOUNT: ["retry"]},
                    "force_retain_stuck_resources": True,
                },
            },
            {"name": "remove_iam_role", "metadata": {"roles": ["blocked", "fixture"]}},
        ],
    )
    result = invoke(workflow_config, aws_environment, "rust", failed=True)
    assert operations.count("DeleteStack") == 2
    assert result["remove_cloudformation_stack"]["result"]["removed_stacks"][0][
        "retained_resources"
    ] == ["keep"]
    assert operations.count("DeleteRole") == 1
    assert (
        result["remove_iam_role"]["result"]["failed_roles"][0]["role_name"] == "blocked"
    )
    assert (
        result["remove_iam_role"]["result"]["removed_roles"][0]["role_name"]
        == "fixture"
    )


def test_linked_resource_checks(
    workflow_config: Path, aws_environment: dict[str, str], operations: list[str]
) -> None:
    """Respect bucket access, cross-account ownership, and IAM trust in previews."""
    operations.append("linked")
    aws.configure_aws(
        workflow_config,
        regions=["us-east-1"],
        dry_run=True,
        tasks=[
            {
                "name": "remove_non_org_cloudtrail",
                "metadata": {"trails": ["trail-a"], "delete_linked_resources": True},
            }
        ],
    )
    result = invoke(workflow_config, aws_environment, "rust")[
        "remove_non_org_cloudtrail"
    ]["result"]
    (trail,) = result["trails_deleted"]
    assert "HeadBucket" in operations
    assert {name: row["action"] for name, row in trail["linked_resources"].items()} == {
        "s3_bucket": "skipped",
        "iam_role": "skipped",
        "kms_key": "skipped",
        "sns_topic": "skipped",
        "log_group": "planned",
    }
    assert not any(op.startswith(("Delete", "Schedule", "Detach")) for op in operations)


@pytest.mark.parametrize("partial", [False, True])
def test_versioned_bucket_cleanup(
    workflow_config: Path,
    aws_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    partial: bool,
) -> None:
    """Use the loopback S3 endpoint for owner checks, markers and partial failures."""
    base = aws.AwsResponses.do_POST
    calls: list[str] = []
    bucket = "fixture-bucket"

    def check_owner(server: aws.AwsResponses) -> None:
        assert server.headers.get("x-amz-expected-bucket-owner") == ACCOUNT
        assert bucket in server.path

    def head(server: aws.AwsResponses) -> None:
        check_owner(server)
        calls.append("head")
        server.send_response(200)
        server.end_headers()

    def get(server: aws.AwsResponses) -> None:
        check_owner(server)
        if "policy" in server.path:
            server.respond_json({"Statement": []})
            return
        assert "versions" in server.path
        if "key-marker=" in server.path:
            assert "version-id-marker=v1" in server.path
            calls.append("marker")
            body = "<IsTruncated>false</IsTruncated><DeleteMarker><Key>log</Key><VersionId>v0</VersionId></DeleteMarker>"
        else:
            calls.append("versions")
            body = "<IsTruncated>true</IsTruncated><NextKeyMarker>log</NextKeyMarker><NextVersionIdMarker>v1</NextVersionIdMarker><Version><Key>log</Key><VersionId>v1</VersionId></Version>"
        server.respond(
            f"<ListVersionsResult>{body}</ListVersionsResult>", "application/xml"
        )

    def delete(server: aws.AwsResponses) -> None:
        check_owner(server)
        calls.append("bucket")
        server.send_response(204)
        server.end_headers()

    def post(server: aws.AwsResponses) -> None:
        service = server.headers["Authorization"].split("/")[3]
        if service not in {"cloudtrail", "s3"}:
            return base(server)
        raw = server.rfile.read(int(server.headers["Content-Length"]))
        if service == "s3":
            check_owner(server)
            assert b"<Key>log</Key>" in raw
            calls.append("v1" if b"<VersionId>v1</VersionId>" in raw else "v0")
            body = (
                "<Error><Key>log</Key><Code>AccessDenied</Code></Error>"
                if partial
                else ""
            )
            server.respond(f"<DeleteResult>{body}</DeleteResult>", "application/xml")
        elif server.headers["X-Amz-Target"].endswith(".DescribeTrails"):
            server.respond_json(
                {
                    "trailList": [
                        {
                            "Name": "fixture",
                            "HomeRegion": "us-east-1",
                            "S3BucketName": bucket,
                            "IsOrganizationTrail": False,
                        }
                    ]
                }
            )
        else:
            assert server.headers["X-Amz-Target"].endswith(".DeleteTrail")
            calls.append("trail")
            server.respond_json({})

    for method, handler in (
        ("GET", get),
        ("HEAD", head),
        ("POST", post),
        ("DELETE", delete),
    ):
        monkeypatch.setattr(aws.AwsResponses, "do_" + method, handler, raising=False)
    task = "remove_non_org_cloudtrail"
    aws.configure_aws(
        workflow_config,
        dry_run=False,
        regions=["us-east-1"],
        tasks=[
            {
                "name": task,
                "metadata": {"trails": ["fixture"], "delete_s3_bucket": True},
            }
        ],
    )
    row = invoke(workflow_config, aws_environment, "rust", failed=partial)[task]
    if partial:
        assert calls == ["head", "versions", "v1"]
        assert row["result"]["trails_kept"][0]["trail_name"] == "fixture"
    else:
        assert calls == ["head", "versions", "v1", "marker", "v0", "bucket", "trail"]
        assert row["result"]["trail_count"] == 1
