"""
List Lambda functions matching specified runtime versions in the current execution region.
"""

from __future__ import annotations

import fnmatch
import logging
import operator
import re
from dataclasses import dataclass

from anvil.actions import ActionRecorder

__LOGGER__ = logging.getLogger(__name__)

TASK_NAME = "list_lambdas_by_runtime"
# A runtime's family is its whole leading letter run, so dotnet and dotnetcore
# stay distinct families.
KNOWN_FAMILIES = ("dotnet", "dotnetcore", "go", "java", "nodejs", "python", "ruby")
MATCH_ALL = "*"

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
            f"non-empty string; got {type(raw).__name__!r}: {raw!r}"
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


def _parse_rules(metadata: dict[str, object], key: str) -> list[_RuntimeRule]:
    """Parse an optional rule list; a missing key yields no rules."""
    value = metadata.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or len(value) == 0:
        raise RuntimeError(
            f"{TASK_NAME} metadata.{key} must be a non-empty list of runtime rules "
            "(e.g. ['python3.8', '<python3.9', 'nodejs1*']) or omitted"
        )
    return [_compile_rule(item, key=key) for item in value]


def _first_match(rules: list[_RuntimeRule], runtime: str) -> _RuntimeRule | None:
    return next((rule for rule in rules if rule.matches(runtime)), None)


def _list_matching_functions(
    lambda_client,
    include_rules: list[_RuntimeRule],
    exclude_rules: list[_RuntimeRule],
) -> tuple[list[dict[str, object]], int, int]:
    matched: list[dict[str, object]] = []
    total_scanned = 0
    total_excluded = 0
    paginator = lambda_client.get_paginator("list_functions")

    for page in paginator.paginate():
        for function in page.get("Functions", []):
            total_scanned += 1
            runtime = function.get("Runtime")
            if not isinstance(runtime, str):
                continue

            if include_rules:
                include = _first_match(include_rules, runtime)
                if include is None:
                    continue
                matched_rule = include.text
            else:
                matched_rule = MATCH_ALL
            if _first_match(exclude_rules, runtime) is not None:
                total_excluded += 1
                continue

            matched.append(
                {
                    "function_name": function.get("FunctionName", ""),
                    "function_arn": function.get("FunctionArn", ""),
                    "runtime": runtime,
                    "matched_rule": matched_rule,
                    "description": function.get("Description", ""),
                    "last_modified": function.get("LastModified", ""),
                    "code_size": function.get("CodeSize", 0),
                }
            )

    return matched, total_scanned, total_excluded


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
    """List Lambda functions whose runtime matches the configured rules.

    This is a read-only AWS task. It scans Lambda functions in the current
    session region and groups matching functions by runtime. A function matches
    when its runtime satisfies any ``runtimes`` rule (or any runtime when
    ``runtimes`` is omitted) and no ``exclude_runtimes`` rule. Functions without
    a runtime, such as container images, never match.

    Rules are one of:

    * an exact runtime, such as ``python3.9``;
    * a glob, such as ``dotnetcore*`` or ``python3.1?``;
    * a numeric comparison written as an operator followed by a runtime name,
      such as ``<python3.9``, ``>=nodejs18.x``, or ``==dotnet8``. Operators are
      ``<``, ``<=``, ``>``, ``>=`` and ``==``; quote the rule in YAML. Only the
      runtime's family and numeric version are used, so suffixes such as
      ``.x`` or ``.al2`` are ignored. Versions compare numerically, so
      ``python3.10`` is newer than ``python3.9``, and a comparison never
      matches another family (``<python3.9`` ignores ``nodejs16.x``, and
      ``dotnet`` is a different family from ``dotnetcore``). Runtimes with no
      numeric version, such as ``provided.al2``, only match exact or glob
      rules. Known families: dotnet, dotnetcore, go, java, nodejs, python,
      ruby.

    Metadata:
        runtimes: Optional non-empty list of include rules. Omit it to match
            every runtime (then use ``exclude_runtimes`` to narrow).
        exclude_runtimes: Optional non-empty list of rules; a function matching
            any of them is dropped even when an include rule matched.

    Args:
        provider: Provider name for the current execution target.
        execution_target_id: Target AWS account ID.
        execution_target_name: Friendly name for the target account.
        execution_target_type: Provider target type.
        region: Current AWS region.
        session: Boto3 session scoped to the current region.
        dry_run: Whether execution is running in dry-run mode.
        metadata: Task metadata containing runtime rules.
        dependency_data: Runtime data selected from declared task dependencies.
        actions: Action recorder provided by the engine.

    Returns:
        A payload containing matching functions (each with the ``matched_rule``
        that selected it), matches grouped by runtime, scan totals including
        how many functions were excluded, and the configured rule lists.

    Raises:
        RuntimeError: If ``runtimes`` or ``exclude_runtimes`` is not a
            non-empty list, or a rule is malformed or names an unknown family.
    """
    account_id = execution_target_id
    account_alias = execution_target_name
    region_name = region
    include_rules = _parse_rules(metadata, "runtimes")
    exclude_rules = _parse_rules(metadata, "exclude_runtimes")
    include_text = [rule.text for rule in include_rules]
    exclude_text = [rule.text for rule in exclude_rules]
    lambda_client = session.client("lambda")

    __LOGGER__.info(
        f"Scanning Lambda functions for runtimes {include_text or [MATCH_ALL]} "
        f"excluding {exclude_text} in account {account_alias} ({account_id}), "
        f"region={region_name}"
    )

    matched, total_scanned, total_excluded = _list_matching_functions(
        lambda_client, include_rules, exclude_rules
    )

    by_runtime: dict[str, list[dict[str, object]]] = {}
    for function in matched:
        runtime = function["runtime"]
        if not isinstance(runtime, str):
            continue
        if runtime not in by_runtime:
            by_runtime[runtime] = []
        by_runtime[runtime].append(function)

    runtime_counts = {
        runtime: len(functions) for runtime, functions in by_runtime.items()
    }

    __LOGGER__.info(
        f"Found {len(matched)} matching Lambda function(s) out of {total_scanned} scanned "
        f"({total_excluded} excluded) in account {account_alias} ({account_id}), "
        f"region={region_name}: {runtime_counts}"
    )

    actions.record(
        f"Listed Lambda functions by runtime in account {account_id} region {region_name}: "
        f"{len(matched)} matched out of {total_scanned} scanned "
        f"({total_excluded} excluded) ({runtime_counts})"
    )

    return {
        "functions": matched,
        "by_runtime": by_runtime,
        "summary": {
            "total_scanned": total_scanned,
            "total_matched": len(matched),
            "total_excluded": total_excluded,
            "matched_by_runtime": runtime_counts,
            "target_runtimes": sorted(include_text),
            "exclude_runtimes": sorted(exclude_text),
        },
    }
