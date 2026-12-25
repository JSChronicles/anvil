"""Validate and compare versioned AWS release measurements."""

import argparse
import json
import math
import re
from datetime import date
from pathlib import Path

from benchmarks.metrics import METRICS
from benchmarks.reports import history as report_history
from benchmarks.run import MODES, REGIONS, TASKS, VERSION

HERE = Path(__file__).resolve().parent


def read_report(path: Path) -> dict:
    report = json.loads(path.read_text(encoding="utf-8"))
    base = {"version", "sha", "date", "regions", "repeats"}
    if (
        set(report) - base not in ({"seconds"}, set(METRICS))
        or not base <= report.keys()
    ):
        raise ValueError("Unexpected benchmark fields")
    if not re.fullmatch(VERSION, report["version"]) or not re.fullmatch(
        "[a-f0-9]{40}", report["sha"]
    ):
        raise ValueError("Invalid benchmark version or commit")
    if date.fromisoformat(report["date"]).isoformat() != report["date"]:
        raise ValueError("Invalid date")
    if report["regions"] != len(REGIONS) or report["repeats"] != 5:
        raise ValueError("Incompatible workload")
    for metric in set(report) - base:
        if set(report[metric]) != set(TASKS):
            raise ValueError("Missing or unknown task")
        for row in report[metric].values():
            if set(row) != set(MODES) or not all(
                type(value) in (float, int) and math.isfinite(value) and value > 0
                for value in row.values()
            ):
                raise ValueError(f"Invalid {metric} data")
    return report


def releases(directory: Path) -> list[dict]:
    reports = []
    for path in directory.glob("*.json"):
        report = read_report(path)
        if path.stem != report["version"]:
            raise ValueError(f"Wrong filename for {report['version']}")
        reports.append(report)
    return sorted(
        reports, key=lambda report: tuple(map(int, report["version"][1:].split(".")))
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--record", type=Path)
    parser.add_argument("--reports", type=Path)
    parser.add_argument("--tag")
    parser.add_argument("--sha")
    args = parser.parse_args()
    data = HERE / "data"
    history = releases(data)
    report_dir = data / "reports"
    if args.compare:
        current = read_report(args.compare)
        if args.reports:
            reports = report_history.read_measurement(args.reports, current["sha"])
            report_history.compare(reports, report_dir, history)
        if not history:
            print("No published baseline yet.")
            return
        last = history[-1]
        print("Comparing against", last["version"])
        for metric in METRICS:
            if metric not in last or metric not in current:
                continue
            for task in TASKS:
                for mode in MODES:
                    delta = current[metric][task][mode] / last[metric][task][mode] - 1
                    prefix = (
                        "::warning::"
                        if delta >= 0.1 and metric != "cpu_percent"
                        else ""
                    )
                    print(f"{prefix}{task} / {mode}: {delta:+.1%} {metric}")
    if args.record:
        report = read_report(args.record)
        if report["version"] != args.tag or report["sha"] != args.sha:
            raise ValueError("Measurement does not match release")
        if args.reports:
            reports = report_history.read_measurement(args.reports, report["sha"])
            report_dir.mkdir(exist_ok=True)
            destination = report_dir / f"{args.tag}.json"
            if destination.exists():
                raise FileExistsError(destination)
        with (data / f"{args.tag}.json").open("x", encoding="utf-8") as out:
            json.dump(report, out, indent=2)
            out.write("\n")
        if args.reports:
            with destination.open("x", encoding="utf-8") as out:
                json.dump(reports, out, indent=2)
                out.write("\n")


if __name__ == "__main__":
    main()
