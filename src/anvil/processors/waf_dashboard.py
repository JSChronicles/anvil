"""Join AWS WAF attachments and Cloudflare WAF coverage into per-resource findings."""

from __future__ import annotations

import csv
import html
import io
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from anvil.processor_loader import ProcessorRunContext

__LOGGER__ = logging.getLogger(__name__)

DEFAULT_TITLE = "WAF Coverage Audit"
DEFAULT_REPORT = "waf-dashboard.html"
AWS_TASKS = frozenset({"list_waf_regional_resource", "list_waf_cloudfront_resource"})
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

    Reads the results of the AWS tasks ``list_waf_regional_resource`` and
    ``list_waf_cloudfront_resource`` plus the Cloudflare tasks ``list_zone``,
    ``list_dns_record``, ``list_zone_waf_ruleset`` and
    ``list_account_waf_ruleset`` from every target in the completed run, then
    emits one row per public AWS resource. Run it against a results directory
    that contains both the AWS organization targets and the Cloudflare targets
    so the join can see both sides.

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
        RuntimeError: If no AWS WAF task results are present.
    """
    title = metadata.get("title")
    title = title.strip() if isinstance(title, str) and title.strip() else DEFAULT_TITLE

    aws_resources, cloudflare, errors, found = collect(context.target_results)
    if not found:
        raise RuntimeError(
            "waf_dashboard requires 'list_waf_regional_resource' or "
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
    report_path.parent.mkdir(parents=True, exist_ok=True)
    json_path = report_path.parent / "findings.json"
    csv_path = report_path.parent / "findings.csv"
    json_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    csv_path.write_text(rows_to_csv(rows), encoding="utf-8", newline="")
    report_path.write_text(
        render_dashboard(
            title=title, rows=rows, generated_at=str(payload["generated_at"])
        ),
        encoding="utf-8",
    )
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
    """Flatten engine target results into AWS resources, Cloudflare data and errors.

    Returns:
        Tuple of AWS resource dicts (with org/account context), Cloudflare data,
        collection errors, and whether any AWS WAF task result was found.
    """
    resources: list[dict[str, object]] = []
    errors: list[dict[str, str]] = []
    zones: dict[str, dict[str, str]] = {}
    records: list[dict[str, str]] = []
    zone_rulesets: dict[str, list[dict[str, object]]] = {}
    account_rulesets: dict[str, list[dict[str, object]]] = {}
    found = False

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

                if task_name in AWS_TASKS:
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
    """Normalize AWS resources into one finding row each and join Cloudflare/CloudFront."""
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
    """Return ``AWS WAF``, ``Cloudflare WAF``, ``Both`` or ``No WAF`` for a row."""
    aws = bool(row["aws_waf_acl"]) or (include_via and bool(row["via_has_waf"]))
    cloudflare = bool(row["cloudflare_waf"])
    if aws and cloudflare:
        return "Both"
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
        counts[str(row["status"])] += 1
    return counts


def rows_to_csv(rows: list[dict[str, Any]]) -> str:
    """Render finding rows as CSV with list fields joined by ``; ``."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_COLUMNS)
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


_DASHBOARD_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root {
  color-scheme: light;
  --color-fg:#1d232b; --color-fg-muted:#667085; --color-bg:#f6f7f9; --color-panel:#fff; --color-border-line:#d8dde5;
  --color-bad:#b42318; --c-aws:#3b82c4; --c-cf:#d98a2b; --c-both:#5aa469;
  --font-anthropic-sans: Inter, system-ui, -apple-system, "Segoe UI", Roboto, Arial, sans-serif;
  --font-anthropic-serif: Georgia, "Iowan Old Style", "Times New Roman", serif;
  --cds-font-size-title:1.75rem; --cds-font-size-heading:1.05rem; --cds-font-size-body:.875rem; --cds-font-size-caption:.75rem;
  --cds-font-weight-medium:600; --cds-gap-xs:4px; --cds-gap-sm:8px; --cds-gap-md:12px; --cds-gap-lg:20px;
  --cds-pad-md:12px; --cds-pad-lg:16px; --cds-radius:8px; --cds-ease-out:cubic-bezier(.2,.7,.2,1);
}
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) {
  color-scheme: dark; --color-fg:#e6e9ee; --color-fg-muted:#98a2b3; --color-bg:#12161c; --color-panel:#1b212a; --color-border-line:#2c3541;
  --color-bad:#f97066; --c-aws:#6aa7e0; --c-cf:#e8a04a; --c-both:#76c083; } }
:root[data-theme="dark"] {
  color-scheme: dark; --color-fg:#e6e9ee; --color-fg-muted:#98a2b3; --color-bg:#12161c; --color-panel:#1b212a; --color-border-line:#2c3541;
  --color-bad:#f97066; --c-aws:#6aa7e0; --c-cf:#e8a04a; --c-both:#76c083; }
* { box-sizing: border-box; }
body { margin: 0; background: var(--color-bg); color: var(--color-fg); font-family: var(--font-anthropic-sans); font-size: var(--cds-font-size-body); line-height: 1.45; }
.wa { --rowh: 36px; display: grid; gap: var(--cds-gap-lg); max-width: 1600px; margin: 0 auto; padding: 22px max(16px, env(safe-area-inset-right, 0px)) 40px max(16px, env(safe-area-inset-left, 0px)); }
.top { display: flex; gap: 12px; align-items: flex-start; justify-content: space-between; flex-wrap: wrap; }
h1 { margin: 0; font-family: var(--font-anthropic-serif); font-weight: 400; font-size: var(--cds-font-size-title); letter-spacing: -0.01em; }
h2 { margin: 0 0 var(--cds-gap-xs); font-size: var(--cds-font-size-heading); font-weight: var(--cds-font-weight-medium); }
.takeaway { margin: var(--cds-gap-xs) 0 0; font-size: var(--cds-font-size-heading); line-height: 1.4; max-width: 62ch; }
.sub { margin: var(--cds-gap-xs) 0 0; color: var(--color-fg-muted); font-size: var(--cds-font-size-caption); }
button, input, select { font: inherit; }
.btn { padding: 7px 12px; cursor: pointer; color: var(--color-fg); background: var(--color-panel); border: 1px solid var(--color-border-line); border-radius: var(--cds-radius); }
.btn:hover { border-color: var(--color-fg-muted); }
.layout { display: grid; grid-template-columns: 15.5rem minmax(0, 1fr); gap: var(--cds-gap-lg); align-items: start; }
.filters { position: sticky; top: 12px; display: grid; gap: var(--cds-gap-md); padding: var(--cds-pad-md); border: 1px solid var(--color-border-line); border-radius: var(--cds-radius); background: var(--color-panel); max-height: calc(100vh - 2rem); overflow: auto; }
fieldset { border: 0; margin: 0; padding: 0; display: grid; gap: 2px; min-width: 0; }
legend { padding: 0; font-size: var(--cds-font-size-caption); letter-spacing: .06em; text-transform: uppercase; color: var(--color-fg-muted); display: flex; justify-content: space-between; align-items: center; width: 100%; margin-bottom: 2px; }
.lnk { all: unset; cursor: pointer; font-size: var(--cds-font-size-caption); letter-spacing: 0; text-transform: none; color: var(--color-fg-muted); text-decoration: underline dotted; }
.lnk:hover, .lnk:focus-visible { color: var(--color-fg); }
.opt { display: flex; align-items: center; gap: 8px; padding: 3px 2px; cursor: pointer; min-width: 0; }
.opt input { margin: 0; flex: none; width: 15px; height: 15px; }
.opt span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dot { width: 9px; height: 9px; border-radius: 50%; flex: none; background: var(--dotc); }
input[type=search] { width: 100%; padding: 7px 9px; color: var(--color-fg); background: var(--color-bg); border: 1px solid var(--color-border-line); border-radius: var(--cds-radius); }
.opts-scroll { max-height: 11rem; overflow: auto; display: grid; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(8.5rem, 1fr)); gap: var(--cds-gap-sm); }
.card { all: unset; box-sizing: border-box; cursor: pointer; display: grid; gap: 2px; padding: var(--cds-pad-md); border: 1px solid var(--color-border-line); border-radius: var(--cds-radius); background: var(--color-panel); position: relative; overflow: hidden; }
.card::before { content: ""; position: absolute; left: 0; right: 0; bottom: 0; height: 3px; background: var(--dotc, var(--color-border-line)); }
.card:hover { border-color: var(--color-fg-muted); }
.card:focus-visible { outline: 2px solid var(--color-fg); outline-offset: 2px; }
.card.on { border-color: var(--color-fg); box-shadow: inset 0 0 0 1px var(--color-fg); }
.card .k { font-size: var(--cds-font-size-caption); color: var(--color-fg-muted); letter-spacing: .04em; text-transform: uppercase; }
.card .v { font-family: var(--font-anthropic-serif); font-weight: 400; font-size: 2rem; line-height: 1.1; font-variant-numeric: tabular-nums; }
.card.none { background: color-mix(in srgb, var(--color-bad) 9%, var(--color-panel)); border-color: color-mix(in srgb, var(--color-bad) 45%, var(--color-border-line)); }
.card.none .v { color: var(--color-bad); }
.panel { padding: var(--cds-pad-lg); border: 1px solid var(--color-border-line); border-radius: var(--cds-radius); background: var(--color-panel); min-width: 0; }
.legend { display: flex; flex-wrap: wrap; gap: 4px 14px; margin: 0 0 var(--cds-gap-sm); font-size: var(--cds-font-size-caption); color: var(--color-fg-muted); }
.legend span { display: inline-flex; align-items: center; gap: 6px; }
.legend i { width: 10px; height: 10px; border-radius: 2px; background: var(--dotc); display: inline-block; }
.charts { display: grid; gap: var(--cds-gap-md); }
.bars { position: relative; min-height: 3rem; }
.bars .msg { position: absolute; margin: 0; color: var(--color-fg-muted); font-size: var(--cds-font-size-caption); }
.brow { position: absolute; left: 0; right: 0; top: 0; height: var(--rowh); display: grid; grid-template-columns: minmax(5rem, 9.5rem) minmax(0, 1fr) minmax(7rem, 11.5rem); gap: 10px; align-items: center; }
.blabel { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.track { display: flex; height: 18px; border-radius: 3px; overflow: hidden; background: color-mix(in srgb, var(--color-border-line) 55%, transparent); }
.seg { display: block; height: 100%; width: 0; flex: none; }
.seg-aws { background: var(--c-aws); } .seg-cf { background: var(--c-cf); } .seg-both { background: var(--c-both); } .seg-none { background: var(--color-bad); }
.bnum { font-size: var(--cds-font-size-caption); color: var(--color-fg-muted); font-variant-numeric: tabular-nums; text-align: right; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.bnum b { color: var(--color-fg); font-weight: var(--cds-font-weight-medium); }
@media (prefers-reduced-motion: no-preference) {
  .brow { transition: transform .6s var(--cds-ease-out), opacity .45s ease; }
  .seg { transition: width .6s var(--cds-ease-out); }
}
.tablewrap { overflow: auto; max-height: 26rem; border: 1px solid var(--color-border-line); border-radius: var(--cds-radius); }
table.res { border-collapse: collapse; width: 100%; font-size: var(--cds-font-size-caption); }
table.res th { position: sticky; top: 0; z-index: 1; text-align: left; padding: 7px 10px; background: var(--color-panel); color: var(--color-fg-muted); font-weight: var(--cds-font-weight-medium); letter-spacing: .04em; text-transform: uppercase; border-bottom: 1px solid var(--color-border-line); white-space: nowrap; }
table.res td { padding: 6px 10px; border-bottom: 1px solid var(--color-border-line); vertical-align: top; max-width: 22rem; overflow-wrap: anywhere; }
.pill { display: inline-block; padding: 1px 8px; border-radius: 999px; color: #fff; white-space: nowrap; background: var(--dotc); }
.note { margin: var(--cds-gap-xs) 0 0; font-size: var(--cds-font-size-caption); color: var(--color-fg-muted); }
.s-aws { --dotc: var(--c-aws); } .s-cf { --dotc: var(--c-cf); } .s-both { --dotc: var(--c-both); } .s-none { --dotc: var(--color-bad); }
@media (max-width: 860px) {
  .layout { grid-template-columns: minmax(0, 1fr); }
  .filters { position: static; max-height: none; }
  .wa { --rowh: 52px; }
  .brow { grid-template-columns: minmax(4.5rem, 7rem) minmax(0, 1fr); row-gap: 2px; }
  .brow .bnum { grid-column: 1 / -1; text-align: left; }
}
</style>
</head>
<body>
<div class="wa" id="wa">
  <header class="top">
    <div>
      <h1>__TITLE__</h1>
      <p class="takeaway" id="takeaway">—</p>
      <p class="sub" id="sub"></p>
    </div>
    <div style="display:flex; gap:8px;">
      <button type="button" class="btn" id="export">Export CSV</button>
      <button type="button" class="btn" id="theme" aria-label="Toggle light and dark mode">Theme</button>
    </div>
  </header>
  <div class="layout">
    <aside class="filters" aria-label="Filters">
      <input type="search" id="q" placeholder="Search name, host, account, ARN" aria-label="Search resources">
      <fieldset>
        <legend>Status</legend>
        <label class="opt s-aws"><input type="checkbox" data-filter="statuses" value="AWS WAF"><i class="dot"></i><span>AWS WAF</span></label>
        <label class="opt s-cf"><input type="checkbox" data-filter="statuses" value="Cloudflare WAF"><i class="dot"></i><span>Cloudflare WAF</span></label>
        <label class="opt s-both"><input type="checkbox" data-filter="statuses" value="Both"><i class="dot"></i><span>Both</span></label>
        <label class="opt s-none"><input type="checkbox" data-filter="statuses" value="No WAF"><i class="dot"></i><span>No WAF</span></label>
      </fieldset>
      <fieldset>
        <legend>Coverage</legend>
        <label class="opt"><input type="checkbox" id="via" checked><span>Count WAF via CloudFront</span></label>
      </fieldset>
      <fieldset>
        <legend><span>Organization</span><span><button type="button" class="lnk" data-all="orgs">all</button> · <button type="button" class="lnk" data-none="orgs">none</button></span></legend>
        <div class="opts-scroll" id="org-filter"></div>
      </fieldset>
      <fieldset>
        <legend><span>Service</span><span><button type="button" class="lnk" data-all="services">all</button> · <button type="button" class="lnk" data-none="services">none</button></span></legend>
        <div class="opts-scroll" id="service-filter"></div>
      </fieldset>
      <button type="button" class="btn" id="reset">Reset filters</button>
    </aside>
    <main style="display:grid; gap: var(--cds-gap-lg); min-width:0;">
      <section class="cards" aria-label="Summary">
        <button type="button" class="card" data-card="total"><span class="k">Total</span><b class="v" id="card-total">—</b></button>
        <button type="button" class="card s-aws" data-card="AWS WAF"><span class="k">AWS WAF</span><b class="v" id="card-aws">—</b></button>
        <button type="button" class="card s-cf" data-card="Cloudflare WAF"><span class="k">Cloudflare WAF</span><b class="v" id="card-cloudflare">—</b></button>
        <button type="button" class="card s-both" data-card="Both"><span class="k">Both</span><b class="v" id="card-both">—</b></button>
        <button type="button" class="card none s-none" data-card="No WAF"><span class="k">No WAF</span><b class="v" id="card-none">—</b></button>
      </section>
      <section class="charts">
        <div class="panel">
          <h2>Coverage by service</h2>
          <p class="legend"><span class="s-aws"><i></i>AWS WAF</span><span class="s-cf"><i></i>Cloudflare WAF</span><span class="s-both"><i></i>Both</span><span class="s-none"><i></i>No WAF</span></p>
          <div class="bars" id="chart-service" role="img" aria-label="Stacked bars of resources by WAF status for each service"></div>
        </div>
        <div class="panel">
          <h2>Coverage by organization</h2>
          <div class="bars" id="chart-org" role="img" aria-label="Stacked bars of resources by WAF status for each organization"></div>
        </div>
        <div class="panel">
          <h2>Accounts with the most unprotected resources</h2>
          <div class="bars" id="chart-account" role="img" aria-label="Stacked bars for the twelve accounts with the most resources without a WAF"></div>
        </div>
      </section>
      <section class="panel">
        <h2>Resources in this view</h2>
        <div class="tablewrap"><table class="res">
          <thead><tr><th>Status</th><th>Service</th><th>Name</th><th>Org</th><th>Account</th><th>Region</th><th>Host</th></tr></thead>
          <tbody id="resource-rows"></tbody>
        </table></div>
        <p class="note" id="table-note">—</p>
      </section>
    </main>
  </div>
</div>
<script id="report-data" type="application/json">__DATA__</script>
<script>
const DATA = JSON.parse(document.getElementById("report-data").textContent);
const ROWS = DATA.rows;
const $ = id => document.getElementById(id);
const STATUSES = ["AWS WAF", "Cloudflare WAF", "Both", "No WAF"];
const fmt = number => Number(number).toLocaleString();
const REDUCE = matchMedia("(prefers-reduced-motion: reduce)").matches;
const uniq = key => [...new Set(ROWS.map(row => row[key]))].sort();
const ORGS = uniq("org"), SERVICES = uniq("service");
const state = { statuses: new Set(STATUSES), orgs: new Set(ORGS), services: new Set(SERVICES), via: true, query: "" };

function statusOf(row) {
  const aws = !!row.aws_waf_acl || (state.via && Number(row.via_has_waf) === 1);
  const cf = Number(row.cloudflare_waf) === 1;
  return aws && cf ? "Both" : aws ? "AWS WAF" : cf ? "Cloudflare WAF" : "No WAF";
}
function group(view, keyOf, labelOf) {
  const groups = new Map();
  view.forEach(row => {
    const groupKey = keyOf(row);
    let bucket = groups.get(groupKey);
    if (!bucket) { bucket = { key: groupKey, label: labelOf(row), aws: 0, cloudflare: 0, both: 0, none: 0, total: 0 }; groups.set(groupKey, bucket); }
    bucket.total++;
    if (row.status === "AWS WAF") bucket.aws++; else if (row.status === "Cloudflare WAF") bucket.cloudflare++;
    else if (row.status === "Both") bucket.both++; else bucket.none++;
  });
  return [...groups.values()]
    .map(bucket => ({ ...bucket, covered_pct: Math.round((bucket.total - bucket.none) / bucket.total * 100) }))
    .sort((left, right) => right.none - left.none || right.total - left.total || left.label.localeCompare(right.label));
}
function compute() {
  const query = state.query.trim().toLowerCase();
  const view = [];
  ROWS.forEach((row, rowIndex) => {
    const status = statusOf(row);
    if (!state.statuses.has(status) || !state.orgs.has(row.org) || !state.services.has(row.service)) return;
    if (query && !row.search_text.includes(query)) return;
    view.push({ ...row, rid: rowIndex, status });
  });
  const summary = { total: view.length, aws: 0, cloudflare: 0, both: 0, none: 0 };
  view.forEach(row => { if (row.status === "AWS WAF") summary.aws++; else if (row.status === "Cloudflare WAF") summary.cloudflare++; else if (row.status === "Both") summary.both++; else summary.none++; });
  summary.none_pct = summary.total ? Math.round(summary.none / summary.total * 100) : 0;
  const order = { "No WAF": 0, "AWS WAF": 1, "Cloudflare WAF": 2, "Both": 3 };
  return {
    view, summary: summary,
    byService: group(view, row => row.service, row => row.service),
    byOrg: group(view, row => row.org, row => row.org),
    byAccount: group(view, row => row.account_id, row => row.account).slice(0, 12),
    resources: [...view].sort((left, right) => order[left.status] - order[right.status] || left.service.localeCompare(right.service) || left.name.localeCompare(right.name)),
  };
}

// ---- filters ----
function buildList(id, values, group) {
  $(id).replaceChildren(...values.map(value => {
    const label = document.createElement("label"); label.className = "opt";
    const box = document.createElement("input"); box.type = "checkbox"; box.value = value; box.dataset.filter = group;
    const text = document.createElement("span"); text.textContent = value; text.title = value;
    label.append(box, text); return label;
  }));
}
buildList("org-filter", ORGS, "orgs");
buildList("service-filter", SERVICES, "services");
function syncControls() {
  document.querySelectorAll("input[data-filter]").forEach(input => { input.checked = state[input.dataset.filter].has(input.value); });
  $("via").checked = state.via;
  const only = state.statuses.size === 1 ? [...state.statuses][0] : null;
  document.querySelectorAll("[data-card]").forEach(card => {
    const on = card.dataset.card === "total" ? state.statuses.size === STATUSES.length : only === card.dataset.card;
    card.classList.toggle("on", on); card.setAttribute("aria-pressed", String(on));
  });
}
document.addEventListener("change", event => {
  const target = event.target;
  if (target.matches("input[data-filter]")) {
    state[target.dataset.filter] = new Set([...document.querySelectorAll(`input[data-filter="${target.dataset.filter}"]:checked`)].map(input => input.value));
  } else if (target.id === "via") state.via = target.checked; else return;
  render();
});
document.addEventListener("click", event => {
  const card = event.target.closest("[data-card]");
  if (card) {
    const only = state.statuses.size === 1 ? [...state.statuses][0] : null;
    state.statuses = (card.dataset.card === "total" || only === card.dataset.card) ? new Set(STATUSES) : new Set([card.dataset.card]);
    render(); return;
  }
  const all = event.target.closest("[data-all]");
  if (all) { state[all.dataset.all] = new Set(all.dataset.all === "orgs" ? ORGS : SERVICES); render(); return; }
  const none = event.target.closest("[data-none]");
  if (none) { state[none.dataset.none] = new Set(); render(); return; }
  if (event.target.closest("#reset")) {
    Object.assign(state, { statuses: new Set(STATUSES), orgs: new Set(ORGS), services: new Set(SERVICES), via: true, query: "" });
    $("q").value = ""; render();
  }
});
let timer = null;
$("q").addEventListener("input", event => { clearTimeout(timer); const value = event.target.value; timer = setTimeout(() => { state.query = value; render(); }, 150); });

// ---- charts: persistent rows so bars slide and resize instead of redrawing ----
const SEGS = [["aws", "seg-aws", "AWS WAF"], ["cloudflare", "seg-cf", "Cloudflare WAF"], ["both", "seg-both", "Both"], ["none", "seg-none", "No WAF"]];
function makeRow() {
  const el = document.createElement("div"); el.className = "brow";
  const label = document.createElement("span"); label.className = "blabel";
  const track = document.createElement("div"); track.className = "track";
  const segs = {};
  SEGS.forEach(([field, className]) => { const segment = document.createElement("i"); segment.className = "seg " + className; segment.style.width = "0%"; segs[field] = segment; track.append(segment); });
  const num = document.createElement("span"); num.className = "bnum";
  const none = document.createElement("b"), pct = document.createElement("span");
  num.append(none, " no WAF · ", pct, " covered");
  el.append(label, track, num);
  return { el, label, segs, none, pct };
}
function makeChart(id) {
  const el = $(id), rows = new Map();
  const msg = document.createElement("p"); msg.className = "msg"; msg.textContent = "Nothing matches the current filters."; msg.hidden = true;
  el.append(msg);
  return data => {
    const rowHeight = parseFloat(getComputedStyle($("wa")).getPropertyValue("--rowh")) || 36;
    el.style.height = Math.max(data.length * rowHeight, 48) + "px";
    msg.hidden = data.length > 0;
    const max = Math.max(1, ...data.map(row => row.total)), seen = new Set();
    data.forEach((row, rowIndex) => {
      seen.add(row.key);
      let item = rows.get(row.key);
      if (!item) {
        item = makeRow(); rows.set(row.key, item);
        item.el.style.opacity = "0"; item.el.style.transform = `translateY(${rowIndex * rowHeight}px)`;
        el.append(item.el); void item.el.offsetWidth;
      }
      item.label.textContent = row.label; item.label.title = row.label;
      item.none.textContent = fmt(row.none); item.pct.textContent = row.covered_pct + "%";
      item.el.style.opacity = "1"; item.el.style.transform = `translateY(${rowIndex * rowHeight}px)`;
      SEGS.forEach(([field, , name]) => { item.segs[field].style.width = (row[field] / max * 100) + "%"; item.segs[field].title = `${name}: ${fmt(row[field])}`; });
    });
    for (const [rowKey, item] of [...rows]) {
      if (seen.has(rowKey)) continue;
      rows.delete(rowKey); item.el.style.opacity = "0";
      setTimeout(() => item.el.remove(), REDUCE ? 0 : 500);
    }
  };
}
const drawService = makeChart("chart-service"), drawOrg = makeChart("chart-org"), drawAccount = makeChart("chart-account");

const PILL = { "AWS WAF": "s-aws", "Cloudflare WAF": "s-cf", "Both": "s-both", "No WAF": "s-none" };
const LIMIT = 150;
let current = null;
function render() {
  current = compute();
  const { summary: summary } = current;
  syncControls();
  ["total", "aws", "cloudflare", "both", "none"].forEach(key => { $("card-" + key).textContent = fmt(summary[key]); });
  $("takeaway").textContent = summary.total
    ? `${fmt(summary.none)} of ${fmt(summary.total)} public resources in this view (${summary.none_pct}%) have no WAF in front of them.`
    : "Nothing matches these filters.";
  drawService(current.byService); drawOrg(current.byOrg); drawAccount(current.byAccount);
  const body = $("resource-rows");
  if (!current.resources.length) {
    const tr = document.createElement("tr"), td = document.createElement("td");
    td.colSpan = 7; td.textContent = "No resources match these filters."; tr.append(td); body.replaceChildren(tr);
  } else {
    body.replaceChildren(...current.resources.slice(0, LIMIT).map(resource => {
      const tr = document.createElement("tr");
      const st = document.createElement("td"), pill = document.createElement("span");
      pill.className = "pill " + (PILL[resource.status] || ""); pill.textContent = resource.status; st.append(pill); tr.append(st);
      [resource.service, resource.name, resource.org, resource.account, resource.region, resource.host].forEach(value => { const td = document.createElement("td"); td.textContent = value || ""; tr.append(td); });
      return tr;
    }));
  }
  $("table-note").textContent = summary.total > LIMIT
    ? `Showing the first ${LIMIT} of ${fmt(summary.total)} resources, No WAF first. Export CSV for all of them.`
    : "All resources in this view are listed, No WAF first.";
}

// ---- export and theme ----
const csvCell = value => { const text = String(value ?? ""); return /[",\n\r]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text; };
$("export").addEventListener("click", () => {
  const header = ["org", "account", "account_id", "region", "service", "name", "arn", "hostnames", "aws_waf_acl", "aws_waf_via_cloudfront", "cloudflare_zone", "cloudflare_record", "status"];
  const lines = [header.join(",")].concat(current.view.map(row => [row.org, row.account, row.account_id, row.region, row.service, row.name, row.arn, row.hostnames, row.aws_waf_acl, row.via_cloudfront, row.cloudflare_zone, row.cloudflare_record, row.status].map(csvCell).join(",")));
  const url = URL.createObjectURL(new Blob([lines.join("\r\n")], { type: "text/csv;charset=utf-8" }));
  const downloadLink = document.createElement("a"); downloadLink.href = url; downloadLink.download = "waf-coverage-filtered.csv"; downloadLink.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
function setTheme(theme) { document.documentElement.dataset.theme = theme; try { localStorage.setItem("waf-theme", theme); } catch (error) {} }
let saved = null; try { saved = localStorage.getItem("waf-theme"); } catch (error) {}
if (saved) document.documentElement.dataset.theme = saved;
$("theme").addEventListener("click", () => {
  const dark = document.documentElement.dataset.theme ? document.documentElement.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  setTheme(dark ? "light" : "dark");
});
$("sub").textContent = "Public AWS resources matched to AWS WAF and Cloudflare WAF · generated " + new Date(DATA.generated_at).toLocaleString();
render();
</script>
</body>
</html>
"""
