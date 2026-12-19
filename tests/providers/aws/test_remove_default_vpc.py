"""Cover default VPC discovery, preview, and guarded removal."""

from unittest.mock import Mock, call

import pytest

from anvil.actions import ActionRecorder
from anvil.providers.aws.tasks import remove_default_vpc
from anvil.task_errors import TaskExecutionError

DEFAULT_VPC = "vpc-0123456789abcdef0"
CUSTOM_VPC = "vpc-11112222333344445"
SUBNET = "subnet-0123456789abcdef0"
GATEWAY = "igw-0123456789abcdef0"
MUTATIONS = {
    "delete_subnet",
    "detach_internet_gateway",
    "delete_internet_gateway",
    "delete_vpc",
}


@pytest.fixture
def ec2() -> Mock:
    """Provide one default VPC with an AWS-created subnet and gateway."""
    pages = {
        "describe_vpcs": [
            {
                "Vpcs": [
                    {
                        "VpcId": CUSTOM_VPC,
                        "IsDefault": False,
                        "Tags": [{"Key": "Name", "Value": "Custom Network"}],
                    }
                ]
            },
            {
                "Vpcs": [
                    {
                        "VpcId": DEFAULT_VPC,
                        "IsDefault": True,
                        "Tags": [{"Key": "Name", "Value": "Default Network"}],
                    }
                ]
            },
        ],
        "describe_subnets": [{"Subnets": [{"SubnetId": SUBNET, "DefaultForAz": True}]}],
        "describe_internet_gateways": [
            {"InternetGateways": [{"InternetGatewayId": GATEWAY}]}
        ],
        "describe_security_groups": [
            {"SecurityGroups": [{"GroupId": "sg-default", "GroupName": "default"}]}
        ],
        "describe_network_acls": [
            {"NetworkAcls": [{"NetworkAclId": "acl-default", "IsDefault": True}]}
        ],
        "describe_route_tables": [
            {
                "RouteTables": [
                    {"RouteTableId": "rtb-main", "Associations": [{"Main": True}]}
                ]
            }
        ],
    }
    client = Mock()
    client.get_paginator.side_effect = lambda name: Mock(
        paginate=Mock(return_value=pages.get(name, [{}]))
    )
    client.describe_vpn_gateways.return_value = {"VpnGateways": []}
    return client


def _run(ec2: Mock, *, metadata: dict[str, object], dry_run: bool) -> dict[str, object]:
    """Invoke the task with a scoped AWS session double."""
    return remove_default_vpc.run(
        provider="aws",
        execution_target_id="111122223333",
        execution_target_name="example-account",
        execution_target_type="account",
        region="us-east-1",
        session=Mock(client=Mock(return_value=ec2)),
        dry_run=dry_run,
        metadata=metadata,
        dependency_data={},
        actions=ActionRecorder([]),
    )


def test_dry_run_discovers_and_previews_without_mutating(ec2: Mock) -> None:
    result = _run(ec2, metadata={}, dry_run=True)

    assert [finding["vpc_id"] for finding in result["vpcs"]] == [DEFAULT_VPC]
    finding = result["vpcs"][0]
    assert finding["status"] == "planned"
    assert finding["default_subnets"] == [SUBNET]
    assert finding["internet_gateways"] == [GATEWAY]
    assert not any(method[0] in MUTATIONS for method in ec2.method_calls)


def test_live_run_deletes_in_dependency_order(ec2: Mock) -> None:
    result = _run(ec2, metadata={}, dry_run=False)

    assert result["vpcs"][0]["status"] == "deleted"
    assert [method for method in ec2.method_calls if method[0] in MUTATIONS] == [
        call.delete_subnet(SubnetId=SUBNET),
        call.detach_internet_gateway(InternetGatewayId=GATEWAY, VpcId=DEFAULT_VPC),
        call.delete_internet_gateway(InternetGatewayId=GATEWAY),
        call.delete_vpc(VpcId=DEFAULT_VPC),
    ]


def test_live_run_skips_vpc_with_network_interface(ec2: Mock) -> None:
    fallback = ec2.get_paginator.side_effect
    ec2.get_paginator.side_effect = lambda name: (
        Mock(
            paginate=Mock(
                return_value=[
                    {"NetworkInterfaces": [{"NetworkInterfaceId": "eni-in-use"}]}
                ]
            )
        )
        if name == "describe_network_interfaces"
        else fallback(name)
    )

    result = _run(ec2, metadata={"vpcs": [DEFAULT_VPC]}, dry_run=False)

    finding = result["vpcs"][0]
    assert finding["status"] == "blocked"
    assert finding["blockers"] == {"network_interfaces": ["eni-in-use"]}
    assert not any(method[0] in MUTATIONS for method in ec2.method_calls)


def test_explicit_selection_never_removes_non_default_vpc(ec2: Mock) -> None:
    result = _run(ec2, metadata={"vpcs": [CUSTOM_VPC, "Custom Network"]}, dry_run=False)

    assert result == {"vpcs": [], "unmatched_vpcs": ["Custom Network", CUSTOM_VPC]}
    assert not any(method[0] in MUTATIONS for method in ec2.method_calls)


def test_name_filter_matches_exact_default_vpc_name(ec2: Mock) -> None:
    result = _run(
        ec2, metadata={"vpcs": ["Default Network", "default network"]}, dry_run=False
    )

    assert [finding["vpc_id"] for finding in result["vpcs"]] == [DEFAULT_VPC]
    assert result["vpcs"][0]["vpc_name"] == "Default Network"
    assert result["unmatched_vpcs"] == ["default network"]
    ec2.delete_vpc.assert_called_once_with(VpcId=DEFAULT_VPC)


def test_explicit_previous_opt_out_does_not_delete_all(ec2: Mock) -> None:
    with pytest.raises(RuntimeError, match="metadata.all_default_vpcs is false"):
        _run(ec2, metadata={"all_default_vpcs": False}, dry_run=False)

    assert ec2.method_calls == []


def test_gateway_delete_failure_preserves_completed_steps(ec2: Mock) -> None:
    from botocore.exceptions import ClientError

    ec2.delete_internet_gateway.side_effect = ClientError(
        {"Error": {"Code": "UnauthorizedOperation", "Message": "Test failure"}},
        "DeleteInternetGateway",
    )
    with pytest.raises(TaskExecutionError) as raised:
        _run(ec2, metadata={"all_default_vpcs": True}, dry_run=False)

    finding = raised.value.partial_result["vpcs"][0]
    assert finding["status"] == "error"
    assert finding["completed_steps"] == [
        f"Deleted subnet {SUBNET}",
        f"Detached internet gateway {GATEWAY}",
    ]
    ec2.delete_vpc.assert_not_called()
