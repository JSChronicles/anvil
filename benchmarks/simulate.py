"""Serve a fixed, local AWS workload for the historical Python-only comparison."""

import argparse
import json
import os
import tempfile
from collections import Counter
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, quote

from benchmarks.backfill import RELEASES, interpreter, replay
from benchmarks.run import REGIONS

ACCOUNT = "210987654321"


class Simulator(BaseHTTPRequestHandler):
    calls: Counter[str] = Counter()

    def do_POST(self) -> None:
        query = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        action = query["Action"][0]
        self.calls[action] += 1
        if action == "GetCallerIdentity":
            body = "<Account>123456789012</Account><UserId>fixture</UserId><Arn>arn:aws:iam::123456789012:user/test</Arn>"
        elif action == "AssumeRole":
            if query["RoleArn"] != [f"arn:aws:iam::{ACCOUNT}:role/AnvilBenchmarkRole"]:
                self.send_error(403)
                return
            body = "<Credentials><AccessKeyId>ASIA210987654321</AccessKeyId><SecretAccessKey>test</SecretAccessKey><SessionToken>test</SessionToken><Expiration>2099-01-01T00:00:00Z</Expiration></Credentials>"
        elif action == "DescribeVpcs":
            region = self.headers["Authorization"].split(",")[0].split("/")[-3]
            page = query.get("NextToken", ["first"])[0]
            token = (
                "<nextToken>second</nextToken>"
                if region == "us-east-1" and page == "first"
                else ""
            )
            self.send_xml(
                f'<DescribeVpcsResponse xmlns="http://ec2.amazonaws.com/doc/2016-11-15/">{token}<vpcSet><item><vpcId>vpc-{region}-{page}</vpcId></item></vpcSet></DescribeVpcsResponse>'
            )
            return
        elif action in ("ListUsers", "ListGroups", "ListRoles"):
            kind = action[4:-1]
            body = f"<{kind}s><member><{kind}Name>fixture</{kind}Name></member></{kind}s><IsTruncated>false</IsTruncated>"
        elif action in ("ListUserPolicies", "ListGroupPolicies", "ListRolePolicies"):
            body = "<PolicyNames><member>example</member></PolicyNames><IsTruncated>false</IsTruncated>"
        elif action in ("GetUserPolicy", "GetGroupPolicy", "GetRolePolicy"):
            document = quote(
                '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":"ec2:DescribeVpcs","Resource":"*"}]}'
            )
            body = f"<PolicyName>example</PolicyName><PolicyDocument>{document}</PolicyDocument>"
        else:
            self.send_error(400)
            return
        self.send_xml(
            f"<{action}Response><{action}Result>{body}</{action}Result></{action}Response>"
        )

    def send_xml(self, text: str) -> None:
        data = text.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/xml")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory", type=Path, help="Directory prepared by benchmarks.backfill"
    )
    root = parser.parse_args().directory.resolve()
    output = root / "simulator"
    output.mkdir(exist_ok=True)
    with (
        tempfile.TemporaryDirectory() as tmp,
        ThreadingHTTPServer(("127.0.0.1", 0), Simulator) as server,
    ):
        for key in list(os.environ):
            if key.startswith(("AWS_", "ANVIL_", "BENCHMARK_")):
                del os.environ[key]
        credentials = Path(tmp) / "credentials"
        credentials.write_text(
            "[default]\naws_access_key_id=fixture\naws_secret_access_key=fixture\n"
        )
        os.environ.update(
            AWS_CONFIG_FILE=str(Path(tmp) / "config"),
            AWS_SHARED_CREDENTIALS_FILE=str(credentials),
            AWS_DEFAULT_REGION="us-east-1",
            AWS_ENDPOINT_URL=f"http://127.0.0.1:{server.server_port}",
            AWS_EC2_METADATA_DISABLED="true",
            AWS_MAX_ATTEMPTS="1",
            NO_PROXY="127.0.0.1",
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for version, sha in RELEASES.items():
                dest = output / f"{version}.json"
                if dest.exists():
                    continue
                Simulator.calls.clear()
                print("Starting", version, flush=True)
                seconds = replay(interpreter(root / version), ACCOUNT)
                for action, expected in {
                    "DescribeVpcs": 108,
                    "GetUserPolicy": 6,
                    "GetGroupPolicy": 6,
                    "GetRolePolicy": 6,
                }.items():
                    if Simulator.calls[action] != expected:
                        raise ValueError(
                            f"Unexpected request counts: {Simulator.calls}"
                        )
                report = dict(
                    version=version,
                    sha=sha,
                    date=datetime.now(UTC).date().isoformat(),
                    regions=len(REGIONS),
                    repeats=5,
                    seconds=seconds,
                    source="simulator",
                )
                dest.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
                print(version, seconds, flush=True)
        finally:
            server.shutdown()
            thread.join()
    records = [
        json.loads((output / f"{version}.json").read_text(encoding="utf-8"))
        for version in RELEASES
    ]
    (root / "simulator.json").write_text(
        json.dumps(records, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
