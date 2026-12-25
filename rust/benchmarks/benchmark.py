"""Compare the three local Anvil noop paths on Windows."""

from __future__ import annotations

import argparse
import ctypes as ct
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from ctypes import wintypes as wt
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from time import perf_counter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator

HERE = Path(__file__).resolve().parent


class JobAccounting(ct.Structure):
    """JOBOBJECT_BASIC_ACCOUNTING_INFORMATION."""

    _fields_ = [
        ("user_time", ct.c_int64),
        ("kernel_time", ct.c_int64),
        ("period_user_time", ct.c_int64),
        ("period_kernel_time", ct.c_int64),
        ("page_faults", wt.DWORD),
        ("total_processes", wt.DWORD),
        ("active_processes", wt.DWORD),
        ("terminated_processes", wt.DWORD),
    ]


class JobLimits(ct.Structure):
    """JOBOBJECT_BASIC_LIMIT_INFORMATION."""

    _fields_ = [
        ("process_time_limit", ct.c_int64),
        ("job_time_limit", ct.c_int64),
        ("flags", wt.DWORD),
        ("minimum_working_set", ct.c_size_t),
        ("maximum_working_set", ct.c_size_t),
        ("active_process_limit", wt.DWORD),
        ("affinity", ct.c_size_t),
        ("priority", wt.DWORD),
        ("scheduling_class", wt.DWORD),
    ]


class JobMemory(ct.Structure):
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION."""

    _fields_ = [
        ("basic_limits", JobLimits),
        ("io_counters", ct.c_uint64 * 6),
        ("process_memory_limit", ct.c_size_t),
        ("job_memory_limit", ct.c_size_t),
        ("peak_process_memory", ct.c_size_t),
        ("peak_job_memory", ct.c_size_t),
    ]


@contextmanager
def process_job() -> Generator[tuple[ct.WinDLL, int]]:
    """Create a Windows job that tracks CPU and memory across descendants."""
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = (wt.LPVOID, wt.LPCWSTR)
    kernel.CreateJobObjectW.restype = wt.HANDLE
    kernel.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
    kernel.OpenProcess.restype = wt.HANDLE
    kernel.AssignProcessToJobObject.argtypes = (wt.HANDLE, wt.HANDLE)
    kernel.AssignProcessToJobObject.restype = wt.BOOL
    kernel.QueryInformationJobObject.argtypes = (
        wt.HANDLE,
        ct.c_int,
        wt.LPVOID,
        wt.DWORD,
        wt.LPVOID,
    )
    kernel.QueryInformationJobObject.restype = wt.BOOL
    kernel.SetInformationJobObject.argtypes = (wt.HANDLE, ct.c_int, wt.LPVOID, wt.DWORD)
    kernel.SetInformationJobObject.restype = wt.BOOL
    kernel.CloseHandle.argtypes = (wt.HANDLE,)
    kernel.CloseHandle.restype = wt.BOOL

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ct.WinError(ct.get_last_error())
    try:
        limits = JobMemory()
        limits.basic_limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(
            job, 9, ct.byref(limits), ct.sizeof(limits)
        ):
            raise ct.WinError(ct.get_last_error())
        yield kernel, job
    finally:
        kernel.CloseHandle(job)


@dataclass(frozen=True, slots=True)
class Sample:
    """Metrics for one runner process and its descendants."""

    wall_seconds: float
    startup_seconds: float
    execution_seconds: float
    cpu_seconds: float
    peak_mib: float
    processes: int
    worker_requests: int


def measure(
    command: list[str], environment: dict[str, str]
) -> tuple[Sample, list[dict[str, object]]]:
    """Run one sample and gather Windows job accounting after it exits."""
    with process_job() as (kernel, job):
        started = perf_counter()
        with (
            ThreadPoolExecutor(max_workers=1) as reader,
            subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=environment,
            ) as process,
        ):
            assert process.stdin is not None and process.stdout is not None
            try:
                # Every runner waits for "prepare" before starting workers.
                handle = kernel.OpenProcess(0x101, False, process.pid)
                if not handle:
                    raise ct.WinError(ct.get_last_error())
                try:
                    if not kernel.AssignProcessToJobObject(job, handle):
                        raise ct.WinError(ct.get_last_error())
                finally:
                    kernel.CloseHandle(handle)
                process.stdin.write("prepare\n")
                process.stdin.flush()
                ready = (
                    reader.submit(process.stdout.readline).result(timeout=120).rstrip()
                )
                startup_seconds = perf_counter() - started
                if ready != "ready":
                    raise RuntimeError(f"unexpected runner response: {ready!r}")
                output, _ = process.communicate("run\n", timeout=120)
            except BaseException:
                process.kill()
                process.wait()
                raise
            wall_seconds = perf_counter() - started
        if process.returncode:
            raise RuntimeError(f"{command[0]} exited with status {process.returncode}")

        accounting = JobAccounting()
        memory = JobMemory()
        for info_class, info in ((1, accounting), (9, memory)):
            if not kernel.QueryInformationJobObject(
                job, info_class, ct.byref(info), ct.sizeof(info), None
            ):
                raise ct.WinError(ct.get_last_error())

    response = json.loads(output)
    return (
        Sample(
            wall_seconds=wall_seconds,
            startup_seconds=startup_seconds,
            execution_seconds=response["execution_seconds"],
            cpu_seconds=(accounting.user_time + accounting.kernel_time) / 10_000_000,
            peak_mib=memory.peak_job_memory / (1024 * 1024),
            processes=accounting.total_processes,
            worker_requests=response.get("worker_requests", 0),
        ),
        response["tasks"],
    )


def positive(value: str) -> int:
    """Require a positive count for every benchmark dimension."""
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("must be at least one")
    return count


def main() -> None:
    """Benchmark matched fixtures and fail if any task result differs."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--targets", nargs="+", type=positive, default=[1, 1000])
    parser.add_argument("--regions", type=positive, default=8)
    parser.add_argument("--workers", nargs="+", type=positive, default=[1, 4])
    parser.add_argument("--repeats", type=positive, default=5)
    parser.add_argument("--batch-size", type=positive, default=32)
    parser.add_argument(
        "--live", action="store_true", help="Pass dry_run=false to the local task"
    )
    parser.add_argument(
        "--binary",
        type=Path,
        default=HERE.parent / "target/release/examples/noop-scheduler.exe",
    )
    parser.add_argument(
        "--plugin",
        type=Path,
        default=HERE.parent / "target/release/anvil-noop-plugin.exe",
    )
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Windows job accounting is required")
    if args.batch_size < 2:
        parser.error(
            "--batch-size must be at least two to compare with single-task dispatch"
        )
    binary = args.binary.resolve()
    if not binary.is_file():
        parser.error(f"build the Rust release binary first: {binary}")
    plugin = args.plugin.resolve()
    if not plugin.is_file():
        parser.error(f"build the example Rust task executable first: {plugin}")

    # Use the real interpreter so the Windows venv launcher cannot start an
    # untracked child before our job assignment. Keep the current import paths.
    python = str(Path(sys.base_prefix) / "python.exe")
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))}
    script = str(HERE / "runner.py")
    modes = (
        "Python -> Python",
        "Rust built-in",
        f"Rust executable ({args.batch_size})",
        "Rust -> Python (1)",
        f"Rust -> Python ({args.batch_size})",
    )
    for target_count in args.targets:
        for workers in dict.fromkeys(
            min(count, target_count) for count in args.workers
        ):
            fixture = [
                str(target_count),
                str(args.regions),
                str(workers),
                str(not args.live).lower(),
            ]
            commands = (
                [python, script, *fixture],
                [str(binary), *fixture],
                [str(binary), *fixture, "--worker", str(args.batch_size), str(plugin)],
                [str(binary), *fixture, "--worker", "1", python, script, "worker"],
                [
                    str(binary),
                    *fixture,
                    "--worker",
                    str(args.batch_size),
                    python,
                    script,
                    "worker",
                ],
            )
            samples: list[list[Sample]] = [[] for _ in commands]
            task_count = target_count * args.regions
            targets_per_batch = args.batch_size // args.regions
            if targets_per_batch:
                batched_requests = (
                    target_count + targets_per_batch - 1
                ) // targets_per_batch
            else:
                batched_requests = target_count * (
                    (args.regions + args.batch_size - 1) // args.batch_size
                )
            expected_requests = (0, 0, batched_requests, task_count, batched_requests)
            expected = None
            for repeat in range(args.repeats):
                for offset in range(len(commands)):
                    index = (repeat + offset) % len(commands)
                    sample, tasks = measure(commands[index], environment)
                    process_count = 1 + workers if index >= 2 else 1
                    if sample.processes != process_count:
                        raise RuntimeError(
                            f"{modes[index]} tracked {sample.processes} processes, "
                            f"expected {process_count}"
                        )
                    if sample.worker_requests != expected_requests[index]:
                        raise RuntimeError(
                            f"{modes[index]} sent {sample.worker_requests} worker requests, "
                            f"expected {expected_requests[index]}"
                        )
                    if len(tasks) != task_count or any(
                        task["status"] != "success" for task in tasks
                    ):
                        raise RuntimeError(
                            f"{modes[index]} failed the {task_count}-task fixture"
                        )
                    if expected is None:
                        expected = tasks
                    if tasks != expected:
                        raise RuntimeError(
                            f"{modes[index]} disagreed with the Python baseline"
                        )
                    samples[index].append(sample)

            print(
                f"\n{task_count:,} tasks, {workers} worker(s), {args.repeats} sample(s)"
            )
            print(
                f"{'Path':<23} {'Wall ms':>9} {'Start ms':>9} {'Exec ms':>9}"
                f" {'CPU ms':>9} {'Peak MiB':>9} {'Tasks/s':>10} {'IPC calls':>9}"
            )
            for mode, group in zip(modes, samples, strict=True):
                execution = median(item.execution_seconds for item in group)
                print(
                    f"{mode:<23} {1000 * median(item.wall_seconds for item in group):9.2f}"
                    f" {1000 * median(item.startup_seconds for item in group):9.2f}"
                    f" {1000 * execution:9.2f} {1000 * median(item.cpu_seconds for item in group):9.2f}"
                    f" {median(item.peak_mib for item in group):9.2f} {task_count / execution:10.0f}"
                    f" {group[0].worker_requests:9,d}"
                )


if __name__ == "__main__":
    main()
