"""Compare task records from paired offline CLI workflows."""

import json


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


def compare_logs(native: str, python: str, *messages: str, level: str = "INFO") -> None:
    """Compare event counts without depending on source paths or scheduling order."""
    for message in messages:
        expected = sum(
            level in line and message in line for line in python.splitlines()
        )
        actual = sum(level in line and message in line for line in native.splitlines())
        assert expected > 0, ("missing Python log", level, message, python)
        assert actual == expected, (level, message, expected, actual, native)
