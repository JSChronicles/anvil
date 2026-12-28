"""Exercise the public native reporting workflow against local AWS endpoints."""

import json
import subprocess
import sys
from pathlib import Path

from parity_artifacts import compare_log_fragments, compare_runs
import test_aws_workflow
import pytest
import yaml
from botocore.serialize import RpcV2CBORSerializer
from botocore.session import get_session
from test_aws_workflow import ACCOUNT, ROOT, BINARY, AwsResponses, standalone_cli
from anvil.providers.aws.tasks.inactive_account_report import build_report


aws_environment = test_aws_workflow.aws_environment


@pytest.mark.parametrize("unavailable", [False, True])
def test_reports(
    record_property,
    unavailable: bool,
    tmp_path: Path,
    aws_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Collect real SDK responses offline, fan in two regions, then render both reports."""
    tags_model = get_session().get_service_model("resourcegroupstaggingapi")
    tags: dict[str, object] = {
        "ResourceTagMappingList": [
            {
                "ResourceARN": "arn:aws:ec2:us-east-1:123:instance/a",
                "Tags": [{"Key": "Owner", "Value": "App"}],
            }
        ]
    }
    original = AwsResponses.do_POST
    calls = []

    def handle(server: AwsResponses) -> None:
        target = server.headers.get("X-Amz-Target", "").split(".")[-1]
        if (
            target
            in {
                "DescribeOrganization",
                "ListAccounts",
                "ListRoots",
                "ListAccountsForParent",
                "ListOrganizationalUnitsForParent",
            }
            or server.path == "/listRegions"
        ):
            return original(server)
        if not target and server.path == "/":
            return original(server)
        body = server.rfile.read(int(server.headers.get("Content-Length", "0")))
        path = {
            "StartQueryExecution": "/query-executions",
            "GetQueryExecution": "/query-executions/query",
            "GetQueryResults": "/query-executions/query/results",
        }.get(target, server.path)
        calls.append(path if path != server.path else target or path)
        if server.headers.get("smithy-protocol") == "rpc-v2-cbor":
            assert server.path.endswith("/GetResources")
            wire = bytearray()
            RpcV2CBORSerializer()._serialize_data_item(
                wire, tags, tags_model.operation_model("GetResources").output_shape
            )
            server.send_response(200)
            server.send_header("Content-Type", "application/cbor")
            server.send_header("smithy-protocol", "rpc-v2-cbor")
            server.send_header("Content-Length", str(len(wire)))
            server.end_headers()
            server.wfile.write(wire)
            return
        data = json.loads(body or b"{}")
        reply: dict[str, object] = {}
        if target == "DescribeTrails":
            reply = {
                "trailList": [
                    {"Name": "local", "IsMultiRegionTrail": True},
                    {"Name": "skip", "IsOrganizationTrail": True},
                ]
            }
        elif target == "GetCostAndUsage":
            if unavailable:
                server.send_error(403, "cost unavailable")
                return
            key = "events" if data["GroupBy"][0]["Key"] == "USAGE_TYPE" else ACCOUNT
            reply = {
                "ResultsByTime": [
                    {
                        "TimePeriod": {
                            "Start": f"2026-0{month}-01",
                            "End": f"2026-0{month + 1}-01",
                        },
                        "Groups": [
                            {
                                "Keys": [key],
                                "Metrics": {
                                    "UnblendedCost": {"Amount": str(40 - month * 10)}
                                },
                            }
                        ],
                    }
                    for month in (1, 2, 3)
                ]
            }
        elif target == "ListTagsForResource":
            reply = {"Tags": [{"Key": "Owner", "Value": "Platform"}]}
        elif server.path == "/getAlternateContact":
            assert "AccountId" not in data
            reply = {
                "AlternateContact": {
                    "Name": "Operator",
                    "EmailAddress": "ops@example.org",
                }
            }
        elif path == "/query-executions":
            assert ACCOUNT in data["QueryString"]
            reply = {"QueryExecutionId": "query"}
        elif path == "/query-executions/query":
            reply = {
                "QueryExecution": {
                    "Status": {"State": "FAILED" if unavailable else "SUCCEEDED"}
                }
            }
        elif path.startswith("/query-executions/query/"):
            rows = []
            if calls.count("/query-executions") == 3:
                rows = [
                    [
                        "recipientaccountid",
                        "last_event_time",
                        "event_count",
                        "role_arn",
                        "user_agent",
                    ],
                    [
                        ACCOUNT,
                        "2025-01-01 00:00:00",
                        "2",
                        "arn:aws:iam::123:role/SecurityAudit",
                        "botocore",
                    ],
                    [
                        ACCOUNT,
                        "2025-01-02 00:00:00",
                        "3",
                        "arn:aws:iam::123:role/Operations",
                        "console",
                    ],
                ]
            reply = {
                "ResultSet": {
                    "Rows": [
                        {"Data": [{"VarCharValue": cell} for cell in row]}
                        for row in rows
                    ]
                }
            }
        elif target == "GetResources":
            reply = tags
        server.respond_json(reply)

    monkeypatch.setattr(AwsResponses, "do_POST", handle)
    monkeypatch.setattr(AwsResponses, "do_GET", handle, raising=False)
    config = tmp_path / "report.yaml"
    data = yaml.safe_load(
        (ROOT / "examples/38-aws-inactive-account-report.yaml").read_bytes()
    )
    target = data["targets"][0]
    target["provider"]["options"] = {"profile": "fixture"}
    target["regions"] = ["us-east-1", "us-west-2"]
    target["tasks"].append({"name": "list_non_org_cloudtrail"})
    target["post_run"] = [
        {"processor": "inactive_account_html_report"},
        {"processor": "non_org_cloudtrail_html_report"},
    ]
    config.write_text(json.dumps(data), encoding="utf-8")
    result = standalone_cli(
        config, aws_environment, "run", "--config-file", config.name
    )
    assert result.returncode == 0, (result.stderr, calls)
    (run,) = (tmp_path / "results/report").iterdir()
    payload = json.loads((run / "targets/inactive-account-review.json").read_bytes())
    tasks = {row["task_name"]: row["result"] for row in payload["tasks"]}
    assert len(tasks) == len(payload["tasks"]) == 4
    assert all(task["task_engine"] == "rust" for task in payload["tasks"])
    context = tasks["inactive_account_context"]["accounts"]
    assert context[0]["ownership_tags"] == {"Owner": "Platform"}
    assert context[0]["operations_contact"]["name"] == "Operator"
    costs = tasks["inactive_account_cost_signal"]["signals_by_account"]
    assert costs[ACCOUNT]["cost_score"] == (50 if unavailable else 85)
    activity = tasks["inactive_account_cloudtrail_signal"]["signals_by_account"]
    if unavailable:
        assert activity[ACCOUNT]["activity_score"] == 50
        assert activity[ACCOUNT]["warnings"] and costs[ACCOUNT]["warnings"]
    else:
        assert activity[ACCOUNT]["activity_score"] == 100
        assert activity[ACCOUNT]["ignored_assume_role_count_90d"] == 2
        assert activity[ACCOUNT]["counted_assume_role_count_90d"] == 3
        assert activity[ACCOUNT]["ignored_activity_reasons"] == [
            "SecurityAudit",
            "botocore",
        ]
    regional = []
    for task in payload["entities"][0]["tasks"]:
        row = task["result"]
        if task["task_name"] == "list_non_org_cloudtrail":
            assert row["trail_count"] == 1
            assert row["region_monthly_cost_usd"] == (None if unavailable else 60.0)
            assert bool(row["cost_error"]) == unavailable
        else:
            regional.append(row)
    assert len(regional) == 2
    for row in regional:
        assert row["resource_count_complete"], row["warnings"]
        assert row["resource_count"] == 1
        assert row["resource_score"] == 85
    assert tasks["inactive_account_report"] == build_report(
        accounts=context, costs=costs, activity=activity, regional_resources=regional
    )
    assert len(list((run / "reports").glob("*.html"))) == 2
    if not unavailable:
        calls.clear()
        comparison = tmp_path / "comparison.yaml"
        comparison.write_bytes(config.read_bytes())
        python = test_aws_workflow.run_anvil_cli(
            comparison, aws_environment, engine="python"
        )
        assert python.returncode == 0, python.stderr
        compare_log_fragments(
            result.stderr,
            python.stderr,
            "Collected inactive-account context",
            "Built inactive-account report",
        )
        compare_runs(
            run, next((tmp_path / "results/comparison").iterdir()), record_property
        )


def test_native_retry(tmp_path: Path, aws_environment: dict[str, str]) -> None:
    """Run the migrated IAM inventory and retry the failed Rust task alone."""
    config = tmp_path / "retry.yaml"
    target = {
        "name": "hybrid",
        "provider": {
            "name": "aws",
            "mode": "organization",
            "options": {"profile": "fixture"},
        },
        "regions": ["us-east-1"],
        "tasks": [{"name": "list_iam_user"}, {"name": "noop_fail"}],
    }
    config.write_text(
        json.dumps({"schema_version": 2, "targets": [target]}), encoding="utf-8"
    )
    env = {
        **aws_environment,
        "ANVIL_PYTHON": str(tmp_path / "missing-python"),
        "PYTHONPATH": str(ROOT / "src"),
    }
    cli = BINARY.with_name("anvil" + BINARY.suffix)
    result = subprocess.run(
        [cli, "run", "--config-file", config.name],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert result.returncode == 1, result.stderr
    (run,) = (tmp_path / "results/retry").iterdir()
    payload = json.loads((run / "targets/hybrid.json").read_bytes())
    assert payload["provider_engine"] == "rust"
    assert [task["task_engine"] for task in payload["entities"][0]["tasks"]] == [
        "rust",
        "rust",
    ]
    summary = json.loads((run / "summary.json").read_bytes())
    assert summary["targets"][0]["task_engines"] == ["rust"]
    assert [task["status"] for task in payload["entities"][0]["tasks"]] == [
        "success",
        "error",
    ]
    retry = standalone_cli(
        config,
        aws_environment,
        "results",
        "--rerun",
        "--results-file",
        str(run / "results.jsonl"),
    )
    assert retry.returncode == 1
    (rerun,) = set(run.parent.iterdir()) - {run}
    payload = json.loads((rerun / "targets/hybrid.json").read_bytes())
    assert [task["task_name"] for task in payload["entities"][0]["tasks"]] == [
        "noop_fail"
    ]


def test_python_provider_with_native_target(
    tmp_path: Path, aws_environment: dict[str, str]
) -> None:
    """A Python-only Cloudflare task shares a Rust run with an independent AWS target."""
    import os

    config = tmp_path / "providers.yaml"
    config.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "max_parallel_targets": 2,
                "targets": [
                    {
                        "name": "aws",
                        "provider": {
                            "name": "aws",
                            "mode": "organization",
                            "options": {"profile": "fixture"},
                        },
                        "regions": ["us-east-1"],
                        "tasks": [{"name": "count_vpc"}],
                    },
                    {
                        "name": "cf",
                        "provider": {
                            "name": "cloudflare",
                            "mode": "accounts",
                            "options": {"api_token_env": "CF_TEST_TOKEN"},
                        },
                        "include": ["a" * 32],
                        "tasks": [{"name": "custom_fail"}],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    package = tmp_path / "cf_tasks"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "custom_fail.py").write_text(
        "from anvil.providers.tasks.noop_fail import run as run\n", encoding="utf-8"
    )
    plugin = tmp_path / "cf_tasks-1.dist-info"
    plugin.mkdir()
    (plugin / "METADATA").write_text("Name: cf-tasks\nVersion: 1\n", encoding="utf-8")
    (plugin / "entry_points.txt").write_text(
        "[anvil.providers.cloudflare.tasks]\nfixture = cf_tasks\n", encoding="utf-8"
    )
    (tmp_path / "sitecustomize.py").write_text(
        "from anvil.providers.cloudflare.session import CloudflareSessionFactory as Factory\n"
        "from types import SimpleNamespace\n"
        "Factory.validate_client = lambda *args, **kwargs: None\n"
        "Factory.create_session = lambda *args, **kwargs: SimpleNamespace(client=None)\n"
        "Factory.close_session = lambda *args, **kwargs: None\n",
        encoding="utf-8",
    )
    env = {
        **aws_environment,
        "CF_TEST_TOKEN": "fixture",
        "ANVIL_PYTHON": sys.executable,
        "PYTHONPATH": os.pathsep.join([str(tmp_path), str(ROOT / "src")]),
    }
    cli = BINARY.with_name("anvil" + BINARY.suffix)

    def invoke(*args: str) -> Path:
        parent = tmp_path / "results/providers"
        before = set(parent.glob("*"))
        result = subprocess.run(
            [cli, *args],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=40,
        )
        created = set(parent.glob("*")) - before
        assert result.returncode == 1 and len(created) == 1, result.stderr
        return created.pop()

    first = invoke("run", "--config-file", config.name)
    assert json.loads((first / "summary.json").read_bytes())["engine"] == "rust"
    assert (first / "targets/aws.json").exists()
    second = invoke(
        "results", "--rerun", "--results-file", str(first / "results.jsonl")
    )
    assert not (second / "targets/aws.json").exists()
    cf = json.loads((second / "targets/cf.json").read_bytes())
    assert cf["provider_engine"] == "python"
    assert cf["entities"][0]["tasks"][0]["task_engine"] == "python"
    assert cf["entities"][0]["tasks"][0]["status"] == "error", cf
