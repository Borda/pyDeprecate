"""Generate the README and documentation example tests from the repository root.

The Makefile and CI use the same phmdoctest settings. Build all outputs in memory before replacing generated files so an
unreadable page cannot silently leave the suite partially refreshed.

"""

from pathlib import Path

from phmdoctest.main import testfile


def main() -> None:
    """Refresh all example tests and retire only generated files whose pages disappeared."""
    docs = Path("docs")
    if not docs.is_dir():
        raise FileNotFoundError("Run from the repository root with the docs directory present")
    output = Path("tests/docs")
    pages = {Path("tests/integration/test_readme.py"): Path("README.md")}
    for page in sorted(docs.rglob("*.md")):
        relative = page.relative_to(docs)
        if any(part.startswith("_") for part in relative.parts):
            continue
        slug = relative.with_suffix("").as_posix().replace("/", "_").replace("-", "_")
        destination = output / f"test_{slug}.py"
        if destination in pages:
            raise ValueError(f"{page} and {pages[destination]} generate the same test file")
        pages[destination] = page

    tests = {dest: testfile(markdown_file=page.as_posix(), skips=["phmdoctest:skip"]) for dest, page in pages.items()}
    for dest, content in tests.items():
        # keep LF line endings on every platform so regenerated files do not differ by OS
        with dest.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    for stale in output.glob("test_*.py"):
        # every test_*.py here is a gitignored generated file, so drop each one that has no page anymore
        if stale not in tests:
            stale.unlink()


if __name__ == "__main__":
    main()
