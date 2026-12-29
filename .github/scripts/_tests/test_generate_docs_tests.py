"""Tests of the script behind ``make docs-tests``, which builds the example tests from the documentation."""

import os
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "generate_docs_tests.py"
_SPEC = spec_from_file_location("generate_docs_tests", _SCRIPT)
assert _SPEC is not None
assert _SPEC.loader is not None
_GENERATOR = module_from_spec(_SPEC)
_SPEC.loader.exec_module(_GENERATOR)

_EXAMPLE_PAGE = "# Page\n\n```python\nprint(1)\n```\n"


class TestDocsTestGenerator:
    """Behaviour of the script behind ``make docs-tests`` that builds the example tests from the pages."""

    @pytest.fixture
    def project(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Create a minimal repository root with a README and the two test output folders, then work inside it."""
        (tmp_path / "docs").mkdir()
        (tmp_path / "tests" / "docs").mkdir(parents=True)
        (tmp_path / "tests" / "integration").mkdir()
        (tmp_path / "README.md").write_text(_EXAMPLE_PAGE, encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        return tmp_path

    def test_writes_lf_test_for_readme_and_each_page(self, project: Path) -> None:
        """Build one example test per page, with the README test next to the integration tests.

        A maintainer runs ``make docs-tests`` after editing a nested page whose name has a dash. The page must become a
        flat ``test_<path>.py`` file and every written test must use LF line endings only.

        """
        (project / "docs" / "usage").mkdir()
        guide = _EXAMPLE_PAGE.replace("print(1)", "print(2)")
        (project / "docs" / "usage" / "intro-guide.md").write_text(guide, encoding="utf-8")
        (project / "docs" / "_hidden.md").write_text(_EXAMPLE_PAGE, encoding="utf-8")
        _GENERATOR.main()
        page_test = project / "tests" / "docs" / "test_usage_intro_guide.py"
        readme_test = project / "tests" / "integration" / "test_readme.py"
        for generated, example in ((page_test, b"print(2)"), (readme_test, b"print(1)")):
            content = generated.read_bytes()
            assert b"\r" not in content
            # one test function that holds the example of its own page
            assert content.count(b"\ndef test_") == 1
            assert content.count(b"print(") == content.count(example) == 1
        assert sorted(path.name for path in (project / "tests" / "docs").glob("test_*.py")) == [page_test.name]

    def test_retires_stale_tests_and_keeps_other_files(self, project: Path) -> None:
        """Remove the test of a page that was deleted while leaving the tracked helper files in place.

        A page is renamed, so its old generated test no longer has a source. The old test must go, because it would fail
        or test a page that no longer exists. The tracked ``conftest.py`` next to it, and any file that is not a
        generated Python test, must survive.

        """
        (project / "docs" / "kept.md").write_text(_EXAMPLE_PAGE, encoding="utf-8")
        output = project / "tests" / "docs"
        for name in ("test_gone.py", "conftest.py", "test_widget.cjs"):
            (output / name).write_text("# marker\n", encoding="utf-8")
        _GENERATOR.main()
        assert not (output / "test_gone.py").exists()
        assert (output / "test_kept.py").is_file()
        assert (output / "conftest.py").read_text(encoding="utf-8") == "# marker\n"
        assert (output / "test_widget.cjs").is_file()

    @pytest.mark.parametrize(
        "directory",
        [pytest.param("docs", id="page-tests"), pytest.param("integration", id="readme-test")],
    )
    def test_refuses_linked_output_directory(self, project: Path, directory: str) -> None:
        """Reject a redirected output directory before replacing or retiring tests.

        A contributor links a test directory to a shared tree. Neither the README test nor stale page tests in that tree
        should change when the documentation examples are regenerated.

        """
        destination = project / "tests" / directory
        shared = project / "shared"
        destination.rename(shared)
        try:
            destination.symlink_to(shared, target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
            pytest.skip("Creating directory links requires the Windows symbolic link privilege")
        readme = project / "tests/integration/test_readme.py"
        stale = project / "tests/docs/test_stale.py"
        readme.write_bytes(b"previous")
        stale.write_bytes(b"keep")

        with pytest.raises(ValueError, match=f"tests.{directory} must be a real directory"):
            _GENERATOR.main()
        assert readme.read_bytes() == b"previous"
        assert stale.read_bytes() == b"keep"

    def test_replaces_link_without_changing_original(self, project: Path) -> None:
        """Keep unrelated content intact when a generated filename links to another file.

        A contributor has a hard link in the output directory. Opening the existing entry for writing would truncate
        both names even if the script checked for symbolic links first.

        """
        marker = project / "marker"
        marker.write_bytes(b"keep")
        page_test = project / "tests/docs/test_intro.py"
        os.link(marker, page_test)
        (project / "docs/intro.md").write_text(_EXAMPLE_PAGE, encoding="utf-8")
        _GENERATOR.main()
        assert marker.read_bytes() == b"keep"
        assert b"print(1)" in page_test.read_bytes()

    def test_failed_scan_preserves_previous_outputs(self, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Leave generated tests intact when listing a documentation directory fails.

        A local permissions change hides an entire topic. Its tests must survive, and even the readable README must wait
        until the generator has a complete list of pages.

        """
        usage = Path("docs/usage")
        usage.mkdir()
        (usage / "intro.md").write_text(_EXAMPLE_PAGE, encoding="utf-8")
        page_test = project / "tests/docs/test_usage_intro.py"
        readme_test = project / "tests/integration/test_readme.py"
        page_test.write_bytes(b"previous page")
        readme_test.write_bytes(b"previous README")
        scandir = os.scandir

        def _refuse_usage(path: Any) -> Any:  # noqa: ANN401
            if Path(path) == usage:
                raise PermissionError("listing denied")
            return scandir(path)

        monkeypatch.setattr(os, "scandir", _refuse_usage)
        with pytest.raises(PermissionError, match="listing denied"):
            _GENERATOR.main()
        assert page_test.read_bytes() == b"previous page"
        assert readme_test.read_bytes() == b"previous README"

    def test_keeps_regenerated_test_after_case_only_rename(self, project: Path) -> None:
        """Keep exactly one updated test after a page name changes case.

        A maintainer lowercases a page name. On case-insensitive volumes the old spelling can still resolve to the new
        output when the generator prunes obsolete files.

        """
        output = project / "tests/docs"
        (output / "test_Current.py").write_bytes(b"previous")
        (project / "docs/current.md").write_text(_EXAMPLE_PAGE, encoding="utf-8")
        _GENERATOR.main()
        assert b"print(1)" in (output / "test_current.py").read_bytes()
        assert len(list(output.glob("test_*.py"))) == 1

    @pytest.mark.parametrize(
        "second",
        [
            pytest.param("a_b.md", id="normalized-slug"),
            pytest.param("A_b.md", id="case-insensitive-slug"),
        ],
    )
    def test_rejects_pages_that_share_one_test_file(self, project: Path, second: str) -> None:
        """Refuse two pages whose names flatten to the same test file instead of silently overwriting one.

        A page ``a-b.md`` and a page ``a_b.md`` both become ``test_a_b.py``, even with different case on some volumes.
        The script must name the conflict so the maintainer renames one page.

        """
        (project / "docs" / "a-b.md").write_text(_EXAMPLE_PAGE, encoding="utf-8")
        (project / "docs" / second).write_text(_EXAMPLE_PAGE, encoding="utf-8")
        with pytest.raises(ValueError, match="generate the same test file"):
            _GENERATOR.main()

    def test_requires_docs_directory(self, project: Path) -> None:
        """Stop with a clear message when run outside the repository root.

        A maintainer runs the script from a subfolder where there is no ``docs`` directory. The script must fail instead
        of producing no tests and deleting the existing ones.

        """
        (project / "docs").rmdir()
        stale = project / "tests" / "docs" / "test_existing.py"
        stale.write_text("# marker\n", encoding="utf-8")
        with pytest.raises(FileNotFoundError, match="docs directory"):
            _GENERATOR.main()
        assert stale.is_file()
