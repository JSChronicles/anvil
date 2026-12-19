"""List public regional AWS resources and the web ACL attached to each."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

from anvil.actions import ActionRecorder

from anvil.providers.aws.tasks._waf_common import (
    acl_attachments,
    error_text,
    fallback_acl,
    list_web_acls,
    paginate,
    partition,
    safe_collect,
)

__LOGGER__ = logging.getLogger(__name__)

# WAFv2 ResourceType values queried with ListResourcesForWebACL (REGIONAL scope).
ATTACHMENT_TYPES = (
    "APPLICATION_LOAD_BALANCER",
    "API_GATEWAY",
    "APPSYNC",
    "COGNITO_USER_POOL",
    "APP_RUNNER_SERVICE",
    "VERIFIED_ACCESS_INSTANCE",
    "AGENTCORE_GATEWAY",
)
# Amplify uses a CLOUDFRONT-scope ACL referenced from the app, not GetWebACLForResource.
NO_FALLBACK_SERVICES = frozenset({"Amplify"})


def _resource(
    service: str, name: str, arn: str, hostnames: list[str], web_acl_arn: str = ""
) -> dict[str, Any]:
    return {
        "service": service,
        "name": name,
        "arn": arn,
        "hostnames": sorted({host for host in hostnames if host}),
        "web_acl_arn": web_acl_arn or "",
        "errors": [],
    }


def _host(url: object) -> str:
    return (urlparse(url).hostname or "") if isinstance(url, str) else ""


def collect_alb(session, region: str, account_id: str) -> list[dict[str, Any]]:
    """Return internet-facing Application Load Balancers."""
    client = session.client("elbv2")
    return [
        _resource(
            "ALB",
            lb["LoadBalancerName"],
            lb["LoadBalancerArn"],
            [lb.get("DNSName", "")],
        )
        for lb in paginate(client, "describe_load_balancers", "LoadBalancers")
        if lb.get("Type") == "application" and lb.get("Scheme") == "internet-facing"
    ]


def collect_api_gateway(session, region: str, account_id: str) -> list[dict[str, Any]]:
    """Return one row per stage of every EDGE or REGIONAL REST API."""
    client = session.client("apigateway")
    mappings: dict[str, list[tuple[str, str]]] = {}
    for domain in paginate(client, "get_domain_names", "items"):
        domain_name = domain["domainName"]
        for mapping in paginate(
            client, "get_base_path_mappings", "items", domainName=domain_name
        ):
            mappings.setdefault(mapping["restApiId"], []).append(
                (mapping.get("stage") or "", domain_name)
            )

    resources: list[dict[str, Any]] = []
    for api in paginate(client, "get_rest_apis", "items"):
        types = api.get("endpointConfiguration", {}).get("types", [])
        if types and all(item == "PRIVATE" for item in types):
            continue
        api_id = api["id"]
        default_host = f"{api_id}.execute-api.{region}.amazonaws.com"
        for stage in client.get_stages(restApiId=api_id).get("item", []):
            stage_name = stage["stageName"]
            custom = [
                domain
                for mapped_stage, domain in mappings.get(api_id, [])
                if mapped_stage in ("", stage_name)
            ]
            resources.append(
                _resource(
                    "API Gateway",
                    f"{api.get('name', api_id)}/{stage_name}",
                    f"arn:{partition(region)}:apigateway:{region}::/restapis/{api_id}/stages/{stage_name}",
                    [default_host, *custom],
                    stage.get("webAclArn", ""),
                )
            )
    return resources


def collect_appsync(session, region: str, account_id: str) -> list[dict[str, Any]]:
    """Return GLOBAL-visibility AppSync GraphQL APIs, including custom domains."""
    from botocore.exceptions import ClientError

    client = session.client("appsync")
    domains: dict[str, list[str]] = {}
    for item in paginate(client, "list_domain_names", "domainNameConfigs"):
        try:
            association = client.get_api_association(domainName=item["domainName"])
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "NotFoundException":
                continue
            raise
        api_id = association.get("apiAssociation", {}).get("apiId")
        if api_id:
            domains.setdefault(api_id, []).append(item["domainName"])

    resources: list[dict[str, Any]] = []
    for api in paginate(client, "list_graphql_apis", "graphqlApis"):
        if api.get("visibility", "GLOBAL") != "GLOBAL":
            continue
        hosts = [_host(url) for url in (api.get("uris") or {}).values()]
        resources.append(
            _resource(
                "AppSync",
                api.get("name", api["apiId"]),
                api["arn"],
                [*hosts, *domains.get(api["apiId"], [])],
                api.get("wafWebAclArn", ""),
            )
        )
    return resources


def collect_cognito(session, region: str, account_id: str) -> list[dict[str, Any]]:
    """Return Cognito user pools with their hosted-UI domains."""
    client = session.client("cognito-idp")
    resources: list[dict[str, Any]] = []
    for summary in paginate(client, "list_user_pools", "UserPools", MaxResults=60):
        pool = client.describe_user_pool(UserPoolId=summary["Id"])["UserPool"]
        hosts = [pool.get("CustomDomain", "")]
        if pool.get("Domain"):
            hosts.append(f"{pool['Domain']}.auth.{region}.amazoncognito.com")
        resources.append(
            _resource("Cognito", pool.get("Name", summary["Id"]), pool["Arn"], hosts)
        )
    return resources


def collect_app_runner(session, region: str, account_id: str) -> list[dict[str, Any]]:
    """Return App Runner services with public ingress."""
    client = session.client("apprunner")
    resources: list[dict[str, Any]] = []
    for summary in paginate(client, "list_services", "ServiceSummaryList"):
        service = client.describe_service(ServiceArn=summary["ServiceArn"])["Service"]
        ingress = service.get("NetworkConfiguration", {}).get(
            "IngressConfiguration", {}
        )
        if not ingress.get("IsPubliclyAccessible", True):
            continue
        custom = [
            item["DomainName"]
            for item in paginate(
                client,
                "describe_custom_domains",
                "CustomDomains",
                ServiceArn=service["ServiceArn"],
            )
        ]
        resources.append(
            _resource(
                "App Runner",
                service["ServiceName"],
                service["ServiceArn"],
                [service.get("ServiceUrl", ""), *custom],
            )
        )
    return resources


def collect_agentcore_gateway(
    session, region: str, account_id: str
) -> list[dict[str, Any]]:
    """Return Bedrock AgentCore gateways.

    The SDK exposes no private/public exposure field (only ``gatewayUrl`` and
    ``domainOverride``), so every gateway is treated as public.
    """
    client = session.client("bedrock-agentcore-control")
    resources: list[dict[str, Any]] = []
    for summary in paginate(client, "list_gateways", "items"):
        gateway = client.get_gateway(gatewayIdentifier=summary["gatewayId"])
        override = gateway.get("domainOverride") or {}
        hosts = [
            _host(gateway.get("gatewayUrl")),
            override.get("defaultDomain", ""),
            *override.get("alternateDomains", []),
        ]
        resources.append(
            _resource(
                "AgentCore Gateway",
                gateway.get("name", summary["gatewayId"]),
                gateway["gatewayArn"],
                hosts,
                gateway.get("webAclArn", ""),
            )
        )
    return resources


def collect_verified_access(
    session, region: str, account_id: str
) -> list[dict[str, Any]]:
    """Return Verified Access instances with their endpoint domains."""
    client = session.client("ec2")
    endpoint_hosts: dict[str, list[str]] = {}
    for endpoint in paginate(
        client, "describe_verified_access_endpoints", "VerifiedAccessEndpoints"
    ):
        endpoint_hosts.setdefault(endpoint["VerifiedAccessInstanceId"], []).extend(
            [endpoint.get("ApplicationDomain", ""), endpoint.get("EndpointDomain", "")]
        )
    return [
        _resource(
            "Verified Access",
            instance["VerifiedAccessInstanceId"],
            f"arn:{partition(region)}:ec2:{region}:{account_id}:verified-access-instance/"
            f"{instance['VerifiedAccessInstanceId']}",
            endpoint_hosts.get(instance["VerifiedAccessInstanceId"], []),
        )
        for instance in paginate(
            client, "describe_verified_access_instances", "VerifiedAccessInstances"
        )
    ]


def collect_amplify(session, region: str, account_id: str) -> list[dict[str, Any]]:
    """Return Amplify apps; the WAF ACL (CLOUDFRONT scope) comes from the app config."""
    client = session.client("amplify")
    resources: list[dict[str, Any]] = []
    for app in paginate(client, "list_apps", "apps"):
        default_domain = app.get("defaultDomain", "")
        hosts = [default_domain]
        for branch in paginate(client, "list_branches", "branches", appId=app["appId"]):
            hosts.append(f"{branch['branchName']}.{default_domain}")
        for association in paginate(
            client, "list_domain_associations", "domainAssociations", appId=app["appId"]
        ):
            for sub in association.get("subDomains", []):
                prefix = sub.get("subDomainSetting", {}).get("prefix", "")
                hosts.append(
                    f"{prefix}.{association['domainName']}"
                    if prefix
                    else association["domainName"]
                )
        resources.append(
            _resource(
                "Amplify",
                app["name"],
                app["appArn"],
                hosts,
                (app.get("wafConfiguration") or {}).get("webAclArn", ""),
            )
        )
    return resources


COLLECTORS = (
    ("ALB", collect_alb),
    ("API Gateway", collect_api_gateway),
    ("AppSync", collect_appsync),
    ("Cognito", collect_cognito),
    ("App Runner", collect_app_runner),
    ("AgentCore Gateway", collect_agentcore_gateway),
    ("Verified Access", collect_verified_access),
    ("Amplify", collect_amplify),
)


def run(
    *,
    provider: str,
    execution_target_id: str,
    execution_target_name: str,
    execution_target_type: str,
    region: str,
    session,
    dry_run: bool,
    metadata: dict[str, object],
    dependency_data: dict[str, object],
    actions: ActionRecorder,
) -> dict[str, object]:
    """List public regional resources in the current region and their direct web ACL.

    Read-only; ``dry_run`` is not consulted because nothing is mutated. Region
    scoped: every call uses the session's region, so the YAML ``regions`` list
    decides what is scanned. Covers internet-facing Application Load Balancers,
    EDGE/REGIONAL API Gateway REST API stages, GLOBAL AppSync APIs, Cognito user
    pools, publicly accessible App Runner services, AgentCore gateways, Verified
    Access instances and Amplify apps.

    Web ACL attachments come from ``wafv2:ListResourcesForWebACL`` per ACL and
    resource type, then ``GetWebACLForResource`` for anything still unmatched
    (skipped when the region has no REGIONAL ACLs). Amplify takes its ACL from
    the app's ``wafConfiguration`` because Amplify uses a CLOUDFRONT-scope ACL.
    A failing service (for example an SCP block or AccessDenied) is recorded in
    ``errors`` and does not stop the other services. A service that is not
    offered in the region (endpoint does not resolve, ``InvalidAction``) is
    recorded in ``skipped`` instead, because it is not a coverage gap.

    Args:
        provider: Provider name for the current execution target.
        execution_target_id: AWS account ID.
        execution_target_name: Friendly account name.
        execution_target_type: Provider target type.
        region: AWS region being scanned.
        session: Boto3 session scoped to the account and region.
        dry_run: Ignored; the task is read-only.
        metadata: Ignored; the task has no options.
        dependency_data: Ignored.
        actions: Action recorder provided by the engine.

    Returns:
        A payload with ``resource_count``, ``resources`` (each with ``service``,
        ``name``, ``arn``, ``hostnames``, ``web_acl_arn`` and ``errors``),
        ``web_acls``, ``errors`` and ``skipped``.
    """
    from botocore.exceptions import BotoCoreError, ClientError

    errors: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    resources: list[dict[str, Any]] = []
    for service, collector in COLLECTORS:
        resources.extend(
            safe_collect(
                service,
                errors,
                lambda collector=collector: collector(
                    session, region, execution_target_id
                ),
                skipped,
            )
        )

    wafv2 = session.client("wafv2")
    try:
        acls = list_web_acls(wafv2, "REGIONAL")
    except (BotoCoreError, ClientError) as error:
        errors.append({"service": "WAF ListWebACLs", "error": error_text(error)})
        acls = []

    mapping = (
        acl_attachments(wafv2, acls, ATTACHMENT_TYPES, errors, skipped) if acls else {}
    )
    for resource in resources:
        arn = str(resource["arn"])
        if not resource["web_acl_arn"]:
            resource["web_acl_arn"] = mapping.get(arn, "")
        if (
            not resource["web_acl_arn"]
            and acls
            and resource["service"] not in NO_FALLBACK_SERVICES
        ):
            try:
                resource["web_acl_arn"] = fallback_acl(wafv2, arn)
            except (BotoCoreError, ClientError) as error:
                resource["errors"].append(
                    f"GetWebACLForResource failed: {error_text(error)}"
                )

    actions.record(
        f"Found {len(resources)} public resource(s) and {len(acls)} REGIONAL web ACL(s) in "
        f"account {execution_target_id} region {region} ({len(errors)} error(s), "
        f"{len(skipped)} service(s) not available)"
    )
    return {
        "resource_count": len(resources),
        "resources": resources,
        "web_acls": acls,
        "errors": errors,
        "skipped": skipped,
    }
