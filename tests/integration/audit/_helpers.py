"""Shared package sources and the subprocess runner of the ``test_cli*.py`` files."""

import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from tests._helpers import _write_pkg

_SRC_DIR = str(Path(__file__).resolve().parents[3] / "src")
#: The JSON Schema the docs ship for the ``--report-json`` file of layout version 1.
_REPORT_SCHEMA_FILE = Path(__file__).resolve().parents[3] / "docs" / "schemas" / "report-1.schema.json"
_MYPKG_INIT = """\
from deprecate import deprecated


def new_fn(x: int) -> int:
    return x


@deprecated(target=new_fn, deprecated_in="1.0", remove_in="9.0", args_mapping={"old": "x"})
def old_fn(old: int) -> int:
    pass
"""

# Package with an invalid args_mapping (the mapped key is not a parameter of old_fn).
# cmd_check exits 1 for this package without --exit-zero.
_MYPKG_INIT_INVALID = """\
from deprecate import deprecated


def new_fn(x: int) -> int:
    return x


@deprecated(target=new_fn, deprecated_in="1.0", remove_in="9.0", args_mapping={"nonexistent": "x"})
def old_fn(old: int) -> int:
    pass
"""

# Package whose remove_in="0.2" discriminates the PEP 440 string "0.10" from the float 0.1 that the old Fire
# CLI parsing coerced an unquoted --version 0.10 into (0.1 < 0.2, so it would wrongly read as not expired).
_MYPKG_INIT_MULTI_DIGIT_MINOR = """\
from deprecate import deprecated


def new_fn(x: int) -> int:
    return x


@deprecated(target=new_fn, deprecated_in="0.1", remove_in="0.2")
def old_fn(x: int) -> int:
    pass
"""


# Package whose wrapper is deprecated and removed in the very same release — trips the ``min-grace`` rule.
_MYPKG_INIT_AGGRESSIVE = """\
from deprecate import deprecated


def new_fn(x: int) -> int:
    return x


@deprecated(target=new_fn, deprecated_in="1.0", remove_in="1.0", args_mapping={"old": "x"})
def old_fn(old: int) -> int:
    pass
"""


def _cli_env(**extra: str) -> dict[str, str]:
    """Build env dict with PYTHONPATH pointing at src/ so subprocess can find deprecate."""
    existing_pythonpath = os.environ.get("PYTHONPATH")
    pythonpath = f"{_SRC_DIR}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else _SRC_DIR
    return {**os.environ, "PYTHONPATH": pythonpath, **extra}


def _make_pkg(tmp_path: Path, name: str = "mypkg", content: str = _MYPKG_INIT) -> Path:
    """Create a minimal importable package with one deprecated wrapper."""
    return _write_pkg(tmp_path, name, content)


def _run_cli(
    *args: str, env: Optional[dict[str, str]] = None, cwd: Optional[Path] = None
) -> subprocess.CompletedProcess[str]:
    """Run 'python -m deprecate <args>' as a real subprocess, always decoding output as UTF-8.

    Without an explicit ``encoding``, ``text=True`` falls back to the platform's default locale
    encoding (``cp1252`` on Windows), which cannot decode the UTF-8 bytes this CLI always writes
    (``_ensure_utf8_streams`` reconfigures its own stdout/stderr to UTF-8 regardless of console
    codepage) — corrupting ``result.stdout``/``result.stderr`` or raising ``UnicodeDecodeError``
    inside the subprocess pipe-reader thread before ``subprocess.run`` ever returns.
    """
    return subprocess.run(
        [sys.executable, "-m", "deprecate", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env if env is not None else _cli_env(),
        cwd=cwd,
    )
