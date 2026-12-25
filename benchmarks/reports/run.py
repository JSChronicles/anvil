"""Compare Python and Rust built-in reports using local synthetic data."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from benchmarks.metrics import summarize
from benchmarks.reports import DATASET, METRICS
from benchmarks.reports.comparison import fingerprints
from benchmarks.reports.fixtures import REPORTS, build_run
from benchmarks.reports.measure import measure
from benchmarks.run import CLI, ROOT


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def _invoke(engine: str, processor: str, directory: Path, output: Path) -> dict:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper()
        in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP"}
    }
    env["HOME"] = env["USERPROFILE"] = str(directory)
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONUTF8"] = "1"
    if engine == "python":
        executable = sys.executable
        paths = [str(ROOT / "src")]
        if sys.platform == "win32":
            # Measure the interpreter directly. The venv launcher spawns a child.
            executable = getattr(sys, "_base_executable", sys.executable)
            paths.extend(
                path for path in sys.path if Path(path).name == "site-packages"
            )
        env["PYTHONPATH"] = os.pathsep.join(paths)
        command = [executable, "-P", "-m", "anvil.cli"]
    else:
        env["ANVIL_PYTHON"] = str(directory / "no-python")
        env["ANVIL_COMPONENT_ROOT"] = str(directory / "components")
        command = [str(CLI)]
    name = "audit.sarif" if processor == "sarif_report" else "audit.html"
    command.extend(
        [
            "results",
            "--results-dir",
            ".",
            "--processor",
            processor,
            "--output",
            f"{output.name}/{name}",
        ]
    )
    sample = measure(command, directory, env)
    sample["output_bytes"] = sum(path.stat().st_size for path in output.iterdir())
    return sample


def benchmark(processor: str, accounts: int, runs: int, root: Path) -> dict:
    """Alternate engines and compare every output against the first warm-up."""
    samples: dict[str, list[dict]] = {"python": [], "rust": []}
    baseline = None
    with tempfile.TemporaryDirectory(dir=root) as temp:
        directory = Path(temp)
        build_run(directory, processor, accounts)
        for iteration in range(runs + 1):
            for engine in reversed(samples) if iteration % 2 else samples:
                folder = directory / "reports" / f"{engine}-{iteration}"
                sample = _invoke(engine, processor, directory, folder)
                actual = fingerprints(folder, processor)
                if baseline is None:
                    baseline = actual
                if actual != baseline:
                    raise ValueError(
                        f"Report mismatch for {processor} ({engine}, pass {iteration})"
                    )
                if iteration:
                    samples[engine].append(sample)
    return samples


def main() -> None:
    """Write measurements after all comparisons pass."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--processor", choices=REPORTS)
    parser.add_argument("--accounts", type=_positive, default=50)
    parser.add_argument("--runs", type=_positive, default=5)
    parser.add_argument(
        "--workflow-output",
        type=Path,
        help="Write only aggregate metrics for release comparison",
    )
    args = parser.parse_args()
    if args.workflow_output and (
        args.processor or args.accounts != 200 or args.runs != 5
    ):
        parser.error(
            "Workflow measurements require all processors, 200 accounts and five runs"
        )
    if not CLI.is_file():
        parser.error(
            "Build Rust with cargo build --release --locked --manifest-path rust/Cargo.toml"
        )
    root = ROOT / "results" / "report-benchmarks"
    root.mkdir(parents=True, exist_ok=True)
    samples = {}
    for processor in [args.processor] if args.processor else REPORTS:
        print(f"Checking {processor}", flush=True)
        samples[processor] = benchmark(processor, args.accounts, args.runs, root)
    medians = summarize(samples, metrics=METRICS)
    print(
        f"{'Report':34} {'Engine':7} {'Wall ms':>10} {'CPU ms':>10} {'Peak MiB':>10} {'Bytes':>12}"
    )
    for processor, modes in samples.items():
        for mode in modes:
            wall, cpu, peak, size = (medians[key][processor][mode] for key in METRICS)
            print(
                f"{processor:34} {mode:7} {wall * 1000:10.2f} {cpu * 1000:10.2f} {peak:10.2f} {size:12.0f}"
            )
    if args.workflow_output:
        record = {
            "dataset": DATASET,
            "accounts": args.accounts,
            "runs": args.runs,
            "platform": sys.platform,
            "sha": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
            ).strip(),
            "medians": medians,
        }
        with args.workflow_output.open("x", encoding="utf-8") as output:
            json.dump(record, output, indent=2)
        return
    with tempfile.NamedTemporaryFile(
        mode="w",
        dir=root,
        prefix="metrics-",
        suffix=".json",
        encoding="utf-8",
        delete=False,
    ) as output:
        json.dump(
            {
                "accounts": args.accounts,
                "runs": args.runs,
                "platform": sys.platform,
                "medians": medians,
                "samples": samples,
            },
            output,
            indent=2,
        )
    print(Path(output.name).relative_to(ROOT))


if __name__ == "__main__":
    main()
