"""Run the Azure collectors against paged management responses without credentials."""

import json
from types import SimpleNamespace

import pytest

from anvil.providers.azure.tasks import _waf


class Arm:
    def __init__(self, *args, **kwargs):
        self.calls = []

    def request(self, method, path, body, headers):
        self.calls.append((method, path, json.loads(body) if body else None))

    def getresponse(self):
        method, path, body = self.calls[-1]
        prefix = "/subscriptions/demo/resourceGroups/group/providers/Microsoft.Cdn/profiles/example"
        status = 200
        if method == "POST":
            assert body["subscriptions"] == ["demo"]
            if "$skipToken" in body["options"]:
                result = {"data": []}
            else:
                result = {
                    "data": [
                        {
                            "id": prefix,
                            "type": "Microsoft.Cdn/profiles",
                            "sku": {"name": "Standard_AzureFrontDoor"},
                            "properties": {"secret": "sensitive"},
                        }
                    ],
                    "$skipToken": "next",
                }
        elif "/securityPolicies?" in path:
            status = 403
            result = {"error": "sensitive"}
        elif "/afdEndpoints?" in path:
            result = {
                "value": [
                    {
                        "id": prefix + "/afdEndpoints/site",
                        "properties": {"hostName": "example.test"},
                    }
                ]
            }
        else:
            result = {"value": []}
        return SimpleNamespace(status=status, read=lambda: json.dumps(result).encode())

    def close(self):
        pass


def test_frontdoor_pages(monkeypatch):
    connection = Arm()
    monkeypatch.setattr(_waf, "HTTPSConnection", lambda *args, **kwargs: connection)
    credential = SimpleNamespace(
        get_token=lambda scope: SimpleNamespace(token="secret")
    )
    result = _waf.inventory("list_waf_frontdoor_resource", "demo", credential, {})
    assert result["resource_count"] == 2
    assert result["errors"][0]["service"] == "Front Door security"
    assert "sensitive" not in json.dumps(result)
    assert any("/site/routes?" in path for _, path, _ in connection.calls)
    assert sum(method == "POST" for method, _, _ in connection.calls) == 2


def test_foreign_pagination_url():
    with pytest.raises(ValueError, match="unexpected ARM URL"):
        list(_waf._pages(Arm(), None, "https://example.org/next"))


def test_container_projection(monkeypatch):
    monkeypatch.setattr(_waf, "_pages", lambda *args: iter([]))
    binding = {
        "controller_id": "/subscriptions/demo/controllers/dev",
        "namespace": "example",
        "kind": "Gateway",
        "name": "site",
        "section": "https",
        "token": "sensitive",
    }
    result = _waf.inventory(
        "list_waf_container_resource",
        "demo",
        None,
        {"kubernetes_bindings": [binding, {"controller_id": "/subscriptions/other/a"}]},
    )
    assert result["resource_count"] == 1
    assert result["resources"][0]["section"] == "https"
    assert "sensitive" not in json.dumps(result)


def test_snapshot_matches_listener_and_namespace():
    from scripts.azure_waf_bindings import bindings

    controller = "/subscriptions/demo/resourceGroups/test/providers/Microsoft.ServiceNetworking/trafficControllers/test"
    gateway = {
        "kind": "Gateway",
        "metadata": {"name": "site", "namespace": "test"},
        "spec": {
            "listeners": [
                {"name": "one", "protocol": "HTTPS", "hostname": "example.test"},
                {"name": "two", "protocol": "HTTP"},
            ]
        },
    }
    policy = {
        "kind": "WebApplicationFirewallPolicy",
        "metadata": {"namespace": "test"},
        "spec": {
            "targetRef": {
                "name": "site",
                "kind": "Gateway",
                "group": "gateway.networking.k8s.io",
                "sectionNames": ["one"],
            },
            "webApplicationFirewall": {"id": "/policy"},
        },
    }
    result = bindings({"items": [gateway, policy]}, controller)
    assert [entry["policy_id"] for entry in result] == ["/policy", ""]
    policy["metadata"]["namespace"] = "other"
    assert not any(
        entry["policy_id"]
        for entry in bindings({"items": [gateway, policy]}, controller)
    )
