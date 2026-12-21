"""Validate and compare versioned AWS release measurements."""

import argparse
import json
import math
import re
from datetime import date
from pathlib import Path

from benchmarks.run import MODES, REGIONS, TASKS, VERSION

HERE = Path(__file__).resolve().parent


def read_report(path: Path) -> dict:
    report = json.loads(path.read_text(encoding="utf-8"))
    if set(report) != {"version", "sha", "date", "regions", "repeats", "seconds"}:
        raise ValueError("Unexpected benchmark fields")
    if not re.fullmatch(VERSION, report["version"]) or not re.fullmatch(
        "[a-f0-9]{40}", report["sha"]
    ):
        raise ValueError("Invalid benchmark version or commit")
    if date.fromisoformat(report["date"]).isoformat() != report["date"]:
        raise ValueError("Invalid date")
    if report["regions"] != len(REGIONS) or report["repeats"] != 5:
        raise ValueError("Incompatible workload")
    if set(report["seconds"]) != set(TASKS):
        raise ValueError("Missing or unknown task")
    for row in report["seconds"].values():
        if set(row) != set(MODES) or not all(
            type(value) in (float, int) and math.isfinite(value) and value > 0
            for value in row.values()
        ):
            raise ValueError("Invalid timing data")
    return report


def releases(directory: Path) -> list[dict]:
    reports = []
    for path in directory.glob("*.json"):
        report = read_report(path)
        if path.stem != report["version"]:
            raise ValueError(f"Wrong filename for {report['version']}")
        reports.append(report)
    return sorted(reports, key=lambda r: tuple(map(int, r["version"][1:].split("."))))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--record", type=Path)
    parser.add_argument("--tag")
    parser.add_argument("--sha")
    args = parser.parse_args()
    data = HERE / "data"
    history = releases(data)
    if args.compare:
        current = read_report(args.compare)
        if not history:
            print("No published baseline yet.")
            return
        last = history[-1]
        print("Comparing against", last["version"])
        for task in TASKS:
            for mode in MODES:
                delta = current["seconds"][task][mode] / last["seconds"][task][mode] - 1
                prefix = "::warning::" if delta >= 0.1 else ""
                print(f"{prefix}{task} / {mode}: {delta:+.1%} wall time")
    if args.record:
        report = read_report(args.record)
        if report["version"] != args.tag or report["sha"] != args.sha:
            raise ValueError("Measurement does not match release")
        with (data / f"{args.tag}.json").open("x", encoding="utf-8") as out:
            json.dump(report, out, indent=2)
            out.write("\n")


if __name__ == "__main__":
    main()
