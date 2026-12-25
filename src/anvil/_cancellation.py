"""Coordinate a single CLI run with its scheduler and child engines."""

from __future__ import annotations

import logging
import os
import signal
import threading
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from types import FrameType


class RunCancellation(threading.Event):
    """Share the existing execution event and a run-local child notification."""

    def __init__(self, marker: Path) -> None:
        super().__init__()
        self.marker = marker.absolute()
        self.interrupted = False
        default = "6000" if os.getenv("GITHUB_ACTIONS") == "true" else "0"
        value = os.getenv("ANVIL_CANCEL_TIMEOUT_MS", default)
        if not value.isascii() or not value.isdigit() or int(value) > 0xFFFFFFFF:
            raise ValueError("ANVIL_CANCEL_TIMEOUT_MS must be an unsigned integer")
        self.timeout = int(value) / 1000

    def interrupt(self, signum: int, frame: FrameType | None) -> None:
        # Python can deliver a signal while the main thread holds an Event lock.
        self.interrupted = True

    def is_set(self) -> bool:
        return self.interrupted or super().is_set()

    def monitor(self, done: threading.Event) -> None:
        """Keep signal handling free of locks, logging and filesystem operations."""
        while not done.wait(0.02):
            if self.marker.exists():
                self.set()
                break
            if self.is_set():
                self.set()
                try:
                    self.marker.touch(exist_ok=False)
                except FileExistsError:
                    pass
                except OSError as error:
                    logging.getLogger(__name__).error(
                        "Could not notify child engine of cancellation: %s", error
                    )
                break
        if self.timeout and not done.wait(self.timeout):
            # The journal already contains each flushed entity. Leave pending
            # requests unconfirmed instead of fabricating a completed summary.
            try:
                self.marker.with_suffix(".timeout").touch()
            finally:
                os._exit(130)


current: ContextVar[RunCancellation | None] = ContextVar("cancellation", default=None)


def child_environment() -> dict[str, str]:
    """Only pass the current run's marker to scheduler subprocesses."""
    event = current.get()
    return {"ANVIL_CANCEL_FILE": str(event.marker)} if event else {}


@contextmanager
def cancellation_scope(marker: Path) -> Generator[RunCancellation]:
    """Stop admission on interrupt and restore the caller's handlers on exit."""
    event = RunCancellation(marker)
    done = threading.Event()
    monitor = threading.Thread(target=event.monitor, args=(done,), daemon=True)
    handlers = {}
    with current.set(event):
        monitor.start()
        try:
            if threading.current_thread() is threading.main_thread():
                for number in (
                    signal.SIGINT,
                    getattr(signal, "SIGBREAK", None)
                    if os.name == "nt"
                    else signal.SIGTERM,
                ):
                    if number is not None:
                        handlers[number] = signal.signal(number, event.interrupt)
            yield event
        finally:
            for number, handler in handlers.items():
                signal.signal(number, handler)
            done.set()
            monitor.join()
