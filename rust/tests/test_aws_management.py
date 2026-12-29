"""Compare native AWS management tasks with Python against local SDK endpoints."""

import json
import time
from pathlib import Path

import pytest
import test_aws_workflow as aws

aws_environment = aws.aws_environment
workflow_config = aws.workflow_config


def compare_tasks(
    record_property, config: Path, env: dict[str, str], failed: bool = False
) -> dict:
    """Compare results from Python and the standalone executable without Python."""
    parent = config.parent / "results/mixed"
    outputs = []
    for engine in ("python", "rust"):
        previous = set(parent.glob("*"))
        run = (
            aws.run_anvil_cli(config, env, engine="python")
            if engine == "python"
            else aws.standalone_cli(config, env, "run", "--config-file", config.name)
        )
        assert run.returncode == int(failed), run.stderr
        (directory,) = set(parent.glob("*")) - previous
        target = json.loads((directory / "targets/rust-aws-mixed.json").read_bytes())
        (task,) = target["tasks"]
        assert task["task_engine"] == engine
        assert all(not entity["tasks"] for entity in target["entities"])
        outputs.append(
            {
                key: task[key]
                for key in (
                    "task_name",
                    "region",
                    "status",
                    "actions",
                    "result",
                    "error",
                )
            }
        )
    assert outputs[0] == outputs[1]
    record_property("native_comparison", "task/aws/" + outputs[1]["task_name"])
    return outputs[1]


@pytest.mark.parametrize("partial", [False, True])
def test_sso_policies(
    record_property,
    workflow_config: Path,
    aws_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    partial: bool,
) -> None:
    """Collect two pages, skip empty policies and retain good data after denial."""
    original = aws.AwsResponses.do_POST
    aws_environment["AWS_MAX_ATTEMPTS"] = "2"
    instance = "arn:aws:sso:::instance/ssoins-1234567890123456"
    prefix = "arn:aws:sso:::permissionSet/ssoins-1234567890123456/ps-"
    first, second, empty = [prefix + digit * 16 for digit in "123"]
    calls = []
    endpoint = "us-west-2" if partial else aws.REGIONS[0]

    def handle(server: aws.AwsResponses) -> None:
        action = server.headers.get("X-Amz-Target", "").split(".")[-1]
        if action not in {
            "ListInstances",
            "ListPermissionSets",
            "DescribePermissionSet",
            "GetInlinePolicyForPermissionSet",
        }:
            return original(server)
        body = json.loads(server.rfile.read(int(server.headers["Content-Length"])))
        calls.append((action, server.headers["Authorization"].split("/")[2]))
        arn = body.get("PermissionSetArn")
        if action == "ListInstances":
            server.respond_json({"Instances": [{"InstanceArn": instance}]})
        elif action == "ListPermissionSets":
            if "NextToken" in body:
                server.respond_json({"PermissionSets": [first]})
            else:
                server.respond_json(
                    {"PermissionSets": [second, empty], "NextToken": "next"}
                )
        elif action == "DescribePermissionSet":
            server.respond_json(
                {"PermissionSet": {"Name": "Fixture", "PermissionSetArn": arn}}
            )
        elif partial and arn == second:
            server.respond(
                json.dumps({"__type": "AccessDeniedException", "Message": "denied"}),
                "application/x-amz-json-1.1",
                status=400,
            )
        else:
            server.respond_json(
                {"InlinePolicy": "" if arn == empty else json.dumps({"Statement": []})}
            )

    monkeypatch.setattr(aws.AwsResponses, "do_POST", handle)
    aws.configure_aws(
        workflow_config,
        regions=list(aws.REGIONS[:2]),
        tasks=[
            {
                "name": "get_aws_sso_inline_policies",
                "metadata": {"identity_center_region": " us-west-2 "}
                if partial
                else {},
            }
        ],
    )
    task = compare_tasks(record_property, workflow_config, aws_environment, partial)
    result = task["result"]
    assert result["identity_center_region"] == endpoint
    assert calls.count(("ListInstances", endpoint)) == 2
    assert all(region == endpoint for _, region in calls)
    assert [policy["PermissionSetArn"] for policy in result["policies"]] == (
        [first] if partial else [first, second]
    )
    assert result["error_count"] == int(partial)


def test_sso_rejects_blank_region(
    record_property, workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Fail before constructing the Identity Center client."""
    aws.configure_aws(
        workflow_config,
        tasks=[
            {
                "name": "get_aws_sso_inline_policies",
                "metadata": {"identity_center_region": "  "},
            }
        ],
    )
    task = compare_tasks(record_property, workflow_config, aws_environment, failed=True)
    assert "identity_center_region" in task["error"]


def test_organization_skips_member(
    record_property, workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """A member account cannot produce the management account inventory."""
    aws.configure_aws(
        workflow_config,
        mode="accounts",
        provider={
            "name": "aws",
            "mode": "accounts",
            "options": {"profile": "fixture", "role_name": "CustomAccess"},
        },
        include=[aws.MEMBER],
        tasks=[{"name": "get_organization_structure"}],
    )
    task = compare_tasks(record_property, workflow_config, aws_environment)
    assert task["result"] == {"skipped": True}
    assert ("ListRoots", "") not in aws.AwsResponses.calls


def test_organization_tree(
    record_property,
    workflow_config: Path,
    aws_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nested OUs, member accounts, SCPs, pagination and unregistered OUs."""
    original = aws.AwsResponses.do_POST
    policy_calls: list[float] = []
    root = "r-fixture"
    parent = "ou-fixture-parent"
    child = "ou-fixture-child"
    prefix = f"arn:aws:organizations::{aws.ACCOUNT}:ou/o-fixture/"

    def handle(server: aws.AwsResponses) -> None:
        action = server.headers.get("X-Amz-Target", "").split(".")[-1]
        if (
            action
            not in {
                "ListOrganizationalUnitsForParent",
                "ListAccountsForParent",
                "DescribeOrganizationalUnit",
                "ListPoliciesForTarget",
            }
            and server.path != "/list-enabled-controls"
        ):
            return original(server)
        params = json.loads(server.rfile.read(int(server.headers["Content-Length"])))
        owner = params.get("ParentId")
        if action == "ListOrganizationalUnitsForParent":
            unit = {root: parent, parent: child}.get(owner)
            server.respond_json(
                {"OrganizationalUnits": [{"Id": unit, "Name": unit}] if unit else []}
            )
        elif action == "ListAccountsForParent":
            server.respond_json(
                {
                    "Accounts": [
                        {
                            "Id": aws.MEMBER,
                            "Name": "Member",
                            "State": "ACTIVE",
                            "JoinedTimestamp": 1700000000,
                            "JoinedMethod": "INVITED",
                        }
                    ]
                    if owner == child
                    else []
                }
            )
        elif action == "DescribeOrganizationalUnit":
            server.respond_json(
                {"OrganizationalUnit": {"Arn": prefix + params["OrganizationalUnitId"]}}
            )
        elif action == "ListPoliciesForTarget":
            policy_calls.append(time.monotonic())
            if len(policy_calls) in {1, 8}:
                server.respond(
                    json.dumps(
                        {"__type": "TooManyRequestsException", "message": "slow down"}
                    ),
                    "application/x-amz-json-1.1",
                    status=400,
                )
            elif "NextToken" not in params:
                server.respond_json({"Policies": [], "NextToken": "next"})
            else:
                server.respond_json(
                    {
                        "Policies": [
                            {
                                "Id": "p-example",
                                "Type": params["Filter"],
                                "AwsManaged": False,
                            }
                        ]
                    }
                )
        elif params["targetIdentifier"] == prefix + child:
            server.respond(
                json.dumps(
                    {"__type": "ResourceNotFoundException", "message": "not enrolled"}
                ),
                "application/json",
                status=404,
            )
        else:
            server.respond_json(
                {
                    "enabledControls": [
                        {
                            "controlIdentifier": "arn:aws:controltower:us-east-1::control/EXAMPLE"
                        }
                    ]
                }
            )

    monkeypatch.setattr(aws.AwsResponses, "do_POST", handle)
    aws.configure_aws(
        workflow_config,
        regions=list(aws.REGIONS[:2]),
        tasks=[{"name": "get_organization_structure"}],
    )
    result = compare_tasks(record_property, workflow_config, aws_environment)["result"]
    # Each engine makes six paginated requests plus one throttled attempt.
    assert len(policy_calls) == 14
    for start in (0, 7):
        assert policy_calls[start + 6] - policy_calls[start] >= 0.9
    nested, top = result["organizational_units"]
    assert nested["ParentId"] == top["Id"] == parent
    assert nested["EnabledControls"] == []
    assert top["EnabledControls"] == ["EXAMPLE"]
    (account,) = result["accounts"]
    assert account["ParentId"] == child
    assert (
        account["Policies"]
        == top["Policies"]
        == [{"Id": "p-example", "Type": "SERVICE_CONTROL_POLICY", "AwsManaged": False}]
    )


def test_organization_error_details(
    record_property,
    workflow_config: Path,
    aws_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A permanent failure keeps the operation, service code and message."""
    original = aws.AwsResponses.do_POST
    denials = []

    def handle(server: aws.AwsResponses) -> None:
        if not server.headers.get("X-Amz-Target", "").endswith(".ListRoots"):
            return original(server)
        server.rfile.read(int(server.headers["Content-Length"]))
        denials.append("ListRoots")
        server.respond(
            json.dumps(
                {"__type": "AccessDeniedException", "message": "denied by fixture"}
            ),
            "application/x-amz-json-1.1",
            status=400,
        )

    monkeypatch.setattr(aws.AwsResponses, "do_POST", handle)
    aws.configure_aws(
        workflow_config,
        regions=[aws.REGIONS[0]],
        tasks=[{"name": "get_organization_structure"}],
    )
    task = compare_tasks(record_property, workflow_config, aws_environment, failed=True)
    assert denials == ["ListRoots", "ListRoots"]
    assert "ListRoots" in task["error"]
    assert "AccessDeniedException" in task["error"]
    assert "denied by fixture" in task["error"]
