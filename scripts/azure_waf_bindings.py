"""Convert a controller's saved Kubernetes JSON List into Anvil task metadata."""

import argparse
import json
from pathlib import Path
from typing import Any


def bindings(snapshot: dict[str, Any], controller: str) -> list[dict[str, str]]:
    """Resolve Gateway listeners and HTTPRoute policies from one controller's export."""
    if (
        "/providers/microsoft.servicenetworking/trafficcontrollers/"
        not in controller.lower()
    ):
        raise ValueError("Expected an ARM traffic controller ID")
    items = snapshot["items"]
    policies: dict[tuple[str, str, str, str], set[str]] = {}
    for item in items:
        if item.get("kind") != "WebApplicationFirewallPolicy":
            continue
        spec = item["spec"]
        target = spec["targetRef"]
        if target.get("group") != "gateway.networking.k8s.io" or target["kind"] not in (
            "Gateway",
            "HTTPRoute",
        ):
            continue
        namespace = item["metadata"]["namespace"]
        if target.get("namespace", namespace) != namespace:
            continue
        for section in target.get("sectionNames") or [""]:
            key = (namespace, target["kind"], target["name"], section)
            policies.setdefault(key, set()).add(spec["webApplicationFirewall"]["id"])

    output = []
    for item in items:
        kind = item.get("kind")
        if kind not in ("Gateway", "HTTPRoute", "Ingress"):
            continue
        namespace = item["metadata"]["namespace"]
        name = item["metadata"]["name"]
        spec = item["spec"]
        if kind == "Gateway":
            endpoints = [
                (entry["name"], entry.get("hostname", ""))
                for entry in spec.get("listeners", [])
                if entry.get("protocol") in ("HTTP", "HTTPS")
            ]
        elif kind == "HTTPRoute":
            endpoints = [("", host) for host in spec.get("hostnames") or [""]]
        else:
            endpoints = [("", rule.get("host", "")) for rule in spec.get("rules", [])]
        for section, host in endpoints:
            selected = policies.get((namespace, kind, name, section)) or policies.get(
                (namespace, kind, name, ""), set()
            )
            output.append(
                {
                    "controller_id": controller,
                    "namespace": namespace,
                    "kind": kind,
                    "name": name,
                    "section": section,
                    "hostname": host,
                    "policy_id": next(iter(selected)) if len(selected) == 1 else "",
                }
            )
    return output


def main() -> None:
    """Print a JSON metadata object for list_waf_container_resource."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="JSON List for one controller")
    parser.add_argument("--controller-id", required=True)
    args = parser.parse_args()
    records = bindings(json.loads(args.snapshot.read_bytes()), args.controller_id)
    print(json.dumps({"kubernetes_bindings": records}, indent=2))


if __name__ == "__main__":
    main()
