# Azure WAF inventory

Use the [example workflow](../examples/azure-waf-inventory.yaml) with an authorized
subscription ID and Azure public-cloud credentials. The six tasks run once per
subscription in both engines. The execution location does not filter discovery.
They read configuration in dry runs too. They do not request cluster credentials,
visit application URLs, modify policies or probe reachability.

```console
anvil validate --config-file examples/azure-waf-inventory.yaml
anvil run --config-file examples/azure-waf-inventory.yaml --engine rust
anvil run --config-file examples/azure-waf-inventory.yaml --engine python
```

Choose one engine for normal use. Python uses the existing Azure extra. Rust
uses its Azure session. Both use the same [resource and field definitions](../src/anvil/providers/azure/waf_inventory.json).
No new provider packages are required.

| Task | Inventory and joins |
| --- | --- |
| `list_waf_policy` | Front Door and Application Gateway policies, mode, enabled state and rule summaries |
| `list_waf_frontdoor_resource` | Standard and Premium profiles, endpoints, domains, security associations, routes, origin groups and origins. Also classic Front Door endpoints and CDN endpoints |
| `list_waf_application_gateway_resource` | HTTP/S listeners, frontend IP references, backend pools, routing and path overrides, inline WAF settings |
| `list_waf_web_resource` | App Service, slots, Functions, Static Web Apps, API Management and Storage website endpoint candidates |
| `list_waf_container_resource` | Container Apps, Container Instances, AKS, Application Gateway for Containers and optional Kubernetes evidence |
| `list_waf_network_resource` | Public IPs, NICs, VMs, scale sets, load balancers and public Azure DNS A, AAAA and CNAME records |

[Resource Graph](https://learn.microsoft.com/azure/governance/resource-graph/reference/supported-tables-resources)
returns only resources visible to the identity. Use subscription read access
that includes the relevant child resources. Anvil follows ARM child collections
for [Front Door security associations](https://learn.microsoft.com/azure/templates/microsoft.cdn/profiles/securitypolicies),
routing and DNS. Graph failure fails that task. Check collection errors in
`findings.json` for partial child reads. Restricted permissions, stale graph
data, omitted subscriptions and uncollected domains can leave gaps.

## Reading the report

The example renders one target after collection. For a combined report put the
Azure, AWS and Cloudflare targets in the same workflow and render the completed
directory. Omit the example's per-target processor if you only need the combined report.

```console
anvil results --results-dir RUN_DIR --processor waf_dashboard
```

The report includes HTML, `findings.json` and `findings.csv`. Each Front Door
domain/route and each Application Gateway listener default or path can have its
own row. [Application Gateway](https://learn.microsoft.com/azure/web-application-firewall/ag/policy-overview)
uses the path override first, then listener policy, then gateway policy.

Status follows the existing association model. An attached policy or a matching
protected frontend contributes provider coverage. Azure uses **Azure WAF**,
AWS uses **AWS WAF**. Cloudflare alone remains **Cloudflare WAF**, and
provider plus Cloudflare remains **Both**. **No WAF** means no observed
association in the available data. An association does not prove blocking.
Check Details for detection mode, disabled policies, partial path coverage,
private networking, candidates and missing evidence. Public network access
on an origin behind a prevention policy raises a potential direct-access
observation. Access restrictions may still block it. Review the
[origin controls](https://learn.microsoft.com/azure/frontdoor/origin-security)
before drawing conclusions. An IP, storage endpoint or compute resource
alone does not establish that a public website exists.

## Optional Kubernetes evidence

[Application Gateway for Containers](https://learn.microsoft.com/azure/web-application-firewall/ag/waf-application-gateway-for-containers-overview)
requires a Kubernetes binding as well as an Azure security policy. Without a
snapshot, Anvil inventories the ARM controller and reports scope as unknown.

Use a trusted local Kubernetes JSON List for **one controller** containing the
relevant Gateways, HTTPRoutes, WebApplicationFirewallPolicy objects and optionally
Ingress objects. Exclude Secrets, credentials and unrelated applications.

```console
python scripts/azure_waf_bindings.py snapshot.json --controller-id ARM_CONTROLLER_ID
```

Place the printed object under the container task's `metadata` in your workflow.
For example, one normalized entry looks like this.

```yaml
- name: list_waf_container_resource
  metadata:
    kubernetes_bindings:
      - controller_id: /subscriptions/SUB/resourceGroups/RG/providers/Microsoft.ServiceNetworking/trafficControllers/edge
        policy_id: /subscriptions/SUB/resourceGroups/RG/providers/Microsoft.Network/applicationGatewayWebApplicationFirewallPolicies/public
        kind: Gateway
        namespace: app
        name: gateway
        section: https
        hostname: app.example.org
```

The helper matches explicit namespaced references and named Gateway listeners.
Anvil checks the controller and policy IDs against ARM. Ingress-only records,
conflicting references and unresolved bindings do not establish a WAF attachment.
Refresh the snapshot after cluster changes. No live Kubernetes session is opened.
