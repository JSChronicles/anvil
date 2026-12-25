//! Resolve policy scopes using saved ARM records. Never probe a backend.
use super::{Inventory, rows, text};
use serde_json::{Value, json};
use std::collections::{BTreeSet, HashMap, HashSet};
pub(super) fn is_task(name: &str) -> bool {
    matches!(
        name,
        "list_waf_policy"
            | "list_waf_frontdoor_resource"
            | "list_waf_application_gateway_resource"
            | "list_waf_web_resource"
            | "list_waf_container_resource"
            | "list_waf_network_resource"
    )
}
type Hosts = BTreeSet<String>;
fn add(hosts: &mut Hosts, value: &Value) {
    let value = text(value).trim().to_lowercase();
    let name = value
        .trim_start_matches("https://")
        .trim_start_matches("http://")
        .split('/')
        .next()
        .unwrap_or_default()
        .trim_end_matches('.');
    if !name.is_empty() {
        hosts.insert(name.to_string());
    }
}
fn id(value: &Value) -> String {
    text(&value["id"]).to_lowercase()
}
fn parent(value: &Value) -> String {
    id(value)
        .rsplitn(3, '/')
        .last()
        .unwrap_or_default()
        .to_owned()
}
fn state(settings: &Value) -> &'static str {
    let flag = ["state", "enabledState", "enabled"]
        .into_iter()
        .map(|key| &settings[key])
        .find(|value| !value.is_null())
        .unwrap_or(&Value::Null);
    if flag == "Disabled" || flag == false {
        return "Disabled";
    }
    if flag != "Enabled" && flag != true {
        return "Unknown";
    }
    match super::first(&[&settings["mode"], &settings["firewallMode"]], "") {
        "Prevention" => "Prevention",
        "Detection" => "Detection only",
        _ => "Unknown",
    }
}

pub(super) fn findings(inventory: &[Inventory], incomplete: bool) -> Vec<(&Inventory, Value)> {
    let records: Vec<_> = inventory
        .iter()
        .filter(|item| is_task(&item.name))
        .flat_map(|item| rows(&item.payload["resources"]).map(move |resource| (item, resource)))
        .collect();
    let lookup: HashMap<_, _> = records
        .iter()
        .filter(|(_, record)| !id(record).is_empty())
        .map(|(_, record)| (id(record), *record))
        .collect();
    let get = |key: &str| {
        lookup
            .get(&key.to_lowercase())
            .copied()
            .unwrap_or(&Value::Null)
    };
    let mut origins = HashMap::<String, Hosts>::new();
    let mut policies = HashMap::<String, Vec<(&str, &Value)>>::new();
    let mut aliases = HashMap::<String, Hosts>::new();
    let mut controllers = HashSet::new();
    let mut addresses = HashMap::<String, Hosts>::new();
    for (_, record) in &records {
        let props = &record["properties"];
        match text(&record["service"]) {
            "Front Door origin" if props["enabledState"] != "Disabled" => add(
                origins.entry(parent(record)).or_default(),
                &props["hostName"],
            ),
            "Front Door security" => {
                let params = &props["parameters"];
                for association in rows(&params["associations"]) {
                    for domain in rows(&association["domains"]) {
                        policies.entry(id(domain)).or_default().push((
                            text(&params["wafPolicy"]["id"]),
                            &association["patternsToMatch"],
                        ));
                    }
                }
            }
            "Container policy binding" => {
                controllers.insert((parent(record), id(&props["wafPolicy"])));
            }
            "DNS record" => {
                let mut targets = Hosts::new();
                add(&mut targets, &props["CNAMERecord"]["cname"]);
                for entry in rows(&props["ARecords"]) {
                    add(&mut targets, &entry["ipv4Address"]);
                }
                for entry in rows(&props["AAAARecords"]) {
                    add(&mut targets, &entry["ipv6Address"]);
                }
                for target in targets {
                    add(aliases.entry(target).or_default(), &props["fqdn"]);
                }
            }
            "Public IP" => {
                let hosts = addresses.entry(id(record)).or_default();
                add(hosts, &props["ipAddress"]);
                add(hosts, &props["dnsSettings"]["fqdn"]);
            }
            _ => (),
        }
    }
    let mut pool_hosts = HashMap::<String, Hosts>::new();
    for (_, record) in &records {
        if record["service"] != "Load Balancer" {
            continue;
        }
        let props = &record["properties"];
        let fronts: HashMap<_, _> = rows(&props["frontendIPConfigurations"])
            .map(|entry| (id(entry), id(&entry["properties"]["publicIPAddress"])))
            .collect();
        for rule in rows(&props["loadBalancingRules"]) {
            let route = &rule["properties"];
            let Some(values) = fronts
                .get(&id(&route["frontendIPConfiguration"]))
                .and_then(|key| addresses.get(key))
            else {
                continue;
            };
            for pool in std::iter::once(&route["backendAddressPool"])
                .chain(rows(&route["backendAddressPools"]))
            {
                if !id(pool).is_empty() {
                    pool_hosts
                        .entry(id(pool))
                        .or_default()
                        .extend(values.iter().cloned());
                }
            }
        }
    }
    let add_pools = |hosts: &mut Hosts, config: &Value| {
        for pool in rows(&config["properties"]["loadBalancerBackendAddressPools"]) {
            if let Some(values) = pool_hosts.get(&id(pool)) {
                hosts.extend(values.iter().cloned());
            }
        }
    };
    for (_, record) in &records {
        if record["service"] == "Network interface" {
            let mut hosts = Hosts::new();
            for config in rows(&record["properties"]["ipConfigurations"]) {
                add_pools(&mut hosts, config);
                if let Some(values) = addresses.get(&id(&config["properties"]["publicIPAddress"])) {
                    hosts.extend(values.iter().cloned());
                }
            }
            addresses.insert(id(record), hosts);
        }
    }
    let mut output = Vec::new();
    let via = std::cell::RefCell::new(HashMap::<String, Hosts>::new());
    let backends = std::cell::RefCell::new(HashMap::<String, HashSet<&str>>::new());
    for frontend in [true, false] {
        for &(item, record) in &records {
            let props = &record["properties"];
            let service = text(&record["service"]);
            let mut emit = |mut hosts: Hosts,
                            policy: &str,
                            status: &'static str,
                            scope: &str,
                            targets: Option<&Hosts>| {
                let status = if !status.is_empty() {
                    status
                } else if policy.is_empty() {
                    "No association"
                } else {
                    state(&get(policy)["properties"]["policySettings"])
                };
                let status = if incomplete && status == "No association" {
                    "Unknown"
                } else {
                    status
                };
                let policy = if service == "Application Gateway"
                    && policy.is_empty()
                    && props["webApplicationFirewallConfiguration"]["enabled"] == true
                {
                    "Inline WAF"
                } else {
                    policy
                };
                let upstream = if frontend {
                    String::new()
                } else {
                    let links = via.borrow();
                    hosts
                        .iter()
                        .filter_map(|host| links.get(host))
                        .flatten()
                        .cloned()
                        .collect::<Hosts>()
                        .into_iter()
                        .collect::<Vec<_>>()
                        .join("; ")
                };
                if let Some(targets) = targets {
                    for target in targets {
                        if !policy.is_empty() {
                            via.borrow_mut()
                                .entry(target.clone())
                                .or_default()
                                .insert(policy.to_owned());
                        }
                        backends
                            .borrow_mut()
                            .entry(target.clone())
                            .or_default()
                            .insert(status);
                    }
                }
                let extra: Vec<_> = hosts
                    .iter()
                    .filter_map(|hostname| aliases.get(hostname))
                    .flatten()
                    .cloned()
                    .collect();
                hosts.extend(extra);
                let finding = json!({
                    "service":service, "region":record["region"],
                    "name":text(&record["name"]), "hostnames":hosts,
                    "resource_id":super::first(&[&record["id"],&record["controller_id"]],""),
                    "azure_waf_policy":policy, "azure_detail":status,
                    "azure_via_waf":upstream, "azure_scope":scope,
                    "azure_origins":targets.cloned().unwrap_or_default()
                });
                output.push((item, finding));
            };
            let mut hosts = Hosts::new();
            if frontend {
                match service {
                    "Front Door route" if props["enabledState"] != "Disabled" => {
                        let mut domains = rows(&props["customDomains"]).map(id).collect::<Vec<_>>();
                        if props["linkToDefaultDomain"] == "Enabled" {
                            domains.push(parent(record));
                        }
                        if domains.is_empty() {
                            domains.push(String::new());
                        }
                        let paths = props["patternsToMatch"]
                            .as_array()
                            .map(Vec::as_slice)
                            .unwrap_or_default();
                        for domain in domains {
                            let mut names = Hosts::new();
                            add(&mut names, &get(&domain)["properties"]["hostName"]);
                            let bindings =
                                policies.get(&domain).map(Vec::as_slice).unwrap_or_default();
                            let (policy, patterns) =
                                bindings.first().copied().unwrap_or(("", &Value::Null));
                            let patterns =
                                patterns.as_array().map(Vec::as_slice).unwrap_or_default();
                            let status = if names.is_empty()
                                || bindings.len() > 1
                                || paths.is_empty()
                                || (!bindings.is_empty() && policy.is_empty())
                            {
                                "Unknown"
                            } else if !bindings.is_empty()
                                && !patterns.iter().any(|pattern| pattern == "/*")
                                && !paths.iter().all(|path| patterns.contains(path))
                            {
                                if state(&get(policy)["properties"]["policySettings"])
                                    == "Prevention"
                                {
                                    "Partial protection"
                                } else {
                                    "Unknown"
                                }
                            } else {
                                ""
                            };
                            emit(
                                names,
                                policy,
                                status,
                                &paths.iter().map(text).collect::<Vec<_>>().join(", "),
                                origins.get(&id(&props["originGroup"])),
                            );
                        }
                    }
                    "Application Gateway" => {
                        let mut pools = HashMap::<String, Hosts>::new();
                        for pool in rows(&props["backendAddressPools"]) {
                            for address in rows(&pool["properties"]["backendAddresses"]) {
                                let targets = pools.entry(id(pool)).or_default();
                                add(
                                    targets,
                                    if text(&address["fqdn"]).is_empty() {
                                        &address["ipAddress"]
                                    } else {
                                        &address["fqdn"]
                                    },
                                );
                            }
                        }
                        for listener in rows(&props["httpListeners"]) {
                            let details = &listener["properties"];
                            if !matches!(text(&details["protocol"]), "Http" | "Https") {
                                continue;
                            }
                            let front = &rows(&props["frontendIPConfigurations"])
                                .find(|entry| id(entry) == id(&details["frontendIPConfiguration"]))
                                .unwrap_or(&Value::Null)["properties"];
                            let public = id(&front["publicIPAddress"]);
                            let mut names = addresses.get(&public).cloned().unwrap_or_default();
                            add(&mut names, &details["hostName"]);
                            if let Some(hostnames) = details["hostNames"].as_array() {
                                for hostname in hostnames {
                                    add(&mut names, hostname);
                                }
                            }
                            let policy = super::first(
                                &[
                                    &details["firewallPolicy"]["id"],
                                    &props["firewallPolicy"]["id"],
                                ],
                                "",
                            );
                            let inline = &props["webApplicationFirewallConfiguration"];
                            let status = if public.is_empty() {
                                if text(&front["privateIPAddress"]).is_empty() {
                                    "Unknown"
                                } else {
                                    "Private"
                                }
                            } else if policy.is_empty() && !inline.is_null() {
                                state(inline)
                            } else {
                                ""
                            };
                            for rule in rows(&props["requestRoutingRules"]) {
                                let route = &rule["properties"];
                                if id(&route["httpListener"]) != id(listener) {
                                    continue;
                                }
                                let mapping = &rows(&props["urlPathMaps"])
                                    .find(|entry| id(entry) == id(&route["urlPathMap"]))
                                    .unwrap_or(&Value::Null)["properties"];
                                let default = super::first(
                                    &[
                                        &route["backendAddressPool"]["id"],
                                        &mapping["defaultBackendAddressPool"]["id"],
                                    ],
                                    "",
                                );
                                let label = text(&listener["name"]);
                                emit(
                                    names.clone(),
                                    policy,
                                    status,
                                    &format!("{label} default"),
                                    pools.get(&default.to_lowercase()),
                                );
                                for entry in rows(&mapping["pathRules"]) {
                                    let path = &entry["properties"];
                                    let selected = text(&path["firewallPolicy"]["id"]);
                                    let paths = path["paths"]
                                        .as_array()
                                        .map(Vec::as_slice)
                                        .unwrap_or_default()
                                        .iter()
                                        .map(text)
                                        .collect::<Vec<_>>()
                                        .join(", ");
                                    emit(
                                        names.clone(),
                                        if selected.is_empty() {
                                            policy
                                        } else {
                                            selected
                                        },
                                        if !public.is_empty() && !selected.is_empty() {
                                            ""
                                        } else {
                                            status
                                        },
                                        &format!("{label} {paths}"),
                                        pools.get(&id(&path["backendAddressPool"])),
                                    );
                                }
                            }
                        }
                    }
                    "Classic Front Door" => {
                        for domain in rows(&props["frontendEndpoints"]) {
                            let mut names = Hosts::new();
                            add(&mut names, &domain["properties"]["hostName"]);
                            emit(
                                names,
                                text(
                                    &domain["properties"]["webApplicationFirewallPolicyLink"]["id"],
                                ),
                                "",
                                text(&domain["name"]),
                                None,
                            );
                        }
                    }
                    "Kubernetes binding" => {
                        let policy = text(&record["policy_id"]);
                        let namespace = text(&record["namespace"]);
                        let kind = text(&record["kind"]);
                        let linked = !policy.is_empty()
                            && !namespace.is_empty()
                            && !text(&record["name"]).is_empty()
                            && matches!(kind, "Gateway" | "HTTPRoute")
                            && controllers.contains(&(
                                text(&record["controller_id"]).to_lowercase(),
                                policy.to_lowercase(),
                            ));
                        add(&mut hosts, &record["hostname"]);
                        emit(
                            hosts,
                            if linked { policy } else { "" },
                            if linked { "" } else { "Unknown" },
                            &[namespace, kind, text(&record["section"])]
                                .into_iter()
                                .filter(|value| !value.is_empty())
                                .collect::<Vec<_>>()
                                .join("/"),
                            None,
                        );
                    }
                    "CDN endpoint" => {
                        add(&mut hosts, &props["hostName"]);
                        let policy = text(&props["webApplicationFirewallPolicyLink"]["id"]);
                        emit(
                            hosts,
                            policy,
                            if policy.is_empty() { "Unknown" } else { "" },
                            "",
                            None,
                        );
                    }
                    _ => (),
                }
                continue;
            }
            if !matches!(
                service,
                "App Service"
                    | "Functions"
                    | "App Service slot"
                    | "Static Web Apps"
                    | "API Management"
                    | "Container Apps"
                    | "Container Instances"
                    | "AKS"
                    | "Application Gateway for Containers"
                    | "Container frontend"
                    | "Storage website"
                    | "Virtual Machine"
                    | "VM Scale Set"
                    | "Load Balancer"
            ) {
                continue;
            }
            for field in [
                "defaultHostName",
                "defaultHostname",
                "gatewayUrl",
                "developerPortalUrl",
                "fqdn",
            ] {
                add(&mut hosts, &props[field]);
            }
            let ingress = &props["configuration"]["ingress"];
            for field in [
                &props["primaryEndpoints"]["web"],
                &ingress["fqdn"],
                &props["ipAddress"]["fqdn"],
                &props["ipAddress"]["ip"],
            ] {
                add(&mut hosts, field);
            }
            if let Some(names) = props["hostNames"].as_array() {
                for name in names {
                    add(&mut hosts, name);
                }
            }
            for entry in rows(&props["hostnameConfigurations"]) {
                add(&mut hosts, &entry["hostName"]);
            }
            for entry in rows(&props["customDomains"]) {
                add(&mut hosts, &entry["name"]);
            }
            if (service == "Storage website" && hosts.is_empty())
                || (service == "Container Apps" && text(&ingress["fqdn"]).is_empty())
            {
                continue;
            }
            if service == "Load Balancer" {
                for entry in rows(&props["frontendIPConfigurations"]) {
                    if let Some(values) =
                        addresses.get(&id(&entry["properties"]["publicIPAddress"]))
                    {
                        hosts.extend(values.iter().cloned());
                    }
                }
            }
            if service == "Virtual Machine" {
                for entry in rows(&props["networkProfile"]["networkInterfaces"]) {
                    if let Some(values) = addresses.get(&id(entry)) {
                        hosts.extend(values.iter().cloned());
                    }
                }
            }
            if service == "VM Scale Set" {
                for interface in rows(
                    &props["virtualMachineProfile"]["networkProfile"]["networkInterfaceConfigurations"],
                ) {
                    for config in rows(&interface["properties"]["ipConfigurations"]) {
                        add_pools(&mut hosts, config);
                    }
                }
            }
            let backend_index = backends.borrow();
            let states: HashSet<_> = hosts
                .iter()
                .filter_map(|name| backend_index.get(name))
                .flatten()
                .copied()
                .collect();
            let status = if props["publicNetworkAccess"] == "Disabled"
                || props["virtualNetworkType"] == "Internal"
                || (service == "Container Apps" && ingress["external"] == false)
            {
                "Private"
            } else if states.contains("Prevention") {
                if props["publicNetworkAccess"] == "Enabled"
                    || (service == "Container Apps" && ingress["external"] == true)
                {
                    "Potential bypass"
                } else {
                    "Partial protection"
                }
            } else if states.contains("Detection only") {
                "Detection only"
            } else if matches!(
                service,
                "AKS" | "Application Gateway for Containers" | "Container frontend"
            ) {
                "Unknown"
            } else {
                "Candidate"
            };
            emit(hosts, "", status, "", None);
        }
    }
    output
}
