"""Measure short, single-process report commands with OS counters."""

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _windows(process: subprocess.Popen) -> tuple[float, float]:
    import ctypes
    from ctypes import wintypes

    class Memory(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD),
            ("faults", wintypes.DWORD),
            ("peak", ctypes.c_size_t),
            ("rest", ctypes.c_size_t * 7),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = wintypes.HANDLE(int(getattr(process, "_handle")))
    memory = Memory()
    memory.size = ctypes.sizeof(memory)
    times = [ctypes.c_ulonglong() for _ in range(4)]
    if not kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.K32GetProcessMemoryInfo(handle, ctypes.byref(memory), memory.size):
        raise ctypes.WinError(ctypes.get_last_error())
    return (times[2].value + times[3].value) / 10_000_000, memory.peak / 2**20


def measure(
    command: list[str], directory: Path, env: dict[str, str]
) -> dict[str, float]:
    """Measure just the CLI, excluding fixture generation and parity checks."""
    with tempfile.TemporaryFile(dir=directory) as log:
        return _measure(command, directory, env, log)


def _measure(
    command: list[str], directory: Path, env: dict[str, str], log
) -> dict[str, float]:
    start = time.perf_counter()
    with subprocess.Popen(
        command,
        cwd=directory,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=log,
    ) as process:
        if sys.platform == "win32":
            process.wait(timeout=300)
            elapsed = time.perf_counter() - start
            cpu, peak = _windows(process)
        else:
            _, status, usage = os.wait4(process.pid, 0)
            elapsed = time.perf_counter() - start
            process.returncode = os.waitstatus_to_exitcode(status)
            cpu = usage.ru_utime + usage.ru_stime
            peak = usage.ru_maxrss / (2**20 if sys.platform == "darwin" else 1024)
        if process.returncode:
            log.seek(0)
            detail = log.read().decode(errors="replace").strip()
            raise RuntimeError(
                f"Report command exited with status {process.returncode}\n{detail}"
            )
    if not peak:
        raise ValueError("Missing peak memory measurement")
    return {"seconds": elapsed, "cpu_seconds": cpu, "peak_rss_mib": peak}
