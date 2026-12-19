"""Unit tests for the static module analyzer."""

from pathlib import Path
from typing import Callable

import pytest

from deprecate._gaps import _INNER_DEPRECATION, _GapKind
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


class TestStringSettingGap:
    """A version setting the source does not give as a string names why, in the gap it leaves."""

    @pytest.mark.parametrize(
        ("value", "reason"),
        [
            pytest.param("3", "`remove_in` is `3`, not a string", id="int"),
            pytest.param("False", "`remove_in` is `False`, not a string", id="false"),
            pytest.param("REMOVAL", "`remove_in` is `REMOVAL`, not a literal", id="unbound-name"),
        ],
    )
    def test_reason_names_why_version_is_unread(self, tmp_path: Path, value: str, reason: str) -> None:
        """A number or a boolean is reported as not a string; only an expression is reported as not a literal.

        ``remove_in=3`` is a literal, so the gap that called it "not a literal" pointed the author at the wrong fix:
        the version must be written as a string such as ``"3.0"``, not moved out of a variable.

        """
        source = f"{_DEP}@deprecated(deprecated_in='1.0', remove_in={value})\ndef old(): pass\n"
        pkg = _write(tmp_path, {"__init__.py": source})
        wrappers, _ = _read_package(pkg)
        # the reason is stored after the ``path:line:`` of the setting
        details = [str(getattr(info, "unresolved", {}).get("remove_in")) for info in wrappers]
        assert [detail.endswith(f": {reason}") for detail in details] == [True], details


class TestInstanceProxyInput:
    """A proxy over a deprecated function keeps that function's schedule as an inner layer in both audit modes."""

    def test_deprecated_function_input_is_an_inner_schedule(
        self, probe_package: Callable[..., Path], recwarn: pytest.WarningsRecorder
    ) -> None:
        """Static and import audits both audit the schedule a proxy wraps instead of reporting it as unread.

        A package keeps a private function that is already deprecated and publishes an instance proxy over it with a
        later deadline. Callers reach the inner schedule through the proxy, so a source read must carry the same inner
        layer as importing the package does, and neither scan reports the layer as missed because both can read it.
        """
        pkg = probe_package(
            {
                "__init__.py": "from deprecate import deprecated, deprecated_instance\n"
                f"@{_EXPIRED}\ndef _inner(): pass\n"
                "legacy = deprecated_instance(_inner, deprecated_in='1.0', remove_in='3.0')\n"
            }
        )
        wrappers, gaps = _read_package(pkg)
        assert _rows(wrappers) == [f"{_PKG}:legacy"]
        # a readable inner layer is audited, so the "not audited" gap stays absent
        assert [gap.detail for gap in gaps] == []
        imported = find_deprecation_wrappers(_PKG)
        assert _rows(imported) == _rows(wrappers)
        # both scans carry the wrapped function's own schedule next to the proxy's
        assert [[(c.deprecated_in, c.remove_in) for c in row._inner_schedules] for row in wrappers] == [
            [("1.0", "2.0")]
        ]
        assert [[(c.deprecated_in, c.remove_in) for c in row._inner_schedules] for row in imported] == [
            [("1.0", "2.0")]
        ]
        assert not [w for w in recwarn if _INNER_DEPRECATION in str(w.message)]


class TestImportedClassAlias:
    """A class body that aliases a name imported from a sibling module keeps what that name holds."""

    @pytest.mark.parametrize(
        ("statement", "source"),
        [
            pytest.param("from .sibling import _old\nclass Service:", "_old", id="bare"),
            pytest.param("from . import sibling\nclass Service:", "sibling._old", id="qualified"),
            pytest.param("from . import sibling\nclass Service:\n    tools = sibling", "tools._old", id="class-alias"),
        ],
    )
    def test_alias_of_imported_wrapper_keeps_row(
        self, probe_package: Callable[..., Path], statement: str, source: str
    ) -> None:
        """Static and import audits both find the member a class body binds to an imported deprecated function.

        A service class re-exposes a private deprecated helper from a sibling module under its public method name.
        Importing the package lists ``Service.old``, so a source read must list the same row.
        """
        pkg = probe_package(
            {
                "__init__.py": f"{statement}\n    old = {source}\n",
                "sibling.py": f"{_DEP}@{_EXPIRED}\ndef _old(): pass\n",
            }
        )
        wrappers, gaps = _read_package(pkg)
        assert _rows(wrappers) == [f"{_PKG}:Service.old"]
        assert (wrappers[0].api_type, wrappers[0].deprecated_info.remove_in) == ("class method", "2.0")
        assert gaps == []
        assert _rows(find_deprecation_wrappers(_PKG)) == _rows(wrappers)

    @pytest.mark.parametrize(
        "statement",
        [
            pytest.param("from . import sibling", id="dynamic-attribute"),
            pytest.param("from .sibling import helpers as sibling", id="opaque-owner"),
        ],
    )
    def test_unresolved_sibling_method_reports_gap(self, tmp_path: Path, statement: str) -> None:
        """Report an unread method supplied by a sibling module.

        A module provides a retired helper through dynamic attribute lookup. A service exposes it as a method,
        so a strict audit needs to know when the source alone cannot identify the wrapper.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": f"{statement}\nclass Service:\n    old = sibling._old\n",
                "sibling.py": _DEP + f"@{_EXPIRED}\ndef _hidden(): pass\ndef __getattr__(name): return _hidden\n"
                "import sys\nhelpers = sys.modules[__name__]\n",
            },
        )
        wrappers, gaps = _read_package(pkg)
        assert wrappers == []
        (gap,) = gaps
        assert gap.kind is _GapKind.STATIC_UNRESOLVED
        assert "sibling._old" in gap.detail
        assert "member `old`" in gap.detail

    @pytest.mark.parametrize(
        ("setup", "value"),
        [
            pytest.param("import os\nclass Settings:\n", "os.sep", id="external-module"),
            pytest.param("from . import os\nclass Settings:\n    import os\n", "os.sep", id="class-local-import"),
            pytest.param(
                "import os\nfrom . import sibling\nclass Settings:\n    sibling = os\n",
                "sibling.path.join",
                id="shadowed-package",
            ),
        ],
    )
    def test_external_attribute_stays_silent(self, tmp_path: Path, setup: str, value: str) -> None:
        """Leave external settings out of the audit.

        A service exposes a path utility from the standard library. A local import or alias can hide a sibling
        package with a retired function under the same name.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": setup + f"    utility = {value}\n",
                "os.py": "",
                "sibling/__init__.py": "",
                "sibling/path.py": _DEP + f"@{_EXPIRED}\ndef join(): pass\n",
            },
        )
        assert _read_package(pkg, recursive=False) == ([], [])

    @pytest.mark.parametrize(
        ("definition", "value"),
        [
            pytest.param("TIMEOUT = 5", "sibling.TIMEOUT", id="constant"),
            pytest.param("import re\nPATTERN = re.compile('x')", "sibling.PATTERN", id="call-result"),
            pytest.param("LIMITS = {'requests': 5}", "sibling.LIMITS", id="dict-literal"),
            pytest.param("from os import path", "sibling.path", id="external-import"),
            pytest.param("class Base:\n    LIMIT = 5", "sibling.Base.LIMIT", id="class-constant"),
            pytest.param(
                "from enum import Enum\nclass Color(Enum):\n    RED = 1", "sibling.Color.RED", id="enum-member"
            ),
            pytest.param("import re\nPATTERN = re.compile('x')", "sibling.PATTERN.pattern", id="object-attribute"),
        ],
    )
    def test_dotted_value_has_no_gap(self, tmp_path: Path, definition: str, value: str) -> None:
        """Ignore ordinary values copied through a sibling module.

        A settings class takes defaults from a shared module, including attributes of classes and compiled patterns.
        A strict audit must accept these defaults without looking for source files for the objects that own them.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": f"from . import sibling\nclass Settings:\n    default = {value}\n",
                "sibling.py": f"{definition}\n",
            },
        )
        assert _read_package(pkg) == ([], [])

    def test_dotted_method_keeps_expired_row(self, tmp_path: Path) -> None:
        """Keep the deadline of a deprecated method copied from a sibling class.

        A service exposes a private method of another class under a public name. Even when the audit skips the
        sibling module's own rows, it must flag the expired method on the service.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "from . import sibling\nclass Service:\n    old = sibling.Base._old\n",
                "sibling.py": f"{_DEP}class Base:\n    @{_EXPIRED}\n    def _old(self): pass\n",
            },
        )
        wrappers, gaps = _read_package(pkg, recursive=False)
        assert gaps == []
        assert _rows(wrappers) == [f"{_PKG}:Service.old"]
        assert wrappers[0].deprecated_info.remove_in == "2.0"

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
