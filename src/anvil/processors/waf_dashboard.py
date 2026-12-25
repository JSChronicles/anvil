"""Join Azure and AWS WAF attachments and Cloudflare WAF coverage into per-resource findings."""

from __future__ import annotations

import csv
import html
import io
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from anvil.processors import _azure_waf
from anvil.processors._output import report_files

if TYPE_CHECKING:
    from anvil.processor_loader import ProcessorRunContext

__LOGGER__ = logging.getLogger(__name__)

DEFAULT_TITLE = "WAF Coverage Audit"
DEFAULT_REPORT = "waf-dashboard.html"
AWS_TASKS = frozenset({"list_waf_regional_resource", "list_waf_cloudfront_resource"})
AZURE_TASKS = frozenset(
    [
        "list_waf_policy",
        "list_waf_frontdoor_resource",
        "list_waf_application_gateway_resource",
        "list_waf_web_resource",
        "list_waf_container_resource",
        "list_waf_network_resource",
    ]
)
AZURE_COLUMNS = (
    "resource_id",
    "azure_waf_policy",
    "azure_scope",
    "azure_origins",
    "azure_detail",
    "azure_via_waf",
)
WAF_PHASES = frozenset(
    {"http_request_firewall_managed", "http_request_firewall_custom"}
)
CSV_COLUMNS = (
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
)


def run(
    *, context: ProcessorRunContext, output: str | None, metadata: dict[str, object]
) -> dict[str, object]:
    """Write ``waf-dashboard.html``, ``findings.json`` and ``findings.csv``.

    ``waf-dashboard.html`` is a self-contained page with checkbox filters,
    animated stacked bars, a resource table and CSV export.

    Reads AWS WAF inventory, Azure subscription WAF inventory and optional
    Cloudflare DNS and ruleset results. Run against the completed run directory
    to correlate targets. Azure routes and listeners can have multiple scopes.
    Status reflects configured associations. Policy mode and origin access
    observations appear separately in Azure details.

    Metadata:
        title: Optional report title. Defaults to ``WAF Coverage Audit``.

    Args:
        context: Completed run context provided by the Anvil processor runner.
        output: Optional dashboard path. Defaults to ``reports/waf-dashboard.html``
            under the run directory. ``findings.json`` and ``findings.csv`` are
            written next to it.
        metadata: Processor metadata containing optional report settings.

    Returns:
        A payload with the written paths and status counts.

    Raises:
        RuntimeError: If no Azure or AWS WAF task results are present.
    """
    title = metadata.get("title")
    title = title.strip() if isinstance(title, str) and title.strip() else DEFAULT_TITLE

    aws_resources, cloudflare, errors, found = collect(context.target_results)
    if not found:
        raise RuntimeError(
            "waf_dashboard requires Azure WAF inventory, 'list_waf_regional_resource' or "
            "'list_waf_cloudfront_resource' task results in the run"
        )

    rows = build_rows(aws_resources=aws_resources, cloudflare=cloudflare)
    summary = summarize(rows)
    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "title": title,
        "summary": summary,
        "rows": rows,
        "collection_errors": errors,
    }

    report_path = (
        Path(output) if output else context.run_dir / "reports" / DEFAULT_REPORT
    )
    with report_files(report_path, findings=True) as (report, findings, spreadsheet):
        json.dump(payload, findings, indent=2, ensure_ascii=False)
        spreadsheet.write(rows_to_csv(rows))
        report.write(
            render_dashboard(
                title=title, rows=rows, generated_at=str(payload["generated_at"])
            )
        )
        report_path = Path(report.name)
        json_path = Path(findings.name)
        csv_path = Path(spreadsheet.name)
    __LOGGER__.info(
        f"Wrote WAF coverage dashboard for {len(rows)} resource(s) to {report_path}"
    )
    return {
        "dashboard": str(report_path),
        "findings_json": str(json_path),
        "findings_csv": str(csv_path),
        "resource_count": len(rows),
        "status_counts": summary,
        "collection_error_count": len(errors),
    }


# ---------------------------------------------------------------- collection


def collect(
    target_results: tuple[dict[str, object], ...],
) -> tuple[list[dict[str, object]], dict[str, object], list[dict[str, str]], bool]:
    """Flatten engine target results into AWS and Azure resources, Cloudflare data and errors.

    Returns:
        Tuple of AWS and Azure resource dicts (with org/account context), Cloudflare data,
        collection errors, and whether any AWS or Azure WAF task result was found.
    """
    resources: list[dict[str, object]] = []
    errors: list[dict[str, str]] = []
    zones: dict[str, dict[str, str]] = {}
    records: list[dict[str, str]] = []
    zone_rulesets: dict[str, list[dict[str, object]]] = {}
    account_rulesets: dict[str, list[dict[str, object]]] = {}
    found = False

    azure: list[dict[str, Any]] = []
    incomplete = False
    for target_result in target_results:
        org = _text(target_result.get("target"))
        for entity in _dicts(target_result.get("entities")):
            entity_id = _text(entity.get("id"))
            entity_name = _text(entity.get("name"))
            if entity.get("error"):
                # e.g. AssumeRole failed, so none of the account's tasks ran.
                errors.append(
                    {
                        "org": org,
                        "account": entity_name,
                        "account_id": entity_id,
                        "region": "",
                        "source": "account access",
                        "error": _text(entity.get("error")),
                    }
                )
            for task in _dicts(entity.get("tasks")):
                task_name = _text(task.get("task_name"))
                region = _text(task.get("region"))
                result = task.get("result")
                result = result if isinstance(result, dict) else {}
                failed = task.get("status") != "success"

                if task_name in AZURE_TASKS:
                    found = True
                    incomplete |= failed or bool(result.get("errors"))
                    if failed:
                        errors.append(
                            _error(org, entity_name, entity_id, region, task_name, task)
                        )
                        continue
                    for issue in _dicts(result.get("errors")):
                        errors.append(
                            {
                                "org": org,
                                "account": entity_name,
                                "account_id": entity_id,
                                "region": region,
                                "source": _text(issue.get("service")) or task_name,
                                "error": _text(issue.get("error")),
                            }
                        )
                    azure.extend(
                        {
                            **record,
                            "org": org,
                            "account_name": entity_name,
                            "account_id": entity_id,
                        }
                        for record in _dicts(result.get("resources"))
                        if record.get("service")
                    )
                elif task_name in AWS_TASKS:
                    found = True
                    if failed:
                        errors.append(
                            _error(org, entity_name, entity_id, region, task_name, task)
                        )
                        continue
                    for item in _dicts(result.get("errors")):
                        if _is_unavailable(_text(item.get("error"))):
                            continue
                        errors.append(
                            {
                                "org": org,
                                "account": entity_name,
                                "account_id": entity_id,
                                "region": region,
                                "source": _text(item.get("service")) or task_name,
                                "error": _text(item.get("error")),
                            }
                        )
                    for resource in _dicts(result.get("resources")):
                        resources.append(
                            {
                                **resource,
                                "org": org,
                                "account_name": entity_name,
                                "account_id": entity_id,
                                "region": _text(resource.get("region")) or region,
                            }
                        )
                elif task_name == "list_zone" and not failed:
                    for zone in _dicts(result.get("zones")):
                        zone_id = _text(zone.get("id"))
                        account = zone.get("account")
                        account = account if isinstance(account, dict) else {}
                        plan = zone.get("plan")
                        plan = plan if isinstance(plan, dict) else {}
                        zones[zone_id] = {
                            "name": _text(zone.get("name")),
                            "account_id": _text(account.get("id")) or entity_id,
                            "plan": _text(plan.get("name")),
                        }
                elif task_name == "list_dns_record" and not failed:
                    for record in _dicts(result.get("records")):
                        if record.get("proxied") is True:
                            records.append(
                                {
                                    "zone_id": entity_id,
                                    "zone": entity_name,
                                    "name": _host(record.get("name")),
                                    "type": _text(record.get("type")),
                                    "content": _host(record.get("content")),
                                }
                            )
                elif task_name == "list_zone_waf_ruleset" and not failed:
                    zone_rulesets[entity_id] = _dicts(result.get("rulesets"))
                elif task_name == "list_account_waf_ruleset" and not failed:
                    account_rulesets[entity_id] = _dicts(result.get("rulesets"))
                elif (
                    task_name.startswith(("list_zone", "list_dns", "list_account_waf"))
                    and failed
                ):
                    errors.append(
                        _error(org, entity_name, entity_id, region, task_name, task)
                    )

    cloudflare = {
        "zones": zones,
        "records": records,
        "zone_rulesets": zone_rulesets,
        "account_rulesets": account_rulesets,
    }
    resources.extend(_azure_waf.findings(azure, incomplete))
    return resources, cloudflare, errors, found


def _is_unavailable(message: str) -> bool:
    """Return True for errors that only mean a service is not offered in the region.

    Newer task output already moves these into ``skipped``; this keeps results
    from earlier runs readable.
    """
    return (
        "EndpointConnectionError" in message
        or "(InvalidAction)" in message
        or "WAFInvalidParameterException" in message
    )


def _error(
    org: str,
    name: str,
    entity_id: str,
    region: str,
    task_name: str,
    task: dict[str, object],
) -> dict[str, str]:
    detail = task.get("error") or task.get("message") or task.get("status")
    return {
        "org": org,
        "account": name,
        "account_id": entity_id,
        "region": region,
        "source": task_name,
        "error": _text(detail) or "task did not succeed",
    }


# ---------------------------------------------------------------- joining


def acl_name(arn: str) -> str:
    """Return the web ACL name from a WAFv2 ARN, or the ARN if it cannot be parsed."""
    parts = arn.split("/")
    return parts[-2] if len(parts) >= 3 and "webacl" in parts else arn


def zone_protection(cloudflare: dict[str, Any]) -> dict[str, dict[str, object]]:
    """Compute per-zone WAF protection from zone and account level rulesets.

    A zone is protected when a managed or custom firewall ruleset with at least
    one enabled rule is deployed on the zone or on its account. Account-level
    rulesets are treated as applying to every zone of the account; their
    expression scope is not evaluated.
    """
    zones: dict[str, dict[str, str]] = cloudflare["zones"]
    zone_rulesets: dict[str, list[dict[str, Any]]] = cloudflare["zone_rulesets"]
    account_rulesets: dict[str, list[dict[str, Any]]] = cloudflare["account_rulesets"]

    zone_ids = set(zones) | set(zone_rulesets)
    protection: dict[str, dict[str, object]] = {}
    for zone_id in zone_ids:
        account_id = zones.get(zone_id, {}).get("account_id", "")
        scoped = [("zone", item) for item in zone_rulesets.get(zone_id, [])] + [
            ("account", item) for item in account_rulesets.get(account_id, [])
        ]
        labels: list[str] = []
        protected = False
        for scope, ruleset in scoped:
            phase = _text(ruleset.get("phase"))
            enabled = int(ruleset.get("enabled_rule_count") or 0) > 0
            if phase in WAF_PHASES and enabled:
                protected = True
            labels.append(
                f"{phase}: {_text(ruleset.get('name'))} ({scope}"
                f"{'' if enabled else ', no enabled rules'})"
            )
        protection[zone_id] = {
            "protected": protected,
            "rulesets": labels,
            "plan": zones.get(zone_id, {}).get("plan", ""),
        }
    return protection


def build_rows(
    *, aws_resources: list[dict[str, object]], cloudflare: dict[str, Any]
) -> list[dict[str, Any]]:
    """Join each finding with Cloudflare and CloudFront data."""
    protection = zone_protection(cloudflare)
    records: list[dict[str, str]] = cloudflare["records"]
    by_host: dict[str, list[dict[str, str]]] = {}
    for record in records:
        for key in {record["name"], record["content"]}:
            if key:
                by_host.setdefault(key, []).append(record)

    # CloudFront origin domain -> distributions (so ALB/API GW/etc. behind a WAF'd
    # distribution can be reported).
    origin_index: dict[str, list[dict[str, object]]] = {}
    for resource in aws_resources:
        if resource.get("service") != "CloudFront":
            continue
        acl_arn = _text(resource.get("web_acl_arn"))
        for origin in _strings(resource.get("origins")):
            origin_index.setdefault(_host(origin), []).append(
                {
                    "distribution": _text(resource.get("name")),
                    "acl": acl_name(acl_arn) if acl_arn else "",
                }
            )

    rows: list[dict[str, Any]] = []
    for resource in aws_resources:
        hostnames = sorted(
            {_host(item) for item in _strings(resource.get("hostnames")) if item}
        )
        acl_arn = _text(resource.get("web_acl_arn"))

        via: list[dict[str, Any]] = []
        if resource.get("service") != "CloudFront":
            seen: set[str] = set()
            for hostname in hostnames:
                for item in origin_index.get(hostname, []):
                    if item["distribution"] not in seen:
                        seen.add(str(item["distribution"]))
                        via.append(item)

        matches: list[dict[str, Any]] = []
        seen_records: set[tuple[str, str, str]] = set()
        for hostname in hostnames:
            for record in by_host.get(hostname, []):
                key = (record["zone_id"], record["name"], record["type"])
                if key in seen_records:
                    continue
                seen_records.add(key)
                zone_info = protection.get(record["zone_id"], {})
                matches.append(
                    {
                        "zone": record["zone"],
                        "record": record["name"],
                        "type": record["type"],
                        "target": record["content"],
                        "plan": zone_info.get("plan", ""),
                        "waf": bool(zone_info.get("protected")),
                        "rulesets": zone_info.get("rulesets", []),
                    }
                )
        cloudflare_waf = any(match["waf"] for match in matches)
        rulesets = sorted(
            {ruleset for match in matches for ruleset in match["rulesets"]}
        )

        row: dict[str, Any] = {
            "org": _text(resource.get("org")),
            "account_name": _text(resource.get("account_name")),
            "account_id": _text(resource.get("account_id")),
            "region": _text(resource.get("region")),
            "service": _text(resource.get("service")),
            "name": _text(resource.get("name")),
            "arn": _text(resource.get("arn")),
            "hostnames": hostnames,
            "aws_waf_acl": acl_name(acl_arn) if acl_arn else "",
            "aws_waf_acl_arn": acl_arn,
            "aws_via_cloudfront": via,
            "via_has_waf": any(item["acl"] for item in via),
            "cloudflare_matches": matches,
            "cloudflare_rulesets": rulesets,
            "cloudflare_waf": cloudflare_waf,
            "errors": _strings(resource.get("errors")),
        }
        if resource.get("provider") == "azure":
            row.update({key: resource[key] for key in AZURE_COLUMNS})
        row["status"] = status_of(row, include_via=True)
        rows.append(row)

    rows.sort(
        key=lambda row: (
            row["org"],
            row["account_name"],
            row["region"],
            row["service"],
            row["name"],
        )
    )
    return rows


def status_of(row: dict[str, object], *, include_via: bool) -> str:
    """Classify by attached WAFs. Azure policy mode is reported separately."""
    aws = bool(row["aws_waf_acl"]) or (include_via and bool(row["via_has_waf"]))
    cloudflare = bool(row["cloudflare_waf"])
    azure = bool(row.get("azure_waf_policy") or row.get("azure_via_waf"))
    if (aws or azure) and cloudflare:
        return "Both"
    if azure:
        return "Azure WAF"
    if aws:
        return "AWS WAF"
    if cloudflare:
        return "Cloudflare WAF"
    return "No WAF"


def summarize(rows: list[dict[str, object]]) -> dict[str, int]:
    """Count rows by status (CloudFront coverage included)."""
    counts = {
        "total": len(rows),
        "AWS WAF": 0,
        "Cloudflare WAF": 0,
        "Both": 0,
        "No WAF": 0,
    }
    for row in rows:
        key = str(row["status"])
        counts[key] = counts.get(key, 0) + 1
    return counts


def rows_to_csv(rows: list[dict[str, Any]]) -> str:
    """Render finding rows as CSV with list fields joined by ``; ``."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    azure = any("resource_id" in row for row in rows)
    writer.writerow(CSV_COLUMNS + (AZURE_COLUMNS if azure else ()))
    for row in rows:
        matches = row["cloudflare_matches"]
        via = row["aws_via_cloudfront"]
        writer.writerow(
            [
                row["org"],
                row["account_name"],
                row["account_id"],
                row["region"],
                row["service"],
                row["name"],
                row["arn"],
                "; ".join(row["hostnames"]),
                row["aws_waf_acl"],
                "; ".join(
                    f"{distribution_link['distribution']} ({distribution_link['acl'] or 'no WAF'})"
                    for distribution_link in via
                ),
                "; ".join(sorted({record_match["zone"] for record_match in matches})),
                "; ".join(record_match["record"] for record_match in matches),
                "; ".join(row["cloudflare_rulesets"]),
                row["status"],
                "; ".join(row["errors"]),
                *(
                    [
                        row.get("resource_id", ""),
                        row.get("azure_waf_policy", ""),
                        row.get("azure_scope", ""),
                        "; ".join(row.get("azure_origins", [])),
                        row.get("azure_detail", ""),
                        row.get("azure_via_waf", ""),
                    ]
                    if azure
                    else []
                ),
            ]
        )
    return buffer.getvalue()


# ---------------------------------------------------------------- helpers


def _text(value: object) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _host(value: object) -> str:
    return _text(value).strip().lower().rstrip(".")


def _strings(value: object) -> list[str]:
    return (
        [item for item in value if isinstance(item, str)]
        if isinstance(value, list)
        else []
    )


def _dicts(value: object) -> list[dict[str, object]]:
    return (
        [item for item in value if isinstance(item, dict)]
        if isinstance(value, list)
        else []
    )


# ---------------------------------------------------------------- dashboard page


def flatten_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """Flatten finding rows into the compact records the dashboard page reads."""
    flat: list[dict[str, object]] = []
    for row in rows:
        via = "; ".join(
            f"{item['distribution']} ({item['acl'] or 'no WAF'})"
            for item in _dicts(row["aws_via_cloudfront"])
        )
        matches = _dicts(row["cloudflare_matches"])
        zones = sorted({_text(match["zone"]) for match in matches})
        records = [_text(match["record"]) for match in matches]
        hostnames = _strings(row["hostnames"])
        flat.append(
            {
                "org": row["org"],
                "account": row["account_name"] or row["account_id"],
                "account_id": row["account_id"],
                "region": row["region"],
                "service": row["service"],
                "name": row["name"],
                "arn": row["arn"],
                **(
                    {
                        "azure_status": row["status"],
                        **{key: row[key] for key in AZURE_COLUMNS},
                    }
                    if "resource_id" in row
                    else {}
                ),
                "host": hostnames[0] if hostnames else "",
                "hostnames": "; ".join(hostnames),
                "aws_waf_acl": row["aws_waf_acl"],
                "via_cloudfront": via,
                "via_has_waf": 1 if row["via_has_waf"] else 0,
                "cloudflare_zone": "; ".join(zones),
                "cloudflare_record": "; ".join(records),
                "cloudflare_waf": 1 if row["cloudflare_waf"] else 0,
                "search_text": " ".join(
                    [
                        str(row["name"]),
                        str(row["account_name"]),
                        str(row["account_id"]),
                        str(row["region"]),
                        str(row["service"]),
                        str(row["arn"]),
                        " ".join(hostnames),
                        str(row["aws_waf_acl"]),
                        via,
                        " ".join(zones),
                        " ".join(records),
                    ]
                ).lower(),
            }
        )
    return flat


def _json_for_script(payload: object) -> str:
    return (
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )


def render_dashboard(
    *, title: str, rows: list[dict[str, object]], generated_at: str
) -> str:
    """Return the dashboard HTML for the given finding rows."""
    payload = {"rows": flatten_rows(rows), "generated_at": generated_at}
    return _DASHBOARD_TEMPLATE.replace("__TITLE__", html.escape(title)).replace(
        "__DATA__", _json_for_script(payload)
    )


_DASHBOARD_TEMPLATE = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
