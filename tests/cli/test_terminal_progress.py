from __future__ import annotations

import logging
import subprocess
import sys
from io import StringIO

import pytest
from rich.console import Console
from rich.logging import RichHandler

from anvil.progress import ProgressEvent, ProgressPhase, ProgressTarget
from anvil.terminal import ProgressMode, TerminalProgress, interactive_progress_enabled


def test_noninteractive_cli_skips_rich_imports() -> None:
    """Exercise startup in a fresh interpreter without pytest's Rich imports."""
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from anvil import cli
from anvil import _dependencies
assert cli._configure_cli_logging(log_level="INFO", progress_mode=cli.ProgressMode.OFF) is None
assert not {"rich.console", "rich.live", "rich.logging"}.intersection(sys.modules)
""",
        ],
        check=True,
    )


@pytest.mark.parametrize(
    ("mode", "stream_is_terminal", "environment", "expected"),
    [
        (ProgressMode.AUTO, True, {}, True),
        (ProgressMode.AUTO, False, {}, False),
        (ProgressMode.AUTO, True, {"CI": "true"}, False),
        (ProgressMode.AUTO, True, {"TERM": "dumb"}, False),
        (ProgressMode.BAR, False, {"CI": "true"}, True),
        (ProgressMode.OFF, True, {}, False),
    ],
)
def test_interactive_progress_selection(
    mode, stream_is_terminal, environment, expected
):
    assert (
        interactive_progress_enabled(
            mode=mode, stream_is_terminal=stream_is_terminal, environment=environment
        )
        is expected
    )


def _target(*, dry_run: bool = False) -> ProgressTarget:
    return ProgressTarget(
        index=0,
        name="production",
        provider="aws",
        provider_display_name="AWS",
        mode="organization",
        dry_run=dry_run,
    )


def test_terminal_progress_renders_headers_bar_and_completion():
    output = StringIO()
    console = Console(file=output, color_system=None, width=100)
    progress = TerminalProgress(console=console)

    progress.handle(
        ProgressEvent(
            target=_target(), phase=ProgressPhase.EXECUTING, completed=61, total=100
        )
    )
    console.print(progress._render())
    progress.handle(
        ProgressEvent(
            target=_target(),
            phase=ProgressPhase.COMPLETED,
            completed=100,
            total=100,
            duration_seconds=8.2,
        )
    )
    console.print(progress._render())

    rendered = output.getvalue()
    assert rendered.splitlines()[0].strip() == ""
    assert "PROVIDER" in rendered
    assert "TARGET" in rendered
    assert "MODE" in rendered
    assert "DRY RUN" in rendered
    assert "PROGRESS" in rendered
    assert "AWS" in rendered
    assert "production" in rendered
    assert "organization" in rendered
    assert "false" in rendered
    assert "61/100" in rendered
    assert "✓ complete · 8.2s" in rendered


def test_terminal_progress_renders_queued_target():
    output = StringIO()
    console = Console(file=output, color_system=None, width=100)
    progress = TerminalProgress(console=console)

    progress.handle(ProgressEvent(target=_target(), phase=ProgressPhase.QUEUED))
    console.print(progress._render())

    assert "○ queued" in output.getvalue()


def test_terminal_progress_marks_dry_run_targets():
    output = StringIO()
    console = Console(file=output, color_system=None, width=100)
    progress = TerminalProgress(console=console)

    progress.handle(
        ProgressEvent(
            target=_target(dry_run=True), phase=ProgressPhase.EXECUTING, total=1
        )
    )
    console.print(progress._render())

    rendered = output.getvalue()
    assert "DRY RUN" in rendered
    assert "true" in rendered


def test_terminal_progress_coordinates_logging_with_live_display():
    output = StringIO()
    console = Console(file=output, color_system=None, force_terminal=True, width=100)
    progress = TerminalProgress(console=console)
    logger = logging.getLogger("tests.terminal-progress")
    logger.handlers = [
        RichHandler(console=console, markup=False, show_time=False, show_path=False)
    ]
    logger.propagate = False
    logger.setLevel(logging.INFO)

    try:
        with progress:
            progress.handle(
                ProgressEvent(target=_target(), phase=ProgressPhase.RESOLVING)
            )
            logger.warning("Region unavailable")
    finally:
        logger.handlers.clear()
        logger.propagate = True

    rendered = output.getvalue()
    assert "Region unavailable" in rendered
    assert "resolving" in rendered
    assert "production" in rendered
