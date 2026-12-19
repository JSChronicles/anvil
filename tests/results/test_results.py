from anvil.results import (
    ComponentEngine,
    EngineResult,
    EngineState,
    EntityResult,
    ExecutionStatus,
    TargetResult,
    TaskResult,
)


def _entity_result(*, entity_id: str, status: ExecutionStatus) -> EntityResult:
    return EntityResult(
        id=entity_id,
        name=f"acct-{entity_id}",
        type="account",
        provider="aws",
        metadata={},
        status=status,
        started_at="2026-03-25T00:00:00+00:00",
        ended_at="2026-03-25T00:00:01+00:00",
        duration_seconds=1.0,
        tasks=[],
    )


def test_engine_summary_counts_interrupted_entities() -> None:
    target_result = TargetResult.create(
        target_name="org-a",
        provider="aws",
        dry_run=True,
        entities=[
            _entity_result(entity_id="111111111111", status=ExecutionStatus.SUCCESS),
            _entity_result(
                entity_id="222222222222", status=ExecutionStatus.INTERRUPTED
            ),
            _entity_result(entity_id="333333333333", status=ExecutionStatus.ERROR),
        ],
    )
    engine_result = EngineResult(
        state=EngineState.CANCELLED,
        generated_at="2026-03-25T00:00:00+00:00",
        auth_results=[],
        target_results=[target_result],
    )

    summary = engine_result.build_summary()

    assert summary["targets"][0]["task_engines"] == []
    assert summary["total_failed_entities"] == 1
    assert summary["total_interrupted_entities"] == 1
    assert summary["targets"][0]["failed_entities"] == 1
    assert summary["targets"][0]["interrupted_entities"] == 1
    assert summary["targets"][0]["has_failures"] is True


def test_summary_lists_distinct_task_engines_across_scopes() -> None:
    """Keep display order independent of task order and scope."""
    entity = _entity_result(entity_id="111111111111", status=ExecutionStatus.SUCCESS)
    engines: tuple[ComponentEngine, ...] = ("external", "python", "rust", "python")
    tasks = [
        TaskResult(
            task_id=str(index),
            task_name="noop",
            region="global",
            status=ExecutionStatus.SUCCESS,
            task_engine=engine,
            started_at=entity.started_at,
            ended_at=entity.ended_at,
            duration_seconds=1.0,
        )
        for index, engine in enumerate(engines)
    ]
    entity.tasks.extend(tasks[1:])
    target = TargetResult.create(
        target_name="org-a",
        provider="aws",
        dry_run=True,
        entities=[entity],
        tasks=tasks[:1],
    )
    result = EngineResult(
        state=EngineState.COMPLETED_SUCCESS,
        generated_at=target.generated_at,
        auth_results=[],
        target_results=[target],
    )
    summary = result.build_summary()["targets"][0]
    assert summary["task_engines"] == ["rust", "python", "external"]
    assert summary["total_tasks"] == 4
