"""Collect per-invocation measurements outside the CLI process tree."""

import os
import subprocess
import sys
import time
from importlib import import_module
from pathlib import Path
from statistics import median

METRICS = ("seconds", "cpu_seconds", "cpu_percent", "peak_rss_mib", "avg_rss_mib")
INTERVAL = 0.025


def summarize(
    samples: dict[str, dict[str, list[dict]]], *, metrics: tuple[str, ...] = METRICS
) -> dict:
    """Reduce each metric independently after excluding warm-ups."""
    return {
        metric: {
            task: {
                mode: round(median(row[metric] for row in rows), 6)
                for mode, rows in modes.items()
            }
            for task, modes in samples.items()
        }
        for metric in metrics
    }


def child_cpu() -> float:
    # The runner waits for one CLI at a time. POSIX includes workers it reaped.
    if sys.platform == "win32":
        raise RuntimeError("Windows uses sampled process CPU time")
    import resource

    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def profile(
    args: list[str],
    cwd: Path,
    env: dict[str, str] | None = None,
    *,
    require_cpu: bool = True,
) -> dict:
    """Measure one CLI invocation without retaining its stdout, argv or inventory."""
    psutil = import_module("psutil")
    sampled_cpu: dict[tuple[int, float], float] = {}
    peak = 0
    area = 0.0
    before = child_cpu() if os.name == "posix" else 0.0
    start = time.perf_counter()
    with subprocess.Popen(
        args, cwd=cwd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ) as proc:
        try:
            root = psutil.Process(proc.pid)
            last = start
            while proc.poll() is None:
                rss = 0
                try:
                    processes = [root, *root.children(recursive=True)]
                except psutil.NoSuchProcess:
                    break
                for process in processes:
                    try:
                        rss += process.memory_info().rss
                        if os.name != "posix":
                            times = process.cpu_times()
                            sampled_cpu[process.pid, process.create_time()] = (
                                times.user + times.system
                            )
                    except psutil.NoSuchProcess:
                        continue
                peak = max(peak, rss)
                try:
                    proc.wait(timeout=INTERVAL)
                except subprocess.TimeoutExpired:
                    if time.perf_counter() - start >= 300:
                        raise TimeoutError("Benchmark exceeded 300 seconds") from None
                now = time.perf_counter()
                area += rss * (now - last)
                last = now
        finally:
            if proc.poll() is None:
                proc.kill()
    elapsed = time.perf_counter() - start
    if proc.returncode:
        raise RuntimeError(f"Benchmark CLI exited with status {proc.returncode}")
    cpu = child_cpu() - before if os.name == "posix" else sum(sampled_cpu.values())
    # A short process tree can finish within one Windows CPU accounting tick.
    # A memory-only measurement still has valid RSS samples in that case.
    if not peak or (require_cpu and cpu <= 0):
        raise ValueError(
            f"Missing process measurements (peak RSS {peak} bytes, CPU {cpu} s)"
        )
    return {
        "seconds": elapsed,
        "cpu_seconds": cpu,
        "cpu_percent": 100 * cpu / elapsed,
        "peak_rss_mib": peak / 2**20,
        "avg_rss_mib": area / elapsed / 2**20,
    }
