//! Join proxied Cloudflare records and CloudFront origins against normalized AWS hosts.
use super::{Inventory, Result, Sidecars, document, first, rows, text};
use serde::ser::{Error, Serialize, SerializeSeq, Serializer};
use serde_json::{Value, json};
use std::cell::RefCell;
use std::collections::{BTreeSet, HashMap, HashSet};

fn host(name: &str) -> String {
    name.trim().trim_end_matches('.').to_lowercase()
}
fn strings(value: &Value) -> impl Iterator<Item = &str> {
    value
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
}
fn acl(arn: &str) -> &str {
    let parts = arn.split('/').collect::<Vec<_>>();
    if parts.len() >= 3 && parts.contains(&"webacl") {
        parts[parts.len() - 2]
    } else {
        arn
    }
}

#[derive(Default)]
struct Zone<'data> {
    account: &'data str,
    plan: &'data str,
    rules: &'data Value,
    labels: Vec<String>,
    protected: bool,
}

struct Record<'data> {
    id: &'data str,
    zone: &'data str,
    name: String,
    kind: &'data str,
    target: String,
}

#[derive(Default)]
struct Coverage<'data> {
    zones: HashMap<&'data str, Zone<'data>>,
    records: Vec<Record<'data>>,
    by_host: HashMap<String, Vec<usize>>,
    origins: HashMap<String, Vec<Value>>,
}

impl<'data> Coverage<'data> {
    fn build(inventory: &'data [Inventory]) -> Self {
        let mut coverage = Self::default();
        let mut accounts = HashMap::new();
        for item in inventory {
            let payload = &item.payload;
            match item.name.as_str() {
                "list_zone" => {
                    for zone in rows(&payload["zones"]) {
                        let info = coverage.zones.entry(text(&zone["id"])).or_default();
                        info.account = first(&[&zone["account"]["id"]], &item.id);
                        info.plan = text(&zone["plan"]["name"]);
                    }
                }
                "list_zone_waf_ruleset" => {
                    coverage.zones.entry(&item.id).or_default().rules = &payload["rulesets"]
                }
                "list_account_waf_ruleset" => {
                    accounts.insert(item.id.as_str(), &payload["rulesets"]);
                }
                "list_dns_record" => {
                    for record in
                        rows(&payload["records"]).filter(|record| record["proxied"] == true)
                    {
                        let name = host(text(&record["name"]));
                        let target = host(text(&record["content"]));
                        for key in [&name, &target].into_iter().filter(|key| !key.is_empty()) {
                            coverage
                                .by_host
                                .entry(key.clone())
                                .or_default()
                                .push(coverage.records.len());
                        }
                        coverage.records.push(Record {
                            id: &item.id,
                            zone: &item.account,
                            name,
                            target,
                            kind: text(&record["type"]),
                        });
                    }
                }
                "list_waf_cloudfront_resource" | "list_waf_regional_resource" => {
                    for resource in rows(&payload["resources"])
                        .filter(|resource| resource["service"] == "CloudFront")
                    {
                        for origin in strings(&resource["origins"]) {
                            coverage
                                .origins
                                .entry(host(origin))
                                .or_default()
                                .push(json!({
                                    "distribution": text(&resource["name"]),
                                    "acl": acl(text(&resource["web_acl_arn"])),
                                }));
                        }
                    }
                }
                _ => {}
            }
        }
        for zone in coverage.zones.values_mut() {
            let rules = accounts.get(zone.account).copied().unwrap_or(&Value::Null);
            for (scope, sets) in [("zone", zone.rules), ("account", rules)] {
                for rule in rows(sets) {
                    let phase = text(&rule["phase"]);
                    let enabled = rule["enabled_rule_count"].as_u64().unwrap_or(0) > 0;
                    zone.protected |= enabled
                        && matches!(
                            phase,
                            "http_request_firewall_managed" | "http_request_firewall_custom"
                        );
                    let suffix = if enabled { "" } else { ", no enabled rules" };
                    zone.labels.push(format!(
                        "{phase}: {} ({scope}{suffix})",
                        text(&rule["name"])
                    ));
                }
            }
        }
        coverage
    }

    fn row(&self, item: &Inventory, resource: &Value) -> Value {
        let hosts = strings(&resource["hostnames"])
            .filter(|value| !value.is_empty())
            .map(host)
            .collect::<BTreeSet<_>>();
        let mut seen_origins = HashSet::new();
        let mut seen_records = HashSet::new();
        let mut via = Vec::new();
        let mut matches = Vec::new();
        let mut rulesets = BTreeSet::new();
        let mut cloudflare = false;
        for hostname in &hosts {
            if resource["service"] != "CloudFront" {
                for origin in self.origins.get(hostname).into_iter().flatten() {
                    if seen_origins.insert(text(&origin["distribution"])) {
                        via.push(origin);
                    }
                }
            }
            for index in self.by_host.get(hostname).into_iter().flatten() {
                let record = &self.records[*index];
                if !seen_records.insert((record.id, &record.name, record.kind)) {
                    continue;
                }
                let zone = self.zones.get(record.id);
                let protected = zone.is_some_and(|zone| zone.protected);
                cloudflare |= protected;
                let labels = zone.map(|zone| zone.labels.as_slice()).unwrap_or_default();
                rulesets.extend(labels);
                matches.push(json!({
                    "zone": record.zone,
                    "record": record.name,
                    "type": record.kind,
                    "target": record.target,
                    "plan": zone.map(|zone|zone.plan).unwrap_or_default(),
                    "waf": protected,
                    "rulesets": labels,
                }));
            }
        }
        let arn = text(&resource["web_acl_arn"]);
        let via_waf = via.iter().any(|origin| !text(&origin["acl"]).is_empty());
        let status = match (!acl(arn).is_empty() || via_waf, cloudflare) {
            (true, true) => "Both",
            (true, false) => "AWS WAF",
            (false, true) => "Cloudflare WAF",
            (false, false) => "No WAF",
        };
        json!({
            "org": item.org,
            "account_name": item.account,
            "account_id": item.id,
            "region": first(&[&resource["region"]],&item.region),
            "service": text(&resource["service"]),
            "name": text(&resource["name"]),
            "arn": text(&resource["arn"]),
            "hostnames": hosts,
            "aws_waf_acl": acl(arn),
            "aws_waf_acl_arn": arn,
            "aws_via_cloudfront": via,
            "via_has_waf": via_waf,
            "cloudflare_matches": matches,
            "cloudflare_rulesets": rulesets,
            "cloudflare_waf": cloudflare,
            "errors": strings(&resource["errors"]).collect::<Vec<_>>(),
            "status": status,
        })
    }
}

// Collect CSV during JSON serialization so flattened rows never need a second collection.
#[derive(serde::Serialize)]
struct Viewer<'data> {
    rows: FlatRows<'data>,
    generated_at: &'data str,
}
struct FlatRows<'data> {
    records: &'data [Value],
    csv: RefCell<Vec<u8>>,
}
impl Serialize for FlatRows<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> std::result::Result<S::Ok, S::Error> {
        let mut flat = serializer.serialize_seq(Some(self.records.len()))?;
        let mut writer = csv::WriterBuilder::new()
            .terminator(csv::Terminator::CRLF)
            .from_writer(Vec::new());
        let azure = self
            .records
            .iter()
            .any(|row| row.get("resource_id").is_some());
        let mut header = vec![
            "org",
            "account",
            "account_id",
            "region",
            "service",
            "name",
            "arn",
            "hostnames",
            "aws_waf_acl",
            "aws_waf_via_cloudfront",
            "cloudflare_zone",
            "cloudflare_record",
            "cloudflare_waf_rulesets",
            "status",
            "errors",
        ];
        if azure {
            header.extend([
                "resource_id",
                "azure_waf_policy",
                "azure_scope",
                "azure_origins",
                "azure_detail",
                "azure_via_waf",
            ]);
        }
        writer.write_record(header).map_err(S::Error::custom)?;
        for row in self.records {
            let via = rows(&row["aws_via_cloudfront"])
                .map(|origin| {
                    format!(
                        "{} ({})",
                        text(&origin["distribution"]),
                        first(&[&origin["acl"]], "no WAF")
                    )
                })
                .collect::<Vec<_>>()
                .join("; ");
            let matches = &row["cloudflare_matches"];
            let zones = rows(matches)
                .map(|record| text(&record["zone"]))
                .collect::<BTreeSet<_>>()
                .into_iter()
                .collect::<Vec<_>>();
            let names = rows(matches)
                .map(|record| text(&record["record"]))
                .collect::<Vec<_>>();
            let hosts = strings(&row["hostnames"]).collect::<Vec<_>>();
            let field = |key: &str| text(&row[key]);
            let join = |key: &str| strings(&row[key]).collect::<Vec<_>>().join("; ");
            let host_list = hosts.join("; ");
            let zone_list = zones.join("; ");
            let name_list = names.join("; ");
            let rules = join("cloudflare_rulesets");
            let errors = join("errors");
            let origins = join("azure_origins");
            let mut columns = vec![
                field("org"),
                field("account_name"),
                field("account_id"),
                field("region"),
                field("service"),
                field("name"),
                field("arn"),
                &host_list,
                field("aws_waf_acl"),
                &via,
                &zone_list,
                &name_list,
                &rules,
                field("status"),
                &errors,
            ];
            if azure {
                columns.extend([
                    field("resource_id"),
                    field("azure_waf_policy"),
                    field("azure_scope"),
                    origins.as_str(),
                    field("azure_detail"),
                    field("azure_via_waf"),
                ]);
            }
            writer.write_record(columns).map_err(S::Error::custom)?;
            let search = [
                field("name"),
                field("account_name"),
                field("account_id"),
                field("region"),
                field("service"),
                field("arn"),
                &hosts.join(" "),
                field("aws_waf_acl"),
                &via,
                &zones.join(" "),
                &names.join(" "),
            ]
            .join(" ")
            .to_lowercase();
            let mut projected = json!({
                "org": row["org"],
                "account": first(&[&row["account_name"]],field("account_id")),
                "account_id": row["account_id"],
                "region": row["region"],
                "service": row["service"],
                "name": row["name"],
                "arn": row["arn"],
                "host": hosts.first().copied().unwrap_or_default(),
                "hostnames": hosts.join("; "),
                "aws_waf_acl": row["aws_waf_acl"],
                "via_cloudfront": via,
                "via_has_waf": u8::from(row["via_has_waf"] == true),
                "cloudflare_zone": zones.join("; "),
                "cloudflare_record": names.join("; "),
                "cloudflare_waf": u8::from(row["cloudflare_waf"] == true),
                "search_text": search,
            });
            if row.get("resource_id").is_some() {
                projected["azure_status"] = row["status"].clone();
                for key in [
                    "resource_id",
                    "azure_scope",
                    "azure_origins",
                    "azure_detail",
                    "azure_via_waf",
                    "azure_waf_policy",
                ] {
                    projected[key] = row[key].clone();
                }
            }
            flat.serialize_element(&projected)?;
        }
        self.csv
            .replace(writer.into_inner().map_err(S::Error::custom)?);
        flat.end()
    }
}

pub(super) fn render(
    writer: &mut impl std::io::Write,
    inventory: &[Inventory],
    errors: Vec<Value>,
    metadata: &Value,
    generated: &str,
) -> Result<Sidecars> {
    let coverage = Coverage::build(inventory);
    let mut records = Vec::new();
    for item in inventory.iter().filter(|item| {
        matches!(
            item.name.as_str(),
            "list_waf_regional_resource" | "list_waf_cloudfront_resource"
        )
    }) {
        for resource in rows(&item.payload["resources"]) {
            records.push(coverage.row(item, resource));
        }
    }
    let incomplete = errors.iter().any(|error| {
        super::azure::is_task(text(&error["source"]))
            || text(&error["error"]) == "ARM collection unavailable or incomplete"
    });
    for (item, mut resource) in super::azure::findings(inventory, incomplete) {
        let mut row = coverage.row(item, &resource);
        let azure = !text(&resource["azure_waf_policy"]).is_empty()
            || !text(&resource["azure_via_waf"]).is_empty();
        if azure {
            row["status"] = json!(if row["cloudflare_waf"] == true {
                "Both"
            } else {
                "Azure WAF"
            });
        }
        for key in [
            "azure_detail",
            "azure_via_waf",
            "resource_id",
            "azure_scope",
            "azure_origins",
            "azure_waf_policy",
        ] {
            row[key] = resource[key].take();
        }
        records.push(row);
    }
    records.sort_by(|left, right| {
        ["org", "account_name", "region", "service", "name"]
            .into_iter()
            .map(|key| text(&left[key]).cmp(text(&right[key])))
            .find(|order| !order.is_eq())
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    let mut summary = json!({
        "total": records.len(),
        "AWS WAF": 0,
        "Cloudflare WAF": 0,
        "Both": 0,
        "No WAF": 0,
    });
    for row in &records {
        let key = text(&row["status"]);
        summary[key] = json!(summary[key].as_u64().unwrap_or(0) + 1);
    }
    let title = text(&metadata["title"]).trim();
    let title = if title.is_empty() {
        "WAF Coverage Audit"
    } else {
        title
    };
    drop(coverage);
    let viewer = Viewer {
        rows: FlatRows {
            records: &records,
            csv: RefCell::new(Vec::new()),
        },
        generated_at: generated,
    };
    document(
        writer,
        include_str!("../../../../../../src/anvil/processors/waf_dashboard.html"),
        title,
        metadata,
        &viewer,
    )?;
    let csv = viewer.rows.csv.into_inner();
    let mut data = json!({"generated_at":generated,"title":title,"summary":summary,"rows":null,"collection_errors":errors});
    data["rows"] = Value::Array(records);
    Ok(Sidecars {
        data,
        csv: Some(csv),
    })
}
