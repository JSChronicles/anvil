"""
Detect Lambda functions running on configured deprecated runtimes.
"""

from __future__ import annotations

import fnmatch
import logging
import operator
import re
from dataclasses import dataclass

from anvil.actions import ActionRecorder

__LOGGER__ = logging.getLogger(__name__)

RULE_ID = "aws.lambda.deprecated_runtime"
TASK_NAME = "detect_deprecated_lambda_runtimes"
# A runtime's family is its whole leading letter run, so dotnet and dotnetcore
# stay distinct families.
KNOWN_FAMILIES = ("dotnet", "dotnetcore", "go", "java", "nodejs", "python", "ruby")

_OPERATOR_PREFIX = re.compile(r"^(<=|>=|==|<|>)(.+)$")
_RUNTIME_VERSION = re.compile(r"^([a-z]+)(\d+(?:\.\d+)*)")
_OPERATORS = {
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "==": operator.eq,
}


@dataclass(frozen=True, slots=True)
class _RuntimeRule:
    """One runtime include/exclude rule.

    A rule is either a comparison (``family``, ``op`` and ``version`` set, for
    example ``python<3.9``) or a glob pattern (``text`` only, which is an exact
    match when it has no wildcard characters).
    """

    text: str
    family: str | None = None
    op: str | None = None
    version: tuple[int, ...] = ()

    def matches(self, runtime: str) -> bool:
        """Return whether a Lambda runtime identifier satisfies this rule."""
        if self.op is None:
            return fnmatch.fnmatchcase(runtime, self.text)

        parsed = _RUNTIME_VERSION.match(runtime)
        if parsed is None or parsed.group(1) != self.family:
            return False
        found = tuple(int(part) for part in parsed.group(2).split("."))
        # Compare numerically and pad, so 3.10 > 3.9 and (18,) == (18, 0).
        width = max(len(found), len(self.version))
        found += (0,) * (width - len(found))
        wanted = self.version + (0,) * (width - len(self.version))
        return _OPERATORS[self.op](found, wanted)


def _compile_rule(raw: object, *, key: str) -> _RuntimeRule:
    if not isinstance(raw, str) or not raw.strip():
        raise RuntimeError(
            f"{TASK_NAME} requires every entry in metadata.{key} to be a "
            f"non-empty string; got {raw!r}"
        )
    text = "".join(raw.split())
    prefixed = _OPERATOR_PREFIX.match(text)
    if prefixed is None:
        if any(char in text for char in "<>="):
            raise RuntimeError(
                f"{TASK_NAME} metadata.{key} rule {raw!r} puts the operator after "
                "the runtime; write the operator first, such as '<python3.9' "
                "(operators: <, <=, >, >=, ==)"
            )
        return _RuntimeRule(text=text)

    op, operand = prefixed.groups()
    parsed = _RUNTIME_VERSION.match(operand)
    if parsed is None or any(char in operand for char in "<>=*?["):
        raise RuntimeError(
            f"{TASK_NAME} metadata.{key} comparison rule {raw!r} needs a runtime "
            "with a numeric version after the operator, such as '<python3.9' or "
            "'>=nodejs18.x'"
        )
    family = parsed.group(1)
    if family not in KNOWN_FAMILIES:
        raise RuntimeError(
            f"{TASK_NAME} metadata.{key} rule {raw!r} uses unknown runtime family "
            f"{family!r}; expected one of {', '.join(KNOWN_FAMILIES)}"
        )
    return _RuntimeRule(
        text=text,
        family=family,
        op=op,
        version=tuple(int(part) for part in parsed.group(2).split(".")),
    )


def _validate_runtimes(metadata: dict[str, object]) -> list[_RuntimeRule]:
    """Parse the required deprecated-runtime rules."""
    runtimes = metadata.get("runtimes")
    if not isinstance(runtimes, list) or len(runtimes) == 0:
        raise RuntimeError(
            f"{TASK_NAME} requires metadata.runtimes to be a non-empty list of "
            "deprecated AWS runtime rules (e.g. ['python3.8', '<python3.9', "
            "'nodejs14.x'])"
        )
    return [_compile_rule(item, key="runtimes") for item in runtimes]


def _validate_exclude_runtimes(metadata: dict[str, object]) -> list[_RuntimeRule]:
    """Parse the optional exclusion rules; a missing key yields no rules."""
    value = metadata.get("exclude_runtimes")
    if value is None:
        return []
    if not isinstance(value, list) or len(value) == 0:
        raise RuntimeError(
            f"{TASK_NAME} metadata.exclude_runtimes must be a non-empty list of "
            "runtime rules or omitted"
        )
    return [_compile_rule(item, key="exclude_runtimes") for item in value]


def _first_match(rules: list[_RuntimeRule], runtime: str) -> _RuntimeRule | None:
    return next((rule for rule in rules if rule.matches(runtime)), None)


def _runtime_rule() -> dict[str, object]:
    return {
        "id": RULE_ID,
        "name": "Lambda function uses a deprecated runtime",
        "short_description": "A Lambda function is configured with a deprecated runtime.",
        "full_description": (
            "Deprecated Lambda runtimes may stop receiving runtime updates and can "
            "increase operational or security risk."
        ),
        "help_markdown": (
            "Upgrade the Lambda function to a supported runtime and validate the "
            "deployment before retiring the deprecated runtime."
        ),
        "level": "warning",
        "security_severity": "6.0",
        "precision": "high",
        "tags": ["security", "aws", "lambda"],
    }


def _location_uri(*, account_id: str, region_name: str, function_name: str) -> str:
    return f"anvil/aws/{account_id}/{region_name}/lambda/functions/{function_name}.json"


def _finding_for_function(
    *,
    account_id: str,
    region_name: str,
    function_name: str,
    function_arn: str,
    runtime: str,
    matched_rule: str,
) -> dict[str, object]:
    return {
        "rule": _runtime_rule(),
        "message": (
            f"Lambda function {function_name} uses deprecated runtime {runtime}."
        ),
        "locations": [
            {
                "uri": _location_uri(
                    account_id=account_id,
                    region_name=region_name,
                    function_name=function_name,
                ),
                "message": f"Lambda function {function_name}",
                "properties": {
                    "aws_account_id": account_id,
                    "aws_region": region_name,
                    "aws_arn": function_arn,
                    "aws_service": "lambda",
                    "aws_resource_type": "function",
                    "function_name": function_name,
                },
            }
        ],
        "fingerprint": (
            f"{RULE_ID}:{account_id}:{region_name}:{function_arn}:{runtime}"
        ),
        "properties": {
            "function_name": function_name,
            "function_arn": function_arn,
            "runtime": runtime,
            "matched_rule": matched_rule,
        },
    }


def _detect_deprecated_runtimes(
    lambda_client,
    *,
    account_id: str,
    region_name: str,
    include_rules: list[_RuntimeRule],
    exclude_rules: list[_RuntimeRule],
) -> tuple[list[dict[str, object]], int]:
    findings: list[dict[str, object]] = []
    checked_count = 0
    paginator = lambda_client.get_paginator("list_functions")

    for page in paginator.paginate():
        for function in page.get("Functions", []):
            checked_count += 1
            runtime = function.get("Runtime")
            if not isinstance(runtime, str):
                continue
            include = _first_match(include_rules, runtime)
            if include is None or _first_match(exclude_rules, runtime) is not None:
                continue

            function_name = function.get("FunctionName")
            function_arn = function.get("FunctionArn")
            if not isinstance(function_name, str) or not isinstance(function_arn, str):
                continue

            findings.append(
                _finding_for_function(
                    account_id=account_id,
                    region_name=region_name,
                    function_name=function_name,
                    function_arn=function_arn,
                    runtime=runtime,
                    matched_rule=include.text,
                )
            )

    return findings, checked_count


def run(
    *,
    provider: str,
    execution_target_id: str,
    execution_target_name: str,
    execution_target_type: str,
    region: str,
    session,
    dry_run: bool,
    metadata: dict[str, object],
    dependency_data: dict[str, object],
    actions: ActionRecorder,
) -> dict[str, object]:
    """Detect Lambda functions using configured deprecated runtimes.

    This is a read-only AWS detection task. It scans Lambda functions in the
    current session region and returns SARIF-compatible findings for functions
    whose runtime matches the configured deprecated runtime rules and none of
    the exclusions. Functions without a runtime, such as container images, are
    never flagged.

    Rules are one of:

    * an exact runtime, such as ``python3.8``;
    * a glob, such as ``dotnetcore*`` or ``python3.1?``;
    * a numeric comparison written as an operator followed by a runtime name,
      such as ``<python3.9``, ``<=nodejs16.x``, or ``==dotnet5.0``. Operators
      are ``<``, ``<=``, ``>``, ``>=`` and ``==``; quote the rule in YAML. Only
      the runtime's family and numeric version are used, so suffixes such as
      ``.x`` or ``.al2`` are ignored. Versions compare numerically, so
      ``python3.10`` is newer than ``python3.9``, and a comparison never
      matches another family (``<python3.9`` ignores ``nodejs16.x``, and
      ``dotnet`` is a different family from ``dotnetcore``). Runtimes with no
      numeric version, such as ``provided.al2``, only match exact or glob
      rules. Known families: dotnet, dotnetcore, go, java, nodejs, python,
      ruby.

    Metadata:
        runtimes: Required non-empty list of deprecated runtime rules. It is
            required (unlike the listing task) so a missing list can never flag
            every function.
        exclude_runtimes: Optional non-empty list of rules; a function matching
            any of them is not flagged even when a ``runtimes`` rule matched.

    Args:
        provider: Provider name for the current execution target.
        execution_target_id: Target AWS account ID.
        execution_target_name: Friendly name for the target account.
        execution_target_type: Provider target type.
        region: Current AWS region.
        session: Boto3 session scoped to the current region.
        dry_run: Whether execution is running in dry-run mode.
        metadata: Task metadata containing deprecated runtime filters.
        dependency_data: Runtime data selected from declared task dependencies.
        actions: Action recorder provided by the engine.

    Returns:
        A payload containing checked function count, finding count, and
        SARIF-compatible findings under `sarif_findings`. Each finding's
        properties include the `matched_rule` that flagged it.

    Raises:
        RuntimeError: If `runtimes` is missing or invalid, `exclude_runtimes`
            is not a non-empty list, or a rule is malformed or names an unknown
            family.
    """
    account_id = execution_target_id
    account_alias = execution_target_name
    region_name = region
    include_rules = _validate_runtimes(metadata)
    exclude_rules = _validate_exclude_runtimes(metadata)
    lambda_client = session.client("lambda")

    __LOGGER__.info(
        f"Detecting Lambda functions using deprecated runtimes "
        f"{[rule.text for rule in include_rules]} excluding "
        f"{[rule.text for rule in exclude_rules]} in account {account_alias} "
        f"({account_id}), region={region_name}"
    )

    sarif_findings, checked_count = _detect_deprecated_runtimes(
        lambda_client,
        account_id=account_id,
        region_name=region_name,
        include_rules=include_rules,
        exclude_rules=exclude_rules,
    )

    actions.record(
        f"Detected {len(sarif_findings)} Lambda deprecated runtime finding(s) "
        f"out of {checked_count} function(s) checked in account {account_id} "
        f"region {region_name}"
    )

    return {
        "checked_count": checked_count,
        "finding_count": len(sarif_findings),
        "sarif_findings": sarif_findings,
    }
