"""Share structured stderr diagnostics between worker processes and the CLI."""

import json
import logging
import os
import sys

_PREFIX = "anvil-log "
_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


class WorkerFormatter(logging.Formatter):
    """Serialize each diagnostic as one line, including multiline exceptions."""

    def format(self, record: logging.LogRecord) -> str:
        """Keep stdout reserved for task results."""
        event = {
            "level": record.levelname,
            "message": record.getMessage(),
            "file": record.filename,
            "line": record.lineno,
            "exception": self.formatException(record.exc_info)
            if record.exc_info
            else None,
        }
        return _PREFIX + json.dumps(event)


def configure_worker_logging() -> None:
    """Opt into structured logs only when a parent is consuming them."""
    if os.environ.get("ANVIL_LOG_EVENTS") != "1":
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(WorkerFormatter())
    logging.basicConfig(
        level=int(os.environ.get("ANVIL_LOG_THRESHOLD", logging.INFO)),
        handlers=[handler],
        force=True,
    )
    logging.getLogger("botocore.tokens").setLevel(logging.WARNING)


def relay_diagnostic(line: str) -> None:
    """Send recognized worker logs to the active CLI handler, preserving raw stderr."""
    if line.startswith(_PREFIX):
        try:
            event = json.loads(line.removeprefix(_PREFIX))
        except json.JSONDecodeError:
            event = None
        if isinstance(event, dict) and _relay_record(event):
            return
    sys.stderr.write(line)


def _relay_record(event: dict[str, object]) -> bool:
    level = event.get("level")
    message = event.get("message")
    filename = event.get("file") or "worker"
    number = event.get("line") or 0
    exception = event.get("exception")
    if (
        not isinstance(level, str)
        or level.upper() not in _LEVELS
        or not isinstance(message, str)
        or not isinstance(filename, str)
        or not isinstance(number, int)
        or not isinstance(exception, str | None)
    ):
        return False
    logger = logging.getLogger("anvil.worker")
    severity = logging.getLevelNamesMapping()[level.upper()]
    if logger.isEnabledFor(severity):
        if exception:
            message = f"{message}\n{exception}"
        record = logger.makeRecord(
            logger.name, severity, filename, number, message, (), None, func="worker"
        )
        logger.handle(record)
    return True
