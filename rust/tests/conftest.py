"""Summarize successful parity comparisons from this pytest invocation only."""

from collections import defaultdict

import pytest

pytest.register_assert_rewrite("parity_artifacts")


def pytest_terminal_summary(terminalreporter):
    covered = defaultdict(set)
    for report in terminalreporter.stats.get("passed", ()):
        for key, value in report.user_properties:
            if isinstance(value, str):
                covered[key].add(value)
    shared = covered["shared_task"]
    if not shared:
        return
    # A universal task is recorded under its execution provider in artifacts.
    for key in tuple(covered["native_comparison"]):
        universal = "task/" + key.split("/")[-1]
        if key not in shared and universal in shared:
            covered["native_comparison"].add(universal)
    terminalreporter.write_sep("-", "Discovered task parity")
    scheduled = covered["scheduler_preview"] & covered["scheduler_failure"]
    for label, passed in (
        ("Offline preflight", covered["preflight"]),
        ("Scheduler preview and failure", scheduled),
        ("Recorded Python and native task comparisons", covered["native_comparison"]),
    ):
        terminalreporter.write_line(f"{label}   {len(passed & shared)}/{len(shared)}")
    if missing := covered["missing_counterpart"]:
        terminalreporter.write_line(
            "Missing counterparts   " + ", ".join(sorted(missing))
        )
    gaps = shared - covered["native_comparison"]
    if gaps:
        terminalreporter.write_line("No recorded native comparison in this run")
        groups = defaultdict(list)
        for task in sorted(gaps):
            _, *owner, name = task.split("/")
            groups[owner[0] if owner else "universal"].append(name)
        for provider, names in groups.items():
            detail = (
                ", ".join(names) if terminalreporter.verbosity > 0 else str(len(names))
            )
            terminalreporter.write_line(f"  {provider}   {detail}")
