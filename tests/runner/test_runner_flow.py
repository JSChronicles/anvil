from __future__ import annotations

from collections import deque
from types import SimpleNamespace

from anvil.descriptors import TargetDescriptor
from anvil.execution_context import ExecutionContext
from anvil.providers.base import (
    ExecutionTarget,
    ProviderAuthResult,
    ProviderExecutionPlan,
    ProviderMetadata,
    ProviderPreparation,
)
from anvil.progress import ProgressEvent, ProgressPhase
from anvil.results import EntityResult, EngineState, ExecutionStatus
from anvil.runner import (
    AuthCheckCache,
    PreparedTarget,
    _execute_provider_targets,
    _next_eligible_target,
    prepare_target,
    run_multiple_targets,
    run_prepared_target,
)
from anvil.singleflight import SingleFlightCache
from anvil.task_loader import ResolvedExecution, ResolvedTask


def _target(**overrides) -> TargetDescriptor:
    values = {
        "name": "target-a",
        "provider": "test",
        "mode": "fleet",
        "regions": ["global"],
        "tasks": [],
    }
    values.update(overrides)
    return TargetDescriptor(**values)


class _Runtime:
    def __init__(self, *, fail_session: bool = False) -> None:
        self.fail_session = fail_session

    def build_session(self, *, region: str):
        if self.fail_session:
            raise RuntimeError("session failed")
        return SimpleNamespace(region_name=region)

    def record_region_outcome(self, **kwargs) -> None:
        return None

    def close(self) -> None:
        return None


class _Provider:
    metadata = ProviderMetadata(
        name="test",
        display_name="Test",
        supported_task_scopes=frozenset({"region", "target"}),
        default_regions=("global",),
    )

    def __init__(
        self,
        *,
        auth_status: ExecutionStatus = ExecutionStatus.SUCCESS,
        fail_session: bool = False,
        fail_resolution: bool = False,
    ) -> None:
        self.auth_status = auth_status
        self.fail_session = fail_session
        self.fail_resolution = fail_resolution
        self.preparation = object()
        self.seen_preparation = None
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1

    def validate_target(self, target) -> None:
        return None

    def resolve_target_filters(self, *, target, include_override, exclude_override):
        include = include_override if include_override is not None else target.include
        exclude = exclude_override if exclude_override is not None else target.exclude
        if include is not None and exclude is not None:
            raise ValueError("test filters are mutually exclusive")
        return include, exclude

    def auth_cache_key(self, target):
        return ("test", target.name)

    def auth_check(self, target):
        return ProviderAuthResult(
            status=self.auth_status,
            source="test",
            message="auth failed" if self.auth_status.is_error else "ok",
        )

    def prepare_target(self, **kwargs):
        return ProviderPreparation(
            data=self.preparation,
            exclusive_execution_keys=(("test", kwargs["target"].name),),
        )

    def resolve_execution_targets(self, **kwargs):
        if self.fail_resolution:
            raise RuntimeError("resolution failed")
        self.seen_preparation = kwargs["preparation"]
        target = kwargs["target"]
        return ProviderExecutionPlan(
            execution_targets=[
                ExecutionTarget(
                    id="entity-a",
                    name="Entity A",
                    type="resource",
                    provider="test",
                    regions=list(kwargs["regions"]),
                    metadata={"target": target.name},
                )
            ]
        )

    def prepare_execution_runtime(self, **kwargs):
        return _Runtime(fail_session=self.fail_session)


def _patch_provider(monkeypatch, provider: _Provider) -> None:
    monkeypatch.setattr("anvil.runner._load_provider", lambda provider_name: provider)


def test_auth_failure_short_circuits_target_execution(monkeypatch):
    provider = _Provider(auth_status=ExecutionStatus.ERROR)
    _patch_provider(monkeypatch, provider)
    events: list[ProgressEvent] = []

    result = run_multiple_targets(
        targets=[_target()],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
        progress_callback=events.append,
    )

    assert result.state is EngineState.AUTH_FAILED
    assert result.target_results == []
    assert result.auth_results[0].message == "auth failed"
    assert provider.close_calls == 1
    assert [event.phase for event in events] == [
        ProgressPhase.QUEUED,
        ProgressPhase.PREPARING,
        ProgressPhase.FAILED,
    ]


def test_provider_dispatch_executes_resolved_target_without_aws_paths(monkeypatch):
    provider = _Provider()
    _patch_provider(monkeypatch, provider)

    result = run_multiple_targets(
        targets=[_target()],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
    )

    assert result.state is EngineState.COMPLETED_SUCCESS
    assert [entity.id for entity in result.target_results[0].entities] == ["entity-a"]
    assert provider.seen_preparation is provider.preparation


def test_run_multiple_targets_emits_target_progress_events(monkeypatch):
    provider = _Provider()
    _patch_provider(monkeypatch, provider)
    events: list[ProgressEvent] = []

    run_multiple_targets(
        targets=[_target()],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
        progress_callback=events.append,
    )

    assert [event.phase for event in events] == [
        ProgressPhase.QUEUED,
        ProgressPhase.PREPARING,
        ProgressPhase.QUEUED,
        ProgressPhase.RESOLVING,
        ProgressPhase.EXECUTING,
        ProgressPhase.EXECUTING,
        ProgressPhase.COMPLETED,
    ]
    assert events[4].completed == 0
    assert events[4].total == 1
    assert events[5].completed == 1
    assert events[5].total == 1
    assert events[0].target.provider_display_name == "test"
    assert events[1].target.provider_display_name == "Test"
    assert events[-1].target.provider_display_name == "Test"


def test_progress_events_report_effective_cli_dry_run(monkeypatch):
    provider = _Provider()
    _patch_provider(monkeypatch, provider)
    events: list[ProgressEvent] = []

    run_multiple_targets(
        targets=[_target(dry_run=False)],
        max_parallel_targets=1,
        cli_dry_run=True,
        cli_include=None,
        cli_exclude=None,
        progress_callback=events.append,
    )

    assert events
    assert all(event.target.dry_run for event in events)


def test_multiple_targets_are_queued_in_configured_order(monkeypatch):
    provider = _Provider()
    events: list[ProgressEvent] = []

    def load_provider(provider_name: str):
        assert provider_name == "test"
        assert [event.target.name for event in events[:2]] == ["first", "second"]
        assert all(event.phase is ProgressPhase.QUEUED for event in events[:2])
        return provider

    monkeypatch.setattr("anvil.runner._load_provider", load_provider)

    run_multiple_targets(
        targets=[_target(name="first"), _target(name="second")],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
        progress_callback=events.append,
    )

    assert [event.target.name for event in events[:2]] == ["first", "second"]
    assert all(event.phase is ProgressPhase.QUEUED for event in events[:2])


def test_task_graph_reports_entity_progress_when_last_instance_settles(monkeypatch):
    provider = _Provider()
    _patch_provider(monkeypatch, provider)
    events: list[ProgressEvent] = []

    def task(**kwargs):
        return {"target": kwargs["execution_target_id"]}

    monkeypatch.setattr(
        "anvil.runner.resolve_tasks",
        lambda **kwargs: ResolvedExecution(
            ordered=[
                ResolvedTask("first", task, depends_on=[]),
                ResolvedTask("second", task, depends_on=["first"]),
            ],
            adjacency={"first": ["second"], "second": []},
        ),
    )

    run_multiple_targets(
        targets=[_target(tasks=[{"name": "first"}, {"name": "second"}])],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
        progress_callback=events.append,
    )

    executing_events = [
        event for event in events if event.phase is ProgressPhase.EXECUTING
    ]
    assert [(event.completed, event.total) for event in executing_events] == [
        (0, 1),
        (1, 1),
    ]


def test_provider_session_failure_becomes_entity_error(monkeypatch):
    provider = _Provider(fail_session=True)
    _patch_provider(monkeypatch, provider)

    result = run_multiple_targets(
        targets=[_target()],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
    )

    entity = result.target_results[0].entities[0]
    assert entity.status is ExecutionStatus.ERROR
    assert entity.error == "session failed"


def test_fail_fast_task_error_remains_engine_failure(monkeypatch):
    provider = _Provider()
    _patch_provider(monkeypatch, provider)

    def fail(**kwargs):
        raise RuntimeError("task failed")

    monkeypatch.setattr(
        "anvil.runner.resolve_tasks",
        lambda **kwargs: ResolvedExecution(
            ordered=[ResolvedTask("failing", fail, depends_on=[])], adjacency={}
        ),
    )

    result = run_multiple_targets(
        targets=[_target(tasks=[{"name": "failing"}], fail_fast=True)],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
    )

    assert result.state is EngineState.COMPLETED_WITH_FAILURES
    assert result.target_results[0].entities[0].status is ExecutionStatus.ERROR


def test_task_error_outweighs_concurrent_external_cancellation(monkeypatch):
    provider = _Provider()
    _patch_provider(monkeypatch, provider)
    context_holder: dict[str, ExecutionContext] = {}

    def fail_during_cancellation(**kwargs):
        context_holder["context"].cancel_event.set()
        raise RuntimeError("task failed during cancellation")

    monkeypatch.setattr(
        "anvil.runner.resolve_tasks",
        lambda **kwargs: ResolvedExecution(
            ordered=[ResolvedTask("failing", fail_during_cancellation, depends_on=[])],
            adjacency={},
        ),
    )
    from anvil import runner as runner_module

    original_build_context = runner_module._build_execution_context

    def capture_context(**kwargs):
        context = original_build_context(**kwargs)
        context_holder["context"] = context
        return context

    monkeypatch.setattr("anvil.runner._build_execution_context", capture_context)

    result = run_multiple_targets(
        targets=[_target(tasks=[{"name": "failing"}])],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
    )

    assert result.state is EngineState.COMPLETED_WITH_FAILURES
    assert result.target_results[0].entities[0].status is ExecutionStatus.ERROR


def test_universal_task_receives_provider_neutral_kwargs_and_records_actions(
    monkeypatch,
):
    provider = _Provider()
    _patch_provider(monkeypatch, provider)
    seen = {}

    def task(
        *,
        provider,
        execution_target_id,
        execution_target_name,
        execution_target_type,
        region,
        session,
        dry_run,
        metadata,
        dependency_data,
        actions,
    ):
        seen.update(locals())
        actions.record("task ran")
        return {"target": execution_target_id}

    monkeypatch.setattr(
        "anvil.runner.resolve_tasks",
        lambda **kwargs: ResolvedExecution(
            ordered=[ResolvedTask("neutral", task, depends_on=[])], adjacency={}
        ),
    )

    result = run_multiple_targets(
        targets=[_target(tasks=[{"name": "neutral"}], metadata={"team": "security"})],
        max_parallel_targets=1,
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
    )

    task_result = result.target_results[0].entities[0].tasks[0]
    assert task_result.status is ExecutionStatus.SUCCESS
    assert task_result.actions == ["task ran"]
    assert seen["provider"] == "test"
    assert seen["execution_target_id"] == "entity-a"
    assert seen["execution_target_name"] == "Entity A"
    assert seen["execution_target_type"] == "resource"
    assert seen["region"] == "global"
    assert seen["session"].region_name == "global"
    assert seen["dry_run"] is False
    assert seen["metadata"] == {"team": "security"}
    assert seen["dependency_data"] == {}


def test_prepare_target_carries_provider_preflight_and_execution_controls(monkeypatch):
    provider = _Provider()
    _patch_provider(monkeypatch, provider)
    target = _target(max_parallel_regions=3)

    prepared = prepare_target(
        index=0,
        target=target,
        cli_dry_run=True,
        cli_include=None,
        cli_exclude=None,
        preparation_cache=SingleFlightCache(),
        auth_cache=AuthCheckCache(),
    )

    assert prepared.provider is provider
    assert prepared.provider_preflight is provider.preparation
    assert prepared.exclusive_execution_keys == (("test", "target-a"),)
    assert prepared.context is not None
    assert prepared.context.max_parallel_regions == 3
    assert prepared.context.dry_run is True


def test_prepare_target_reports_provider_filter_errors_as_config_auth_results(
    monkeypatch,
):
    provider = _Provider()
    _patch_provider(monkeypatch, provider)

    prepared = prepare_target(
        index=0,
        target=_target(include=["a"]),
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=["b"],
        preparation_cache=SingleFlightCache(),
        auth_cache=AuthCheckCache(),
    )

    assert prepared.context is None
    assert prepared.auth_result.status is ExecutionStatus.ERROR
    assert prepared.auth_result.source == "config"
    assert "mutually exclusive" in str(prepared.auth_result.message)


def test_run_prepared_target_passes_opaque_preflight_to_provider(monkeypatch):
    provider = _Provider()
    _patch_provider(monkeypatch, provider)
    prepared = prepare_target(
        index=0,
        target=_target(),
        cli_dry_run=None,
        cli_include=None,
        cli_exclude=None,
        preparation_cache=SingleFlightCache(),
        auth_cache=AuthCheckCache(),
    )

    outcome = run_prepared_target(prepared_target=prepared)

    assert outcome.target_result.error is None
    assert provider.seen_preparation is provider.preparation
    assert provider.close_calls == 1


def test_run_prepared_target_converts_provider_resolution_errors(caplog):
    provider = _Provider(fail_resolution=True)
    target = _target()
    prepared = PreparedTarget(
        index=0,
        provider=provider,
        effective_target=target,
        auth_result=SimpleNamespace(status=ExecutionStatus.SUCCESS),
        context=ExecutionContext(
            regions=["global"], dry_run=False, tasks=[], metadata={}
        ),
    )

    outcome = run_prepared_target(prepared_target=prepared)

    assert (
        f"Discovery failed for target={target.name} provider={target.provider}"
        in caplog.messages
    )
    assert outcome.target_result.error == "resolution failed"
    assert outcome.target_result.entities == []
    assert provider.close_calls == 1


def test_scheduler_skips_targets_with_overlapping_provider_keys():
    target = _target()
    context = ExecutionContext(regions=["global"], dry_run=False, tasks=[], metadata={})
    blocked = PreparedTarget(
        index=0,
        provider=_Provider(),
        effective_target=target,
        auth_result=SimpleNamespace(),
        context=context,
        exclusive_execution_keys=(("test", "shared"),),
    )
    eligible = PreparedTarget(
        index=1,
        provider=_Provider(),
        effective_target=_target(name="target-b"),
        auth_result=SimpleNamespace(),
        context=context,
        exclusive_execution_keys=(("test", "other"),),
    )
    pending = deque([blocked, eligible])

    selected = _next_eligible_target(
        pending=pending, active_execution_keys={("test", "shared")}
    )

    assert selected is eligible
    assert list(pending) == [blocked]


def test_fail_fast_does_not_start_pending_execution_targets(monkeypatch):
    calls = []

    def execute(**kwargs):
        execution_target = kwargs["execution_target"]
        calls.append(execution_target.id)
        if execution_target.id != "first":
            raise AssertionError("pending target started after fail-fast")
        return EntityResult(
            id="first",
            name="first",
            type="resource",
            provider="test",
            metadata={},
            status=ExecutionStatus.ERROR,
            started_at="2026-01-01T00:00:00+00:00",
            ended_at="2026-01-01T00:00:01+00:00",
            duration_seconds=1.0,
            tasks=[],
            error="failed",
        )

    monkeypatch.setattr("anvil.runner._execute_provider_execution_target", execute)
    target = _target(fail_fast=True, max_workers=1)
    context = ExecutionContext(
        regions=["global"], dry_run=False, tasks=[], metadata={}, fail_fast=True
    )

    result = _execute_provider_targets(
        provider=_Provider(),
        target=target,
        context=context,
        execution_targets=[
            ExecutionTarget(
                id="first",
                name="first",
                type="resource",
                provider="test",
                regions=["global"],
            ),
            ExecutionTarget(
                id="second",
                name="second",
                type="resource",
                provider="test",
                regions=["global"],
            ),
        ],
        benchmark_data=None,
    )

    assert calls == ["first"]
    assert result.entities[0].status is ExecutionStatus.ERROR
