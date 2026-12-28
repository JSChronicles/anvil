"""Exercise the Rust task catalog and read-only results query directly."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anvil import result_query
from anvil._cli_launcher import _find_frontend
from anvil.cli import _select_task_descriptors, _print_grouped_listing
from anvil.descriptors import LoadedConfig, TargetDescriptor
from anvil.task_loader import discover_tasks


@pytest.fixture(autouse=True)
def native_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    if _find_frontend() is None:
        pytest.skip("build the Rust CLI in release mode first")
    monkeypatch.setenv("ANVIL_CLI_NATIVE", "1")


def test_task_catalog_uses_discovered_descriptors(
    capsys: pytest.CaptureFixture[str],
) -> None:
    tasks = discover_tasks().tasks
    expected = [task for task in tasks if task.name == "noop"]
    assert expected
    assert (
        _select_task_descriptors(descriptors=tasks, task_names=["noop", "noop"])
        == expected
    )
    _print_grouped_listing(label="tasks", descriptors=tasks)
    listing = capsys.readouterr().out
    assert listing is not None and listing.startswith("Available tasks:\n")
    assert "  - noop\n" in listing
    with pytest.raises(ValueError, match=r"Unknown task\(s\): xyz, abc\."):
        _select_task_descriptors(descriptors=tasks, task_names=["xyz", "abc"])


def test_results_native_filter_honors_limit_before_invalid_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "results.jsonl"
    failed = {
        "record_type": "task",
        "status": "interrupted",
        "entity_name": "Example",
        "task_name": "Noop",
        "result": {"z": 1, "a": 2},
    }
    path.write_text(
        '\n{"status":"success"}\n' + json.dumps(failed) + "\ninvalid json\n",
        encoding="utf-8",
    )

    def unexpected_python_scan(*args: object, **kwargs: object) -> None:
        pytest.fail("Rust should read the matching record before the invalid line")

    monkeypatch.setattr(result_query, "iter_result_records", unexpected_python_scan)
    records = result_query.query_result_records(
        results_dir=tmp_path,
        files=None,
        filters=result_query.ResultFilters(
            status=" Failed ", entity="EXAMPLE", task="NOOP"
        ),
        limit=1,
        native=True,
    )
    assert records == [failed]
    result = records[0]["result"]
    assert isinstance(result, dict) and list(result) == ["z", "a"]


def test_results_preserve_unicode_matching_and_legacy_errors(tmp_path: Path) -> None:
    path = tmp_path / "readable.jsonl"
    record = {"entity_name": "İnventory", "status": "success"}
    path.write_text(json.dumps(record) + "\n[1]\n", encoding="utf-8")
    filters = result_query.ResultFilters(entity="i\u0307nventory")
    assert result_query.query_result_records(
        results_dir=tmp_path, files=[path], filters=filters, limit=1, native=True
    ) == [record]
    with pytest.raises(ValueError, match=r"on line 2: expected object"):
        result_query.query_result_records(
            results_dir=tmp_path, files=[path], filters=filters, native=True
        )


def test_results_preserve_bare_carriage_return_line_numbers(tmp_path: Path) -> None:
    path = tmp_path / "old.jsonl"
    path.write_bytes(b'{"status":"success"}\r{"status":"error"}\r[1]\r')
    with pytest.raises(ValueError, match=r"on line 3: expected object"):
        result_query.query_result_records(
            results_dir=tmp_path,
            files=[path],
            filters=result_query.ResultFilters(),
            native=True,
        )


@pytest.mark.parametrize("output_format", ["table", "json", "jsonl"])
@pytest.mark.parametrize(
    "fields",
    [None, ["record_type", "entity_name", "result", "dry_run", "record_type", "error"]],
)
def test_results_native_rendering_matches_python(
    output_format: str, fields: list[str] | None
) -> None:
    records: list[dict[str, object]] = [
        {
            "record_type": "task",
            "entity_name": "Café 😃",
            "result": {"z": [-0.0, 1e-7, 10**40, {"ñ": True, "a": "\x7f"}], "a": None},
            "dry_run": False,
        },
        {"record_type": "entity", "entity_name": "Ano\tther", "error": "a\nb"},
    ]
    projected = result_query.project_records(records, fields=fields)
    if output_format == "table":
        expected = result_query.format_records_table(records, fields=fields)
    elif output_format == "json":
        expected = json.dumps(projected, indent=2)
    else:
        expected = result_query.format_records_jsonl(projected)
    assert (
        result_query.render_records_in_rust(
            records, fields=fields, output_format=output_format
        )
        == expected
    )


@pytest.mark.parametrize(
    ("output_format", "expected"),
    [("table", "No matching results."), ("json", "[]"), ("jsonl", "")],
)
def test_results_native_empty_output(output_format: str, expected: str) -> None:
    assert (
        result_query.render_records_in_rust(
            [], fields=None, output_format=output_format
        )
        == expected
    )


def test_results_leave_non_finite_values_to_python() -> None:
    assert (
        result_query.render_records_in_rust(
            [{"duration_seconds": float("nan")}], fields=None, output_format="json"
        )
        is None
    )


def test_rerun_queries_select_only_failed_tasks_and_entities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "results.jsonl"
    records = [
        {"record_type": "task", "status": "success"},
        {"record_type": "task", "status": "ERROR"},
        {"record_type": "entity", "status": "interrupted"},
        {"record_type": "summary", "status": "error"},
        {"record_type": "task", "status": "skipped"},
    ]
    path.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")

    def unexpected_python_scan(*args: object, **kwargs: object) -> None:
        pytest.fail("Rust should select the failures from JSONL")

    monkeypatch.setattr(result_query, "iter_result_records", unexpected_python_scan)
    assert (
        result_query.query_result_records(
            results_dir=tmp_path,
            files=[path],
            filters=result_query.ResultFilters(),
            native=True,
            failures_only=True,
        )
        == records[1:3]
    )


@pytest.mark.parametrize("configured_failure", [False, True])
def test_native_rerun_scope_matches_python(
    monkeypatch: pytest.MonkeyPatch, configured_failure: bool
) -> None:
    target = TargetDescriptor(
        name="inventory",
        provider="aws",
        mode="organization",
        regions=["us-west-2", "us-east-1"],
        exclude=["skip"],
        tasks=[
            {"name": "noop", "id": "seed"},
            {"name": "noop", "id": "failed", "depends_on": ["seed"]},
            {"name": "noop", "id": "other"},
        ],
    )
    datadog = TargetDescriptor(
        name="monitoring", provider="datadog", mode="organization"
    )
    config = LoadedConfig(targets=[target, datadog])
    failures: list[dict[str, object]] = [
        {
            "target": "monitoring",
            "record_type": "entity",
            "entity_id": "org",
            "status": "error",
        },
        {
            "target": "inventory",
            "record_type": "entity",
            "entity_id": "b",
            "status": "error",
        },
        {
            "target": "inventory",
            "record_type": "task",
            "entity_id": "a",
            "task_id": "failed",
            "status": "interrupted",
            "region": "us-east-1",
            "dry_run": True,
        },
    ]
    if configured_failure:
        failures.append(
            {
                "target": "inventory",
                "record_type": "task",
                "entity_type": "configured_target",
                "task_id": "other",
                "status": "error",
            }
        )
    expected = result_query.build_rerun_targets(loaded_config=config, failures=failures)

    def unexpected_python_plan(*args: object, **kwargs: object) -> None:
        pytest.fail("Rust should plan the scope for these failures")

    monkeypatch.setattr(
        result_query, "_narrow_target_for_failure_records", unexpected_python_plan
    )
    assert (
        result_query.build_rerun_targets(
            loaded_config=config, failures=failures, native=True
        )
        == expected
    )
