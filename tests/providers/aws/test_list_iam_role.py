"""Verify IAM role activity collection and report output."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from anvil.actions import ActionRecorder
from anvil.processor_loader import ProcessorRunContext
from anvil.processors import iam_roles_report
from anvil.providers.aws.tasks import list_iam_role

NOW = datetime(2026, 12, 16, tzinfo=UTC)


@pytest.fixture
def iam(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Provide two role pages and a fixed reference time."""
    monkeypatch.setattr(list_iam_role, "datetime", Mock(now=Mock(return_value=NOW)))
    client = Mock()
    client.get_paginator.return_value.paginate.return_value = [
        {"Roles": [{"RoleName": "stale"}, {"RoleName": "recent"}]},
        {"Roles": [{"RoleName": "unrecorded"}]},
    ]

    def get_role(**request: str) -> dict[str, object]:
        """Return details for the requested IAM role."""
        name = request["RoleName"]
        role: dict[str, object] = {
            "Arn": f"arn:aws:iam::111122223333:role/{name}",
            "Path": "/",
            "CreateDate": NOW - timedelta(days=500),
        }
        if name != "unrecorded":
            days = 60 if name == "stale" else 59
            role["RoleLastUsed"] = {
                "LastUsedDate": NOW - timedelta(days=days),
                "Region": "us-west-2",
            }
        return {"Role": role}

    client.get_role.side_effect = get_role
    return client


def _run(iam: Mock, metadata: dict[str, object]) -> dict[str, object]:
    """Run the role task through its public entry point."""
    return list_iam_role.run(
        provider="aws",
        execution_target_id="111122223333",
        execution_target_name="example-account",
        execution_target_type="account",
        region="us-east-1",
        session=Mock(client=Mock(return_value=iam)),
        dry_run=True,
        metadata=metadata,
        dependency_data={},
        actions=ActionRecorder([]),
    )


def test_default_window_and_report(iam: Mock, tmp_path: Path) -> None:
    """Keep the cutoff inclusive and missing timestamps visible in the report."""
    result = _run(iam, {})
    assert result["inactive_days"] == 60
    assert result["role_count"] == 3
    iam.get_paginator.assert_called_once_with("list_roles")
    assert iam.get_role.call_args_list == [
        call(RoleName="stale"),
        call(RoleName="recent"),
        call(RoleName="unrecorded"),
    ]
    context = ProcessorRunContext(
        run_dir=tmp_path,
        summary_path=tmp_path / "summary.json",
        summary={},
        target_result_paths={},
        target_results=(
            {
                "target": "audit",
                "entities": [
                    {
                        "id": "111122223333",
                        "name": "example-account",
                        "tasks": [
                            {
                                "task_name": "list_iam_role",
                                "status": "success",
                                "result": result,
                            }
                        ],
                    },
                    {
                        "id": "444455556666",
                        "name": "denied-account",
                        "tasks": [
                            {
                                "task_name": "list_iam_role",
                                "status": "failed",
                                "error": "Access denied",
                            }
                        ],
                    },
                ],
            },
        ),
    )
    output = iam_roles_report.run(context=context, output=None, metadata={})
    report = tmp_path / "reports" / "iam-roles.html"
    assert output["report"] == str(report)
    payload = json.loads(report.with_suffix(".json").read_text(encoding="utf-8"))
    rows = {row["role_name"]: row for row in payload["rows"]}
    assert rows["stale"]["activity"] == "Inactive"
    assert rows["stale"]["inactive_days"] == 60
    assert rows["stale"]["last_used_region"] == "us-west-2"
    assert rows["recent"]["activity"] == "Below threshold"
    assert rows["unrecorded"]["activity"] == "No recorded use"
    assert rows["unrecorded"]["last_used_at"] is None
    assert rows["unrecorded"]["inactive_days"] is None
    assert output["summary"] == {
        "roles": 3,
        "inactive_roles": 1,
        "roles_without_recorded_use": 1,
    }
    assert output["collection_error_count"] == 1
    page = report.read_text(encoding="utf-8")
    assert '"key":"f_inactive"' in page
    assert '"key":"f_no_recorded_use"' in page


def test_role_selector_and_custom_threshold(iam: Mock) -> None:
    """Read details only for selected roles and honor the configured cutoff."""
    result = _run(iam, {"roles": ["stale"], "inactive_days": 61})

    iam.get_role.assert_called_once_with(RoleName="stale")
    roles = result["roles"]
    assert isinstance(roles, list)
    assert roles[0]["inactive"] is False


def test_get_role_failure_surfaces_as_collection_failure(iam: Mock) -> None:
    """Propagate IAM errors so a failed lookup cannot look like missing usage."""
    from botocore.exceptions import ClientError

    iam.get_role.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "Denied"}}, "GetRole"
    )
    with pytest.raises(ClientError, match="AccessDenied"):
        _run(iam, {})
