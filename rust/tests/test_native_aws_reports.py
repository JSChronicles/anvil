"""Compare both specialized Rust viewers to their Python equivalents offline."""

import json
import os
from datetime import datetime, UTC
from pathlib import Path

import pytest
from test_aws_workflow import standalone_cli
from test_native_html import parts

from anvil.processor_loader import load_completed_run_context
from anvil.processors import (
    inactive_account_html_report,
    non_org_cloudtrail_html_report,
)

REPORTS = {
    "inactive_account_html_report": inactive_account_html_report,
    "non_org_cloudtrail_html_report": non_org_cloudtrail_html_report,
}
UNSAFE = "</script><script>test</script>&✓\u2028\u2029"


def target(name: str, empty: bool, neutral: bool) -> dict[str, object]:
    """Supply both target and entity results from a synthetic organization."""
    account = {
        "account_id": name,
        "account_name": "Development",
        "status": "ACTIVE",
        "final_score": 83,
        "scores": {
            "activity_score": 50.0,
            "iam_usage_score": 50 if neutral else 22,
            "resource_score": True,
        },
        "signals": {
            "cost": {"avg_monthly_cost_3m": 45.2, "cost_trend": "flat"},
            "resources": {"resource_count": 12},
        },
        "ownership_context": {
            "account_tags": {"Environment": "dev"},
            "account_ownership_tags": {"Owner": "Engineering"},
            "resource_ownership": {"owner_counts": {"Zoe": 1, "Ada": 2}},
            "operations_contact": {"name": "Operations", "email": "ops@example.org"},
        },
        "recommendation": UNSAFE,
        "warnings": [UNSAFE, 2, None, True],
    }
    accounts = (
        []
        if empty
        else [
            account,
            {**account, "final_score": 75.5},
            {**account, "status": "LIKELY_INACTIVE", "final_score": False},
            None,
        ]
    )
    trails = (
        []
        if empty
        else [
            {
                "trail_name": UNSAFE,
                "trail_arn": "demo",
                "home_region": "us-west-2",
                "is_multi_region": True,
                "estimated_monthly_cost_usd": 2.675,
            },
            {"trail_name": "Audit", "estimated_monthly_cost_usd": False},
            None,
        ]
    )
    task = {
        "task_name": "list_non_org_cloudtrail",
        "region": "us-east-1",
        "status": "success",
        "result": {
            "trails": trails,
            "cost_month": "2026-07",
            "cost_error": "Estimate unavailable",
        },
    }
    return {
        "target": name,
        "generated_at": name + "-timestamp",
        "tasks": [
            {"result": {"record_type": "inactive_account_report", "accounts": accounts}}
        ],
        "entities": [
            {
                "id": name,
                "name": "Development",
                "tasks": [task, {**task, "status": "error"}, {**task, "result": None}],
            }
        ],
    }


@pytest.mark.parametrize("processor", REPORTS)
@pytest.mark.parametrize(
    "empty,neutral", [(True, False), (False, True), (False, False)]
)
def test_saved_report(
    tmp_path: Path, processor: str, empty: bool, neutral: bool
) -> None:
    """Compare every field except the clock, plus the full HTML shell."""
    directory = tmp_path / "run"
    targets = directory / "targets"
    targets.mkdir(parents=True)
    (directory / "summary.json").write_text("{}", encoding="utf-8")
    for name in ("alpha", "beta"):
        (targets / f"{name}.json").write_text(
            json.dumps(target(name, empty, neutral)), encoding="utf-8"
        )
    expected = tmp_path / "expected.html"
    module = REPORTS[processor]
    module.run(
        context=load_completed_run_context(results_dir=directory),
        output=str(expected),
        metadata={},
    )
    result = standalone_cli(
        expected,
        dict(os.environ),
        "results",
        "--results-dir",
        str(directory),
        "--processor",
        processor,
    )
    assert result.returncode == 0, result.stderr
    actual = directory / "reports" / module.DEFAULT_OUTPUT
    assert UNSAFE not in actual.read_text(encoding="utf-8")
    expected_shell, reference = parts(expected)
    actual_shell, native = parts(actual)
    assert expected_shell == actual_shell
    for data in (reference, native):
        assert isinstance(data, dict)
        assert datetime.fromisoformat(data.pop("rendered_at")).tzinfo == UTC
    assert native == reference


@pytest.mark.parametrize("processor", REPORTS)
def test_missing_input(tmp_path: Path, processor: str) -> None:
    """An unrelated task must not produce a misleading empty report."""
    (tmp_path / "targets").mkdir()
    (tmp_path / "targets/test.json").write_text('{"target":"test"}', encoding="utf-8")
    summary = tmp_path / "summary.json"
    summary.write_text("{}", encoding="utf-8")
    result = standalone_cli(
        summary,
        dict(os.environ),
        "results",
        "--results-dir",
        str(tmp_path),
        "--processor",
        processor,
    )
    assert result.returncode != 0
    assert f"{processor} requires" in result.stderr
    assert not list((tmp_path / "reports").glob("*.html"))
