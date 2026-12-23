"""Compare standalone audit reports to the Python processors on the same saved data."""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_aws_workflow import standalone_cli
from test_native_html import parts

from anvil.processor_loader import load_completed_run_context
from anvil.processors import (
    iam_roles_report,
    iam_users_report,
    r53_domain_billing_report,
    s3_storage_report,
    sso_permissions_report,
    waf_dashboard,
)

REPORTS = {
    "iam_roles_report": (iam_roles_report, "iam-roles.html"),
    "iam_users_report": (iam_users_report, "iam-users.html"),
    "r53_domain_billing_report": (r53_domain_billing_report, "r53-domain-billing.html"),
    "s3_storage_report": (s3_storage_report, "s3-storage.html"),
    "sso_permissions_report": (sso_permissions_report, "sso-permissions-explorer.html"),
    "waf_dashboard": (waf_dashboard, "waf-dashboard.html"),
}
UNSAFE = '</script><script>"test",\n&✓\u2028\u2029'


def task(name: str, **payload: object) -> dict[str, object]:
    return {
        "task_name": "list_" + name,
        "status": "success",
        "region": "east",
        "result": payload,
    }


def fixture_targets() -> list[dict[str, object]]:
    """Cover both configured and entity tasks, partial failures and cross-target joins."""
    expiry = (datetime.now(UTC) + timedelta(days=6, hours=2)).isoformat()
    inventory = [
        task(
            "iam_role",
            inactive_days=90,
            roles=[
                {"role_name": UNSAFE, "inactive": None, "arn": "example"},
                {"role_name": "Admin", "inactive": True},
                {"role_name": "operator", "inactive": False},
            ],
        ),
        task(
            "iam_user",
            inactive_days=90,
            users=[
                {
                    "user_name": "Alice",
                    "console_access": True,
                    "password_inactive_days": 90,
                    "inactive": True,
                    "tags": [{"key": "org", "value": UNSAFE}],
                    "access_keys": [
                        {
                            "access_key_id": "active",
                            "age_days": 75,
                            "status": "Active",
                            "inactive_days": 90,
                        },
                        {"access_key_id": "other", "age_days": 2, "status": "Inactive"},
                    ],
                },
                {"user_name": "Bob", "console_access": False, "access_keys": []},
                {
                    "user_name": "Carol",
                    "access_keys": [
                        {"status": "Active", "access_key_id": "recent", "age_days": 2}
                    ],
                },
            ],
        ),
        task(
            "route53_domain",
            domains=[
                {"domain_name": "example.org", "expiry": expiry, "cost": 12.125},
                {"domain_name": UNSAFE, "auto_renew": True, "expiry": "invalid"},
                {"domain_name": "old", "expiry": "2020-04-01", "cost": "3.75"},
            ],
        ),
        task(
            "waf_regional_resource",
            resources=[
                {
                    "name": UNSAFE,
                    "service": "ALB",
                    "hostnames": ["ALB.EXAMPLE.", "alb.example"],
                    "errors": ["example,error"],
                },
                {"name": "open", "service": "ALB"},
                {"name": "edge", "service": "ALB", "hostnames": ["edge.example"]},
            ],
            errors=[
                {"service": "ALB", "error": "partial"},
                {"error": "EndpointConnectionError"},
            ],
        ),
        task(
            "waf_cloudfront_resource",
            resources=[
                {
                    "name": "distribution",
                    "service": "CloudFront",
                    "origins": ["alb.example"],
                    "web_acl_arn": "example/webacl/acl/1",
                }
            ],
        ),
        {"task_name": "list_iam_user", "status": "error", "message": "unavailable"},
    ]
    return [
        {
            "target": "aws",
            "entities": [
                {"name": "Dev", "id": "001", "tasks": inventory},
                {"name": "failed", "error": "denied"},
            ],
            "tasks": [
                task(
                    "storage_lens_usage",
                    orgs=[
                        {
                            "org": "one",
                            "total_tb": 3,
                            "accounts": [
                                {
                                    "account_id": "001",
                                    "storage_bytes": 1,
                                    "storage_tb": 1,
                                },
                                {
                                    "account_id": "002",
                                    "storage_bytes": 2,
                                    "storage_tb": 2,
                                },
                            ],
                        },
                        {"org": "zero", "accounts": [{"account_id": "003"}]},
                    ],
                ),
                task(
                    "sso_permission_assignment",
                    sso_instance={"owner_account_id": "001"},
                    accounts=[
                        {
                            "account_id": "001",
                            "account_name": UNSAFE,
                            "permission_sets": [
                                {
                                    "permission_set": "Admin",
                                    "assigned_to_groups": ["ops"],
                                }
                            ],
                        }
                    ],
                    errors=[{"account_name": "omitted", "error": "access"}],
                ),
            ],
        },
        {
            "target": "second",
            "tasks": [
                task(
                    "sso_permission_assignment",
                    sso_instance={"owner_account_id": "001"},
                    accounts=[{"account_id": "002", "account_name": "second"}],
                )
            ],
        },
        {
            "target": "cf",
            "entities": [
                {
                    "id": "acct",
                    "tasks": [
                        task("zone", zones=[{"id": "zone", "plan": {"name": "Pro"}}]),
                        task(
                            "account_waf_ruleset",
                            rulesets=[
                                {
                                    "phase": "http_request_firewall_custom",
                                    "name": "Custom",
                                    "enabled_rule_count": 1,
                                }
                            ],
                        ),
                    ],
                },
                {
                    "id": "zone",
                    "name": "example",
                    "tasks": [
                        task(
                            "dns_record",
                            records=[
                                {
                                    "name": "edge.example",
                                    "type": "CNAME",
                                    "content": "alb.example",
                                    "proxied": True,
                                }
                            ],
                        ),
                        task(
                            "zone_waf_ruleset",
                            rulesets=[
                                {
                                    "phase": "http_request_firewall_managed",
                                    "name": "Managed",
                                    "enabled_rule_count": 0,
                                }
                            ],
                        ),
                    ],
                },
            ],
        },
    ]


def without_clock(value: object) -> object:
    if isinstance(value, dict):
        if "generated_at" in value:
            assert datetime.fromisoformat(value.pop("generated_at")).tzinfo == UTC
        return {key: without_clock(item) for key, item in value.items()}
    if isinstance(value, list):
        return [without_clock(item) for item in value]
    return value


def report_parts(path: Path) -> tuple[str, object]:
    html = path.read_text(encoding="utf-8")
    assert UNSAFE not in html
    if "window.__SSO_DATA__ = " in html:
        head, body = html.split("window.__SSO_DATA__ = ", 1)
        payload, tail = body.split(";</script>", 1)
        return head + tail, without_clock(json.loads(payload))
    shell, data = parts(path)
    return shell, without_clock(data)


@pytest.mark.parametrize("processor", REPORTS)
@pytest.mark.parametrize("empty", [False, True])
def test_audit_report(tmp_path: Path, processor: str, empty: bool) -> None:
    directory = tmp_path / "run"
    targets = directory / "targets"
    targets.mkdir(parents=True)
    summary = directory / "summary.json"
    summary.write_text("{}", encoding="utf-8")
    if not empty:
        for target in fixture_targets():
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
        processor,
    )
    if empty:
        assert result.returncode != 0 and f"{processor} requires" in result.stderr
        assert not list(directory.glob("reports/*"))
        return
    assert result.returncode == 0, result.stderr
    module, filename = REPORTS[processor]
    expected = tmp_path / filename
    module.run(
        context=load_completed_run_context(results_dir=directory),
        output=str(expected),
        metadata={},
    )
    actual = directory / "reports" / filename
    assert report_parts(actual) == report_parts(expected)
    sidecar = (
        "findings.json"
        if processor == "waf_dashboard"
        else expected.with_suffix(".json").name
    )
    assert without_clock(
        json.loads(actual.with_name(sidecar).read_bytes())
    ) == without_clock(json.loads(expected.with_name(sidecar).read_bytes()))
    if processor == "waf_dashboard":
        assert (
            actual.with_name("findings.csv").read_bytes()
            == expected.with_name("findings.csv").read_bytes()
        )


@pytest.mark.parametrize("engine", ["python", "rust"])
def test_repeat_waf_report(tmp_path: Path, engine: str) -> None:
    """An explicit output path keeps all three files together across repeats."""
    targets = tmp_path / "targets"
    targets.mkdir()
    summary = tmp_path / "summary.json"
    summary.write_text("{}", encoding="utf-8")
    (targets / "aws.json").write_text(
        json.dumps(fixture_targets()[0]), encoding="utf-8"
    )
    reports = tmp_path / "reports" / "audit"
    for suffix in ("", "-1"):
        if engine == "python":
            output = waf_dashboard.run(
                context=load_completed_run_context(results_dir=tmp_path),
                output=str(reports / "dashboard.html"),
                metadata={},
            )
            assert output["dashboard"] == str(reports / f"dashboard{suffix}.html")
            assert output["findings_json"] == str(reports / f"findings{suffix}.json")
            assert output["findings_csv"] == str(reports / f"findings{suffix}.csv")
        else:
            result = standalone_cli(
                summary,
                dict(os.environ),
                "results",
                "--results-dir",
                str(tmp_path),
                "--processor",
                "waf_dashboard",
                "--output",
                "audit/dashboard.html",
            )
            assert result.returncode == 0, result.stderr
        assert (reports / f"dashboard{suffix}.html").is_file()
        assert (reports / f"findings{suffix}.csv").is_file()
        assert (reports / f"findings{suffix}.json").is_file()
