"""Validate synthetic report medians and compare compatible releases."""

import json
import math
import os
from pathlib import Path

from benchmarks.reports import DATASET, METRICS
from benchmarks.reports.fixtures import REPORTS

# Suppress noise from small changes in fast reports.
MIN_CHANGE = {"seconds": 0.010, "cpu_seconds": 0.010, "peak_rss_mib": 1.0}


def read_measurement(path: Path, sha: str) -> dict:
    """Accept only aggregate measurements from the expected release workload."""
    record = json.loads(path.read_bytes())
    expected = {
        "dataset": DATASET,
        "accounts": 200,
        "runs": 5,
        "platform": "linux",
        "sha": sha,
    }
    if set(record) != {*expected, "medians"} or any(
        type(record[key]) is not type(value) or record[key] != value
        for key, value in expected.items()
    ):
        raise ValueError("Incompatible report workload or commit")
    medians = record["medians"]
    if not isinstance(medians, dict) or set(medians) != set(METRICS):
        raise ValueError("Invalid report metrics")
    for metric, processors in medians.items():
        if not isinstance(processors, dict) or set(processors) != set(REPORTS):
            raise ValueError("Missing or unknown report")
        for engines in processors.values():
            if (
                not isinstance(engines, dict)
                or set(engines) != {"python", "rust"}
                or not all(
                    type(value) in (int, float) and math.isfinite(value) and value > 0
                    for value in engines.values()
                )
            ):
                raise ValueError(f"Invalid report {metric}")
    return record


def compare(current: dict, directory: Path, releases: list[dict]) -> None:
    """Summarize both engines and warn on meaningful increases."""
    baseline = None
    heading = "No compatible report baseline yet."
    for release in reversed(releases):
        path = directory / f"{release['version']}.json"
        if not path.exists() or json.loads(path.read_bytes())["dataset"] != DATASET:
            continue
        baseline = read_measurement(path, release["sha"])["medians"]
        heading = f"Compared with {release['version']}."
        break

    lines = [
        "## Report benchmarks",
        heading,
        "",
        "| Report | Engine | Wall ms | CPU ms | Peak MiB | Bytes |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for processor in REPORTS:
        for engine in ("python", "rust"):
            cells = [processor, engine]
            for metric in METRICS:
                value = current["medians"][metric][processor][engine]
                display = (
                    f"{value * 1000:.2f}"
                    if metric.endswith("seconds")
                    else f"{value:,.2f}"
                )
                if metric == "output_bytes":
                    display = f"{value:,.0f}"
                if baseline:
                    prior = baseline[metric][processor][engine]
                    delta = value / prior - 1
                    display += f" ({delta:+.1%})"
                    if (
                        metric in MIN_CHANGE
                        and round(value - prior, 6) >= MIN_CHANGE[metric]
                        and round(delta, 10) >= 0.10
                    ):
                        print(
                            f"::warning::{processor} / {engine}: {delta:+.1%} {metric}"
                        )
                cells.append(display)
            lines.append("| " + " | ".join(cells) + " |")
    summary = "\n".join(lines) + "\n"
    print(summary)
    if destination := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(destination).open("a", encoding="utf-8") as output:
            output.write(summary)
