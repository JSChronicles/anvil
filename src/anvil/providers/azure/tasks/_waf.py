"""Subscription-scoped Azure WAF inventory. Only call Azure Resource Manager."""

import json
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

HOST = "management.azure.com"
GRAPH = (
    f"https://{HOST}/providers/Microsoft.ResourceGraph/resources?api-version=2024-04-01"
)


def _select(value: Any, fields: set[str]) -> Any:
    """Exclude secrets, tags, rule match values and unrelated Azure properties."""
    if isinstance(value, list):
        return [_select(item, fields) for item in value]
    if isinstance(value, dict):
        return {
            key: _select(item, fields)
            for key, item in value.items()
            if key.lower() in fields
        }
    return value


def _pages(connection, credential, url: str, body: dict | None = None):
    seen = set()
    while True:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != HOST or parsed.fragment:
            raise ValueError("unexpected ARM URL")
        token = credential.get_token(f"https://{HOST}/.default").token
        connection.request(
            "POST" if body else "GET",
            parsed.path + "?" + parsed.query,
            body=json.dumps(body) if body else None,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        data = response.read()
        if response.status != 200:
            raise ValueError(f"ARM status {response.status}")
        page = json.loads(data)
        if not isinstance(page, dict) or not isinstance(
            page.get("data" if body else "value"), list
        ):
            raise ValueError("invalid ARM page")
        yield from page["data" if body else "value"]
        cursor = page.get("$skipToken" if body else "nextLink")
        if not cursor:
            if str(page.get("resultTruncated")).lower() == "true":
                raise ValueError("truncated Azure inventory")
            return
        if not isinstance(cursor, str) or cursor in seen:
            raise ValueError("invalid Azure pagination")
        seen.add(cursor)
        if body:
            body["options"]["$skipToken"] = cursor
        else:
            url = cursor


def inventory(
    task: str, subscription: str, credential: Any, metadata: dict[str, object]
) -> dict[str, Any]:
    """Discover ARM resources once per subscription and expand only relevant children."""
    spec = json.loads((Path(__file__).parents[1] / "waf_inventory.json").read_bytes())
    types = spec["tasks"][task]
    fields = {
        key.lower()
        for key in spec["fields"] + ["id", "name", "type", "properties", "kind", "sku"]
    }
    query = (
        "Resources | where type in~ ("
        + ",".join(f"'{name}'" for name in types)
        + ") | project id,name,type,location,kind,sku,properties"
    )
    body = {
        "subscriptions": [subscription],
        "query": query,
        "options": {"resultFormat": "objectArray", "$top": 1000},
    }
    resources: list[dict[str, Any]] = []
    errors = []
    connection = HTTPSConnection(HOST, timeout=60)
    pending: list[tuple[str, str, dict | None]] = [(GRAPH, "", body)]
    try:
        while pending:
            url, child, request = pending.pop()
            try:
                for raw in _pages(connection, credential, url, request):
                    if not isinstance(raw, dict):
                        raise ValueError("invalid Azure resource")
                    resource_id = str(raw.get("id", ""))
                    if not resource_id.lower().startswith(
                        f"/subscriptions/{subscription}/".lower()
                    ) or any(part in resource_id for part in ("?", "#", "\\", "/../")):
                        raise ValueError("invalid resource ID")
                    service = child or types.get(str(raw.get("type")).lower())
                    if not service:
                        continue
                    if service == "Front Door profile" and not str(
                        (raw.get("sku") or {}).get("name", "")
                    ).endswith("_AzureFrontDoor"):
                        continue
                    if (
                        service == "App Service"
                        and "functionapp" in str(raw.get("kind", "")).lower()
                    ):
                        service = "Functions"
                    if service == "DNS record" and str(raw.get("type", "")).split("/")[
                        -1
                    ].lower() not in {"a", "aaaa", "cname"}:
                        continue
                    resource = _select(raw, fields)
                    resource.update(
                        service=service, region=raw.get("location") or "global"
                    )
                    resources.append(resource)
                    for path, label in spec["children"].get(service, {}).items():
                        version = (
                            "2018-05-01" if service == "DNS zone" else "2025-04-15"
                        )
                        pending.append(
                            (
                                f"https://{HOST}{resource_id}/{path}?api-version={version}",
                                label,
                                None,
                            )
                        )
            except (ValueError, HTTPException, OSError) as error:
                connection.close()
                if not child:
                    raise RuntimeError(
                        "Azure Resource Graph inventory failed or was incomplete"
                    ) from error
                errors.append(
                    {
                        "service": child,
                        "error": "ARM collection unavailable or incomplete",
                    }
                )
    finally:
        connection.close()
    if task == "list_waf_container_resource":
        bindings = metadata.get("kubernetes_bindings")
        for item in bindings if isinstance(bindings, list) else []:
            if isinstance(item, dict) and str(
                item.get("controller_id", "")
            ).lower().startswith(f"/subscriptions/{subscription}/".lower()):
                resources.append(
                    {
                        "service": "Kubernetes binding",
                        "region": "global",
                        **{
                            key: item.get(key)
                            for key in (
                                "controller_id",
                                "policy_id",
                                "namespace",
                                "kind",
                                "name",
                                "hostname",
                                "section",
                            )
                            if isinstance(item.get(key), str)
                        },
                    }
                )
    return {"resources": resources, "resource_count": len(resources), "errors": errors}
