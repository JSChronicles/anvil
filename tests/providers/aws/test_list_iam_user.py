"""Verify IAM user activity and credential findings from inventory to report."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from anvil.actions import ActionRecorder
from anvil.processor_loader import ProcessorRunContext
from anvil.processors import iam_users_report
from anvil.providers.aws.tasks import list_iam_user


@pytest.fixture
def iam() -> Mock:
    """Provide IAM users with different password and access-key histories."""
    from botocore.exceptions import ClientError

    now = datetime.now(UTC)

    def user(name: str, age: int, password_age: int | None = None) -> dict[str, object]:
        record = {
            "UserName": name,
            "Arn": f"arn:aws:iam::111122223333:user/{name}",
            "CreateDate": now - timedelta(days=age, minutes=1),
        }
        if password_age is not None:
            record["PasswordLastUsed"] = now - timedelta(days=password_age, minutes=1)
        return record

    list_users = Mock()
    list_users.paginate.return_value = [
        {"Users": [user("recent-password", 150, 3), user("recent-key", 150, 95)]},
        {
            "Users": [
                user("stale", 150, 60),
                user("older-unused", 65),
                user("new-unused", 25),
            ]
        },
    ]
    list_access_keys = Mock()
    key_usage = {
        "older-key": {"LastUsedDate": now - timedelta(days=125)},
        "recent-key-key": {"LastUsedDate": now - timedelta(days=12)},
        "unused-active-key": {"LastUsedDate": now - timedelta(days=60)},
        "stale-key": {"LastUsedDate": now - timedelta(days=79)},
    }
    client = Mock()
    client.get_paginator.side_effect = {
        "list_users": list_users,
        "list_user_tags": Mock(paginate=Mock(return_value=[{"Tags": []}])),
        "list_access_keys": list_access_keys,
    }.__getitem__

    def access_key_usage(**kwargs: str) -> dict[str, object]:
        if kwargs["AccessKeyId"] == "older-unused-key":
            return {"AccessKeyLastUsed": None}
        return {"AccessKeyLastUsed": key_usage.get(kwargs["AccessKeyId"], {})}

    def access_key_pages(**kwargs: str) -> list[dict[str, object]]:
        name = kwargs["UserName"]
        created = now - timedelta(days=20)
        if name == "recent-password":
            return [
                {
                    "AccessKeyMetadata": [
                        {
                            "AccessKeyId": "unused-active-key",
                            "Status": "Active",
                            "CreateDate": now - timedelta(days=70),
                        },
                        {
                            "AccessKeyId": "new-active-key",
                            "Status": "Active",
                            "CreateDate": created,
                        },
                    ]
                }
            ]
        if name == "new-unused":
            return [{"AccessKeyMetadata": []}]
        if name == "older-unused":
            return [
                {
                    "AccessKeyMetadata": [
                        {
                            "AccessKeyId": "older-unused-key",
                            "Status": "Inactive",
                            "CreateDate": created,
                        }
                    ]
                }
            ]
        return [
            {
                "AccessKeyMetadata": [
                    {
                        "AccessKeyId": "older-key",
                        "Status": "Inactive",
                        "CreateDate": created,
                    }
                ]
            },
            {
                "AccessKeyMetadata": [
                    {
                        "AccessKeyId": f"{name}-key",
                        "Status": "Active" if name == "recent-key" else "Inactive",
                        "CreateDate": created,
                    }
                ]
            },
        ]

    def login_profile(**kwargs: str) -> dict[str, object]:
        name = kwargs["UserName"]
        if name in {"recent-password", "recent-key", "stale"}:
            return {
                "LoginProfile": {
                    "UserName": name,
                    "CreateDate": now - timedelta(days=100),
                }
            }
        raise ClientError(
            {"Error": {"Code": "NoSuchEntity", "Message": "No login profile"}},
            "GetLoginProfile",
        )

    list_access_keys.paginate.side_effect = access_key_pages
    client.get_access_key_last_used.side_effect = access_key_usage
    client.get_login_profile.side_effect = login_profile
    return client


def _run(iam: Mock, metadata: dict[str, object]) -> dict[str, object]:
    """Run the read-only task through its public entry point."""
    return list_iam_user.run(
        provider="aws",
        execution_target_id="111122223333",
        execution_target_name="example-account",
        execution_target_type="account",
        region="us-east-1",
        session=Mock(client=Mock(return_value=iam)),
        dry_run=False,
        metadata=metadata,
        dependency_data={},
        actions=ActionRecorder([]),
    )


def test_default_window_uses_most_recent_activity_or_creation_date(iam: Mock) -> None:
    result = _run(iam, {})

    assert result["inactive_days"] == 60
    assert result["user_count"] == 5
    by_name = {user["user_name"]: user for user in result["users"]}
    assert {name for name, user in by_name.items() if user["inactive"]} == {
        "stale",
        "older-unused",
    }
    assert by_name["stale"]["inactive_days"] == 60
    assert by_name["stale"]["last_used_at"] == by_name["stale"]["password_last_used"]
    assert by_name["stale"]["console_access"] is True
    assert all(key["status"] == "Inactive" for key in by_name["stale"]["access_keys"])
    assert by_name["older-unused"]["inactive_days"] == 65
    assert by_name["older-unused"]["last_used_at"] is None
    assert (
        iam.get_access_key_last_used.call_args_list.count(
            call(AccessKeyId="recent-key-key")
        )
        == 1
    )


def test_uses_configured_window(iam: Mock) -> None:
    result = _run(iam, {"inactive_days": 62})

    assert result["inactive_days"] == 62
    assert [user["user_name"] for user in result["users"] if user["inactive"]] == [
        "older-unused"
    ]
    rows = iam_users_report.build_rows(
        [{"org": "audit", "account": "Current", "account_id": "1", "result": result}],
        old_days=75,
    )
    assert not any(row["f_unused_active_key"] for row in rows)
    assert [row["user"] for row in rows if row["f_unused_console_password"]] == [
        "recent-key"
    ]


def test_unused_password_window_starts_with_current_login_profile(iam: Mock) -> None:
    """Apply creation age to passwords with no use since the profile was created."""
    now = datetime.now(UTC)
    profile_ages = {"stale": 10, "older-unused": 60, "new-unused": 20}

    def login_profile(**request: str) -> dict[str, object]:
        """Return the creation date of each current login profile."""
        created = now - timedelta(days=profile_ages[request["UserName"]])
        return {"LoginProfile": {"CreateDate": created}}

    iam.get_login_profile.side_effect = login_profile
    result = _run(iam, {"users": list(profile_ages)})
    rows = iam_users_report.build_rows(
        [{"org": "audit", "account": "Current", "account_id": "1", "result": result}],
        old_days=75,
    )
    by_name = {row["user"]: row for row in rows}
    assert by_name["stale"]["password_inactive_days"] == 10
    assert by_name["stale"]["f_unused_console_password"] is False
    assert by_name["older-unused"]["password_inactive_days"] == 60
    assert by_name["older-unused"]["f_unused_console_password"] is True
    assert by_name["new-unused"]["password_inactive_days"] == 20
    assert by_name["new-unused"]["f_unused_console_password"] is False


def test_reports_no_console_or_active_key_independent_of_inactivity(iam: Mock) -> None:
    result = _run(iam, {"inactive_days": 90})

    assert not any(user["inactive"] for user in result["users"])
    assert {
        user["user_name"]
        for user in result["users"]
        if user["no_console_or_active_keys"]
    } == {"older-unused", "new-unused"}


def test_login_profile_permission_error_is_not_reported_as_no_console(
    iam: Mock,
) -> None:
    from botocore.exceptions import ClientError

    iam.get_login_profile.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "Test failure"}},
        "GetLoginProfile",
    )
    with pytest.raises(ClientError, match="AccessDenied"):
        _run(iam, {})


def test_rejects_invalid_window_before_accessing_iam(iam: Mock) -> None:
    with pytest.raises(RuntimeError, match="metadata.inactive_days"):
        _run(iam, {"inactive_days": False})

    iam.get_paginator.assert_not_called()


def test_report_labels_activity_and_credential_status_for_current_and_older_runs(
    iam: Mock, tmp_path: Path
) -> None:
    result = _run(iam, {})
    legacy_user = {"user_name": "legacy", "console_access": False, "access_keys": []}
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
                        "name": "Current inventory",
                        "tasks": [
                            {
                                "task_name": "list_iam_user",
                                "status": "success",
                                "result": result,
                            }
                        ],
                    },
                    {
                        "id": "444455556666",
                        "name": "Earlier inventory",
                        "tasks": [
                            {
                                "task_name": "list_iam_user",
                                "status": "success",
                                "result": {"users": [legacy_user]},
                            }
                        ],
                    },
                ],
            },
        ),
    )

    output = iam_users_report.run(context=context, output=None, metadata={})

    report = Path(output["report"])
    payload = json.loads(report.with_suffix(".json").read_text(encoding="utf-8"))
    rows = {row["user"]: row for row in payload["rows"]}
    assert rows["stale"]["activity"] == "Inactive"
    assert rows["stale"]["inactive_days"] == 60
    assert rows["new-unused"]["activity"] == "Below threshold"
    assert rows["new-unused"]["f_no_console_or_active_keys"] is True
    assert rows["legacy"]["activity"] == "Not evaluated"
    assert rows["legacy"]["f_no_console_or_active_keys"] is True
    assert rows["legacy"]["unused_active_keys"] is None
    assert rows["legacy"]["password_inactive_days"] is None
    assert rows["recent-password"]["f_inactive"] is False
    assert rows["recent-password"]["unused_active_keys"] == 1
    assert rows["recent-password"]["unused_active_key_ids"] == ["unused-active-key"]
    assert "unused for 60d" in rows["recent-password"]["keys"]
    assert rows["recent-password"]["f_old"] is False
    assert rows["recent-password"]["flagged"] is True
    assert rows["recent-key"]["f_inactive"] is False
    assert rows["recent-key"]["f_unused_console_password"] is True
    assert rows["recent-key"]["password_inactive_days"] == 95
    assert rows["recent-key"]["flagged"] is True
    assert rows["stale"]["unused_active_keys"] == 0
    assert output["summary"]["unused_active_keys"] == 1
    assert output["summary"]["unused_console_passwords"] == 2
    assert output["summary"]["inactive_users"] == 2
    assert output["summary"]["users_without_console_or_active_keys"] == 3
    page = report.read_text(encoding="utf-8")
    assert '"key":"f_inactive"' in page
    assert '"key":"f_no_console_or_active_keys"' in page
    assert '"key":"f_unused_active_key"' in page
    assert '"key":"f_unused_console_password"' in page
