"""Build deterministic, offline saved runs without reading local configuration."""

import json
from pathlib import Path

REPORTS = (
    "html_report",
    "iam_roles_report",
    "iam_users_report",
    "inactive_account_html_report",
    "non_org_cloudtrail_html_report",
    "r53_domain_billing_report",
    "s3_storage_report",
    "sarif_report",
    "sso_permissions_report",
    "waf_dashboard",
)


def _task(name: str, **payload: object) -> dict:
    return {
        "task_name": name,
        "region": "us-east-1",
        "status": "success",
        "result": payload,
    }


def _tasks(processor: str, account: str, name: str, dns: list[dict]) -> list[dict]:
    match processor:
        case "iam_roles_report":
            return [
                _task(
                    "list_iam_role",
                    inactive_days=90,
                    roles=[
                        {
                            "role_name": f"role-{index}",
                            "arn": f"arn:aws:iam::{account}:role/role-{index}",
                            "inactive": index % 3 == 0,
                            "path": "/",
                            "inactive_days": index,
                        }
                        for index in range(100)
                    ],
                )
            ]
        case "iam_users_report":
            return [
                _task(
                    "list_iam_user",
                    inactive_days=90,
                    users=[
                        {
                            "user_name": f"user-{index}",
                            "inactive": index % 3 == 0,
                            "console_access": index % 2 == 0,
                            "access_keys": [
                                {
                                    "access_key_id": f"sample-{index}-{slot}",
                                    "status": "Active",
                                    "age_days": 3 * index + slot,
                                }
                                for slot in range(2)
                            ],
                        }
                        for index in range(50)
                    ],
                )
            ]
        case "r53_domain_billing_report":
            return [
                _task(
                    "list_route53_domain",
                    domains=[
                        {
                            "domain_name": f"{name}-{index}.example",
                            "expiry": "2030-05-20T12:30:00Z",
                            "cost": 12.25 + index,
                        }
                        for index in range(25)
                    ],
                )
            ]
        case "waf_dashboard":
            resources = []
            distributions = []
            for index in range(40):
                host = f"lb-{index}.{name}.example"
                resources.append(
                    {
                        "service": "ALB",
                        "name": f"lb-{index}",
                        "hostnames": [host],
                        "arn": f"arn:aws:elasticloadbalancing:us-east-1:{account}:loadbalancer/app/lb-{index}/sample",
                        "web_acl_arn": "arn:sample/webacl/primary/id"
                        if index % 3 == 0
                        else "",
                    }
                )
                if index % 2 == 0:
                    dns.append(
                        {
                            "name": f"www.{host}",
                            "content": host,
                            "type": "CNAME",
                            "proxied": True,
                        }
                    )
                if index % 4 == 0:
                    distributions.append(
                        {
                            "service": "CloudFront",
                            "name": f"{name}-cdn-{index}",
                            "origins": [host],
                            "hostnames": [f"cdn.{host}"],
                            "web_acl_arn": "arn:sample/webacl/cdn/id",
                        }
                    )
            return [
                _task("list_waf_regional_resource", resources=resources),
                _task("list_waf_cloudfront_resource", resources=distributions),
            ]
        case "non_org_cloudtrail_html_report":
            return [
                _task(
                    "list_non_org_cloudtrail",
                    cost_month="2026-01",
                    trails=[
                        {
                            "trail_name": f"trail-{index}",
                            "trail_arn": f"arn:aws:cloudtrail:us-east-1:{account}:trail/sample-{index}",
                            "home_region": "us-east-1",
                            "is_multi_region": True,
                            "estimated_monthly_cost_usd": 2.5,
                        }
                        for index in range(10)
                    ],
                )
            ]
        case "sarif_report":
            return [
                _task(
                    "detect_sample",
                    sarif_findings=[
                        {
                            "rule": {"id": "sample"},
                            "message": f"Sample {index}",
                            "locations": [{"uri": f"{name}.json"}],
                        }
                        for index in range(10)
                    ],
                )
            ]
        case "html_report":
            return [
                _task(f"sample_{index}", values=list(range(30))) for index in range(10)
            ]
        case _:
            return []


def _configured(processor: str, accounts: list[dict]) -> list[dict]:
    if processor == "inactive_account_html_report":
        return [
            _task("sample", record_type="inactive_account_report", accounts=accounts)
        ]
    if processor == "s3_storage_report":
        return [
            _task(
                "list_storage_lens_usage",
                orgs=[
                    {
                        "org": "sample",
                        "export_date": "2026-01-01",
                        "total_tb": sum(item["storage_tb"] for item in accounts),
                        "accounts": accounts,
                    }
                ],
            )
        ]
    if processor == "sso_permissions_report":
        return [
            _task(
                "list_sso_permission_assignment",
                sso_instance={"owner_account_id": accounts[0]["account_id"]},
                accounts=accounts,
            )
        ]
    return []


def build_run(directory: Path, processor: str, count: int) -> None:
    """Write just the selected workload into a new directory."""
    if processor not in REPORTS or count < 1:
        raise ValueError("Choose a built-in report and a positive account count")
    targets = directory / "targets"
    targets.mkdir(parents=True)
    (directory / "summary.json").write_text(
        '{"state":"completed_success"}', encoding="utf-8"
    )
    entities = []
    accounts = []
    dns: list[dict] = []
    for number in range(count):
        account = f"{number + 1:012d}"
        name = f"sample-{number + 1:05d}"
        tasks = _tasks(processor, account, name, dns)
        if tasks:
            entities.append({"id": account, "name": name, "tasks": tasks})
            continue
        entry: dict = {"account_id": account, "account_name": name}
        if processor == "sso_permissions_report":
            entry["permission_sets"] = [
                {
                    "permission_set": f"set-{index}",
                    "arn": f"arn:aws:sso:::permissionSet/sample/set-{index}",
                    "assigned_to_users": ["user-1", "user-2"],
                    "assigned_to_groups": ["group-a"],
                }
                for index in range(40)
            ]
        elif processor == "s3_storage_report":
            entry.update(storage_tb=number + 1, storage_bytes=(number + 1) * 2**40)
        else:
            entry.update(
                status="ACTIVE",
                final_score=80,
                scores={"activity_score": 50},
                signals={"resources": {"resource_count": 12}},
            )
        accounts.append(entry)
    with (targets / "sample.json").open("x", encoding="utf-8") as output:
        json.dump(
            {
                "target": "sample",
                "entities": entities,
                "tasks": _configured(processor, accounts),
            },
            output,
        )
    if dns:
        zone = {
            "id": "zone",
            "name": "example",
            "tasks": [
                _task("list_dns_record", records=dns),
                _task(
                    "list_zone_waf_ruleset",
                    rulesets=[
                        {
                            "phase": "http_request_firewall_custom",
                            "enabled_rule_count": 1,
                            "name": "sample",
                        }
                    ],
                ),
            ],
        }
        with (targets / "dns.json").open("x", encoding="utf-8") as output:
            json.dump({"target": "dns", "entities": [zone]}, output)
