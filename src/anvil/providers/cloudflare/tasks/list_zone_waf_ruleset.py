"""List the WAF rulesets deployed on a Cloudflare zone."""

from __future__ import annotations

import logging

from anvil.actions import ActionRecorder
from anvil.providers.tasks._task_helpers import require_provider, require_target_type

from anvil.providers.cloudflare.tasks._waf_ruleset import read_phase_rulesets

__LOGGER__ = logging.getLogger(__name__)
TASK_SCOPE = "target"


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
    """List managed, custom and rate-limit rulesets deployed on a zone.

    Read-only; ``dry_run`` is not consulted because nothing is mutated. The
    Cloudflare API is zone-wide, so ``region`` (always ``global``) is ignored.
    Only the zone's own entry-point rulesets are returned; account-level
    rulesets come from ``list_account_waf_ruleset``.

    Args:
        provider: Provider name; must be ``cloudflare``.
        execution_target_id: Cloudflare zone ID.
        execution_target_name: Zone name.
        execution_target_type: Provider target type; must be ``zone``.
        region: Ignored.
        session: Cloudflare session scoped to the zone.
        dry_run: Ignored; the task is read-only.
        metadata: Ignored; the task has no options.
        dependency_data: Ignored.
        actions: Action recorder provided by the engine.

    Returns:
        A payload with ``ruleset_count`` and ``rulesets`` (each with ``id``,
        ``name``, ``phase``, ``kind``, ``rule_count``, ``enabled_rule_count``).

    Raises:
        RuntimeError: If invoked outside a Cloudflare zone target.
    """
    require_provider(
        task_name="list_zone_waf_ruleset", provider=provider, expected="cloudflare"
    )
    require_target_type(
        task_name="list_zone_waf_ruleset",
        execution_target_type=execution_target_type,
        expected="zone",
    )
    rulesets = read_phase_rulesets(
        session.client, task_name="list_zone_waf_ruleset", zone_id=execution_target_id
    )
    actions.record(
        f"Found {len(rulesets)} WAF ruleset(s) on Cloudflare zone {execution_target_name}"
    )
    return {"ruleset_count": len(rulesets), "rulesets": rulesets}
