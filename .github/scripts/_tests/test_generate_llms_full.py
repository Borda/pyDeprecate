"""Tests of the script behind ``make llms-full``, which builds the full agent context from the compact contract."""

import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "generate_llms_full.py"
_SPEC = spec_from_file_location("generate_llms_full", _SCRIPT)
assert _SPEC is not None
assert _SPEC.loader is not None
_GENERATOR = module_from_spec(_SPEC)
_SPEC.loader.exec_module(_GENERATOR)


def test_llms_full_render_holds_contract_and_api_map() -> None:
    """Render the full agent context from the contract and the public exports.

    A docs build generates the file that agents download next to the compact contract. The render must carry the whole
    contract verbatim and an API map entry for every public export.

    """
    rendered = _GENERATOR.render()
    contract = (_SCRIPT.parents[2] / "docs/llms.txt").read_text(encoding="utf-8")
    assert contract in rendered
    assert "## API Map" in rendered
    assert "- `deprecate.deprecated` (function)" in rendered


def _run_generator(monkeypatch: pytest.MonkeyPatch, *flags: str) -> int:
    monkeypatch.setattr(sys, "argv", ["generate_llms_full.py", *flags])
    return _GENERATOR.main()


class TestLlmsFullGenerator:
    """Command-line behaviour of the full agent context generator run by the docs build."""

    @pytest.fixture
    def generator_paths(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
        """Point the generator at a temporary contract and output file."""
        source = tmp_path / "llms.txt"
        output = tmp_path / "llms-full.txt"
        source.write_bytes(b"# Contract\n\n- rule one\n")
        monkeypatch.setattr(_GENERATOR, "SOURCE", source)
        monkeypatch.setattr(_GENERATOR, "OUTPUT", output)
        return source, output

    def test_writes_lf_output_from_crlf_source(
        self, generator_paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Generate LF-only output from a contract checked out with CRLF line endings.

        A maintainer on Windows regenerates the full context from a CRLF checkout. The written file must use LF only and
        match the render of the same contract with LF endings.

        """
        source, output = generator_paths
        source.write_bytes(b"# Contract\r\n\r\n- rule one\r\n")
        assert _run_generator(monkeypatch) == 0
        written = output.read_bytes()
        assert b"\r" not in written
        source.write_bytes(b"# Contract\n\n- rule one\n")
        assert written == _GENERATOR.render().encode("utf-8")
