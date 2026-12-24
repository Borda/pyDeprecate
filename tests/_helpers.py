"""Shared helpers for test modules in more than one test package (``unittests/*`` and ``integration``)."""

import importlib.util
import os
import subprocess
import sys
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

_PACKAGING_AVAILABLE = importlib.util.find_spec("packaging") is not None
#: Skip a test that needs the optional ``packaging`` library (``pip install 'pyDeprecate[audit]'``).
_requires_packaging = pytest.mark.skipif(
    not _PACKAGING_AVAILABLE, reason="requires packaging (pip install 'pyDeprecate[audit]')"
)


@contextmanager
def _captured_warnings() -> Iterator[list[warnings.WarningMessage]]:
    """Record every warning raised inside the block, whatever the active filters and the once-per-location registry.

    Equivalent to ``warnings.catch_warnings(record=True)`` followed by ``warnings.simplefilter("always")``: use it when
    a test asserts on the exact count, order or absence of warnings; when any matching warning suffices, use
    ``pytest.warns`` instead.

    """
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        yield caught


class _Collector(list[str]):
    """Warning stream that records each message, starting falsey until the first message arrives."""

    def __call__(self, message: str) -> None:
        """Record the message."""
        self.append(message)


def _run_isolated_python(code: str) -> str:
    """Run *code* in a fresh isolated interpreter (``python -I``) and return its stripped stdout.

    An import-cost probe needs a child whose ``sys.modules`` holds only what the code under test loads. The child gets
    no ``COVERAGE_*`` variables, so under ``--cov`` the ``run.patch = ["subprocess"]`` setting does not start coverage
    in it. That is not enough on coverage 7.10.x, the newest release that installs on Python 3.9: its site ``.pth``
    file imports coverage, and with it ``json``, in every child whatever the environment says. Probes that inspect
    ``sys.modules`` therefore also need a pytest run without ``--cov``, which CI gives ``test_import_cost.py``.

    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("COVERAGE_")}
    result = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True, timeout=60, env=env
    )
    return result.stdout.strip()


def _write_pkg(root: Path, name: str, init_body: str) -> Path:
    """Create an importable ``name`` package under *root* with *init_body* as its ``__init__.py`` and return it."""
    pkg = root / name
    pkg.mkdir()
    (pkg / "__init__.py").write_text(init_body)
    return pkg
