"""Unit tests for the static module analyzer."""

import re
from pathlib import Path
from typing import Callable

import pytest

from deprecate._gaps import _INNER_DEPRECATION
from deprecate.audit import find_deprecation_wrappers
from tests.unittests.static._helpers import _DEP, _EXPIRED, _PKG, _read_package, _rows, _write
from tests.unittests.static._helpers import probe_package as probe_package

_OLD_WRAPPER = f"import sys\n{_DEP}@{_EXPIRED}\ndef old(): pass\n"

_REBIND_OLD = "setattr(sys.modules[__name__], 'old', None)"


class TestNamespaceWriteScope:
    """Only a namespace write that runs when the statement runs unsettles a wrapper the module holds."""

    def test_uncalled_function_body_does_not_rebind(self, tmp_path: Path) -> None:
        """A function that could write the module namespace, but is never called, leaves the wrapper audited.

        A package guards a helper definition with ``try`` and the helper's body would replace ``old`` in the module
        namespace if somebody called it. Nothing in the module calls it, so ``old`` keeps its deprecation wrapper and
        the scan must neither drop its row nor report a rebind gap.
        """
        helper = f"try:\n    def _helper():\n        {_REBIND_OLD}\nexcept ImportError:\n    pass\n"
        pkg = _write(tmp_path, {"__init__.py": _OLD_WRAPPER + helper})
        wrappers, gaps = _read_package(pkg)
        assert _rows(wrappers) == [f"{_PKG}:old"]
        assert not any("may be rebound" in item.detail for item in gaps)

    @pytest.mark.parametrize(
        "statement",
        [
            pytest.param(f"def _helper(arg={_REBIND_OLD}):\n    pass\n", id="default-value"),
            pytest.param(
                f"@({_REBIND_OLD} or (lambda func: func))\ndef _helper():\n    pass\n",
                id="decorator",
            ),
            pytest.param(f"class _Helper:\n    {_REBIND_OLD}\n", id="class-body"),
        ],
    )
    def test_definition_time_write_still_rebinds(self, tmp_path: Path, statement: str) -> None:
        """A default value, a decorator and a class body run when the definition runs, so they can rebind a wrapper.

        A package defines a helper inside a ``try`` block, and the helper's decorator, default value or enclosing class
        body writes the module namespace while the definition executes. That write may replace ``old``, so the wrapper
        is left out of the audit and the scan says why.
        """
        guarded = (
            "try:\n" + "".join(f"    {line}\n" for line in statement.splitlines()) + "except ImportError:\n    pass\n"
        )
        pkg = _write(tmp_path, {"__init__.py": _OLD_WRAPPER + guarded})
        wrappers, gaps = _read_package(pkg)
        assert wrappers == []
        assert any("`old` may be rebound" in item.detail for item in gaps)


class TestInstanceProxyInput:
    """A proxy over a deprecated function hides that function's schedule in both audit modes."""

    def test_deprecated_function_input_is_an_inner_schedule(self, probe_package: Callable[..., Path]) -> None:
        """Static and import audits both report the schedule a proxy hides.

        A package keeps a private function that is already deprecated and publishes an instance proxy over it with a
        later deadline. Callers reach the inner schedule through the proxy, so a source read must name the same
        omission as importing the package does.
        """
        pkg = probe_package(
            {
                "__init__.py": "from deprecate import deprecated, deprecated_instance\n"
                f"@{_EXPIRED}\ndef _inner(): pass\n"
                "legacy = deprecated_instance(_inner, deprecated_in='1.0', remove_in='3.0')\n"
            }
        )
        expected = f"{_PKG}.legacy: {_INNER_DEPRECATION}"
        wrappers, gaps = _read_package(pkg)
        assert _rows(wrappers) == [f"{_PKG}:legacy"]
        assert [gap.detail for gap in gaps] == [expected]
        with pytest.warns(UserWarning, match=re.escape(expected)):
            imported = find_deprecation_wrappers(_PKG)
        assert _rows(imported) == _rows(wrappers)


class TestImportedClassAlias:
    """A class body that aliases a name imported from a sibling module keeps what that name holds."""

    def test_alias_of_imported_wrapper_keeps_row(self, probe_package: Callable[..., Path]) -> None:
        """Static and import audits both find the member a class body binds to an imported deprecated function.

        A service class re-exposes a private deprecated helper from a sibling module under its public method name.
        Importing the package lists ``Service.old``, so a source read must list the same row.
        """
        pkg = probe_package(
            {
                "__init__.py": "from .sibling import _old\nclass Service:\n    old = _old\n",
                "sibling.py": f"{_DEP}@{_EXPIRED}\ndef _old(): pass\n",
            }
        )
        wrappers, gaps = _read_package(pkg)
        assert _rows(wrappers) == [f"{_PKG}:Service.old"]
        assert gaps == []
        assert _rows(find_deprecation_wrappers(_PKG)) == _rows(wrappers)

    def test_alias_of_plain_import_has_no_gap(self, tmp_path: Path) -> None:
        """An imported constant that a class body copies is no deprecation and needs no gap.

        A settings class copies a default from a sibling module. The name holds no wrapper, so the scan stays quiet.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "from .sibling import LIMIT\nclass Settings:\n    limit = LIMIT\n",
                "sibling.py": "LIMIT = 5\n",
            },
        )
        wrappers, gaps = _read_package(pkg)
        assert wrappers == []
        assert gaps == []

    def test_alias_through_import_cycle_is_a_gap(self, tmp_path: Path) -> None:
        """A class member whose imported name is lost in an import cycle is reported, not dropped.

        Two modules import the same name from each other, so the name never settles to a wrapper. The class member
        that aliases it may be a deprecated method, so the scan names it as not audited.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "",
                "first.py": "from .second import _old\nclass Service:\n    old = _old\n",
                "second.py": "from .first import _old\n",
            },
        )
        wrappers, gaps = _read_package(pkg)
        assert wrappers == []
        details = [gap.detail.split(": ", 1)[1] for gap in gaps]
        assert (
            f"`_old` is imported from `{_PKG}.second` through an import cycle that is not followed, so member `old` is"
            " not audited"
        ) in details
