"""Compare task records from paired offline CLI workflows."""

import json
import re
from collections import Counter


def log_lines(output: str) -> list[str]:
    """Remove terminal styling and cursor controls before matching log fields."""
    return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output).splitlines()


def compare_runs(native, python, record_property):
    def records(directory, engine):
        result = {}
        for file in (directory / "targets").glob("*.json"):
            target = json.loads(file.read_bytes())
            assert target["engine"] == target["provider_engine"] == engine
            groups: list[dict] = [
                *target["entities"],
                {"id": None, "tasks": target.get("tasks", [])},
            ]
            for entity in groups:
                for task in entity["tasks"]:
                    assert task["task_engine"] == engine
                    key = (
                        target["provider"],
                        file.stem,
                        entity["id"],
                        task["region"],
                        task["task_name"],
                    )
                    assert key not in result
                    result[key] = {
                        field: task.get(field)
                        for field in (
                            "status",
                            "actions",
                            "result",
                            "error",
                            "skip_reason",
                        )
                    }
        assert result
        return result

    expected = records(python, "python")
    actual = records(native, "rust")
    assert expected.keys() == actual.keys()
    for key in expected:
        assert expected[key] == actual[key], key
        record_property("native_comparison", f"task/{key[0]}/{key[-1]}")


def workflow_logs(output: str) -> Counter[tuple[str, str]]:
    """Strip CLI source locations and the run-specific artifact path."""
    events: Counter[tuple[str, str]] = Counter()
    for line in log_lines(output):
        match = re.fullmatch(
            r"(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+(?:\[[^]]+\.py:[^]]+:\d+\] )?(.+?)(?:  \S+\.rs:\d+)?",
            line,
        )
        if match and not match[2].startswith("Wrote run results to "):
            events[match[1], match[2]] += 1
    return events


def compare_logs(native: str, python: str, *messages: str, level: str = "INFO") -> None:
    """Check every emitted event, including tasks added to a paired workflow."""
    expected = workflow_logs(python)
    assert expected
    assert workflow_logs(native) == expected
    compare_log_fragments(native, python, *messages, level=level)


def compare_log_fragments(
    native: str, python: str, *messages: str, level: str = "INFO"
) -> None:
    """Compare event counts without depending on source paths or scheduling order."""
    python_lines = log_lines(python)
    native_lines = log_lines(native)
    for message in messages:
        expected = sum(level in line and message in line for line in python_lines)
        actual = sum(level in line and message in line for line in native_lines)
        assert expected > 0, ("missing Python log", level, message, python)
        assert actual == expected, (level, message, expected, actual, native)


def assert_provider_logs(
    output: str,
    provider: str,
    target: str,
    selected: int | None = None,
    *,
    auth: str = "passed",
    candidates: int | None = None,
    discovery_failed: bool = False,
) -> None:
    """Check one target's ordered lifecycle even when other targets run concurrently."""
    label = f"target={target} provider={provider}"
    pattern = re.compile(
        r"(Running auth check|Auth check (?:passed|failed|deferred)|Starting discovery|Discovery (?:complete|candidates|failed)) for "
        + re.escape(label)
        + r"\b( (?:count|selected)=\d+)?"
    )
    events = []
    for line in log_lines(output):
        if match := pattern.search(line):
            event = match[1] + (match[2] or "")
            level = "ERROR" if "failed" in event else "INFO"
            assert level in line, line
            events.append(event)
    expected = ["Running auth check", f"Auth check {auth}"]
    if selected is not None or discovery_failed:
        expected.append("Starting discovery")
        if candidates is not None:
            expected.append(f"Discovery candidates count={candidates}")
        expected.append(
            "Discovery failed"
            if discovery_failed
            else f"Discovery complete selected={selected}"
        )
    assert events == expected, (label, output)
