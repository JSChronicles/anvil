"""Find and remove unused default VPCs in the current AWS region."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from anvil.actions import ActionRecorder
from anvil.providers.tasks._task_helpers import metadata_bool, metadata_string_array
from anvil.task_errors import TaskExecutionError

if TYPE_CHECKING:
    from boto3.session import Session
    from botocore.client import BaseClient

__LOGGER__ = logging.getLogger(__name__)
TASK_NAME = "remove_default_vpc"


def _describe(
    ec2: BaseClient, operation: str, collection: str, **filters: str
) -> Iterator[dict[str, Any]]:
    """Yield every EC2 result that matches the supplied filters."""
    parameters = (
        {
            "Filters": [
                {"Name": name, "Values": [value]} for name, value in filters.items()
            ]
        }
        if filters
        else {}
    )
    for page in ec2.get_paginator(operation).paginate(**parameters):
        yield from page.get(collection, [])


def _inspect_vpc(ec2: BaseClient, vpc_id: str) -> dict[str, Any]:
    """Identify removable default components and dependencies that block deletion."""
    subnets = list(_describe(ec2, "describe_subnets", "Subnets", **{"vpc-id": vpc_id}))
    default_subnets = [item["SubnetId"] for item in subnets if item.get("DefaultForAz")]
    blockers = {
        "non_default_subnets": [
            item["SubnetId"] for item in subnets if not item.get("DefaultForAz")
        ]
    }

    dependencies = (
        ("vpc_endpoints", "describe_vpc_endpoints", "VpcEndpoints", "VpcEndpointId"),
        (
            "transit_gateway_attachments",
            "describe_transit_gateway_vpc_attachments",
            "TransitGatewayVpcAttachments",
            "TransitGatewayAttachmentId",
        ),
    )
    for name, operation, collection, id_key in dependencies:
        blockers[name] = [
            item[id_key]
            for item in _describe(ec2, operation, collection, **{"vpc-id": vpc_id})
            if item.get("State") != "deleted"
        ]
    blockers["network_interfaces"] = [
        item["NetworkInterfaceId"]
        for page in ec2.get_paginator("describe_network_interfaces").paginate(
            Filters=[{"Name": "vpc-id", "Values": [vpc_id]}],
            IncludeManagedResources=True,
        )
        for item in page.get("NetworkInterfaces", [])
    ]
    blockers["nat_gateways"] = [
        item["NatGatewayId"]
        for page in ec2.get_paginator("describe_nat_gateways").paginate(
            Filter=[{"Name": "vpc-id", "Values": [vpc_id]}]
        )
        for item in page.get("NatGateways", [])
        if item.get("State") != "deleted"
    ]
    blockers["egress_only_internet_gateways"] = [
        item["EgressOnlyInternetGatewayId"]
        for item in _describe(
            ec2, "describe_egress_only_internet_gateways", "EgressOnlyInternetGateways"
        )
        if any(
            attachment.get("VpcId") == vpc_id and attachment.get("State") != "detached"
            for attachment in item.get("Attachments", [])
        )
    ]

    blockers["custom_security_groups"] = [
        item["GroupId"]
        for item in _describe(
            ec2, "describe_security_groups", "SecurityGroups", **{"vpc-id": vpc_id}
        )
        if item["GroupName"] != "default"
    ]
    blockers["custom_network_acls"] = [
        item["NetworkAclId"]
        for item in _describe(
            ec2, "describe_network_acls", "NetworkAcls", **{"vpc-id": vpc_id}
        )
        if not item["IsDefault"]
    ]
    blockers["non_main_route_tables"] = [
        item["RouteTableId"]
        for item in _describe(
            ec2, "describe_route_tables", "RouteTables", **{"vpc-id": vpc_id}
        )
        if not any(
            association.get("Main") for association in item.get("Associations", [])
        )
    ]
    blockers["vpn_gateways"] = [
        item["VpnGatewayId"]
        for item in ec2.describe_vpn_gateways(
            Filters=[{"Name": "attachment.vpc-id", "Values": [vpc_id]}]
        ).get("VpnGateways", [])
        if any(
            attachment["VpcId"] == vpc_id and attachment.get("State") != "detached"
            for attachment in item.get("VpcAttachments", [])
        )
    ]
    blockers["peering_connections"] = sorted(
        {
            item["VpcPeeringConnectionId"]
            for side in ("requester", "accepter")
            for item in _describe(
                ec2,
                "describe_vpc_peering_connections",
                "VpcPeeringConnections",
                **{f"{side}-vpc-info.vpc-id": vpc_id},
            )
            if item.get("Status", {}).get("Code")
            not in {"deleted", "failed", "expired", "rejected"}
        }
    )
    gateways = [
        item["InternetGatewayId"]
        for item in _describe(
            ec2,
            "describe_internet_gateways",
            "InternetGateways",
            **{"attachment.vpc-id": vpc_id},
        )
    ]
    return {
        "vpc_id": vpc_id,
        "default_subnets": default_subnets,
        "internet_gateways": gateways,
        "blockers": {name: sorted(ids) for name, ids in blockers.items() if ids},
        "completed_steps": [],
    }


def _delete_vpc(
    ec2: BaseClient, finding: dict[str, Any], actions: ActionRecorder
) -> None:
    """Delete the inspected default components and record completed steps."""
    vpc_id = finding["vpc_id"]
    steps = finding["completed_steps"]
    for subnet_id in finding["default_subnets"]:
        ec2.delete_subnet(SubnetId=subnet_id)
        steps.append(f"Deleted subnet {subnet_id}")
    for gateway_id in finding["internet_gateways"]:
        ec2.detach_internet_gateway(InternetGatewayId=gateway_id, VpcId=vpc_id)
        steps.append(f"Detached internet gateway {gateway_id}")
        ec2.delete_internet_gateway(InternetGatewayId=gateway_id)
        steps.append(f"Deleted internet gateway {gateway_id}")
    ec2.delete_vpc(VpcId=vpc_id)
    steps.append(f"Deleted VPC {vpc_id}")
    actions.record(f"Deleted default VPC {vpc_id}")


def run(
    *,
    provider: str,
    execution_target_id: str,
    execution_target_name: str,
    execution_target_type: str,
    region: str,
    session: Session,
    dry_run: bool,
    metadata: dict[str, object],
    dependency_data: dict[str, object],
    actions: ActionRecorder,
) -> dict[str, object]:
    """Find and delete unused AWS default VPCs and their default components.

    Runs once per selected account and region. Before deletion, checks for
    network interfaces, non-default subnets, custom networking resources and
    other common dependencies. VPCs with blockers are reported and skipped.
    Removes default subnets and attached internet gateways before deleting the
    VPC. EC2 cleans up the VPC's default security group, main route table and
    default network ACL.

    Args:
        region: AWS region to inspect.
        session: Anvil's AWS session scoped to the account and region.
        dry_run: Discover default VPCs and preview removal without mutations.
        metadata: Optional ``vpcs`` lists exact VPC IDs or case-sensitive
            ``Name`` tag values. Omit it to process every default VPC in the
            selected accounts and regions.
        actions: Records planned or completed VPC deletions.

    Returns:
        Matching VPC findings with their blockers, status and completed steps,
        plus selectors that did not match a default VPC in this region.

    Raises:
        RuntimeError: If selectors are invalid.
        TaskExecutionError: If inspection or deletion fails, with partial results.
    """
    from botocore.exceptions import BotoCoreError, ClientError

    selected = (
        metadata_string_array(
            task_name=TASK_NAME, metadata=metadata, key="vpcs", required=True
        )
        if "vpcs" in metadata
        else None
    )
    all_default = metadata_bool(
        task_name=TASK_NAME, metadata=metadata, key="all_default_vpcs", default=True
    )
    if not dry_run and selected is None and not all_default:
        raise RuntimeError(
            f"{TASK_NAME} metadata.all_default_vpcs is false. Remove it or supply metadata.vpcs."
        )

    ec2 = session.client("ec2", region_name=region)
    requested = set(selected or [])
    unmatched = requested.copy()
    matches: dict[str, str | None] = {}
    for vpc in _describe(ec2, "describe_vpcs", "Vpcs", **{"is-default": "true"}):
        if vpc.get("IsDefault") is not True:
            continue
        vpc_id = vpc["VpcId"]
        vpc_name = next(
            (
                tag.get("Value")
                for tag in vpc.get("Tags", [])
                if tag.get("Key") == "Name"
            ),
            None,
        )
        matched_selectors = requested.intersection((vpc_id, vpc_name))
        if selected is not None and not matched_selectors:
            continue
        matches[vpc_id] = vpc_name
        unmatched.difference_update(matched_selectors)

    findings: list[dict[str, Any]] = []
    result = {"vpcs": findings, "unmatched_vpcs": sorted(unmatched)}
    for vpc_id, vpc_name in sorted(matches.items()):
        try:
            finding = _inspect_vpc(ec2, vpc_id)
            finding["vpc_name"] = vpc_name
            findings.append(finding)
            if finding["blockers"]:
                finding["status"] = "blocked"
                __LOGGER__.warning(
                    f"Skipping default VPC {vpc_id}: {finding['blockers']}"
                )
            elif dry_run:
                finding["status"] = "planned"
                actions.record(f"(dry-run) Would delete default VPC {vpc_id}")
            else:
                finding["status"] = "deleting"
                _delete_vpc(ec2, finding, actions)
                finding["status"] = "deleted"
        except (BotoCoreError, ClientError) as error:
            if findings and findings[-1]["vpc_id"] == vpc_id:
                findings[-1].update(status="error", error=str(error))
            raise TaskExecutionError(
                f"Could not process default VPC {vpc_id} in {region}: {error}",
                partial_result=result,
            ) from error
    return result
