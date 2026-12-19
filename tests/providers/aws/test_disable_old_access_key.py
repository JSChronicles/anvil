"""Cover access-key cleanup without an inventory dependency."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, call

import pytest

from anvil.actions import ActionRecorder
from anvil.providers.aws.tasks import disable_old_access_key


@pytest.fixture
def iam() -> Mock:
    """Provide two pages of users and keys with mixed ages and statuses."""
    now = datetime.now(UTC)
    list_users = Mock()
    list_users.paginate.return_value = [
        {"Users": [{"UserName": "service-user"}]},
        {"Users": [{"UserName": "another-user"}]},
    ]
    list_keys = Mock()
    keys_by_user = {
        "service-user": [
            {
                "AccessKeyId": "at-default-cutoff",
                "Status": "Active",
                "CreateDate": now - timedelta(days=120, minutes=1),
            },
            {
                "AccessKeyId": "inactive-key",
                "Status": "Inactive",
                "CreateDate": now - timedelta(days=130),
            },
        ],
        "another-user": [
            {
                "AccessKeyId": "recent-key",
                "Status": "Active",
                "CreateDate": now - timedelta(days=100),
            }
        ],
    }
    list_keys.paginate.side_effect = lambda **kwargs: [
        {"AccessKeyMetadata": keys_by_user[kwargs["UserName"]]}
    ]
    client = Mock()
    client.get_paginator.side_effect = {
        "list_users": list_users,
        "list_access_keys": list_keys,
    }.__getitem__
    return client


def _run(iam: Mock, *, metadata: dict[str, object], dry_run: bool) -> dict[str, object]:
    """Invoke the Anvil task without upstream task data."""
    return disable_old_access_key.run(
        provider="aws",
        execution_target_id="111122223333",
        execution_target_name="example-account",
        execution_target_type="account",
        region="us-east-1",
        session=Mock(client=Mock(return_value=iam)),
        dry_run=dry_run,
        metadata=metadata,
        dependency_data={},
        actions=ActionRecorder([]),
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_discovers_users_and_uses_default_age(iam: Mock, dry_run: bool) -> None:
    result = _run(iam, metadata={}, dry_run=dry_run)

    assert result["min_age_days"] == 120
    assert [key["access_key_id"] for key in result["keys"]] == ["at-default-cutoff"]
    iam.delete_access_key.assert_not_called()
    if dry_run:
        iam.update_access_key.assert_not_called()
    else:
        iam.update_access_key.assert_called_once_with(
            UserName="service-user", AccessKeyId="at-default-cutoff", Status="Inactive"
        )


def test_delete_uses_custom_age_and_includes_inactive_keys(iam: Mock) -> None:
    result = _run(iam, metadata={"delete": True, "min_age_days": 90}, dry_run=False)

    assert result["operation"] == "delete"
    iam.update_access_key.assert_not_called()
    iam.delete_access_key.assert_has_calls(
        [
            call(UserName="another-user", AccessKeyId="recent-key"),
            call(UserName="service-user", AccessKeyId="at-default-cutoff"),
            call(UserName="service-user", AccessKeyId="inactive-key"),
        ]
    )
    assert iam.delete_access_key.call_count == 3


@pytest.mark.parametrize("include_existing_user", [True, False])
def test_reports_missing_users_and_limits_cleanup(
    iam: Mock, include_existing_user: bool
) -> None:
    users = ["missing-user"]
    if include_existing_user:
        users.append("service-user")

    result = _run(iam, metadata={"users": users, "min_age_days": 90}, dry_run=False)

    assert result["missing_users"] == ["missing-user"]
    mutations = (
        [
            call(
                UserName="service-user",
                AccessKeyId="at-default-cutoff",
                Status="Inactive",
            )
        ]
        if include_existing_user
        else []
    )
    assert iam.update_access_key.call_args_list == mutations
    iam.delete_access_key.assert_not_called()


@pytest.mark.parametrize("metadata", [{"delete": "true"}, {"users": []}])
def test_invalid_metadata_fails_before_discovery(
    iam: Mock, metadata: dict[str, object]
) -> None:
    with pytest.raises(RuntimeError):
        _run(iam, metadata=metadata, dry_run=False)

    iam.get_paginator.assert_not_called()
