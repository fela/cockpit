from __future__ import annotations

from pathlib import Path

import pytest

EARLIER: list[Path] = []


@pytest.mark.parametrize("turn", range(3))
def test_each_test_gets_a_folder_no_earlier_test_had_and_a_passed_tests_files_are_gone(turn: int, tmp_path: Path) -> None:
    """The turns share the start of their name, which is what pytest numbers a test's folder by. Worker processes
    each keep their own EARLIER, so a turn checks the turns that ran before it in its own process."""
    for folder in EARLIER:
        assert folder != tmp_path
        assert folder.is_dir()
        assert list(folder.iterdir()) == []
    (tmp_path / "notes.txt").write_text("left by the test")
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder" / "deep.txt").write_text("left by the test")
    (tmp_path / "link").symlink_to(tmp_path / "folder")
    EARLIER.append(tmp_path)
