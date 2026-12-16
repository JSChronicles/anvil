"""Shared helpers for the AWS WAF coverage inventory tasks.

Import-safe: ``boto3``/``botocore`` are imported inside the helpers that need
them so Anvil can discover tasks without the ``anvil[aws]`` extra installed.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from botocore.client import BaseClient

__LOGGER__ = logging.getLogger(__name__)


def partition(region: str) -> str:
    """Return the AWS partition name for a region."""
    if region.startswith("cn-"):
        return "aws-cn"
    if region.startswith("us-gov-"):
        return "aws-us-gov"
    return "aws"


def error_text(error: Exception) -> str:
    """Return a compact ``ErrorType: message`` string for a result payload."""
    return f"{type(error).__name__}: {error}"


def paginate(
    client: BaseClient, operation: str, result_key: str, **kwargs: object
) -> Iterator[dict[str, Any]]:
    """Yield items from a list API, using a paginator or a manual token loop.

    Args:
        client: Boto3 client.
        operation: Snake-case API method name, such as ``list_apps``.
        result_key: Top-level response key that holds the item list.
        **kwargs: Extra request parameters.

    Yields:
        Each item from every page.
    """
    if client.can_paginate(operation):
        for page in client.get_paginator(operation).paginate(**kwargs):
            yield from page.get(result_key, [])
        return

    request = dict(kwargs)
    while True:
        response = getattr(client, operation)(**request)
        yield from response.get(result_key, [])
        token_key = next(
            (key for key in ("nextToken", "NextToken") if response.get(key)), None
        )
        if token_key is None:
            return
        request[token_key] = response[token_key]


def list_web_acls(client: BaseClient, scope: str) -> list[dict[str, str]]:
    """List every web ACL for a WAFv2 scope.

    WAFv2 has no paginator, so this follows ``NextMarker`` manually.

    Args:
        client: WAFv2 client for the scope's region.
        scope: ``REGIONAL`` or ``CLOUDFRONT``.

    Returns:
        Dicts with ``name``, ``id`` and ``arn``.
    """
    acls: list[dict[str, str]] = []
    request: dict[str, object] = {"Scope": scope, "Limit": 100}
    while True:
        response = client.list_web_acls(**request)
        acls.extend(
            {"name": item["Name"], "id": item["Id"], "arn": item["ARN"]}
            for item in response.get("WebACLs", [])
        )
        marker = response.get("NextMarker")
        if not marker:
            return acls
        request["NextMarker"] = marker


def acl_attachments(
    client: BaseClient,
    acls: list[dict[str, str]],
    resource_types: tuple[str, ...],
    errors: list[dict[str, str]],
    skipped: list[dict[str, str]] | None = None,
) -> dict[str, str]:
    """Map attached resource ARN to web ACL ARN using ``ListResourcesForWebACL``.

    Args:
        client: Regional WAFv2 client.
        acls: Regional web ACLs from :func:`list_web_acls`.
        resource_types: WAFv2 ``ResourceType`` values to query.
        errors: Collector that receives one entry per failing resource type.

    Returns:
        Mapping of resource ARN to the ACL ARN attached to it.
    """
    from botocore.exceptions import BotoCoreError, ClientError

    mapping: dict[str, str] = {}
    for resource_type in resource_types:
        for acl in acls:
            try:
                response = client.list_resources_for_web_acl(
                    WebACLArn=acl["arn"], ResourceType=resource_type
                )
            except (BotoCoreError, ClientError) as error:
                if skipped is not None and is_unavailable(error):
                    skipped.append(
                        {"service": f"WAF {resource_type}", "reason": error_text(error)}
                    )
                else:
                    errors.append(
                        {"service": f"WAF {resource_type}", "error": error_text(error)}
                    )
                break
            for arn in response.get("ResourceArns", []):
                mapping[arn] = acl["arn"]
    return mapping


def fallback_acl(client: BaseClient, resource_arn: str) -> str:
    """Return the ACL ARN from ``GetWebACLForResource``, or ``""`` when none.

    Raises:
        botocore.exceptions.ClientError: For any error other than "no ACL".
    """
    from botocore.exceptions import ClientError

    try:
        response = client.get_web_acl_for_resource(ResourceArn=resource_arn)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "WAFNonexistentItemException":
            return ""
        raise
    return (response.get("WebACL") or {}).get("ARN", "")


UNAVAILABLE_CODES = frozenset(
    {
        "InvalidAction",
        "UnknownOperationException",
        "UnsupportedOperation",
        "WAFInvalidParameterException",
    }
)


def is_unavailable(error: Exception) -> bool:
    """Return True when an error means the service/feature does not exist in the region.

    Examples are an endpoint that does not resolve (service not offered there) or
    an ``InvalidAction`` response. These are not coverage gaps, so callers record
    them as skipped instead of errors. AccessDenied and SCP blocks are *not*
    unavailable and remain errors.
    """
    from botocore.exceptions import ClientError, EndpointConnectionError

    if isinstance(error, EndpointConnectionError):
        return True
    return (
        isinstance(error, ClientError)
        and error.response.get("Error", {}).get("Code") in UNAVAILABLE_CODES
    )


def safe_collect(
    service: str,
    errors: list[dict[str, str]],
    collector: Callable[[], list[dict[str, Any]]],
    skipped: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Run one service collector and turn SDK errors into result errors.

    An AccessDenied or SCP block for one service must not hide the others, so
    failures are recorded in ``errors`` and an empty list is returned. A service
    that is simply not offered in the region is recorded in ``skipped`` instead.
    """
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        return collector()
    except (BotoCoreError, ClientError) as error:
        if skipped is not None and is_unavailable(error):
            skipped.append({"service": service, "reason": error_text(error)})
            return []
        __LOGGER__.warning(f"{service} collection failed: {error_text(error)}")
        errors.append({"service": service, "error": error_text(error)})
        return []
