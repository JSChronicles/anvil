"""Azure-only and combined WAF dashboard parity on saved ARM data."""

import json
import os
from pathlib import Path

import pytest
from test_native_audit_reports import (
    fixture_targets,
    report_parts,
    standalone_cli,
    task,
    without_clock,
)
from anvil.processor_loader import load_completed_run_context
from anvil.processors import waf_dashboard


def azure_target():
    policy = "/subscriptions/sub/policies/one"
    monitor = "/subscriptions/sub/policies/two"

    def record(service, identifier, **properties):
        return {
            "service": service,
            "name": identifier.split("/")[-1],
            "id": identifier,
            "region": "global",
            "properties": properties,
        }

    return {
        "target": "azure",
        "entities": [
            {
                "id": "sub",
                "name": "demo",
                "tasks": [
                    task(
                        "waf_policy",
                        resources=[
                            record(
                                "Front Door policy",
                                policy,
                                policySettings={
                                    "enabledState": "Enabled",
                                    "mode": "Prevention",
                                },
                            ),
                            record(
                                "Application Gateway policy",
                                monitor,
                                policySettings={
                                    "state": "Enabled",
                                    "mode": "Detection",
                                },
                            ),
                        ],
                    ),
                    task(
                        "waf_frontdoor_resource",
                        resources=[
                            record(
                                "Front Door endpoint",
                                "/profile/afdEndpoints/front",
                                hostName="edge.example",
                            ),
                            record(
                                "Front Door domain", "/domain", hostName="app.example"
                            ),
                            record(
                                "Front Door route",
                                "/profile/afdEndpoints/front/routes/test",
                                patternsToMatch=["/*"],
                                linkToDefaultDomain="Enabled",
                                originGroup={"id": "/group"},
                                customDomains=[{"id": "/domain"}],
                            ),
                            record(
                                "Front Door security",
                                "/profile/securityPolicies/one",
                                parameters={
                                    "wafPolicy": {"id": policy.upper()},
                                    "associations": [
                                        {
                                            "domains": [{"id": "/domain"}],
                                            "patternsToMatch": ["/*"],
                                        }
                                    ],
                                },
                            ),
                            record(
                                "Front Door origin",
                                "/group/origins/backend",
                                hostName="backend.example",
                            ),
                        ],
                    ),
                    task(
                        "waf_web_resource",
                        resources=[
                            record(
                                "App Service",
                                "/web",
                                defaultHostName="backend.example",
                                publicNetworkAccess="Enabled",
                            ),
                            record(
                                "Functions",
                                "/functions",
                                defaultHostName="func.example",
                                publicNetworkAccess="Disabled",
                            ),
                        ],
                    ),
                    task(
                        "waf_application_gateway_resource",
                        resources=[
                            record(
                                "Application Gateway",
                                "/ag",
                                firewallPolicy={"id": policy},
                                frontendIPConfigurations=[
                                    {
                                        "id": "/front",
                                        "properties": {
                                            "publicIPAddress": {"id": "/ip"}
                                        },
                                    }
                                ],
                                httpListeners=[
                                    {
                                        "name": "https",
                                        "id": "/listener",
                                        "properties": {
                                            "hostName": "listener.example",
                                            "protocol": "Https",
                                            "frontendIPConfiguration": {"id": "/front"},
                                            "firewallPolicy": {"id": monitor},
                                        },
                                    }
                                ],
                                requestRoutingRules=[
                                    {
                                        "properties": {
                                            "httpListener": {"id": "/listener"},
                                            "urlPathMap": {"id": "/map"},
                                        }
                                    }
                                ],
                                urlPathMaps=[
                                    {
                                        "id": "/map",
                                        "properties": {
                                            "pathRules": [
                                                {
                                                    "properties": {
                                                        "paths": ["/secure/*"],
                                                        "firewallPolicy": {
                                                            "id": policy
                                                        },
                                                    }
                                                }
                                            ]
                                        },
                                    }
                                ],
                            )
                        ],
                    ),
                    task(
                        "waf_container_resource",
                        resources=[
                            record(
                                "Container policy binding",
                                "/controller/securityPolicies/binding",
                                wafPolicy={"id": monitor},
                            ),
                            {
                                "service": "Kubernetes binding",
                                "name": "api",
                                "namespace": "demo",
                                "kind": "HTTPRoute",
                                "hostname": "api.example",
                                "controller_id": "/controller",
                                "policy_id": monitor,
                                "region": "global",
                            },
                            {
                                "service": "Kubernetes binding",
                                "name": "other",
                                "namespace": "demo",
                                "kind": "Gateway",
                                "controller_id": "/other",
                                "policy_id": monitor,
                                "region": "global",
                            },
                            record(
                                "Container Apps",
                                "/container",
                                configuration={
                                    "ingress": {
                                        "external": False,
                                        "fqdn": "container.example",
                                    }
                                },
                            ),
                        ],
                    ),
                    task(
                        "waf_network_resource",
                        resources=[
                            record(
                                "Load Balancer",
                                "/lb",
                                frontendIPConfigurations=[
                                    {
                                        "id": "/frontend",
                                        "properties": {
                                            "publicIPAddress": {"id": "/ip"}
                                        },
                                    }
                                ],
                                loadBalancingRules=[
                                    {
                                        "properties": {
                                            "frontendIPConfiguration": {
                                                "id": "/frontend"
                                            },
                                            "backendAddressPool": {"id": "/pool"},
                                        }
                                    }
                                ],
                            ),
                            record(
                                "VM Scale Set",
                                "/scale",
                                virtualMachineProfile={
                                    "networkProfile": {
                                        "networkInterfaceConfigurations": [
                                            {
                                                "properties": {
                                                    "ipConfigurations": [
                                                        {
                                                            "properties": {
                                                                "loadBalancerBackendAddressPools": [
                                                                    {"id": "/pool"}
                                                                ]
                                                            }
                                                        }
                                                    ]
                                                }
                                            }
                                        ]
                                    }
                                },
                            ),
                            record("Public IP", "/ip", ipAddress="192.0.2.19"),
                            record(
                                "DNS record",
                                "/zone/CNAME/alias",
                                fqdn="alias.example.",
                                CNAMERecord={"cname": "backend.example."},
                            ),
                            record(
                                "Network interface",
                                "/nic",
                                ipConfigurations=[
                                    {"properties": {"publicIPAddress": {"id": "/ip"}}}
                                ],
                            ),
                            record(
                                "Virtual Machine",
                                "/vm",
                                networkProfile={"networkInterfaces": [{"id": "/nic"}]},
                            ),
                        ],
                    ),
                ],
            }
        ],
    }


@pytest.mark.parametrize("mixed", [False, True])
def test_azure_waf(mixed: bool, tmp_path: Path):
    directory = tmp_path / "run"
    targets = directory / "targets"
    targets.mkdir(parents=True)
    summary = directory / "summary.json"
    summary.write_text("{}", encoding="utf-8")
    for target in [azure_target(), *(fixture_targets() if mixed else [])]:
        (targets / f"{target['target']}.json").write_text(
            json.dumps(target), encoding="utf-8"
        )
    result = standalone_cli(
        summary,
        dict(os.environ),
        "results",
        "--results-dir",
        str(directory),
        "--processor",
        "waf_dashboard",
    )
    assert result.returncode == 0, result.stderr
    expected = tmp_path / "waf-dashboard.html"
    waf_dashboard.run(
        context=load_completed_run_context(results_dir=directory),
        output=str(expected),
        metadata={},
    )
    actual = directory / "reports" / expected.name
    data = json.loads(actual.with_name("findings.json").read_bytes())
    assert without_clock(data) == without_clock(
        json.loads(expected.with_name("findings.json").read_bytes())
    )
    assert report_parts(actual) == report_parts(expected)
    assert (
        actual.with_name("findings.csv").read_bytes()
        == expected.with_name("findings.csv").read_bytes()
    )
    rows = [row for row in data["rows"] if row["org"] == "azure"]
    assert {
        row["azure_scope"]: row["status"]
        for row in rows
        if row["service"] == "Application Gateway"
    } == {"https default": "Azure WAF", "https /secure/*": "Azure WAF"}
    assert {
        row["hostnames"][0]: row["status"]
        for row in rows
        if row["service"] == "Front Door route"
    } == {
        "app.example": "Azure WAF",
        "edge.example": "Cloudflare WAF" if mixed else "No WAF",
    }
    by_name = {row["name"]: row for row in rows}
    assert by_name["web"]["status"] == "Azure WAF"
    assert by_name["web"]["azure_detail"] == "Potential bypass"
    assert "alias.example" in by_name["web"]["hostnames"]
    assert by_name["scale"]["hostnames"] == by_name["lb"]["hostnames"] == ["192.0.2.19"]
    assert by_name["vm"]["hostnames"] == ["192.0.2.19"]
    assert (
        by_name["functions"]["azure_detail"]
        == by_name["container"]["azure_detail"]
        == "Private"
    )
    assert by_name["api"]["status"] == "Azure WAF"
    assert by_name["api"]["azure_detail"] == "Detection only"
    assert by_name["other"]["status"] == "No WAF"
    assert by_name["other"]["azure_detail"] == "Unknown"


def test_policy_mode_is_separate_from_status():
    for detail in ("Prevention", "Detection only", "Disabled", "Unknown"):
        row: dict[str, object] = {
            "aws_waf_acl": "",
            "via_has_waf": False,
            "cloudflare_waf": False,
            "azure_waf_policy": "/policy",
            "azure_detail": detail,
        }
        assert waf_dashboard.status_of(row, include_via=True) == "Azure WAF"
        row["cloudflare_waf"] = True
        assert waf_dashboard.status_of(row, include_via=True) == "Both"
