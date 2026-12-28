"""Opt-in process-tree benchmark against the local AWS protocol fixture."""

import json
import os
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from statistics import median

import pytest
from test_aws_workflow import aws_environment as aws_environment

from benchmarks.metrics import profile
from benchmarks.run import CLI, MODES, checked_results, config


@pytest.fixture(autouse=True)
def fixture_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Accept simultaneous account initializations without a listen backlog bottleneck."""
    monkeypatch.setattr(ThreadingHTTPServer, "request_queue_size", 128)


@pytest.mark.skipif(
    not os.getenv("ANVIL_SCALE_OUTPUT"), reason="opt-in scaling benchmark"
)
def test_memory_scaling(tmp_path: Path, aws_environment: dict[str, str]) -> None:
    """Compare the same account and regional coverage in all three modes."""
    output = Path(os.environ["ANVIL_SCALE_OUTPUT"])
    repeats = int(os.getenv("ANVIL_SCALE_REPEATS", "5"))
    if repeats < 1 or output.exists():
        raise ValueError("Use positive repeats and a new output file")
    env = {
        **aws_environment,
        "ANVIL_PYTHON": sys.executable,
        "AWS_PROFILE": "fixture",
        "AWS_MAX_ATTEMPTS": "3",
    }
    rows = []
    for count, parallel in [(2, 4), (36, 1), (36, 4)]:
        accounts = [str(100000000000 + index) for index in range(count)]
        samples = {mode: [] for mode in MODES}
        for iteration in range(repeats + 1):
            offset = iteration % len(MODES)
            for mode in MODES[offset:] + MODES[:offset]:
                root = tmp_path / f"{count}-{parallel}-{iteration}-{mode}"
                root.mkdir()
                workflow = config(accounts[0], "noop", mode)
                target = workflow["targets"][0]
                target.update(
                    include=accounts, max_workers=10, max_parallel_regions=parallel
                )
                target["provider"]["options"]["profile"] = "fixture"
                (root / "scale.yaml").write_text(json.dumps(workflow), encoding="utf-8")
                engine = "python" if mode == "python" else "rust"
                command = [
                    str(CLI),
                    "run",
                    "--config-file",
                    "scale.yaml",
                    "--engine",
                    engine,
                    "--benchmark",
                ]
                print(root.name, flush=True)
                try:
                    metrics = profile(command, root, env, require_cpu=False)
                except RuntimeError:
                    for result_path in root.glob("results/scale/*/targets/*.json"):
                        report = json.loads(result_path.read_text(encoding="utf-8"))
                        print(
                            report.get("error"),
                            [
                                entity["error"]
                                for entity in report["entities"]
                                if entity.get("error")
                            ][:1],
                        )
                    raise
                (result,) = (root / "results/scale").glob("*/targets/benchmark.json")
                payload = json.loads(result.read_text(encoding="utf-8"))
                assert (
                    sorted(entity["id"] for entity in payload["entities"]) == accounts
                )
                for entity in payload["entities"]:
                    checked_results(
                        {**payload, "entities": [entity]}, entity["id"], "noop", mode
                    )
                if iteration:
                    samples[mode].append(metrics["peak_rss_mib"])
        rows.append(
            {
                "accounts": count,
                "parallel_regions": parallel,
                "peak_rss_mib": {
                    mode: median(values) for mode, values in samples.items()
                },
                "samples": samples,
            }
        )
    with output.open("x", encoding="utf-8") as stream:
        json.dump(
            {
                "source": "loopback-sts",
                "regions": 17,
                "max_workers": 10,
                "repeats": repeats,
                "rows": rows,
            },
            stream,
            indent=2,
        )
        stream.write("\n")
