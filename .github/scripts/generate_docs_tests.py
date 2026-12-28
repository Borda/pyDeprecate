"""Generate the README and documentation example tests from the repository root.

The Makefile and CI use the same phmdoctest settings. Build all outputs in memory before replacing generated files so an
unreadable page cannot silently leave the suite partially refreshed.

"""

import os
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

from phmdoctest.main import testfile


def _pages(docs: Path) -> Iterator[Path]:
    """Walk visible pages and propagate scan failures before any generated tests are retired."""

    def _raise_error(error: OSError) -> None:
        raise error

    for root, directories, files in os.walk(docs, onerror=_raise_error):
        directories[:] = [name for name in directories if not name.startswith("_")]
        for name in files:
            if not name.startswith("_") and Path(name).match("*.md"):
                yield Path(root) / name


def main() -> None:
    """Refresh all example tests and retire only generated files whose pages disappeared."""
    docs = Path("docs")
    if not docs.is_dir():
        raise FileNotFoundError("Run from the repository root with the docs directory present")
    output = Path("tests/docs")
    readme_test = Path("tests/integration/test_readme.py")
    root = Path.cwd().resolve()
    # A linked directory would aim the writes and the stale-file removal below at a place outside this checkout.
    for directory in (output, readme_test.parent):
        if directory.resolve() != root / directory:
            raise ValueError(f"{directory} must be a real directory of this checkout, not a link to another place")
    pages = {readme_test: Path("README.md")}
    destinations: dict[str, Path] = {}
    for page in sorted(_pages(docs)):
        relative = page.relative_to(docs)
        slug = relative.with_suffix("").as_posix().replace("/", "_").replace("-", "_")
        destination = output / f"test_{slug}.py"
        # Reject collisions on every host so a checkout also works on case-insensitive volumes.
        key = destination.name.casefold()
        if key in destinations:
            raise ValueError(f"{page} and {pages[destinations[key]]} generate the same test file")
        destinations[key] = destination
        pages[destination] = page

    tests = {dest: testfile(markdown_file=page.as_posix(), skips=["phmdoctest:skip"]) for dest, page in pages.items()}
    for dest, content in tests.items():
        # Replace the entry without opening an existing link. Close the LF-only file before renaming on Windows.
        with TemporaryDirectory(dir=dest.parent) as staging:
            fresh = Path(staging) / dest.name
            fresh.write_bytes(content.encode("utf-8"))
            fresh.replace(dest)
    for stale in output.glob("test_*.py"):
        # A case-only rename can leave the old spelling pointing to the freshly generated file.
        current = destinations.get(stale.name.casefold())
        if current is None or stale.is_symlink() or not stale.samefile(current):
            stale.unlink()


if __name__ == "__main__":
    main()
