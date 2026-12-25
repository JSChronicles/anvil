"""Join Azure ARM inventory by ID, then correlate configured origin hostnames."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

Record = dict[str, Any]


def _items(value: Any) -> list[Record]:
    return (
        [item for item in value if isinstance(item, dict)]
        if isinstance(value, list)
        else []
    )


def _get(record: Any, path: str) -> str:
    for part in path.split("."):
        if not isinstance(record, dict):
            return ""
        record = record.get(part)
    return record if isinstance(record, str) else ""


def _hosts(*values: Any) -> list[str]:
    return sorted(
        {
            host.strip()
            .lower()
            .removeprefix("https://")
            .removeprefix("http://")
            .split("/")[0]
            .rstrip(".")
            for host in values
            if isinstance(host, str) and host.strip()
        }
    )


def _id(item: Record) -> str:
    return _get(item, "id").lower()


def _props(item: Record) -> Record:
    return item["properties"] if isinstance(item.get("properties"), dict) else {}


def _state(settings: Record) -> str:
    enabled = (
        settings.get("state") or settings.get("enabledState") or settings.get("enabled")
    )
    if enabled in ("Disabled", False):
        return "Disabled"
    if enabled not in ("Enabled", True):
        return "Unknown"
    return {"Prevention": "Prevention", "Detection": "Detection only"}.get(
        _get(settings, "mode") or _get(settings, "firewallMode"), "Unknown"
    )


def findings(resources: list[Record], incomplete: bool) -> list[Record]:
    """Expand frontend paths. A backend match alone never proves enforcement."""
    by_id = {_id(item): item for item in resources if _id(item)}
    origins: dict[str, list[str]] = defaultdict(list)
    policies: dict[str, list[tuple[str, list[str]]]] = defaultdict(list)
    aliases: dict[str, list[str]] = defaultdict(list)
    controllers = set()
    addresses: dict[str, list[str]] = defaultdict(list)
    output: list[Record] = []
    via: dict[str, set[str]] = defaultdict(set)
    backend_states: dict[str, set[str]] = defaultdict(set)
    for item in resources:
        props = _props(item)
        service = item["service"]
        parent = _id(item).rsplit("/", 2)[0]
        if service == "Front Door origin" and props.get("enabledState") != "Disabled":
            origins[parent].extend(_hosts(props.get("hostName")))
        if service == "Front Door security":
            params = props.get("parameters") or {}
            for association in _items(params.get("associations")):
                for domain in _items(association.get("domains")):
                    policies[_id(domain)].append(
                        (
                            _get(params, "wafPolicy.id"),
                            association.get("patternsToMatch") or [],
                        )
                    )
        if service == "Container policy binding":
            controllers.add((parent, _get(props, "wafPolicy.id").lower()))
        if service == "DNS record":
            for target in _hosts(
                _get(props, "CNAMERecord.cname"),
                *[
                    record.get("ipv4Address")
                    for record in _items(props.get("ARecords"))
                ],
                *[
                    record.get("ipv6Address")
                    for record in _items(props.get("AAAARecords"))
                ],
            ):
                aliases[target].extend(_hosts(props.get("fqdn")))
        if service == "Public IP":
            addresses[_id(item)] = _hosts(
                props.get("ipAddress"), _get(props, "dnsSettings.fqdn")
            )
    pool_hosts: dict[str, set[str]] = defaultdict(set)
    for item in resources:
        if item["service"] != "Load Balancer":
            continue
        props = _props(item)
        fronts = {
            _id(entry): addresses.get(
                _get(entry, "properties.publicIPAddress.id").lower(), []
            )
            for entry in _items(props.get("frontendIPConfigurations"))
        }
        for rule in _items(props.get("loadBalancingRules")):
            route = _props(rule)
            for pool in [
                _get(route, "backendAddressPool.id").lower(),
                *[_id(link) for link in _items(route.get("backendAddressPools"))],
            ]:
                if pool:
                    pool_hosts[pool].update(
                        fronts.get(
                            _get(route, "frontendIPConfiguration.id").lower(), []
                        )
                    )
    for item in resources:
        if item["service"] == "Network interface":
            for config in _items(_props(item).get("ipConfigurations")):
                for pool in _items(
                    _props(config).get("loadBalancerBackendAddressPools")
                ):
                    addresses[_id(item)].extend(pool_hosts.get(_id(pool), set()))
                addresses[_id(item)].extend(
                    addresses.get(
                        _get(config, "properties.publicIPAddress.id").lower(), []
                    )
                )

    def emit(
        item: Record,
        hosts: list[str],
        policy: str = "",
        status: str = "",
        scope: str = "",
        backends: list[str] | None = None,
    ) -> None:
        if not status:
            settings = _props(by_id.get(policy.lower(), {})).get("policySettings") or {}
            status = _state(settings) if policy else "No association"
        if incomplete and status == "No association":
            status = "Unknown"
        if (
            item["service"] == "Application Gateway"
            and not policy
            and (_props(item).get("webApplicationFirewallConfiguration") or {}).get(
                "enabled"
            )
            is True
        ):
            policy = "Inline WAF"
        upstream = (
            sorted({reference for host in hosts for reference in via.get(host, ())})
            if item["service"]
            not in (
                "Application Gateway",
                "Front Door route",
                "Kubernetes binding",
                "Classic Front Door",
                "CDN endpoint",
            )
            else []
        )
        for backend in backends or []:
            if policy:
                via[backend].add(policy)
            backend_states[backend].add(status)
        output.append(
            {
                **{
                    key: item.get(key, "")
                    for key in (
                        "org",
                        "account_id",
                        "account_name",
                        "region",
                        "name",
                        "service",
                    )
                },
                "provider": "azure",
                "resource_id": item.get("id", item.get("controller_id", "")),
                "hostnames": _hosts(
                    *hosts,
                    *(alias for host in hosts for alias in aliases.get(host, [])),
                ),
                "azure_waf_policy": policy,
                "azure_scope": scope,
                "azure_detail": status,
                "azure_via_waf": "; ".join(upstream),
                "azure_origins": sorted(set(backends or [])),
            }
        )

    for item in resources:
        props = _props(item)
        service = item["service"]
        if service == "Front Door route":
            if props.get("enabledState") == "Disabled":
                continue
            endpoint = _id(item).rsplit("/", 2)[0]
            domains = [_id(domain) for domain in _items(props.get("customDomains"))]
            if props.get("linkToDefaultDomain") == "Enabled":
                domains.append(endpoint)
            paths = props.get("patternsToMatch") or []
            for domain in domains or [""]:
                host = _get(by_id.get(domain), "properties.hostName")
                bindings = policies.get(domain, [])
                policy, patterns = bindings[0] if bindings else ("", [])
                state = ""
                if not host or len(bindings) > 1 or not paths:
                    state = "Unknown"
                elif (
                    bindings
                    and "/*" not in patterns
                    and not set(paths).issubset(patterns)
                ):
                    state = (
                        "Partial protection"
                        if _state(
                            _props(by_id.get(policy.lower(), {})).get("policySettings")
                            or {}
                        )
                        == "Prevention"
                        else "Unknown"
                    )
                elif bindings and not policy:
                    state = "Unknown"
                emit(
                    item,
                    _hosts(host),
                    policy,
                    state,
                    ", ".join(paths),
                    origins.get(_get(props, "originGroup.id").lower()),
                )
        elif service == "Application Gateway":
            pools = {
                _id(pool): _hosts(
                    *(
                        address.get("fqdn") or address.get("ipAddress")
                        for address in _items(_props(pool).get("backendAddresses"))
                    )
                )
                for pool in _items(props.get("backendAddressPools"))
            }
            maps = {
                _id(entry): _props(entry) for entry in _items(props.get("urlPathMaps"))
            }
            frontends = {
                _id(entry): _props(entry)
                for entry in _items(props.get("frontendIPConfigurations"))
            }
            for listener in _items(props.get("httpListeners")):
                details = _props(listener)
                if details.get("protocol") not in ("Http", "Https"):
                    continue
                frontend = frontends.get(
                    _get(details, "frontendIPConfiguration.id").lower(), {}
                )
                public = _get(frontend, "publicIPAddress.id").lower()
                hosts = _hosts(
                    details.get("hostName"),
                    *(details.get("hostNames") or []),
                    *addresses.get(public, []),
                )
                policy = _get(details, "firewallPolicy.id") or _get(
                    props, "firewallPolicy.id"
                )
                inline = props.get("webApplicationFirewallConfiguration")
                state = _state(inline) if inline and not policy else ""
                if not public:
                    state = "Private" if frontend.get("privateIPAddress") else "Unknown"
                for rule in _items(props.get("requestRoutingRules")):
                    route = _props(rule)
                    if _get(route, "httpListener.id").lower() != _id(listener):
                        continue
                    mapping = maps.get(_get(route, "urlPathMap.id").lower(), {})
                    default = _get(route, "backendAddressPool.id") or _get(
                        mapping, "defaultBackendAddressPool.id"
                    )
                    emit(
                        item,
                        hosts,
                        policy,
                        state,
                        _get(listener, "name") + " default",
                        pools.get(default.lower()),
                    )
                    for entry in _items(mapping.get("pathRules")):
                        path = _props(entry)
                        override = _get(path, "firewallPolicy.id")
                        emit(
                            item,
                            hosts,
                            override or policy,
                            "" if public and override else state,
                            _get(listener, "name")
                            + " "
                            + ", ".join(path.get("paths") or []),
                            pools.get(_get(path, "backendAddressPool.id").lower()),
                        )
        elif service == "Classic Front Door":
            for endpoint in _items(props.get("frontendEndpoints")):
                emit(
                    item,
                    _hosts(_get(endpoint, "properties.hostName")),
                    _get(endpoint, "properties.webApplicationFirewallPolicyLink.id"),
                    scope=_get(endpoint, "name"),
                )
        elif service == "Kubernetes binding":
            policy = _get(item, "policy_id")
            linked = (
                (_get(item, "controller_id").lower(), policy.lower()) in controllers
                and policy
                and item.get("namespace")
                and item.get("name")
                and item.get("kind") in ("Gateway", "HTTPRoute")
            )
            emit(
                item,
                _hosts(item.get("hostname")),
                policy if linked else "",
                "" if linked else "Unknown",
                "/".join(
                    filter(
                        None,
                        [
                            _get(item, "namespace"),
                            _get(item, "kind"),
                            _get(item, "section"),
                        ],
                    )
                ),
            )
        elif service == "CDN endpoint":
            emit(
                item,
                _hosts(props.get("hostName")),
                _get(props, "webApplicationFirewallPolicyLink.id"),
                "Unknown"
                if not _get(props, "webApplicationFirewallPolicyLink.id")
                else "",
            )
    for item in resources:
        props = _props(item)
        service = item["service"]
        if service not in {
            "App Service",
            "Functions",
            "App Service slot",
            "Static Web Apps",
            "API Management",
            "Container Apps",
            "Container Instances",
            "AKS",
            "Application Gateway for Containers",
            "Container frontend",
            "Storage website",
            "Virtual Machine",
            "VM Scale Set",
            "Load Balancer",
        }:
            continue
        hosts = _hosts(
            props.get("defaultHostName"),
            props.get("defaultHostname"),
            props.get("gatewayUrl"),
            props.get("developerPortalUrl"),
            props.get("fqdn"),
            _get(props, "primaryEndpoints.web"),
            _get(props, "configuration.ingress.fqdn"),
            _get(props, "ipAddress.fqdn"),
            _get(props, "ipAddress.ip"),
            *(props.get("hostNames") or []),
            *(
                entry.get("hostName")
                for entry in _items(props.get("hostnameConfigurations"))
            ),
            *(entry.get("name") for entry in _items(props.get("customDomains"))),
        )
        if service == "Storage website" and not hosts:
            continue
        if service == "Container Apps" and not _get(
            props, "configuration.ingress.fqdn"
        ):
            continue
        if service == "Load Balancer":
            for frontend in _items(props.get("frontendIPConfigurations")):
                hosts.extend(
                    addresses.get(
                        _get(frontend, "properties.publicIPAddress.id").lower(), []
                    )
                )
        if service == "Virtual Machine":
            for interface in _items(
                (props.get("networkProfile") or {}).get("networkInterfaces")
            ):
                hosts.extend(addresses.get(_id(interface), []))
        if service == "VM Scale Set":
            profile = (props.get("virtualMachineProfile") or {}).get(
                "networkProfile"
            ) or {}
            for interface in _items(profile.get("networkInterfaceConfigurations")):
                for config in _items(_props(interface).get("ipConfigurations")):
                    for pool in _items(
                        _props(config).get("loadBalancerBackendAddressPools")
                    ):
                        hosts.extend(pool_hosts.get(_id(pool), set()))
        states = {state for host in hosts for state in backend_states.get(host, ())}
        status = "Candidate"
        if service in (
            "AKS",
            "Application Gateway for Containers",
            "Container frontend",
        ):
            status = "Unknown"
        if (
            props.get("publicNetworkAccess") == "Disabled"
            or props.get("virtualNetworkType") == "Internal"
            or (
                service == "Container Apps"
                and props["configuration"]["ingress"].get("external") is False
            )
        ):
            status = "Private"
        elif "Prevention" in states:
            status = (
                "Potential bypass"
                if props.get("publicNetworkAccess") == "Enabled"
                or (
                    service == "Container Apps"
                    and props["configuration"]["ingress"].get("external") is True
                )
                else "Partial protection"
            )
        elif "Detection only" in states:
            status = "Detection only"
        emit(item, hosts, status=status)
    return output
