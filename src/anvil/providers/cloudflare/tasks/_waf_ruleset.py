"""Shared helper for reading Cloudflare WAF phase rulesets (read-only)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# Entry-point ruleset phases that make up WAF coverage.
WAF_PHASES = (
    "http_request_firewall_managed",
    "http_request_firewall_custom",
    "http_ratelimit",
)


def _value(item: object, key: str) -> object | None:
    if isinstance(item, Mapping):
        return item.get(key)
    return getattr(item, key, None)


def read_phase_rulesets(
    client: object, *, task_name: str, **scope: str
) -> list[dict[str, object]]:
    """Read the deployed entry-point ruleset for each WAF phase.

    Uses ``rulesets.phases.get()``, which returns the ruleset currently deployed
    for a phase at a zone or account. A 404 means nothing is deployed for that
    phase and is skipped.

    Args:
        client: Cloudflare SDK client.
        task_name: Calling task name for error messages.
        **scope: Either ``zone_id=...`` or ``account_id=...``.

    Returns:
        One dict per deployed phase with ``id``, ``name``, ``phase``, ``kind``,
        ``rule_count`` and ``enabled_rule_count``.

    Raises:
        RuntimeError: If the SDK does not expose ``rulesets.phases.get()``.
    """
    from cloudflare import NotFoundError

    phases_api = getattr(getattr(client, "rulesets", None), "phases", None)
    get_phase = getattr(phases_api, "get", None)
    if not callable(get_phase):
        raise RuntimeError(f"{task_name} requires Cloudflare rulesets.phases.get()")

    rulesets: list[dict[str, object]] = []
    for phase in WAF_PHASES:
        try:
            ruleset = get_phase(phase, **scope)
        except NotFoundError:
            continue
        rules: Any = _value(ruleset, "rules") or []
        rulesets.append(
            {
                "id": _value(ruleset, "id"),
                "name": _value(ruleset, "name"),
                "phase": phase,
                "kind": _value(ruleset, "kind"),
                "rule_count": len(rules),
                "enabled_rule_count": sum(
                    1 for rule in rules if _value(rule, "enabled") is not False
                ),
            }
        )
    return rulesets
