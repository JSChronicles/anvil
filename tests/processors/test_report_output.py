"""Built-in reports preserve previous artifacts when generated again."""

from pathlib import Path

import pytest

from anvil.processors._output import report_files, write_page


def test_repeat_standalone(tmp_path: Path) -> None:
    output = tmp_path / "anvil.sarif"
    assert write_page(output, "first") == output
    assert write_page(output, "second") == tmp_path / "anvil-1.sarif"
    assert output.read_text() == "first"


def test_existing_json_is_preserved(tmp_path: Path) -> None:
    existing = tmp_path / "users.json"
    existing.write_text("previous", encoding="utf-8")
    with report_files(tmp_path / "users.html", with_json=True) as (page, data):
        assert Path(page.name) == tmp_path / "users.html"
        assert Path(data.name) == tmp_path / "users-1.json"
    assert existing.read_text() == "previous"


def test_incomplete_report_cleanup(tmp_path: Path) -> None:
    original = tmp_path / "findings.csv"
    original.write_text("previous", encoding="utf-8")
    with pytest.raises(OSError, match="failed"):
        with report_files(tmp_path / "dashboard.html", findings=True) as (
            page,
            data,
            csv,
        ):
            assert Path(csv.name) == tmp_path / "findings-1.csv"
            assert Path(data.name) == tmp_path / "findings-1.json"
            page.write("partial")
            raise OSError("failed")
    assert list(tmp_path.iterdir()) == [original]
    assert original.read_text() == "previous"
