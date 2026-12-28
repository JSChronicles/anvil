"""Run discovered task bodies using offline clients in the Rust test build."""

import json
import logging
import os
import subprocess
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

import pytest
from test_aws_workflow import ROOT
from test_discovery_parity import Identity, native_components, python_components

from anvil.actions import ActionRecorder
from anvil.providers._artifactory_session import ArtifactorySession

if TYPE_CHECKING:
    from pyartifactory import Artifactory

PROJECT = {
    "projectId": "fixture",
    "name": "projects/42",
    "displayName": "Sample",
    "state": "ACTIVE",
}


USERS = [{"id": "fixture-user", "attributes": {"name": "Example"}}]
DASHBOARDS = [{"id": "board", "title": "Example"}]
MONITORS = [{"id": 23, "name": "Sample"}]
GROUPS = [
    {
        "id": "/subscriptions/fixture/resourceGroups/demo",
        "name": "demo",
        "location": "eastus",
    }
]
BUILDS = [{"uri": "/release%20build", "lastStarted": "2025-01-01"}]


def graph_resources(body):
    # Return matching records for the resource types in the actual ARM query.
    return [
        {
            "id": f"/subscriptions/fixture/resources/{i}",
            "name": f"example-{i}",
            "location": "eastus",
            "type": kind,
            "properties": {"privateField": "redact-me"},
            "sku": {"name": "Standard_AzureFrontDoor"},
        }
        for i, kind in enumerate(sorted(body["query"].split("'")[1::2]))
    ]


class Api(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        payload = {
            "/v3/projects/fixture": PROJECT,
            "/api/v2/users": {"data": USERS},
            "/api/v1/dashboard": {"dashboards": DASHBOARDS},
            "/api/v1/monitor": MONITORS,
            "/artifactory/api/repositories": [],
            "/artifactory/api/build": {"builds": BUILDS},
            "/subscriptions/fixture/resourcegroups": {"value": GROUPS},
        }.get(path)
        if path.startswith("/subscriptions/fixture/resources/"):
            payload = {"value": []}
        self.reply(payload)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["subscriptions"] == ["fixture"]
        self.reply({"data": graph_resources(body), "resultTruncated": "false"})

    def reply(self, data):
        payload = json.dumps(data).encode()
        self.send_response(200 if data is not None else 400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture(scope="module")
def native_rows():
    # Use the same workspace/features as CI so Cargo can reuse the unit test binary.
    with ThreadingHTTPServer(("127.0.0.1", 0), Api) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            run = subprocess.run(
                [
                    "cargo",
                    "test",
                    "--release",
                    "--locked",
                    "--offline",
                    "--workspace",
                    "--manifest-path",
                    "rust/Cargo.toml",
                    "offline_parity",
                    "--",
                    "--ignored",
                    "--nocapture",
                    "--test-threads=1",
                ],
                cwd=ROOT,
                env={
                    **os.environ,
                    "ANVIL_TEST_PORT": str(server.server_port),
                    "ANVIL_LOG_EVENTS": "1",
                    "NO_PROXY": "127.0.0.1",
                },
                capture_output=True,
                text=True,
                timeout=600,
            )
        finally:
            server.shutdown()
            thread.join()
    assert run.returncode == 0, run.stderr + run.stdout[-700:]
    rows = {}
    for line in run.stdout.splitlines():
        if "ANVIL_CASE " in line:
            row = json.loads(line.split("ANVIL_CASE ", 1)[1])
            call = row["call"]
            key = Identity("task", call["provider"], call["task_name"])
            assert key not in rows
            rows[key] = row
    assert rows
    # The Rust harness runs one task at a time. Preserve task boundaries so
    # diagnostics from one handler cannot compensate for a missing sibling log.
    logs = {}
    current = None
    for line in run.stderr.splitlines():
        if line.startswith("ANVIL_TASK "):
            owner, name = line.removeprefix("ANVIL_TASK ").split("/")
            current = Identity("task", owner, name)
            assert current not in logs
            logs[current] = Counter()
        elif line.startswith("anvil-log "):
            assert current is not None
            event = json.loads(line.removeprefix("anvil-log "))
            logs[current][event["level"], event["message"]] += 1
    assert logs.keys() == rows.keys()
    return rows, logs


@pytest.fixture
def azure_session(monkeypatch):
    import azure.mgmt.resource

    from anvil.providers.azure.tasks import _waf

    monkeypatch.setattr(
        _waf, "HTTPSConnection", lambda *a, **kw: SimpleNamespace(close=lambda: None)
    )
    monkeypatch.setattr(
        _waf,
        "_pages",
        lambda conn, cred, url, body: graph_resources(body) if body else [],
    )
    monkeypatch.setattr(
        azure.mgmt.resource,
        "ResourceManagementClient",
        lambda *a, **kw: SimpleNamespace(
            resource_groups=SimpleNamespace(list=lambda: GROUPS), close=lambda: None
        ),
        raising=False,
    )
    return SimpleNamespace(credential=object())


@pytest.fixture
def gcp_session(monkeypatch):
    from google.cloud import resourcemanager_v3

    project = dict(
        parent="",
        name=PROJECT["name"],
        project_id=PROJECT["projectId"],
        display_name=PROJECT["displayName"],
        state=PROJECT["state"],
    )
    monkeypatch.setattr(
        resourcemanager_v3,
        "ProjectsClient",
        lambda **kw: SimpleNamespace(
            get_project=lambda **kw: project, close=lambda: None
        ),
    )
    return SimpleNamespace(credentials=object())


@pytest.fixture
def jfrogartifactory_session():
    client = SimpleNamespace(
        repositories=SimpleNamespace(list=lambda: []),
        builds=SimpleNamespace(
            list=lambda: SimpleNamespace(
                builds=[
                    SimpleNamespace(uri=b["uri"], last_started=b["lastStarted"])
                    for b in BUILDS
                ]
            )
        ),
        close=lambda: None,
    )
    return ArtifactorySession(cast("Artifactory", client), include=None, exclude=())


@pytest.fixture
def pagerduty_session():
    return SimpleNamespace(client=SimpleNamespace(iter_all=lambda resource: iter(())))


@pytest.fixture
def datadog_session(monkeypatch):
    from datadog_api_client.v1.api import dashboards_api, monitors_api
    from datadog_api_client.v2.api import users_api

    monkeypatch.setattr(
        dashboards_api,
        "DashboardsApi",
        lambda _: SimpleNamespace(
            list_dashboards=lambda **kw: SimpleNamespace(dashboards=DASHBOARDS)
        ),
    )
    monkeypatch.setattr(
        monitors_api,
        "MonitorsApi",
        lambda _: SimpleNamespace(list_monitors=lambda **kw: MONITORS),
    )
    monkeypatch.setattr(
        users_api,
        "UsersApi",
        lambda _: SimpleNamespace(list_users=lambda **kw: SimpleNamespace(data=USERS)),
    )
    return SimpleNamespace(client=object())


def test_sdk_parity(native_rows, request, record_property, caplog):
    native_rows, native_logs = native_rows
    caplog.set_level(logging.INFO, logger="anvil.providers")
    owners = {key.owner for key in native_rows}
    assert set(native_rows) == {
        key for key in native_components() if key.kind == "task" and key.owner in owners
    }
    for key, row in native_rows.items():
        call = row["call"]
        session = request.getfixturevalue(key.owner + "_session")
        actions = ActionRecorder([])
        caplog.clear()
        result = python_components()[key].load()(
            **{
                k: call[k]
                for k in (
                    "provider",
                    "execution_target_id",
                    "execution_target_type",
                    "execution_target_name",
                    "region",
                    "metadata",
                    "dry_run",
                    "dependency_data",
                )
            },
            session=session,
            actions=actions,
        )
        native = row["response"]
        assert native["status"] == "success", key
        assert native["actions"] == actions.actions, key
        assert native["result"] == result, key
        assert "redact-me" not in json.dumps(result)
        record_property("native_comparison", str(key))
        python_logs = Counter(
            (record.levelname, record.getMessage())
            for record in caplog.records
            if record.name.startswith("anvil.providers.")
        )
        assert native_logs[key] == python_logs, key
        record_property("sdk_task_logs", str(key))
    assert any(native_logs.values())
