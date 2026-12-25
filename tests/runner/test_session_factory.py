from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import pytest
from botocore.config import Config
from botocore.exceptions import ClientError

from anvil.providers.aws import session as session_module
from anvil.providers.aws.config import DEFAULT_ROLE_SESSION_NAME
from anvil.providers.aws.session import AssumedRoleCredentials, SessionFactory


class FakeBotoSession:
    created = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        FakeBotoSession.created.append(self)


class FakeSTSClient:
    def __init__(self, *, response=None, error=None, close_error=None) -> None:
        self.response = response
        self.error = error
        self.close_error = close_error
        self.calls = []
        self.closed = False

    def assume_role(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.response

    def close(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


class FakeSession:
    def __init__(self, *, sts_client: FakeSTSClient) -> None:
        self.sts_client = sts_client
        self.client_calls = []

    def client(self, service_name, **kwargs):
        self.client_calls.append((service_name, kwargs))
        assert service_name == "sts"
        return self.sts_client


class FakeClientSession:
    def __init__(self) -> None:
        self.region_name = "us-east-1"
        self.profile_name = "profile-a"
        self.client_calls = []

    def client(self, service_name, *args, **kwargs):
        self.client_calls.append((service_name, args, kwargs))
        return object()


class ClosableClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.closed = False
        self.fail = fail

    def close(self) -> None:
        self.closed = True
        if self.fail:
            raise RuntimeError("client close failed")


class ClosableClientSession(FakeClientSession):
    def __init__(self, clients: list[ClosableClient]) -> None:
        super().__init__()
        self.clients = iter(clients)

    def client(self, service_name, *args, **kwargs):
        self.client_calls.append((service_name, args, kwargs))
        return next(self.clients)


def test_create_base_session_omits_none_profile(monkeypatch):
    FakeBotoSession.created = []
    monkeypatch.setattr(session_module.boto3, "Session", FakeBotoSession)

    session = SessionFactory().create_base_session(
        profile_name=None, region_name="us-east-1"
    )

    assert session.kwargs == {"region_name": "us-east-1"}


def test_create_base_session_passes_profile_name(monkeypatch):
    FakeBotoSession.created = []
    monkeypatch.setattr(session_module.boto3, "Session", FakeBotoSession)

    session = SessionFactory().create_base_session(
        profile_name="profile-a", region_name="us-east-1"
    )

    assert session.kwargs == {"profile_name": "profile-a", "region_name": "us-east-1"}


def test_get_worker_session_caches_by_profile_and_region(monkeypatch):
    FakeBotoSession.created = []
    monkeypatch.setattr(session_module.boto3, "Session", FakeBotoSession)

    factory = SessionFactory()

    first = factory.get_worker_session(
        profile_name="profile-a", region_name="us-east-1"
    )
    second = factory.get_worker_session(
        profile_name="profile-a", region_name="us-east-1"
    )
    third = factory.get_worker_session(
        profile_name="profile-a", region_name="us-west-2"
    )

    assert first is second
    assert third is not first
    assert [session.kwargs for session in FakeBotoSession.created] == [
        {"profile_name": "profile-a", "region_name": "us-east-1"},
        {"profile_name": "profile-a", "region_name": "us-west-2"},
    ]


def test_get_worker_session_cache_is_thread_local(monkeypatch):
    FakeBotoSession.created = []
    monkeypatch.setattr(session_module.boto3, "Session", FakeBotoSession)

    factory = SessionFactory()
    barrier = threading.Barrier(3)
    sessions: list[object] = []
    sessions_lock = threading.Lock()

    def get_session_twice() -> None:
        barrier.wait()
        first = factory.get_worker_session(
            profile_name="profile-a", region_name="us-east-1"
        )
        second = factory.get_worker_session(
            profile_name="profile-a", region_name="us-east-1"
        )
        assert first is second
        with sessions_lock:
            sessions.append(first)

    threads = [threading.Thread(target=get_session_twice) for _ in range(2)]
    for thread in threads:
        thread.start()

    barrier.wait()
    for thread in threads:
        thread.join()

    assert len(sessions) == 2
    assert sessions[0] is not sessions[1]
    assert [session.kwargs for session in FakeBotoSession.created] == [
        {"profile_name": "profile-a", "region_name": "us-east-1"},
        {"profile_name": "profile-a", "region_name": "us-east-1"},
    ]


def test_assume_role_credentials_maps_sts_response():
    sts_client = FakeSTSClient(
        response={
            "Credentials": {
                "AccessKeyId": "access",
                "SecretAccessKey": "secret",
                "SessionToken": "token",
                "Expiration": "expiration",
            }
        }
    )
    session = FakeSession(sts_client=sts_client)

    credentials = SessionFactory().assume_role_credentials(
        session=session,
        account_id="123456789012",
        role_name="TestRole",
        role_session_name="test-session",
        external_id="customer-92d53c9d",
    )

    assert credentials == AssumedRoleCredentials(
        access_key_id="access",
        secret_access_key="secret",
        session_token="token",
        expiration="expiration",
    )
    assert sts_client.calls == [
        {
            "RoleArn": "arn:aws:iam::123456789012:role/TestRole",
            "RoleSessionName": "test-session",
            "ExternalId": "customer-92d53c9d",
        }
    ]
    assert sts_client.closed is True


def test_assume_role_credentials_reraises_client_error():
    error = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "AssumeRole"
    )
    sts_client = FakeSTSClient(error=error)
    session = FakeSession(sts_client=sts_client)

    with pytest.raises(ClientError):
        SessionFactory().assume_role_credentials(
            session=session, account_id="123456789012", role_name="TestRole"
        )

    assert sts_client.calls == [
        {
            "RoleArn": "arn:aws:iam::123456789012:role/TestRole",
            "RoleSessionName": DEFAULT_ROLE_SESSION_NAME,
        }
    ]
    assert sts_client.closed is True


def test_assume_role_credentials_preserves_operation_error_when_cleanup_fails():
    operation_error = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "AssumeRole"
    )
    sts_client = FakeSTSClient(
        error=operation_error, close_error=RuntimeError("client close failed")
    )

    with pytest.raises(ClientError) as exc_info:
        SessionFactory().assume_role_credentials(
            session=FakeSession(sts_client=sts_client),
            account_id="123456789012",
            role_name="TestRole",
        )

    assert exc_info.value is operation_error
    assert any("cleanup also failed" in note for note in exc_info.value.__notes__)
    assert sts_client.closed is True


def test_create_session_from_credentials_passes_credentials_to_boto3(monkeypatch):
    FakeBotoSession.created = []
    monkeypatch.setattr(session_module.boto3, "Session", FakeBotoSession)

    credentials = AssumedRoleCredentials(
        access_key_id="access", secret_access_key="secret", session_token="token"
    )

    session = SessionFactory().create_session_from_credentials(
        credentials=credentials, region_name="us-west-2"
    )

    assert session.kwargs == {
        "aws_access_key_id": "access",
        "aws_secret_access_key": "secret",
        "aws_session_token": "token",
        "region_name": "us-west-2",
    }


def signing_identity(client) -> tuple[str, str]:
    url = client.generate_presigned_url("describe_vpcs")
    query = parse_qs(urlsplit(url).query)
    return query["X-Amz-Credential"][0].split("/")[0], query["X-Amz-Security-Token"][0]


def test_assumed_clients_reuse_sdk_setup_without_reusing_account_credentials(
    monkeypatch,
):
    factory = SessionFactory()
    created_builders = []
    create_session = session_module.boto3.Session

    def create_builder(**kwargs):
        created_builders.append((threading.get_ident(), kwargs))
        return create_session(**kwargs)

    monkeypatch.setattr(session_module.boto3, "Session", create_builder)
    first = factory.create_assumed_role_client_session(
        credentials=AssumedRoleCredentials("key-a", "secret-a", "token-a"),
        region_name="us-east-1",
    )
    second = factory.create_assumed_role_client_session(
        credentials=AssumedRoleCredentials("key-b", "secret-b", "token-b"),
        region_name="us-east-1",
    )

    try:
        first_client = first.client("ec2")
        second_client = second.client("ec2")
        assert first.client("ec2") is first_client
        assert signing_identity(second_client) == ("key-b", "token-b")
        assert signing_identity(first_client) == ("key-a", "token-a")
        assert created_builders == [(threading.get_ident(), {})]

        with ThreadPoolExecutor(max_workers=1) as other_worker:
            # A later graph task can miss the same coordinate's client cache
            # on another worker. The new client must use that worker's builder.
            other_client = other_worker.submit(
                first.client, "ec2", config=Config(region_name="us-west-2")
            ).result()
        assert signing_identity(other_client) == ("key-a", "token-a")
        assert other_client.meta.region_name == "us-west-2"
        assert len(created_builders) == 2
        assert created_builders[0][0] != created_builders[1][0]
    finally:
        first.close()
        second.close()


def test_rust_worker_reuses_builder_across_account_runtime_evictions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep one builder while each account signs requests with its own credentials."""
    from anvil import _rust_task_worker as worker
    from anvil.providers.aws.account import Account

    options = worker.AwsSessionOptions(None, "assume_role", "Inventory", None, None)
    create_session = session_module.boto3.Session
    builders = []

    def credentials(account: Account) -> AssumedRoleCredentials:
        return AssumedRoleCredentials(
            account.account_id, "secret", f"token-{account.account_id}"
        )

    def track_session(**kwargs):
        session = create_session(**kwargs)
        if not kwargs:
            builders.append(session)
        return session

    monkeypatch.setattr(Account, "_get_assumed_role_credentials", credentials)
    monkeypatch.setattr(session_module.boto3, "Session", track_session)
    worker._aws_runtime.cache_clear()
    worker._assume_role_factory.cache_clear()
    try:
        # The worker caches eight runtimes. Return to the first after eviction.
        for index in [*range(9), 0]:
            account_id = str(100000000000 + index)
            runtime = worker._aws_runtime(account_id, "us-east-1", options)
            session = runtime.build_session(region="us-west-2")
            try:
                client = session.client("ec2")
                assert signing_identity(client) == (account_id, f"token-{account_id}")
                assert client.meta.region_name == "us-west-2"
            finally:
                session.close()
        assert len(builders) == 1
    finally:
        worker._aws_runtime.cache_clear()
        worker._assume_role_factory.cache_clear()


def test_assumed_session_keeps_plugin_access_scoped_to_member_credentials():
    session = SessionFactory().create_assumed_role_client_session(
        credentials=AssumedRoleCredentials(
            "member-key", "member-secret", "member-token"
        ),
        region_name="us-east-1",
    )
    try:
        assert session.region_name == "us-east-1"
        get_credentials = getattr(session, "get_credentials")
        assert get_credentials().get_frozen_credentials().token == "member-token"
    finally:
        session.close()


def test_assumed_clients_share_one_builder_across_regions(monkeypatch) -> None:
    factory = SessionFactory()
    created_builders = []
    create_session = session_module.boto3.Session

    def create_builder(**kwargs):
        builder = create_session(**kwargs)
        created_builders.append(builder)
        return builder

    monkeypatch.setattr(session_module.boto3, "Session", create_builder)
    credentials = AssumedRoleCredentials("member-key", "member-secret", "member-token")

    for region in ("us-east-1", "us-west-2", "eu-west-1"):
        session = factory.create_assumed_role_client_session(
            credentials=credentials, region_name=region
        )
        try:
            assert session.client("sts").meta.region_name == region
            assert session.client("sts", region_name=None).meta.region_name == region
            config = Config(region_name="ap-southeast-2")
            assert (
                session.client("sts", config=config).meta.region_name
                == "ap-southeast-2"
            )
            explicit_client = session.client(
                "sts", region_name="eu-central-1", config=config
            )
            assert explicit_client.meta.region_name == "eu-central-1"
        finally:
            session.close()

    assert len(created_builders) == 1


def test_assumed_session_preserves_event_hooks_across_workers() -> None:
    factory = SessionFactory()
    session = factory.create_assumed_role_client_session(
        credentials=AssumedRoleCredentials(
            "member-key", "member-secret", "member-token"
        ),
        region_name="us-east-1",
    )
    other_session = factory.create_assumed_role_client_session(
        credentials=AssumedRoleCredentials("other-key", "other-secret", "other-token"),
        region_name="us-east-1",
    )
    hook_calls: list[int] = []

    def record_client_creation(**_kwargs: object) -> None:
        hook_calls.append(threading.get_ident())

    try:
        session.events.register("creating-client-class.sts", record_client_creation)
        with ThreadPoolExecutor(max_workers=1) as worker:
            worker_id = worker.submit(threading.get_ident).result()
            worker.submit(session.client, "sts").result()
            worker.submit(other_session.client, "sts").result()

        assert hook_calls == [worker_id]
    finally:
        session.close()
        other_session.close()


@pytest.mark.parametrize(
    "credentials",
    [("", "secret", "token"), ("key", "", "token"), ("key", "secret", "")],
)
def test_assumed_session_rejects_incomplete_credentials(credentials):
    with pytest.raises(ValueError, match="must include keys and a token"):
        SessionFactory().create_assumed_role_client_session(
            credentials=AssumedRoleCredentials(*credentials), region_name="us-east-1"
        )


def test_cached_client_session_reuses_matching_client_calls():
    raw_session = FakeClientSession()
    session = SessionFactory().create_cached_client_session(session=raw_session)

    first = session.client("ec2")
    second = session.client("ec2")

    assert first is second
    assert raw_session.client_calls == [("ec2", (), {})]
    assert session.region_name == "us-east-1"
    assert session.profile_name == "profile-a"


def test_cached_client_session_separates_services_and_kwargs():
    raw_session = FakeClientSession()
    session = SessionFactory().create_cached_client_session(session=raw_session)

    ec2_default = session.client("ec2")
    ec2_west = session.client("ec2", region_name="us-west-2")
    s3_default = session.client("s3")

    assert ec2_default is not ec2_west
    assert ec2_default is not s3_default
    assert raw_session.client_calls == [
        ("ec2", (), {}),
        ("ec2", (), {"region_name": "us-west-2"}),
        ("s3", (), {}),
    ]


def test_cached_client_session_closes_and_releases_cached_clients():
    ec2_client = ClosableClient()
    s3_client = ClosableClient()
    replacement_client = ClosableClient()
    raw_session = ClosableClientSession([ec2_client, s3_client, replacement_client])
    session = SessionFactory().create_cached_client_session(session=raw_session)
    session.client("ec2")
    session.client("s3")

    session.close()

    assert ec2_client.closed is True
    assert s3_client.closed is True
    replacement = session.client("ec2")
    assert replacement is replacement_client
