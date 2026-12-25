"""Allocate output names for built-in reports without overwriting earlier runs."""

from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from itertools import count
from pathlib import Path
from typing import TextIO


def _available(paths: tuple[Path, ...]) -> tuple[Path, ...]:
    """Use one suffix for companion files, even when only one exists."""
    for number in count():
        candidates = tuple(
            path.with_name(f"{path.stem}-{number}{path.suffix}") if number else path
            for path in paths
        )
        if not any(path.exists() or path.is_symlink() for path in candidates):
            return candidates
    raise RuntimeError("Cannot allocate report names")


@contextmanager
def report_files(
    path: Path, *, with_json: bool = False, findings: bool = False
) -> Generator[tuple[TextIO, ...]]:
    """Open a new report and optional sibling files. Remove incomplete writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    (primary,) = _available((path,))
    siblings: tuple[Path, ...] = ()
    if findings:
        siblings = (
            primary.with_name("findings.json"),
            primary.with_name("findings.csv"),
        )
    elif with_json:
        siblings = (primary.with_suffix(".json"),)
    if primary in siblings:
        raise RuntimeError("report output must be a path for the HTML page")
    created: list[Path] = []
    try:
        with ExitStack() as stack:

            def create(destination: Path) -> TextIO:
                stream = stack.enter_context(
                    destination.open(
                        "x",
                        encoding="utf-8",
                        newline="" if destination.suffix == ".csv" else None,
                    )
                )
                created.append(destination)
                return stream

            main = create(primary)
            yield (main, *(create(sibling) for sibling in _available(siblings)))
    except BaseException:
        for destination in created:
            destination.unlink(missing_ok=True)
        raise


def write_page(path: Path, content: str) -> Path:
    """Save a standalone report and return the actual destination."""
    with report_files(path) as (stream,):
        stream.write(content)
        return Path(stream.name)
