"""Check diagnostic exchange between Python workers and the CLI."""

import logging
import sys

import pytest

from anvil._worker_logging import WorkerFormatter, relay_diagnostic


def test_relay(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """Replay exception text, severity and location without interpreting malformed lines."""
    logger = logging.getLogger("test")
    try:
        raise ValueError("device unavailable")
    except ValueError:
        record = logger.makeRecord(
            "test", logging.ERROR, "plugin.py", 12, "failed", (), sys.exc_info()
        )
    event = WorkerFormatter().format(record)
    assert len(event.splitlines()) == 1
    relay_diagnostic(event)
    (result,) = caplog.records
    assert result.levelname == "ERROR"
    assert (result.filename, result.lineno) == ("plugin.py", 12)
    assert "ValueError: device unavailable" in result.getMessage()
    relay_diagnostic('anvil-log {"level":"DEBUG","message":"hidden"}')
    assert len(caplog.records) == 1
    for raw in ("ordinary text", "anvil-log broken", "anvil-log {}"):
        relay_diagnostic(raw)
        assert capsys.readouterr().err == raw


@pytest.mark.parametrize("progress", [False, True])
def test_worker_process(caplog: pytest.LogCaptureFixture, progress: bool) -> None:
    """Keep logs separate from result JSON with and without live progress."""
    from anvil._rust_engine import _run_with_diagnostics

    caplog.set_level(logging.INFO)
    command = [
        sys.executable,
        "-c",
        """
import logging
from anvil._worker_logging import configure_worker_logging
configure_worker_logging()
logging.info("from plugin")
logging.debug("hidden")
print("{}")
""",
    ]
    process = _run_with_diagnostics(
        command, None, (lambda _event: None) if progress else None, []
    )
    assert process.returncode == 0
    assert process.stdout.strip() == "{}"
    assert caplog.messages == ["from plugin"]
