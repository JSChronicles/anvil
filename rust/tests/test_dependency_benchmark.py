"""Opt-in cold and warm provider measurements with local wheels and AWS responses."""

import json
import os
import sys
from pathlib import Path

import pytest
import test_aws_workflow as aws
from test_provider_dependencies import offline_plugin

from benchmarks.metrics import profile, summarize
from benchmarks.run import CLI

aws_environment = aws.aws_environment
workflow_config = aws.workflow_config


@pytest.mark.skipif(
    not os.getenv("ANVIL_DEPENDENCY_BENCHMARK"), reason="opt-in provider benchmark"
)
def test_provider_environments(
    workflow_config: Path, aws_environment: dict[str, str]
) -> None:
    """Compare fresh installs with reuse of the same install for each CLI engine."""
    root = workflow_config.parent
    offline_plugin(root)
    aws.configure_aws(
        workflow_config, regions=["us-east-1"], tasks=[{"name": "check_sdk"}]
    )
    samples = {}
    for repeat in range(5):
        for engine in ("rust", "python"):
            cache = root / f"{repeat}-{engine}"
            environment = {
                **aws_environment,
                "ANVIL_PYTHON": sys.executable,
                "PYTHONPATH": os.pathsep.join([str(root), str(aws.ROOT / "src")]),
                "ANVIL_DEPENDENCY_DIR": str(cache),
                "UV_NO_INDEX": "1",
                "UV_OFFLINE": "1",
                "UV_FIND_LINKS": root.as_uri(),
                "UV_CACHE_DIR": str(root / f"{cache.name}-uv"),
            }
            for phase in ("cold", "warm"):
                command = [
                    str(CLI),
                    "run",
                    "--config-file",
                    workflow_config.name,
                    "--benchmark",
                    "--dry-run",
                    "--engine",
                    engine,
                    "--dependencies",
                    "auto",
                    "--progress",
                    "bar",
                ]
                before = set((root / "results/mixed").glob("*/summary.json"))
                sample = profile(command, root, environment)
                (summary,) = (
                    set((root / "results/mixed").glob("*/summary.json")) - before
                )
                sample["setup"] = json.loads(summary.read_bytes())["benchmark"][
                    "dependency_preparation_seconds"
                ]
                (target,) = (summary.parent / "targets").glob("*.json")
                result = json.loads(target.read_bytes())["entities"][0]["tasks"][0][
                    "result"
                ]
                assert result["installed"]
                if engine == "rust":
                    prefix = Path(result["prefix"])
                    assert prefix.parent.samefile(cache)
                samples.setdefault(phase, {}).setdefault(engine, []).append(sample)
    medians = summarize(
        samples, metrics=("setup", "seconds", "cpu_seconds", "peak_rss_mib")
    )
    with Path(os.environ["ANVIL_DEPENDENCY_BENCHMARK"]).open(
        "x", encoding="utf-8"
    ) as output:
        json.dump({"samples": samples, "medians": medians}, output, indent=2)
