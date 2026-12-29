"""Compare the remaining stock AWS task contracts with local SDK responses."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import test_aws_workflow as aws
from botocore.serialize import RpcV2CBORSerializer
from botocore.session import get_session
from parity_artifacts import compare_log_fragments
from test_native_aws_tasks import (
    ACCOUNT,
    GROUP,
    INSTANCE,
    SET,
    ApiCalls,
    invoke,
    run_cli,
)

aws_environment = aws.aws_environment
workflow_config = aws.workflow_config

WRITE_CHAINS = {
    "disable_old_access_key": ("UpdateAccessKey",),
    "remove_default_vpc": ("DeleteSubnet", "DeleteVpc"),
    "remove_lambda_version": ("UpdateAlias", "DeleteFunction"),
    "remove_unused_assigned_permission_set": (
        "CreateAccountAssignment",
        "DeleteAccountAssignment",
    ),
}
WRITES = {operation for chain in WRITE_CHAINS.values() for operation in chain}


@pytest.fixture
def remaining_api(monkeypatch: pytest.MonkeyPatch) -> ApiCalls:
    """Mock AWS reads and capture every attempted write."""
    original = aws.AwsResponses.do_POST
    calls = ApiCalls()
    key = "prefix/dt=2025-01-01/report.csv"
    user = f"<member><Path>/</Path><UserName>fixture</UserName><UserId>fixture</UserId><Arn>arn:aws:iam::{ACCOUNT}:user/fixture</Arn><CreateDate>2025-01-01T00:00:00Z</CreateDate></member>"
    role = f"<Path>/</Path><RoleName>fixture</RoleName><RoleId>fixture</RoleId><Arn>arn:aws:iam::{ACCOUNT}:role/fixture</Arn><CreateDate>2025-01-01T00:00:00Z</CreateDate>"
    alb = (
        f"arn:aws:elasticloadbalancing:us-east-1:{ACCOUNT}:loadbalancer/app/fixture/abc"
    )
    acl = f"arn:aws:wafv2:us-east-1:{ACCOUNT}:regional/webacl/fixture/abc"
    domains_model = get_session().get_service_model("route53domains")

    def post(server: aws.AwsResponses) -> None:
        service = server.headers.get("Authorization", "").split("/")[3]
        if service not in {
            "iam",
            "lambda",
            "ec2",
            "elasticloadbalancing",
            "sso",
            "identitystore",
            "route53domains",
            "wafv2",
            "cognito-idp",
            "apprunner",
        }:
            original(server)
            return
        raw = server.rfile.read(int(server.headers.get("Content-Length", 0)))
        action = server.headers.get("X-Amz-Target", "").split(".")[-1]
        cbor = server.headers.get("smithy-protocol") == "rpc-v2-cbor"
        if cbor:
            assert service == "route53domains"
            action = server.path.rsplit("/", 1)[-1]
        if service == "lambda":
            if not calls.record(server, "UpdateAlias"):
                return
            server.respond_json({"Name": "live", "FunctionVersion": "$LATEST"})
            return
        if action:
            if not calls.record(server, action) or calls.interrupt_read(server, action):
                return
            replies: dict[str, dict[str, object]] = {
                "ListInstances": {
                    "Instances": [
                        {
                            "InstanceArn": INSTANCE,
                            "IdentityStoreId": "d-1234567890",
                            "OwnerAccountId": ACCOUNT,
                            "Status": "ACTIVE",
                        }
                    ]
                },
                "ListPermissionSets": {"PermissionSets": [SET]},
                "DescribePermissionSet": {"PermissionSet": {"Name": "Fixture"}},
                "ListPermissionSetsProvisionedToAccount": {"PermissionSets": [SET]},
                "ListAccountAssignments": {"AccountAssignments": []},
                "CreateAccountAssignment": {
                    "AccountAssignmentCreationStatus": {
                        "RequestId": "11111111-2222-3333-4444-555555555556",
                        "Status": "IN_PROGRESS",
                    }
                },
                "DescribeAccountAssignmentCreationStatus": {
                    "AccountAssignmentCreationStatus": {"Status": "SUCCEEDED"}
                },
                "DeleteAccountAssignment": {
                    "AccountAssignmentDeletionStatus": {
                        "RequestId": "11111111-2222-3333-4444-555555555557",
                        "Status": "IN_PROGRESS",
                    }
                },
                "DescribeAccountAssignmentDeletionStatus": {
                    "AccountAssignmentDeletionStatus": {"Status": "SUCCEEDED"}
                },
                "ListDomains": {
                    "Domains": [
                        {
                            "DomainName": "example.org",
                            "AutoRenew": True,
                            "Expiry": 1767225600,
                        }
                    ]
                },
                "ViewBilling": {
                    "BillingRecords": [
                        {
                            "DomainName": "example.org",
                            "BillDate": 1735689600,
                            "Price": 12.5,
                        }
                    ]
                },
                "ListWebACLs": {"WebACLs": []},
                "ListUserPools": {"UserPools": []},
                "ListServices": {"ServiceSummaryList": []},
            }
            if calls.committed("DeleteAccountAssignment"):
                replies["ListPermissionSetsProvisionedToAccount"] = {
                    "PermissionSets": []
                }
            elif calls.committed("CreateAccountAssignment"):
                replies["ListAccountAssignments"] = {
                    "AccountAssignments": [
                        {
                            "AccountId": ACCOUNT,
                            "PermissionSetArn": SET,
                            "PrincipalId": GROUP,
                            "PrincipalType": "GROUP",
                        }
                    ]
                }
            if action == "ListWebACLs" and json.loads(raw)["Scope"] == "CLOUDFRONT":
                replies[action] = {
                    "WebACLs": [
                        {
                            "Name": "global",
                            "Id": "abc",
                            "ARN": acl.replace(":regional/", ":global/"),
                        }
                    ]
                }
            if action == "ListWebACLs" and json.loads(raw)["Scope"] == "REGIONAL":
                replies[action] = {
                    "WebACLs": [{"Name": "fixture", "Id": "abc", "ARN": acl}]
                }
            if action == "ListResourcesForWebACL":
                kind = json.loads(raw)["ResourceType"]
                if "attachment-errors" in calls and kind in {"API_GATEWAY", "APPSYNC"}:
                    code = (
                        "InvalidAction"
                        if kind == "API_GATEWAY"
                        else "AccessDeniedException"
                    )
                    server.respond(
                        json.dumps({"__type": code, "message": "fixture denied"}),
                        "application/x-amz-json-1.1",
                        status=400,
                    )
                    return
                replies[action] = {
                    "ResourceArns": [alb] if kind == "APPLICATION_LOAD_BALANCER" else []
                }
            if action in replies:
                if cbor:
                    payload = bytearray()
                    shape = domains_model.operation_model(action).output_shape
                    RpcV2CBORSerializer()._serialize_data_item(
                        payload, replies[action], shape
                    )
                    server.send_response(200)
                    server.send_header("Content-Type", "application/cbor")
                    server.send_header("smithy-protocol", "rpc-v2-cbor")
                    server.send_header("Content-Length", str(len(payload)))
                    server.end_headers()
                    server.wfile.write(payload)
                else:
                    server.respond_json(replies[action])
                return
            server.send_error(400, f"Unexpected fixture operation {action}")
            return
        query = parse_qs(raw.decode())
        action = query.get("Action", [""])[0]
        if not calls.record(server, action):
            return
        replies = {
            "ListUsers": f"<Users>{user}</Users>",
            "ListRoles": f"<Roles><member>{role}</member></Roles>",
            "GetRole": f"<Role>{role}</Role>",
            "GetLoginProfile": "<LoginProfile><UserName>fixture</UserName><CreateDate>2025-01-01T00:00:00Z</CreateDate></LoginProfile>",
            "ListUserTags": "<Tags><member><Key>owner</Key><Value>team</Value></member></Tags>",
            "ListAccessKeys": "<AccessKeyMetadata><member><AccessKeyId>AKIAFIXTURE123456789</AccessKeyId><Status>Active</Status><CreateDate>2025-01-01T00:00:00Z</CreateDate></member></AccessKeyMetadata>",
            "GetAccessKeyLastUsed": "<AccessKeyLastUsed><LastUsedDate>2025-02-01T00:00:00Z</LastUsedDate><ServiceName>s3</ServiceName><Region>us-east-1</Region></AccessKeyLastUsed><UserName>fixture</UserName>",
            "UpdateAccessKey": "",
            "DescribeLoadBalancers": f"<LoadBalancers><member><LoadBalancerArn>{alb}</LoadBalancerArn><LoadBalancerName>fixture</LoadBalancerName><DNSName>example.org</DNSName><Scheme>internet-facing</Scheme><Type>application</Type></member></LoadBalancers>",
        }
        if calls.committed("UpdateAccessKey"):
            replies["ListAccessKeys"] = replies["ListAccessKeys"].replace(
                "<Status>Active</Status>", "<Status>Inactive</Status>"
            )
        if service == "ec2":
            body = {
                "DescribeVpcs": "<vpcSet><item><vpcId>vpc-fixture</vpcId><isDefault>true</isDefault></item><item><vpcId>vpc-empty</vpcId><isDefault>true</isDefault></item></vpcSet>",
                "DescribeSubnets": "<subnetSet><item><subnetId>subnet-custom</subnetId><defaultForAz>false</defaultForAz></item></subnetSet>"
                if "vpc-fixture" in raw.decode()
                else "<subnetSet><item><subnetId>subnet-default</subnetId><defaultForAz>true</defaultForAz></item></subnetSet>",
            }.get(action, "")
            if action == "DescribeVpcs" and calls.committed("DeleteVpc"):
                body = "<vpcSet><item><vpcId>vpc-fixture</vpcId><isDefault>true</isDefault></item></vpcSet>"
            if (
                action == "DescribeSubnets"
                and "vpc-empty" in raw.decode()
                and calls.committed("DeleteSubnet")
            ):
                body = "<subnetSet/>"
            if action.startswith("Delete") or action.startswith("Detach"):
                assert action in {"DeleteSubnet", "DeleteVpc"}
                assert query.get("SubnetId") == ["subnet-default"] or query.get(
                    "VpcId"
                ) == ["vpc-empty"]
                body = "<return>true</return>"
            server.respond(f"<{action}Response>{body}</{action}Response>", "text/xml")
            return
        if action in replies:
            server.respond(
                f"<{action}Response><{action}Result>{replies[action]}</{action}Result></{action}Response>",
                "text/xml",
            )
            return
        server.send_error(400, f"Unexpected query operation {action}")

    def get(server: aws.AwsResponses) -> None:
        path = urlsplit(server.path).path
        service = server.headers.get("Authorization", "").split("/")[3]
        if service == "s3":
            if path.endswith("/report.csv"):
                server.respond(
                    f"aws_account_number,metric_name,metric_value,record_type\n{ACCOUNT},StorageBytes,1099511627776,ACCOUNT\n",
                    "text/csv",
                )
            else:
                server.respond(
                    f"<ListBucketResult><IsTruncated>false</IsTruncated><Contents><Key>{key}</Key></Contents></ListBucketResult>",
                    "text/xml",
                )
            return
        if service == "lambda":
            if path.endswith("/aliases"):
                calls.append("ListAliases")
                server.respond_json(
                    {
                        "Aliases": [
                            {
                                "Name": "live",
                                "FunctionVersion": "$LATEST"
                                if calls.committed("UpdateAlias")
                                else "1",
                                "RevisionId": "revision",
                            }
                        ]
                    }
                )
            elif path.endswith("/versions"):
                calls.append("ListVersionsByFunction")
                versions = [{"Version": "$LATEST"}]
                if not calls.committed("DeleteFunction"):
                    versions.append({"Version": "1"})
                server.respond_json({"Versions": versions})
            else:
                server.respond_json(
                    {"Functions": [{"FunctionName": "fixture-function"}]}
                )
            return
        if service == "cloudfront":
            # CloudFront omits HttpVersion on the reverse lookup. Only the
            # second page associates the distribution from the main inventory.
            reverse = "distributionsByWebACLId" in path
            first = reverse and "Marker=next" not in server.path
            version = "" if reverse else "<HttpVersion>http2</HttpVersion>"
            marker = "<NextMarker>next</NextMarker>" if first else ""
            server.respond(
                f"<DistributionList><Marker></Marker>{marker}<MaxItems>100</MaxItems>"
                f"<IsTruncated>{str(first).lower()}</IsTruncated><Quantity>1</Quantity>"
                f"<Items><DistributionSummary><Id>{'OTHER' if first else 'EXAMPLE'}</Id>"
                "<ARN>arn:aws:cloudfront::123456789012:distribution/EXAMPLE</ARN>"
                "<Status>Deployed</Status><LastModifiedTime>2025-01-01T00:00:00Z</LastModifiedTime>"
                "<DomainName>example.cloudfront.net</DomainName><Comment>fixture</Comment>"
                "<PriceClass>PriceClass_All</PriceClass><Enabled>true</Enabled>"
                f"<WebACLId></WebACLId>{version}<Staging>false</Staging>"
                "</DistributionSummary></Items></DistributionList>",
                "text/xml",
            )
            return
        if service in {
            "apigateway",
            "appsync",
            "bedrock-agentcore",
            "bedrock-agentcore-control",
            "amplify",
        }:
            server.respond_json(
                {"items": [], "domainNameConfigs": [], "graphqlApis": [], "apps": []}
            )
            return
        server.send_error(400, f"Unexpected fixture GET {service} {path}")

    def delete(server: aws.AwsResponses) -> None:
        assert "Qualifier=1" in server.path
        if not calls.record(server, "DeleteFunction"):
            return
        server.send_response(204)
        server.end_headers()

    monkeypatch.setattr(aws.AwsResponses, "do_POST", post)
    monkeypatch.setattr(aws.AwsResponses, "do_GET", get, raising=False)
    monkeypatch.setattr(aws.AwsResponses, "do_DELETE", delete, raising=False)
    monkeypatch.setattr(aws.AwsResponses, "do_PUT", post, raising=False)
    return calls


@pytest.mark.parametrize("engine", ["rust", "python"])
def test_assignment_inventory_retry_policy(
    workflow_config: Path,
    aws_environment: dict[str, str],
    remaining_api: ApiCalls,
    engine: str,
) -> None:
    """The Python inventory client uses adaptive retries even with a one-attempt default."""
    remaining_api.drop_first_read = "ListInstances"
    aws_environment.update(AWS_MAX_ATTEMPTS="1", AWS_RETRY_MODE="standard")
    name = "list_sso_permission_assignment"
    aws.configure_aws(
        workflow_config, regions=["us-east-1"], dry_run=True, tasks=[{"name": name}]
    )
    row = invoke(workflow_config, aws_environment, engine, failed=engine == "rust")[
        name
    ]
    assert remaining_api.count("ListInstances:us-east-1") == (
        1 if engine == "rust" else 2
    )
    assert row["status"] == ("error" if engine == "rust" else "success")
    assert not WRITES.intersection(remaining_api)


def test_aws_log_levels(
    workflow_config: Path, aws_environment: dict[str, str], remaining_api: ApiCalls
) -> None:
    """Check provider and task diagnostics without exposing them on stdout."""
    aws.configure_aws(
        workflow_config,
        regions=["us-east-1"],
        dry_run=True,
        tasks=[
            {"name": "list_iam_role"},
            {"name": "list_iam_user"},
            {"name": "disable_old_access_key", "metadata": {"users": ["missing"]}},
        ],
    )
    logs = {}
    for engine in ("python", "rust"):
        run = run_cli(workflow_config, aws_environment, engine, "--log-level", "DEBUG")
        assert run.returncode == 0, run.stderr
        assert not run.stdout
        logs[engine] = run.stderr
    compare_log_fragments(
        logs["rust"],
        logs["python"],
        "Reading last-use details for IAM role fixture",
        f"Listing IAM users in account {ACCOUNT}",
        level="DEBUG",
    )
    compare_log_fragments(
        logs["rust"], logs["python"], "IAM user missing does not exist", level="WARNING"
    )
    quiet = run_cli(workflow_config, aws_environment, "rust", "--log-level", "ERROR")
    assert (quiet.returncode, quiet.stdout, quiet.stderr) == (0, "", "")
    assert not WRITES.intersection(remaining_api)


@pytest.mark.parametrize("dry_run", [True, False])
def test_remaining_aws_tasks(
    record_property,
    workflow_config: Path,
    aws_environment: dict[str, str],
    remaining_api: list[str],
    dry_run: bool,
) -> None:
    """Verify all eleven tasks natively and compare their result contracts."""
    tasks = [
        {"name": "list_iam_role"},
        {"name": "list_iam_user"},
        {
            "name": "disable_old_access_key",
            "metadata": {"users": ["fixture", "missing"]},
        },
        {"name": "list_route53_domain"},
        {"name": "list_sso_permission_assignment"},
        {
            "name": "remove_unused_assigned_permission_set",
            "metadata": {
                "accounts": [ACCOUNT],
                "temporary_principal_id": GROUP,
                "temporary_principal_type": "GROUP",
            },
        },
        {
            "name": "list_storage_lens_usage",
            "metadata": {
                "bucket": "fixture-bucket",
                "bucket_account_id": ACCOUNT,
                "orgs": [{"org": "example", "prefix": "prefix"}],
            },
        },
        {"name": "remove_default_vpc"},
        {
            "name": "remove_lambda_version",
            "metadata": {"function_name_prefixes": ["fixture-"]},
        },
        {"name": "list_waf_cloudfront_resource"},
        {"name": "list_waf_regional_resource"},
    ]
    aws.configure_aws(
        workflow_config, regions=["us-east-1"], dry_run=dry_run, tasks=tasks
    )
    results = []
    for engine in ("rust", "python"):
        remaining_api.clear()
        rows = invoke(workflow_config, aws_environment, engine)
        assert set(rows) == {task["name"] for task in tasks}
        assert all(row["status"] == "success" for row in rows.values()), rows
        attempted = [operation for operation in remaining_api if operation in WRITES]
        assert sorted(attempted) == ([] if dry_run else sorted(WRITES))
        vpcs = {
            vpc["vpc_id"]: vpc["status"]
            for vpc in rows["remove_default_vpc"]["result"]["vpcs"]
        }
        assert vpcs == {
            "vpc-fixture": "blocked",
            "vpc-empty": "planned" if dry_run else "deleted",
        }
        assert rows["list_storage_lens_usage"]["result"]["orgs"][0]["total_tb"] == 1.0
        cloudfront = rows["list_waf_cloudfront_resource"]["result"]
        assert cloudfront["errors"] == []
        assert (
            cloudfront["resources"][0]["web_acl_arn"]
            == cloudfront["web_acls"][0]["arn"]
        )
        assert rows["list_waf_regional_resource"]["result"]["errors"] == []
        assert rows["list_waf_regional_resource"]["result"]["resources"][0][
            "web_acl_arn"
        ].endswith("regional/webacl/fixture/abc")
        results.append(rows)
    assert results[0] == results[1]
    for name in rows:
        record_property("native_comparison", f"task/aws/{name}")


@pytest.mark.parametrize("first,second", [("rust", "python"), ("python", "rust")])
@pytest.mark.parametrize("attempts", [1, 2])
@pytest.mark.parametrize(
    "name,operation",
    [(name, op) for name, chain in WRITE_CHAINS.items() for op in chain],
)
def test_lost_write_response_rechecks_state(
    workflow_config: Path,
    aws_environment: dict[str, str],
    remaining_api: ApiCalls,
    first: str,
    second: str,
    attempts: int,
    name: str,
    operation: str,
) -> None:
    """Count SDK transmissions separately from writes in a fresh execution."""
    metadata = {
        "disable_old_access_key": {"users": ["fixture"]},
        "remove_lambda_version": {"function_name_prefixes": ["fixture-"]},
        "remove_unused_assigned_permission_set": {
            "accounts": [ACCOUNT],
            "temporary_principal_id": GROUP,
            "temporary_principal_type": "GROUP",
        },
    }
    aws.configure_aws(
        workflow_config,
        regions=["us-east-1"],
        dry_run=False,
        tasks=[{"name": name, "metadata": metadata.get(name, {})}],
    )
    aws_environment.update(AWS_MAX_ATTEMPTS=str(attempts), AWS_RETRY_MODE="standard")
    remaining_api.lose_response = operation
    task = invoke(workflow_config, aws_environment, first, failed=True)[name]
    assert task["status"] == "error"
    chain = WRITE_CHAINS[name]
    index = chain.index(operation)
    discovery = {
        "disable_old_access_key": "ListAccessKeys",
        "remove_default_vpc": "DescribeVpcs",
        "remove_lambda_version": "ListAliases",
        "remove_unused_assigned_permission_set": "ListPermissionSetsProvisionedToAccount",
    }[name]
    assert remaining_api.count(discovery) == 1
    assert [op for op in remaining_api if op in WRITES] == [
        *chain[:index],
        *([operation] * attempts),
    ]
    if operation == "UpdateAccessKey":
        assert task["actions"] == []
    if operation.endswith("AccountAssignment"):
        assignment = task["result"]["assignment_to_check"]
        assert assignment["PrincipalId"] == GROUP
        assert assignment["TargetId"] == ACCOUNT
        assert assignment["PermissionSetArn"] == SET
        assert ("creation_request_id" in assignment) == (index == 1)
        assert "deletion_request_id" not in assignment
        assert "Check the temporary assignment" in task["error"]

    boundary = len(remaining_api)
    recovered = invoke(workflow_config, aws_environment, second)[name]
    assert recovered["status"] == "success"
    fresh = remaining_api[boundary:]
    assert fresh.count(discovery) == 1
    # A temporary assignment can still be active. Never delete it on speculation.
    expected = (
        [] if operation == "CreateAccountAssignment" else list(chain[index + 1 :])
    )
    assert [op for op in fresh if op in WRITES] == expected
    if operation == "UpdateAccessKey":
        assert recovered["result"]["keys"] == []
    if operation == "DeleteFunction":
        assert "ListVersionsByFunction" in fresh
    if operation == "DeleteSubnet":
        assert "DescribeSubnets" in fresh
    if operation.endswith("AccountAssignment"):
        assert recovered["result"]["candidates"] == []
        assert ("ListAccountAssignments" in fresh) == (index == 0)


def test_native_audit_post_run(
    workflow_config: Path, aws_environment: dict[str, str], remaining_api: list[str]
) -> None:
    """Run the complete audit suite against the local SDK fixture without Python."""
    processors = [
        {"processor": "iam_roles_report"},
        {
            "processor": "iam_users_report",
            "output": "users.html",
            "metadata": {"old_key_days": 30, "title": "Users <test>"},
        },
        {"processor": "r53_domain_billing_report", "metadata": {"expiring_days": 60}},
        {"processor": "s3_storage_report"},
        {"processor": "sso_permissions_report"},
        {"processor": "waf_dashboard"},
    ]
    aws.configure_aws(
        workflow_config,
        regions=["us-east-1"],
        dry_run=True,
        tasks=[
            {"name": "list_iam_role"},
            {"name": "list_iam_user"},
            {"name": "list_route53_domain"},
            {"name": "list_sso_permission_assignment"},
            {
                "name": "list_storage_lens_usage",
                "metadata": {
                    "bucket": "fixture-bucket",
                    "bucket_account_id": ACCOUNT,
                    "orgs": [{"org": "example", "prefix": "prefix"}],
                },
            },
            {"name": "list_waf_cloudfront_resource"},
            {"name": "list_waf_regional_resource"},
        ],
        post_run=processors,
    )
    result = aws.standalone_cli(
        workflow_config, aws_environment, "run", "--config-file", workflow_config.name
    )
    assert result.returncode == 0, result.stderr
    (run,) = (workflow_config.parent / "results" / workflow_config.stem).iterdir()
    target = json.loads((run / "summary.json").read_bytes())["targets"][0]
    assert target["processors"] == [
        {"name": spec["processor"], "processor_engine": "rust", "status": "success"}
        for spec in processors
    ]
    reports = run / "reports"
    assert len(list(reports.glob("*.html"))) == 6
    assert len(list(reports.glob("*.json"))) == 6
    assert (reports / "findings.csv").is_file()
    (users,) = reports.glob("*-users.html")
    assert "Users &lt;test&gt;" in users.read_text(encoding="utf-8")
    assert json.loads(users.with_suffix(".json").read_bytes())["old_key_days"] == 30
    assert (
        json.loads((reports / "r53-domain-billing.json").read_bytes())["expiring_days"]
        == 60
    )


def test_waf_attachment_errors(
    workflow_config: Path, aws_environment: dict[str, str], remaining_api: list[str]
) -> None:
    """Distinguish an unavailable service from denied WAF coverage."""
    aws.configure_aws(
        workflow_config,
        regions=["us-east-1"],
        tasks=[{"name": "list_waf_regional_resource"}],
    )
    remaining_api.append("attachment-errors")
    results = [
        invoke(workflow_config, aws_environment, engine)
        for engine in ("rust", "python")
    ]
    # Botocore appends its own retry accounting to the service error message.
    python_result = results[1]["list_waf_regional_resource"]["result"]
    for rows, key in (("errors", "error"), ("skipped", "reason")):
        for row in python_result[rows]:
            row[key] = row[key].replace(" (reached max retries: 0)", "")
    assert results[0] == results[1]
    result = results[0]["list_waf_regional_resource"]["result"]
    assert [row["service"] for row in result["errors"]] == ["WAF APPSYNC"]
    assert [row["service"] for row in result["skipped"]] == ["WAF API_GATEWAY"]
