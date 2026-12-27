"""Shared wrapper fixtures and expected messages for the :mod:`deprecate._cli` unit tests."""

import json
import sys
from collections.abc import Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock, patch

import pytest

from deprecate._cli.report import _REPORT_SCHEMA, _ScanRecord
from deprecate._types import DeprecationConfig, TargetMode
from deprecate.audit import DeprecationWrapperInfo
from deprecate.audit._findings import _Check, _make_finding, _Rule
from tests._helpers import _write_pkg

# Warn-only wrapper with no replacement named — trips the ``message-required`` policy rule.
_POLICY_VIOLATION = DeprecationWrapperInfo(
    module="mod",
    function="warn_only_fn",
    deprecated_info=DeprecationConfig(deprecated_in="1.0", target=TargetMode.NOTIFY),
)


_EXPIRED_MSG = (
    "Callable `fn` was scheduled for removal in version 1.0"
    " but still exists in version 2.0. Please delete this deprecated code."
)
# The ``expired`` finding the expiry check derives, carrying :data:`_EXPIRED_MSG`.
_EXPIRED_FINDING = _make_finding(DeprecationWrapperInfo(function="fn"), _Rule.EXPIRED, _Check.EXPIRY, _EXPIRED_MSG)


def _scanned(
    wrappers: list[DeprecationWrapperInfo], version: Optional[str] = None
) -> AbstractContextManager[MagicMock]:
    """Make the subcommands' scan prologue return *wrappers*, scanned at *version*, without importing anything."""
    return patch(
        "deprecate._cli.commands._scan_for_command", return_value=_ScanRecord("some_module", wrappers, version)
    )


@pytest.fixture(autouse=True)
def _forget_scanned_tmp_packages(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Drop the packages a test imported from its temporary directory once the test ends.

    Many tests here scan a fresh ``mypkg`` in their own ``tmp_path``. Left in ``sys.modules``, the first one would
    shadow every later one, which the scan refuses as a package already imported from elsewhere.

    """
    yield
    base = str(tmp_path_factory.getbasetemp())
    for name, module in list(sys.modules.items()):
        if str(getattr(module, "__file__", None) or "").startswith(base):
            del sys.modules[name]


# Markdown table the patched renderer returns in the ``--output`` tests of ``cmd_all``.
_ALL_TABLE = "| Col |\n| :--- |\n| `fn` |"


# A package whose only submodule fails to import: one `module not audited` gap per scan, no finding.
_BROKEN_SUBMODULE = "raise RuntimeError('broken submodule')\n"


#: A package a ``--static`` read cannot fully settle: the first wrapper's ``remove_in`` is an f-string (``min-grace``
#: and ``expiry`` cannot read it) and the second's ``target`` is a subscript (``message-required`` cannot read it).
_UNSETTLED_PKG = """\
from deprecate import deprecated

_MAJOR = 2
_REPLACEMENTS = {"new": print}


@deprecated(deprecated_in="1.0", remove_in=f"{_MAJOR}.0")
def formatted_removal(x: int) -> int:
    return x


@deprecated(target=_REPLACEMENTS["new"], deprecated_in="1.0", remove_in="2.0")
def looked_up_target(x: int) -> int:
    return x
"""


# One wrapper scheduled for removal in 2.0, so whether it is expired depends on the version of its own package.
_REMOVED_IN_TWO = """\
from deprecate import deprecated


def new_fn(x: int) -> int:
    return x


@deprecated(target=new_fn, deprecated_in="1.0", remove_in="2.0")
def old_fn(x: int) -> int:
    pass
"""


def _project(root: Path, name: str, *, pyproject: str = "", body: str = "", broken: bool = False) -> Path:
    """Create a project directory *root* holding package *name*, optionally a ``pyproject.toml`` and a broken module."""
    root.mkdir(parents=True)
    pkg = _write_pkg(root, name, body)
    if broken:
        (pkg / "broken.py").write_text(_BROKEN_SUBMODULE)
    if pyproject:
        (root / "pyproject.toml").write_text(pyproject)
    return pkg


# One wrapper that names its replacement, so `message-required` passes it; its versions are filled in per test.
_VERSIONED_WRAPPER_INIT = """\
from deprecate import deprecated


def new_fn(x: int) -> int:
    return x


@deprecated(target=new_fn, {versions})
def old_fn(x: int) -> int:
    pass
"""
#: A renamed dataclass field with the given version keywords; its hooks share one schedule.
_FIELD_RENAME_INIT = """\
from dataclasses import dataclass

from deprecate import deprecated_fields


@deprecated_fields({{"weight": "mass"}}, {versions})
@dataclass
class Parcel:
    mass: float = 0.0
"""


def _write_baseline(path: Path, ids: list[str]) -> Path:
    """Write a baseline report at *path* accepting *ids*, in the report layout this pyDeprecate writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    report = {"schema": _REPORT_SCHEMA, "findings": [{"id": item} for item in ids]}
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


def _pkg_with_files(pkg: Path, files: dict[str, str]) -> Path:
    """Create the package directory *pkg* holding *files* (file name -> source) and return it."""
    pkg.mkdir(parents=True)
    for name, source in files.items():
        (pkg / name).write_text(source)
    return pkg
