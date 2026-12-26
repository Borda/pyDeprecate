"""Unit tests for the presentation-free audit gaps in :mod:`deprecate._gaps`."""

from pathlib import Path

import pytest

from deprecate._gaps import _FoundGap, _GapKind, _nested_files_gap


def test_flat_directory_has_no_gap(tmp_path: Path) -> None:
    """A flat directory has no nested-file gap.

    A project keeps its scripts directly in one directory. Every Python file is included by a plain-directory scan,
    so discovery has no omission to report.
    """
    (tmp_path / "script.py").touch()
    assert _nested_files_gap(tmp_path) is None


@pytest.mark.parametrize(
    "relative",
    [
        pytest.param("helpers/script.py", id="nested_file"),
        pytest.param("nested/pkg/__init__.py", id="nested_init"),
        pytest.param("nested/pkg/__main__.py", id="nested_main"),
    ],
)
def test_nested_file_has_gap(tmp_path: Path, relative: str) -> None:
    """A nested Python file produces the shared plain-directory omission message.

    A project adds a helper below its scripts directory, or keeps its only deprecated API in a nested initializer or
    entry point. A plain-directory scan omits it, so discovery returns a gap for an API caller or the CLI to show.
    """
    nested = tmp_path / relative
    nested.parent.mkdir(parents=True)
    nested.touch()
    assert _nested_files_gap(tmp_path) == _FoundGap(
        _GapKind.NESTED_FILES,
        "Skipping nested Python files in plain directory scan. Use an importable package layout with '__init__.py'"
        " files, or scan an importable module/package path instead.",
    )
