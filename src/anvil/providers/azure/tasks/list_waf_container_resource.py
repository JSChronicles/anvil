"""Collect waf container resource configuration across one Azure subscription."""

from anvil.actions import ActionRecorder
from anvil.providers.azure.tasks._waf import inventory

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
    """Read waf container resource inventory, including during dry runs."""
    if provider != "azure" or execution_target_type != "subscription":
        raise RuntimeError("list_waf_container_resource requires an Azure subscription")
    if getattr(session, "subscription_id", execution_target_id) != execution_target_id:
        raise RuntimeError("Azure session subscription mismatch")
    result = inventory(
        "list_waf_container_resource", execution_target_id, session.credential, metadata
    )
    actions.record(f"Collected {result['resource_count']} Azure WAF inventory records")
    return result
