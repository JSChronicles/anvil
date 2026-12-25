import sys
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


class DummySTSClient:
    def __init__(self) -> None:
        self.closed = False

    def get_caller_identity(self):
        return {"Account": "123456789012"}

    def close(self) -> None:
        self.closed = True


class DummySession:
    def __init__(self, client: DummySTSClient) -> None:
        self._client = client

    def client(self, service_name):
        assert service_name == "sts"
        return self._client


@pytest.fixture
def patch_boto3_success(monkeypatch):
    import boto3

    client = DummySTSClient()
    monkeypatch.setattr(boto3, "Session", lambda *args, **kwargs: DummySession(client))
    return client


@pytest.fixture
def patch_boto3_failure(monkeypatch):
    import boto3
    from botocore.exceptions import NoCredentialsError

    class FailingSession:
        def __init__(self, *args, **kwargs):
            raise NoCredentialsError()

    monkeypatch.setattr(boto3, "Session", FailingSession)
