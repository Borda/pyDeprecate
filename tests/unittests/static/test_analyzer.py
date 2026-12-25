"""Unit tests for the static module analyzer."""

from pathlib import Path
from typing import Callable, Optional

import pytest

from deprecate._gaps import _INNER_DEPRECATION, _GapKind
from deprecate.audit import find_deprecation_wrappers
from tests.unittests.static._helpers import _DEP, _EXPIRED, _PKG, _read_package, _rows, _write
from tests.unittests.static._helpers import probe_package as probe_package

_OLD_WRAPPER = f"import sys\n{_DEP}@{_EXPIRED}\ndef old(): pass\n"

_REBIND_OLD = "setattr(sys.modules[__name__], 'old', None)"

_SUPPRESS = "from contextlib import suppress\ndef fail(): raise ValueError\n"

_SERVICE = f"{_DEP}class Service:\n    @{_EXPIRED}\n    def old(self): pass\n"

_PRIVATE_WRAPPER = f"{_DEP}@{_EXPIRED}\ndef _old(): pass\n"

_HELPER = f"{_DEP}class Helper:\n    @{_EXPIRED}\n    def old(self): pass\n"

#: A shared instance of a private service class with a plain ``label`` attribute and an expired ``old`` method.
_PRIVATE_SERVICE_INSTANCE = (
    f"{_DEP}class _Service:\n    label = 'service'\n    @{_EXPIRED}\n    def old(self): pass\ninstance = _Service()\n"
)

#: The fixed text of the one gap a module gets when it uses its namespace other than to read it.
_DYNAMIC_NAMESPACE = "dynamic namespace changes are not fully analysed"

#: A facade keeping an expired ``old`` and then star-importing every public name of its ``helper`` module.
_STAR_FACADE = f"{_DEP}@{_EXPIRED}\ndef old(): pass\nfrom .helper import *\n"

#: A class ``Outer`` nesting a class ``Inner`` with an expired ``old`` method; more of the ``Outer`` body may follow.
_NESTED_INNER = f"{_DEP}class Outer:\n    class Inner:\n        @{_EXPIRED}\n        def old(self): pass\n"

#: A class decorator that swaps the class it receives for one serving an expired ``old`` method.
_SWAPPING_DECORATOR = f"{_DEP}def swap(cls):\n    class Replaced:\n        @{_EXPIRED}\n        def old(self): pass\n"
_SWAPPING_DECORATOR += "    return Replaced\n"


def _compare_with_import_scan(pkg: Path, imported: list[str], gap: Optional[str]) -> None:
    """Check the static read of *pkg* against the import scan: the same rows and no gap, or no row and *gap* first."""
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:{name}" for name in imported]
    wrappers, gaps = _read_package(pkg)
    if gap is None:
        assert (_rows(wrappers), gaps) == ([f"{_PKG}:{name}" for name in imported], [])
    else:
        assert wrappers == []
        assert {item.kind for item in gaps} == {_GapKind.STATIC_UNRESOLVED}
        assert gap in gaps[0].detail


class TestNamespaceWriteScope:
    """Only a write that runs when the statement runs unsettles a wrapper the module holds."""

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
        ("statement", "imported", "gap"),
        [
            pytest.param("items = [(old := x) for x in (None,)]", [], "`old` may be rebound", id="comprehension"),
            pytest.param("items = [(old := x) for x in ()]", ["old"], "`old` may be rebound", id="empty-comprehension"),
            pytest.param("id((old := None))", [], "held a deprecation wrapper", id="call-argument"),
            pytest.param(
                "_held = old\nold = None\nitems = [(old := _held) for _ in (1,)]",
                ["old"],
                "`_held` may give the deprecation wrapper",
                id="published-wrapper",
            ),
            pytest.param(
                "def helper(arg=(old := None)): pass", [], "held a deprecation wrapper", id="walrus-in-default"
            ),
            pytest.param(
                "enabled = False\ndef helper(arg=enabled and (old := None)): pass",
                ["old"],
                "`old` may be rebound",
                id="guarded-walrus-in-default",
            ),
            pytest.param("((old := None) for _ in (0,))", ["old"], "`old` may be rebound", id="unconsumed-generator"),
            pytest.param("list((lambda: (old := None))() for _ in (0,))", ["old"], None, id="lambda-local-walrus"),
            pytest.param("2 < 1 < (old := None)", ["old"], "`old` may be rebound", id="later-comparator"),
            pytest.param(
                "def helper(arg=1 > 2 > (old := None)): pass",
                ["old"],
                "`old` may be rebound",
                id="later-comparator-in-default",
            ),
            pytest.param(
                f"from . import other\ndef helper(arg=setattr(sys.modules['{_PKG}.other'], 'old', None)): pass",
                ["old"],
                None,
                id="other-module-entry",
            ),
        ],
    )
    def test_execution_time_write_matches_import_scan(
        self, probe_package: Callable[..., Path], statement: str, imported: list[str], gap: Optional[str]
    ) -> None:
        """A write that runs with a statement leaves a gap for the wrapper it replaces, or may replace.

        A package keeps an expired ``old`` and then runs a statement that may rebind it on the way: a walrus inside an
        assigned comprehension, a call argument, a default value, a chained comparison or a generator nobody consumes.
        Where the write surely runs, another module may have imported the wrapper before, and where it may be skipped,
        ``old`` may still hold it; either way the read must leave a gap rather than drop the wrapper silently. A walrus
        in a lambda body and a write into another module's ``sys.modules`` entry leave ``old`` alone.
        """
        pkg = probe_package({"__init__.py": f"{_OLD_WRAPPER}{statement}\n", "other.py": ""})
        _compare_with_import_scan(pkg, imported, gap)


class TestSkippedWithStatement:
    """A statement that a suppressed error may skip leaves a gap only when it could replace or publish a wrapper."""

    @pytest.mark.parametrize(
        "block",
        [
            pytest.param("with suppress(ValueError):\n    fail()\n    helper = None\n", id="skipped-with"),
            pytest.param("if not fail:\n    helper = None\n", id="guarded-if"),
        ],
    )
    def test_read_through_rebound_module_is_followed_or_gap(
        self, probe_package: Callable[..., Path], block: str
    ) -> None:
        """A module name that a skipped or guarded statement may rebind no longer hides a wrapper read through it.

        A package imports its ``helper`` submodule, may set ``helper = None`` in a block that a suppressed error skips
        or whose condition is false, and then re-exports ``helper.Helper.old``, an expired method. Importing the
        package keeps the module, so ``old`` is listed; the source read cannot settle what ``helper`` holds, so it must
        list the row or name ``helper`` in a gap rather than drop the row silently.
        """
        source = f"from . import helper\n{_SUPPRESS}{block}old = helper.Helper.old\n"
        pkg = probe_package({"__init__.py": source, "helper.py": _HELPER})
        assert f"{_PKG}:old" in _rows(find_deprecation_wrappers(_PKG))
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("`helper`" in detail for detail in details)

    @pytest.mark.parametrize(
        ("write", "expected"),
        [
            pytest.param("count = 1", [], id="plain-literal"),
            pytest.param("count = _old", ["`_old` may give the deprecation wrapper"], id="published-alias"),
        ],
    )
    def test_gap_only_for_possible_wrapper(
        self, probe_package: Callable[..., Path], write: str, expected: list[str]
    ) -> None:
        """A skipped literal write publishes no deprecation, while a skipped alias of a wrapper might.

        A package calls a setup helper inside ``with suppress(ValueError)`` and then sets a counter or re-exports a
        private deprecated function. When the helper raises, neither line runs. A literal counter holds no wrapper
        either way, so a strict audit must not fail on it; the alias would publish an expired wrapper, so it stays a
        gap.
        """
        block = f"with suppress(ValueError):\n    fail()\n    {write}\n"
        pkg = probe_package({"__init__.py": f"{_DEP}{_SUPPRESS}@{_EXPIRED}\ndef _old(): pass\n{block}"})
        assert _rows(find_deprecation_wrappers(_PKG)) == []
        wrappers, gaps = _read_package(pkg)
        assert wrappers == []
        assert [gap.detail.split(": ", 1)[1].partition(",")[0] for gap in gaps] == expected


class TestPackageAttributeBinding:
    """A package's own binding of a name replaces the submodule attribute an earlier import set."""

    @pytest.mark.parametrize(
        "reimport",
        [
            pytest.param("", id="single-import"),
            pytest.param(f"import {_PKG}.impl\n", id="cached-reimport"),
            pytest.param(f"import {_PKG}.impl.sub\n", id="cached-parent-of-new-child"),
        ],
    )
    def test_later_binding_replaces_child_module(self, probe_package: Callable[..., Path], reimport: str) -> None:
        """Read a dotted path through the package attribute the initializer bound after importing the submodule.

        A package initializer imports its ``impl`` submodule and then replaces the package attribute ``impl`` with a
        holder class whose nested ``_Widget`` has an expired method. The public proxy wraps ``pkg.impl._Widget``, which
        at runtime is the holder's class, so the static read must audit that method like the import scan does. Importing
        ``impl`` again, or a new child of it, finds ``impl`` already loaded and leaves the holder in place.
        """
        pkg = probe_package(
            {
                "__init__.py": f"from deprecate import deprecated, deprecated_class\nimport {_PKG}.impl\n"
                f"class _Holder:\n    class _Widget:\n        @{_EXPIRED}\n        def old(self): pass\n"
                f"impl = _Holder\n{reimport}"
                f"Widget = deprecated_class(deprecated_in='1.0', remove_in='3.0')({_PKG}.impl._Widget)\n",
                "impl/__init__.py": "class _Widget:\n    def old(self): pass\n",
                "impl/sub.py": "",
            }
        )
        wrappers, gaps = _read_package(pkg)
        assert gaps == []
        assert _rows(wrappers) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]


class TestChainedStarImport:
    """A name a module may not bind stays possibly absent through every star import that copies it."""

    @pytest.mark.parametrize(
        ("impl", "imported", "gap"),
        [
            pytest.param("if False:\n    old = None\n", ["old"], "`old` may be rebound", id="possibly-absent"),
            pytest.param("old = None\n", [], "held a deprecation wrapper", id="definite"),
        ],
    )
    def test_second_hop_keeps_absence(
        self, probe_package: Callable[..., Path], impl: str, imported: list[str], gap: str
    ) -> None:
        """A facade star-imports a bridge that star-imports an implementation binding ``old`` only under a guard.

        The facade defines an expired ``old`` before the star import. When the guard never runs neither star import
        copies ``old``, so the wrapper stays live; the static read must report that it cannot tell, as it does for a
        direct star import. A definite binding replaces the wrapper, which another module may have imported before.
        """
        pkg = probe_package(
            {
                "__init__.py": f"{_DEP}@{_EXPIRED}\ndef old(): pass\nfrom .bridge import *\n",
                "bridge.py": "from .impl import *\n",
                "impl.py": impl,
            }
        )
        _compare_with_import_scan(pkg, imported, gap)


class TestClassPreservingDecorator:
    """A standard decorator known to return the class it receives keeps the class's members readable."""

    @pytest.mark.parametrize(
        "source",
        [
            pytest.param(
                "from enum import Enum, unique\n@unique\nclass Color(Enum):\n    RED = 1\nDEFAULT = Color.RED\n",
                id="enum-unique",
            ),
            pytest.param(
                "import functools\nclass Base: pass\n@functools.total_ordering\nclass Version(Base):\n"
                "    def __lt__(self, other): return True\n    def __eq__(self, other): return True\n",
                id="total-ordering",
            ),
            pytest.param(
                "from typing import Protocol, runtime_checkable\n@runtime_checkable\nclass Sized(Protocol):\n"
                "    def size(self) -> int: ...\nLIMIT = Sized.size\n",
                id="runtime-checkable",
            ),
        ],
    )
    def test_clean_class_has_no_gap(self, tmp_path: Path, source: str) -> None:
        """A clean enum, ordered value class or runtime protocol leaves a strict audit with nothing to report.

        These decorators add behaviour and return the very class they receive, so neither the class nor an attribute
        read from it can hide a deprecation the source does not show.
        """
        assert _read_package(_write(tmp_path, {"__init__.py": source})) == ([], [])

    def test_member_under_unique_keeps_row(self, probe_package: Callable[..., Path]) -> None:
        """An expired method of a ``@unique`` enum is audited like the import scan audits it.

        A package keeps a deprecated helper method on an enum it marks ``@unique``. The decorator returns the same
        enum, so the method's row must be listed rather than hidden behind a class-replacement gap.
        """
        source = f"{_DEP}from enum import Enum, unique\n@unique\nclass Color(Enum):\n    RED = 1\n"
        pkg = probe_package({"__init__.py": f"{source}    @{_EXPIRED}\n    def old(self): pass\n"})
        wrappers, gaps = _read_package(pkg)
        assert gaps == []
        assert _rows(wrappers) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Color.old"]


class TestStringSettingGap:
    """A version setting the source does not give as a string names why, in the gap it leaves."""

    @pytest.mark.parametrize(
        ("value", "reason"),
        [
            pytest.param("3", "`remove_in` is `3`, not a string", id="int"),
            pytest.param("REMOVAL", "`remove_in` is `REMOVAL`, not a literal", id="unbound-name"),
            pytest.param("('3', '0')", "`remove_in` is `('3', '0')`, not a string", id="tuple"),
        ],
    )
    def test_reason_names_why_version_is_unread(self, tmp_path: Path, value: str, reason: str) -> None:
        """A number or a container is reported as not a string; only an expression is not a literal.

        ``remove_in=3`` or a tuple is a literal, so the gap that called it "not a literal" pointed the author at the
        wrong fix: the version must be written as a string such as ``"3.0"``, not moved out of a variable.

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

    def test_alias_of_imported_class_matches_import_scan(self, probe_package: Callable[..., Path]) -> None:
        """A class body that aliases an imported class bare lists exactly the rows the import scan lists.

        A service class re-exposes a helper class of a sibling module under a public name. The helper stays the
        sibling's class, so its expired method is listed once, under the sibling module, and never as a nested member.
        """
        pkg = probe_package(
            {
                "__init__.py": "from .sibling import Helper\nclass Service:\n    old = Helper\n",
                "sibling.py": _HELPER,
            }
        )
        wrappers, gaps = _read_package(pkg)
        assert (_rows(wrappers), gaps) == (_rows(find_deprecation_wrappers(_PKG)), [])

    @pytest.mark.parametrize(
        ("body", "sibling"),
        [
            pytest.param("from . import sibling\nold = sibling._old", _PRIVATE_WRAPPER, id="module"),
            pytest.param("from .sibling import _old\nold = _old", _PRIVATE_WRAPPER, id="function"),
            pytest.param("from .sibling import _old as old", _PRIVATE_WRAPPER, id="renamed-function"),
            pytest.param("from .sibling import Helper\nold = Helper.old", _HELPER, id="class"),
            pytest.param("from .sibling import _old\nold = wrap(_old)", _PRIVATE_WRAPPER, id="call-argument"),
            pytest.param(
                "from . import sibling\nif not wrap:\n    sibling = None\nold = sibling._old",
                _PRIVATE_WRAPPER,
                id="module-a-block-may-clear",
            ),
        ],
    )
    def test_import_in_class_body_is_a_gap(self, probe_package: Callable[..., Path], body: str, sibling: str) -> None:
        """A class body that imports from its own package leaves one gap naming the class.

        A service class pulls a deprecated helper into its own namespace with an import in the class body and publishes
        it, directly, under another name, or through a call. Importing the package lists ``Service.old``. The source
        read does not follow class-body imports, so it must name the class in a gap rather than drop the row silently.
        """
        lines = "".join(f"    {line}\n" for line in body.splitlines())
        source = f"def wrap(target): return target\nclass Service:\n{lines}"
        pkg = probe_package({"__init__.py": source, "sibling.py": sibling})
        assert f"{_PKG}:Service.old" in _rows(find_deprecation_wrappers(_PKG))
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert sum("class `Service` imports names in its body" in detail for detail in details) == 1

    @pytest.mark.parametrize(
        ("statement", "expected"),
        [
            pytest.param(
                "from . import sibling",
                "`sibling._old` is not resolved, so member `old` is not audited",
                id="dynamic-attribute",
            ),
            pytest.param("from .sibling import helpers as sibling", _DYNAMIC_NAMESPACE, id="opaque-owner"),
        ],
    )
    def test_unresolved_sibling_method_reports_gap(self, tmp_path: Path, statement: str, expected: str) -> None:
        """Report an unread method supplied by a sibling module.

        A module provides a retired helper through dynamic attribute lookup, or through a name bound to the module
        object itself. A service exposes it as a method, so a strict audit needs to know when the source alone cannot
        identify the wrapper.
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
        assert {gap.kind for gap in gaps} == {_GapKind.STATIC_UNRESOLVED}
        assert any(expected in gap.detail for gap in gaps)

    @pytest.mark.parametrize(
        ("files", "source"),
        [
            pytest.param(
                {"__init__.py": "from .sibling import instance\n", "sibling.py": f"{_SERVICE}instance = Service()\n"},
                "instance.old",
                id="imported-instance",
            ),
            pytest.param({"__init__.py": f"{_SERVICE}instance = Service()\n"}, "instance.old", id="local-instance"),
            pytest.param(
                {
                    "__init__.py": "from . import sibling\n",
                    "sibling.py": "from .impl import Service\ninstance = Service()\n",
                    "impl.py": _SERVICE,
                },
                "sibling.instance.old",
                id="class-imported-by-sibling",
            ),
        ],
    )
    def test_instance_method_copy_reports_gap(
        self, probe_package: Callable[..., Path], files: dict[str, str], source: str
    ) -> None:
        """A method copied off an instance whose class has an expired method of that name is a gap, not a silent skip.

        A service class re-exposes a bound method of a shared instance. The instance's type is not something the
        static read infers, but a class of the instance's module serves a deprecated method under the copied name,
        so the import scan's ``Api.old`` row may be hidden and a strict audit must hear about it.
        """
        pkg = probe_package({**files, "__init__.py": f"{files['__init__.py']}class Api:\n    old = {source}\n"})
        assert f"{_PKG}:Api.old" in _rows(find_deprecation_wrappers(_PKG))
        wrappers, gaps = _read_package(pkg)
        assert f"{_PKG}:Api.old" not in _rows(wrappers)
        assert [gap.kind for gap in gaps] == [_GapKind.STATIC_UNRESOLVED]
        assert f"`{source}` is not resolved, so member `old` is not audited" in gaps[0].detail

    @pytest.mark.parametrize(
        ("files", "binding", "gapped"),
        [
            pytest.param(
                {"__init__.py": _PRIVATE_SERVICE_INSTANCE},
                "old = instance.old",
                True,
                id="private-class-instance",
            ),
            pytest.param(
                {"__init__.py": "from .sibling import instance\n", "sibling.py": f"{_SERVICE}instance = Service()\n"},
                "old = instance.old",
                True,
                id="imported-instance",
            ),
            pytest.param(
                {"__init__.py": _PRIVATE_SERVICE_INSTANCE},
                "label = instance.label",
                False,
                id="unserved-attribute",
            ),
        ],
    )
    def test_module_instance_method_copy_matches_import_scan_or_gap(
        self, probe_package: Callable[..., Path], files: dict[str, str], binding: str, gapped: bool
    ) -> None:
        """A module-level copy of an instance's deprecated method is a gap, as the same copy in a class body is.

        A package keeps a shared instance of a private service class whose ``old`` method is expired, and publishes the
        bound method at module level as ``old``. The private class is not scanned on its own, so the public copy is the
        only place a strict audit can catch the expired method. The instance's type is not inferred, but a class of the
        instance's module serves a deprecated ``old``, so the source read must name the copy in a gap. An attribute
        that no class of the module deprecates stays exact, with no gap.
        """
        pkg = probe_package({**files, "__init__.py": f"{files['__init__.py']}{binding}\n"})
        assert (f"{_PKG}:old" in _rows(find_deprecation_wrappers(_PKG))) is gapped
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("`instance.old` is not resolved" in detail for detail in details) is gapped
        # a copy that needs no gap stays exact, with no gap of any other kind either
        assert gapped or details == []

    def test_external_attribute_stays_silent(self, tmp_path: Path) -> None:
        """Leave external settings out of the audit.

        A settings class exposes a path utility from the standard library. The package has its own ``os`` module and
        a sibling with a retired function, neither of which the absolute ``import os`` reaches.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "import os\nclass Settings:\n    utility = os.sep\n",
                "os.py": "",
                "sibling/__init__.py": "",
                "sibling/path.py": _DEP + f"@{_EXPIRED}\ndef join(): pass\n",
            },
        )
        assert _read_package(pkg, recursive=False) == ([], [])

    @pytest.mark.parametrize(
        ("imported", "definition", "value"),
        [
            pytest.param("from . import sibling", "TIMEOUT = 5", "sibling.TIMEOUT", id="constant"),
            pytest.param(
                "from . import sibling", "import re\nPATTERN = re.compile('x')", "sibling.PATTERN", id="call-result"
            ),
            pytest.param("from . import sibling", "LIMITS = {'requests': 5}", "sibling.LIMITS", id="dict-literal"),
            pytest.param("from . import sibling", "from os import path", "sibling.path", id="external-import"),
            pytest.param(
                "from . import sibling", "class Base:\n    LIMIT = 5", "sibling.Base.LIMIT", id="class-constant"
            ),
            pytest.param(
                "from . import sibling",
                "from enum import Enum\nclass Color(Enum):\n    RED = 1",
                "sibling.Color.RED",
                id="enum-member",
            ),
            pytest.param(
                "from . import sibling",
                "import re\nPATTERN = re.compile('x')",
                "sibling.PATTERN.pattern",
                id="object-attribute",
            ),
            pytest.param(
                "from .sibling import CONFIG",
                "import types\nCONFIG = types.SimpleNamespace(old=1)",
                "CONFIG.old",
                id="constant-attribute-copy",
            ),
            pytest.param("from .sibling import LIMIT", "LIMIT = 5", "LIMIT", id="alias-of-plain-import"),
        ],
    )
    def test_dotted_value_has_no_gap(self, tmp_path: Path, imported: str, definition: str, value: str) -> None:
        """Ignore ordinary values copied through a sibling module.

        A settings class takes defaults from a shared module: constants, attributes of classes and compiled patterns,
        an attribute of a shared settings object, or a plain imported name. No class of that module has a deprecated
        member of the copied name, so a strict audit must accept these defaults without looking for source files for
        the objects that own them.
        """
        pkg = _write(
            tmp_path,
            {"__init__.py": f"{imported}\nclass Settings:\n    old = {value}\n", "sibling.py": f"{definition}\n"},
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


def _assert_rows_or_gap(pkg: Path, *, dynamic: bool) -> list[str]:
    """Check the static read of *pkg* never adds a row, and leaves a gap wherever it misses one of the import scan.

    With *dynamic*, the read must also carry exactly one gap saying the module namespace is not fully analysed; the rows
    beside it are those the rest of the source shows, so one the change drops may still be listed. Returns the gap
    details for further checks.
    """
    imported = _rows(find_deprecation_wrappers(_PKG))
    wrappers, gaps = _read_package(pkg)
    details = [gap.detail for gap in gaps]
    # a row the import scan does not list needs the module gap, and a missing one needs any gap saying why
    assert dynamic or set(_rows(wrappers)) <= set(imported)
    assert _rows(wrappers) == imported or details
    assert sum(_DYNAMIC_NAMESPACE in detail for detail in details) == (1 if dynamic else 0)
    return details


class TestDynamicNamespaceGap:
    """A module that uses its namespace other than to read it gets one gap, and its other rows stay."""

    @pytest.mark.parametrize(
        "helper",
        [
            pytest.param("old = None\nglobals().pop('old', None)\n", id="namespace-pop"),
            pytest.param("old = None\nkey = 'old'\ndel globals()[key]\n", id="computed-key-deletion"),
            pytest.param(
                "import sys\nold = None\ndef _f(arg=delattr(sys.modules[__name__], 'old')): pass\n",
                id="deletion-in-default",
            ),
            pytest.param(
                "import sys\nold = None\n@(delattr(sys.modules[__name__], 'old') or (lambda f: f))\ndef _f(): pass\n",
                id="deletion-in-decorator",
            ),
            pytest.param(
                "import sys\nold = None\nclass _Cleanup:\n    delattr(sys.modules[__name__], 'old')\n",
                id="deletion-in-class-body",
            ),
            pytest.param(
                "import sys\nold = None\nlist(delattr(sys.modules[__name__], 'old') for _ in (0,))\n",
                id="deletion-in-generator",
            ),
            pytest.param(
                "from typing import TYPE_CHECKING\nold = None\nif TYPE_CHECKING:\n    pass\n"
                "else:\n    globals().pop('old', None)\n",
                id="pop-in-type-checking-else",
            ),
            pytest.param(
                "TYPE_CHECKING = True\nold = None\nif TYPE_CHECKING:\n    globals().pop('old', None)\n",
                id="pop-under-own-flag",
            ),
            pytest.param(
                "old = None\nclass _Holder:\n    def helper(self, value=globals().pop('old')): pass\n",
                id="globals-pop-in-class-default",
            ),
            pytest.param("old = None\nlocals().pop('old', None)\n", id="module-locals-pop"),
            pytest.param("old = None\nnamespace = globals()\nnamespace.pop('old', None)\n", id="namespace-alias-pop"),
            pytest.param(
                "import sys\nold = None\nsys.modules[__name__].__dict__.pop('old', None)\n", id="module-dict-pop"
            ),
            pytest.param(
                "import sys\nold = None\nnamespace = sys.modules[__name__].__dict__\ndel namespace['old']\n",
                id="module-dict-alias-deletion",
            ),
            pytest.param("old = None\nglobals()['old'] = 1\n", id="literal-namespace-write"),
            pytest.param("import sys\nold = None\nsetattr(sys.modules[__name__], 'old', 1)\n", id="literal-setattr"),
            pytest.param("old = None\nglobals().update({'other': 1})\n", id="namespace-update"),
            pytest.param("import sys\n_this = sys.modules[__name__]\nold = _this.__name__\n", id="module-alias"),
            pytest.param(f"old = None\n__name__ = '{_PKG}.other'\n", id="renamed-module"),
        ],
    )
    def test_change_in_helper_is_gap(self, probe_package: Callable[..., Path], helper: str) -> None:
        """A helper that changes its own namespace leaves the facade's star import under one gap.

        A facade keeps an expired ``old`` and star-imports a helper that binds ``old`` and then drops or rewrites it
        through ``globals()``, a computed key, an alias of the namespace or of the module, or a ``delattr`` run by a
        default value, a decorator, a class body or a consumed generator, or gives itself the name of another module.
        The source read follows none of this, so it must report the helper once rather than settle the row silently.
        """
        pkg = probe_package({"__init__.py": _STAR_FACADE, "helper.py": helper})
        _assert_rows_or_gap(pkg, dynamic=True)

    @pytest.mark.parametrize(
        "bound",
        [
            pytest.param(_OLD_WRAPPER, id="defined-here"),
            pytest.param("import sys\nfrom .core import _old as old\n", id="re-exported"),
        ],
    )
    @pytest.mark.parametrize(
        "change",
        [
            pytest.param("globals().pop('old')", id="pop"),
            pytest.param("globals()['old'] = None", id="literal-write"),
            pytest.param("key = 'old'\nglobals()[key] = None", id="computed-key"),
            pytest.param("delattr(sys.modules[__name__], 'old')", id="delattr"),
            pytest.param("sys.modules[__name__].old = None", id="attribute-write"),
            pytest.param(f"delattr(sys.modules['{_PKG}'], 'old')", id="entry-under-its-literal-name"),
            pytest.param("key = __name__\ndelattr(sys.modules[key], 'old')", id="entry-under-computed-key"),
            pytest.param("g = globals\ng()['old'] = None", id="builtin-alias"),
            pytest.param("import sys as s\ns.modules[__name__].old = None", id="sys-alias"),
            pytest.param("table = sys.modules\ntable[__name__].old = None", id="module-table-alias"),
            pytest.param("items = setattr(sys.modules[__name__], 'old', None)", id="assigned-value"),
            pytest.param(
                "def configure(plugins=[setattr(sys.modules[__name__], 'old', None) for plugin in ()]): pass",
                id="empty-comprehension-in-default",
            ),
            pytest.param("if not old:\n    globals().pop('old')", id="guarded"),
            pytest.param("class Helper: globals()['old'] = None", id="class-body"),
            pytest.param("@(globals().update(old=None) or str)\ndef helper(): pass", id="decorator"),
        ],
    )
    def test_own_rows_stay_beside_gap(self, probe_package: Callable[..., Path], bound: str, change: str) -> None:
        """A module that rewrites its own namespace keeps the row of its wrapper and says that the row may be wrong.

        A package defines an expired ``old``, or is a facade that only re-exports it from a private module, and then
        removes or replaces it through its namespace, possibly in code that never runs, such as a comprehension over an
        empty plugin list. The source read does not work out what is left of ``old``. It keeps the row, so an overdue
        wrapper that survives still fails the audit, and one module gap tells a strict audit that the namespace was not
        followed.
        """
        pkg = probe_package({"__init__.py": f"{bound}{change}\n", "core.py": _PRIVATE_WRAPPER})
        wrappers, gaps = _read_package(pkg)
        assert _rows(wrappers) == [f"{_PKG}:old"]
        assert [gap.detail for gap in gaps] == [
            f"{_PKG}: {_DYNAMIC_NAMESPACE}, so its rows and star exports may be incomplete"
        ]

    def test_unwalked_helper_gap_reaches_facade_scan(self, probe_package: Callable[..., Path]) -> None:
        """A non-recursive scan of a facade still reports the module gap of a helper it star-imports.

        A facade keeps an expired ``old`` and star-imports a helper that drops ``old`` through ``globals().pop``. The
        helper is outside a non-recursive walk, but its exports decide the facade's rows, so its gap must surface.
        """
        pkg = probe_package({"__init__.py": _STAR_FACADE, "helper.py": "old = None\nglobals().pop('old', None)\n"})
        _, gaps = _read_package(pkg, recursive=False)
        assert [gap.detail for gap in gaps if _DYNAMIC_NAMESPACE in gap.detail] == [
            f"{_PKG}.helper: {_DYNAMIC_NAMESPACE}, so its rows and star exports may be incomplete"
        ]

    @pytest.mark.parametrize(
        "publish",
        [
            pytest.param("globals()['old'] = _old", id="literal-write"),
            pytest.param("key = 'old'\nglobals()[key] = _old", id="computed-key"),
            pytest.param("setattr(sys.modules[__name__], 'old', _old)", id="setattr"),
            pytest.param("list(setattr(sys.modules[__name__], 'old', _old) for _ in (0,))", id="consumed-generator"),
            pytest.param("key = __name__\nsetattr(sys.modules[key], 'old', _old)", id="entry-under-computed-key"),
            pytest.param(f"setattr(sys.modules['{_PKG}'], 'old', _old)", id="entry-under-its-literal-name"),
        ],
    )
    def test_published_private_wrapper_is_gap(self, probe_package: Callable[..., Path], publish: str) -> None:
        """A private wrapper published through the module namespace leaves a module gap.

        A package defines an expired private function and publishes it as ``old`` by writing its own namespace.
        Importing the package lists the published wrapper; the source read does not follow the write, so it must report
        the module rather than miss the expired function silently.
        """
        pkg = probe_package({"__init__.py": f"import sys\n{_PRIVATE_WRAPPER}{publish}\n"})
        assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:old"]
        _assert_rows_or_gap(pkg, dynamic=True)

    @pytest.mark.parametrize(
        "change",
        [
            pytest.param("locals().pop('old')", id="locals-pop-statement"),
            pytest.param("del vars()['old']", id="item-deletion"),
            pytest.param("vars().update(old=None)", id="update"),
            pytest.param("if __debug__:\n    vars().pop('old')", id="guarded-pop"),
            pytest.param("alias = vars().pop('old')", id="popped-member-published"),
        ],
    )
    def test_class_namespace_change_is_gap(self, probe_package: Callable[..., Path], change: str) -> None:
        """A class body that changes its own namespace through ``vars()`` or ``locals()`` leaves the module gap.

        A service class defines an expired ``old`` method and then removes or renames it through the class namespace
        while the body runs. Importing the package finds no ``Service.old``. The source read does not follow the change,
        so it keeps the member and must say that the rows of the module may be incomplete.
        """
        body = "".join(f"    {line}\n" for line in change.splitlines())
        pkg = probe_package({"__init__.py": f"{_SERVICE}{body}"})
        assert f"{_PKG}:Service.old" not in _rows(find_deprecation_wrappers(_PKG))
        wrappers, _ = _read_package(pkg)
        assert _rows(wrappers) == [f"{_PKG}:Service.old"]
        _assert_rows_or_gap(pkg, dynamic=True)

    def test_unsettled_deletion_never_keeps_facade_row(self, probe_package: Callable[..., Path]) -> None:
        """A helper deletion through a rebound ``__name__`` never lets the facade keep its wrapper.

        A facade keeps an expired ``old`` and star-imports a helper that binds ``old``, rebinds ``__name__`` to a
        sibling module and then deletes ``old`` through ``sys.modules[__name__]``, which deletes the sibling's
        ``old``. The helper still exports ``old``, so importing the package lists no row; the source read must not
        list the facade's wrapper, and reports the module namespace as not fully analysed.
        """
        helper = (
            f"import sys\nfrom . import other\nold = None\n__name__ = '{_PKG}.other'\ndel sys.modules[__name__].old\n"
        )
        pkg = probe_package({"__init__.py": _STAR_FACADE, "helper.py": helper, "other.py": "old = None\n"})
        assert _rows(find_deprecation_wrappers(_PKG)) == []
        assert _read_package(pkg)[0] == []
        _assert_rows_or_gap(pkg, dynamic=True)

    @pytest.mark.parametrize(
        "helper",
        [
            pytest.param("tmp = None\nif __debug__:\n    del tmp\n", id="guarded-plain-deletion"),
            pytest.param("old = None\ndel old\n", id="plain-deletion"),
            pytest.param("old = None\n_names = sorted(globals())\n", id="globals-read"),
            pytest.param("old = None\ndef reset(): globals()['old'] = 1\n", id="write-in-uncalled-function"),
            pytest.param(
                "from typing import TYPE_CHECKING\nold = None\nif TYPE_CHECKING:\n    globals().pop('old', None)\n",
                id="pop-under-type-checking",
            ),
            pytest.param(
                "import typing\nold = None\nif typing.TYPE_CHECKING:\n    globals().pop('old', None)\n",
                id="pop-under-qualified-type-checking",
            ),
            pytest.param(f"old = None\n__name__ = '{_PKG}.helper'\n", id="own-name-assigned"),
            pytest.param("old = None\nclass _Proxy:\n    __name__ = 'proxy'\n", id="name-of-a-class"),
        ],
    )
    def test_harmless_code_has_no_gap(self, probe_package: Callable[..., Path], helper: str) -> None:
        """A helper that leaves its namespace alone adds no module gap.

        A helper deletes a name with a plain statement, only reads ``globals()``, writes them in a function that import
        does not call, pops a name under ``if TYPE_CHECKING:``, or assigns ``__name__`` the literal name it already has,
        as compatibility modules such as ``_yaml`` do. None of these can change a name of the helper unseen, so a facade
        star-importing it must not fail a strict audit on a coarse module gap.
        """
        pkg = probe_package({"__init__.py": _STAR_FACADE, "helper.py": helper, "other.py": "flag = 1\n"})
        _assert_rows_or_gap(pkg, dynamic=False)


class TestUnsettledBinding:
    """A binding that may not run leaves a gap naming what it may hide, not the coarse module gap."""

    def test_star_import_keeps_surviving_wrapper(self, probe_package: Callable[..., Path]) -> None:
        """A helper that may not bind ``old`` at its star import leaves a gap naming it.

        A facade keeps an expired ``old`` and star-imports a helper. The helper binds ``old`` only after a call that
        raises inside ``with suppress(...)``, so it may export no ``old`` and the facade's wrapper may stay live. The
        read names ``old`` in a gap, not in the coarse module gap.
        """
        helper = "from contextlib import suppress\nwith suppress(ValueError):\n    int('x')\n    old = None\n"
        pkg = probe_package({"__init__.py": _STAR_FACADE, "helper.py": helper})
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert [("`old`" in detail) for detail in details] == [True]

    @pytest.mark.parametrize(
        ("bindings", "flag"),
        [
            pytest.param("FLAG = True\ndef _f(arg=(FLAG := False)): pass", "FLAG", id="rebound-in-a-default"),
            pytest.param("__FLAG = True\n_Sub__FLAG = False", "__FLAG", id="mangled"),
            pytest.param("FLAG = False\nfrom .options import *", "FLAG", id="intervening-star"),
        ],
    )
    def test_flag_leaves_override_unsettled(self, probe_package: Callable[..., Path], bindings: str, flag: str) -> None:
        """A conditional override can hide an inherited deprecation.

        A subclass overrides an expired inherited method only under a flag. It keeps the expired method when a default
        value rebinds the flag, Python reads a mangled flag, or a plugin leaves the flag unchanged. The scan does not
        evaluate the flag and reports a conditional override in every case.
        """
        source = (
            f"{_DEP}{bindings}\n"
            f"class Base:\n    @{_EXPIRED}\n    def old(self): pass\n"
            f"class Sub(Base):\n    if {flag}:\n        def old(self): pass\n"
        )
        pkg = probe_package({"__init__.py": source, "options.py": "__all__ = []\n"})
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("conditional override of `old`" in detail for detail in details)


class TestCallFormWrapping:
    """A value that may pass on a wrapper, or a class serving one, is reported like the equivalent decorator."""

    @pytest.mark.parametrize(
        ("source", "gapped"),
        [
            pytest.param(f"{_PRIVATE_WRAPPER}old = wrap(_old)\n", True, id="wrapper-argument"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = wrap(target=_old)\n", True, id="wrapper-keyword"),
            pytest.param(f"{_SERVICE}Api = wrap(Service)\n", True, id="class-argument"),
            pytest.param(f"{_PRIVATE_WRAPPER}count = wrap(1)\n", False, id="literal-argument"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = {_EXPIRED}(wrap)\n", False, id="factory-call"),
            pytest.param(f"{_PRIVATE_WRAPPER}class Api:\n    old = wrap(_old)\n", True, id="class-body-module-wrapper"),
            pytest.param(f"{_SERVICE}    old = wrap(old)\n", True, id="class-body-member-wrapper"),
            pytest.param(
                f"{_PRIVATE_WRAPPER}class Api:\n    count = wrap(1)\n", False, id="class-body-literal-argument"
            ),
            pytest.param(f"{_SERVICE}    label = repr(old)\n", False, id="class-body-builtin-call"),
            pytest.param(f"{_SERVICE}    new = {_EXPIRED}(wrap)\n", False, id="class-body-factory-call"),
            pytest.param(
                f"{_PRIVATE_WRAPPER}class Api:\n    _old = 1\n    old = wrap(_old)\n",
                False,
                id="class-local-shadows-wrapper",
            ),
            pytest.param(f"{_PRIVATE_WRAPPER}old = next(wrap(_old) for _ in (0,))\n", True, id="generator-body"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = wrap(_old) if True else _old\n", True, id="conditional-expression"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = lambda: wrap(_old)\n", False, id="lambda-body"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = [wrap(_old)][0]\n", True, id="subscripted-display"),
            pytest.param(f"{_PRIVATE_WRAPPER}registry = [wrap(_old)]\n", False, id="unsubscripted-display"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = (wrap(_old),)[0]\n", True, id="selected-tuple-element"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = {{'k': wrap(_old)}}['k']\n", True, id="selected-dict-value"),
            pytest.param(
                f"{_PRIVATE_WRAPPER}class Api:\n    old = [wrap(_old)][0]\n", True, id="class-selected-list-element"
            ),
            pytest.param(f"{_PRIVATE_WRAPPER}old = wrap(wrap(_old))\n", True, id="nested-call-argument"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = wrap if not wrap else _old\n", True, id="branch"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = None or _old\n", True, id="boolean-operand"),
            pytest.param(f"{_PRIVATE_WRAPPER}class Api:\n    old = None or _old\n", True, id="class-body-operand"),
            pytest.param(f"{_PRIVATE_WRAPPER}known = _old is not None\n", False, id="comparison"),
            pytest.param(
                f"{_PRIVATE_WRAPPER}def register(cls):\n    cls.old = _old\n    return cls\n"
                "class Plain: pass\nPublic = register(Plain)\n",
                True,
                id="class-given-a-member",
            ),
        ],
    )
    def test_matches_import_scan_or_gap(self, probe_package: Callable[..., Path], source: str, gapped: bool) -> None:
        """A value that may be the wrapper or class it reads leaves its name under a gap.

        A package passes a private expired function or a class with an expired method to a home-grown ``wrap`` helper
        that returns its argument, and publishes the result at module level or as a class attribute, including over
        the expired method it wraps and from a list, tuple or dict display it indexes at once. Another package picks
        the expired function in one branch of ``fast if FAST else _old``, or registers a plain class through a helper
        that adds the expired method to it. Importing the package lists the published wrapper, so the source read must
        list it or name the value in a gap; a literal argument, a builtin, a comparison, a recognized factory call, a
        lambda body or a display nobody indexes stays exact, with no gap.
        """
        pkg = probe_package({"__init__.py": f"def wrap(target): return target\n{source}"})
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("may give the deprecation wrapper" in detail for detail in details) is gapped
        # a case that needs no gap stays exact, with no gap of any other kind either
        assert gapped or details == []

    def test_module_argument_is_gap(self, probe_package: Callable[..., Path]) -> None:
        """A call that receives a module of the package may return its private wrapper.

        A package picks its backend with a helper that takes the backend module and returns one function of it. That
        function is private, deprecated and expired, so importing the package lists it only under the public name. The
        source read does not run the helper and must name the call in a gap.
        """
        source = "from . import _fast\ndef pick(backend): return backend._old\nrun = pick(_fast)\n"
        pkg = probe_package({"__init__.py": source, "_fast.py": _PRIVATE_WRAPPER})
        assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:run"]
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert ["`pick(_fast)` may give the deprecation wrapper" in detail for detail in details] == [True]

    @pytest.mark.parametrize(
        ("body", "gapped"),
        [
            pytest.param("old = functools.partial(_old)", False, id="stdlib-callee"),
            pytest.param("import functools\nold = functools.partial(_old)", True, id="stdlib-module-of-the-class"),
            pytest.param("from functools import partial\nold = partial(_old)", True, id="stdlib-name-of-the-class"),
            pytest.param("from .shim import partial\nold = partial(_old)", True, id="project-name-of-the-class"),
        ],
    )
    def test_callee_bound_in_class_body(self, probe_package: Callable[..., Path], body: str, gapped: bool) -> None:
        """A call through a name the class body binds may return its argument; a standard-library callee does not.

        A package publishes an expired private function as a class attribute through ``partial``. The class may bind
        that name itself, to the standard-library function or to a home-grown helper that returns its argument. The
        source read does not look up what a class body binds, so it reports each such call. A module-level import of
        the standard library is known to build a new object and stays exact, with no gap.
        """
        lines = "".join(f"    {line}\n" for line in body.splitlines())
        source = f"import functools\n{_PRIVATE_WRAPPER}class Api:\n{lines}"
        pkg = probe_package({"__init__.py": source, "shim.py": "def partial(target): return target\n"})
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert ["partial(_old)` may give the deprecation wrapper" in detail for detail in details] == [True] * gapped


class TestConditionalStarImport:
    """An in-tree star import that may not run leaves the names it may copy unsettled."""

    @pytest.mark.parametrize(
        ("body", "fallback"),
        [
            pytest.param(
                "try:\n    from ._speedups import *\nexcept ImportError:\n    from ._fallback import *\n",
                "old = None\n",
                id="try-fallback",
            ),
            pytest.param("if __debug__:\n    from ._fallback import *\n", "old = None\n", id="guarded"),
            pytest.param(
                "from contextlib import suppress\n"
                "with suppress(ValueError):\n    int('x')\n    from ._fallback import *\n",
                "old = None\n",
                id="skipped-in-with",
            ),
            pytest.param(
                "if __debug__:\n    from ._fallback import *\n",
                "__all__ = list(('old',))\nold = None\n",
                id="unread-exports",
            ),
        ],
    )
    def test_matches_import_scan_or_gap(self, probe_package: Callable[..., Path], body: str, fallback: str) -> None:
        """A star import under ``try`` or ``if`` that may replace the facade's wrapper leaves it under a gap.

        A facade keeps an expired ``old`` and then star-imports an accelerated module, falling back to a pure-Python
        one, or star-imports a module only in debug builds. Both modules bind ``old``, so importing the package
        replaces the wrapper; the source read must not keep it silently, and must say why when it cannot list the
        names the import copies.
        """
        files = {"__init__.py": f"{_DEP}@{_EXPIRED}\ndef old(): pass\n{body}", "_speedups.py": "old = None\n"}
        pkg = probe_package({**files, "_fallback.py": fallback})
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("`old` may be rebound" in detail for detail in details)

    @pytest.mark.parametrize(
        ("guard", "helper", "gapped"),
        [
            pytest.param("if True:\n    from .helper import *\n", _PRIVATE_WRAPPER, True, id="guarded"),
            pytest.param(
                "try:\n    from .helper import *\nexcept ImportError:\n    pass\n", _PRIVATE_WRAPPER, True, id="try"
            ),
            pytest.param("if True:\n    from .helper import *\n", "_old = 1\n", False, id="plain-export"),
        ],
    )
    def test_private_export_published_later_is_gap(
        self, probe_package: Callable[..., Path], guard: str, helper: str, gapped: bool
    ) -> None:
        """A guarded star import that alone brings in a private wrapper leaves a gap when the wrapper is published.

        A facade star-imports a helper under ``if`` or ``try``; the helper's ``__all__`` lists its private expired
        ``_old``, and the facade then publishes it as ``old``. Importing the package lists ``old``, while the source
        read cannot settle whether the guarded import ran, so it must name ``_old`` in a gap rather than drop the row
        silently. A plain value exported the same way brings no wrapper and stays exact, with no gap.
        """
        pkg = probe_package({"__init__.py": f"{guard}old = _old\n", "helper.py": f"__all__ = ['_old']\n{helper}"})
        assert (f"{_PKG}:old" in _rows(find_deprecation_wrappers(_PKG))) is gapped
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("`_old` may be rebound" in detail for detail in details) is gapped
        assert gapped or details == []


class TestBoundInBlock:
    """A block that may not run and gives a name a wrapper no module lists leaves a gap for it."""

    @pytest.mark.parametrize(
        "block",
        [
            pytest.param(
                "try:\n    from ._fast import _old as run\nexcept ImportError:\n    run = None\n", id="try-fallback"
            ),
            pytest.param("if __debug__:\n    from ._fast import _old as run\n", id="guarded"),
            pytest.param(
                "from contextlib import suppress\nwith suppress(ImportError):\n    import json\n"
                "    from ._fast import _old as run\n",
                id="with-after-another-import",
            ),
        ],
    )
    def test_private_wrapper_is_gap(self, probe_package: Callable[..., Path], block: str) -> None:
        """A private wrapper that a guarded import publishes under a public name is reported.

        A package prefers the accelerated ``_old`` of its ``_fast`` module and publishes it as ``run``, with a fallback
        for installations without it. The function is deprecated and expired, and ``_fast`` gives it no row since its
        name there is private. Importing the package lists ``run``, so a source read that does not settle which binding
        ran must name ``run`` in a gap.
        """
        pkg = probe_package({"__init__.py": block, "_fast.py": _PRIVATE_WRAPPER})
        assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:run"]
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert ["`run` may be rebound" in detail for detail in details] == [True]

    def test_public_function_keeps_its_row_without_gap(self, probe_package: Callable[..., Path]) -> None:
        """A guarded import of a public deprecated function hides nothing, since its own module lists it.

        A package re-exports the expired ``old`` of a submodule with a ``try`` import and a fallback. The submodule's
        row covers the function, as in the import scan, so a strict audit must not fail on the import.
        """
        block = "try:\n    from .impl import old\nexcept ImportError:\n    old = None\n"
        pkg = probe_package({"__init__.py": block, "impl.py": f"{_DEP}@{_EXPIRED}\ndef old(): pass\n"})
        wrappers, gaps = _read_package(pkg)
        assert (_rows(wrappers), gaps) == ([f"{_PKG}.impl:old"], [])
        assert _rows(find_deprecation_wrappers(_PKG)) == _rows(wrappers)

    @pytest.mark.parametrize(
        ("use", "published", "gap"),
        [
            pytest.param("run = Service.old\n", "run", "`Service.old` is not resolved", id="module-alias"),
            pytest.param(
                "class Api:\n    run = Service.old\n", "Api.run", "`Service.old` is not resolved", id="class-member"
            ),
            pytest.param("class Api:\n    run = old\n", "Api.run", "`old` is not resolved", id="function-as-member"),
            pytest.param(
                "run = Service.old or None\n", "run", "`Service.old or None` may give the deprecation", id="operand"
            ),
        ],
    )
    def test_read_of_imported_name_is_gap(
        self, probe_package: Callable[..., Path], use: str, published: str, gap: str
    ) -> None:
        """A deprecation copied from a name that a guarded import binds is reported where it is copied.

        A package takes a service class and a function from an optional module, with a fallback, and publishes the
        expired method or function again under its own name. The optional module lists its own deprecations, but not the
        new name, which importing the package does list. The source read does not settle what the guarded import bound,
        so it must name the read in a gap.
        """
        block = "try:\n    from ._fast import Service, old\nexcept ImportError:\n    Service = old = None\n"
        impl = f"{_SERVICE}@{_EXPIRED}\ndef old(): pass\n"
        pkg = probe_package({"__init__.py": f"{block}{use}", "_fast.py": impl})
        assert f"{_PKG}:{published}" in _rows(find_deprecation_wrappers(_PKG))
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert [gap in detail for detail in details] == [True]

    @pytest.mark.parametrize(
        ("body", "published"),
        [
            pytest.param("if __debug__:\n    class Client(_Service): pass\n", "Client.old", id="subclass"),
            pytest.param("for run in (_old,): pass\n", "run", id="loop"),
            pytest.param("class Client:\n    if __debug__:\n        run = _old\n", "Client.run", id="member"),
            pytest.param("class Client:\n    for run in (_old,): pass\n", "Client.run", id="member-of-loop"),
            pytest.param(
                "class Client:\n    try:\n        class Inner(_Service): pass\n    except TypeError: pass\n",
                "Client.Inner.old",
                id="nested-subclass",
            ),
        ],
    )
    def test_value_is_gap(self, probe_package: Callable[..., Path], body: str, published: str) -> None:
        """A wrapper that a block binds to a public name, or a public subclass inherits, is reported.

        A package keeps an expired function and a service class with an expired method private. It publishes one under a
        public name inside an ``if``, ``try`` or loop, at module level or in a class body, for example only when an
        optional feature is available. Importing the package lists the public name; the source read does not settle
        whether the block ran, so it must leave a gap.
        """
        source = f"{_PRIVATE_WRAPPER}class _Service:\n    @{_EXPIRED}\n    def old(self): pass\n{body}"
        pkg = probe_package({"__init__.py": source})
        assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:{published}"]
        assert len(_assert_rows_or_gap(pkg, dynamic=False)) == 1


class TestReplacedOwnerRead:
    """Reading a member off a class a decorator may replace is reported, even when the original body lacks it."""

    def test_read_through_replaced_class_is_gap(self, probe_package: Callable[..., Path]) -> None:
        """A public alias read off a decorator-swapped class leaves a gap naming the read.

        A package decorates an empty private facade class with a helper that returns another class serving an expired
        ``old`` method, then publishes ``old = _Facade.old``. Importing the package lists the published method, so the
        source read must name the read in a gap rather than lose the row silently.
        """
        pkg = probe_package({"__init__.py": f"{_SWAPPING_DECORATOR}@swap\nclass _Facade: pass\nold = _Facade.old\n"})
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("`_Facade.old`" in detail for detail in details)


class TestUncommonShapes:
    """Unusual shapes give the import scan's rows, or fewer with a gap, never a silent miss or an extra row."""

    @pytest.mark.parametrize(
        "statement",
        [
            pytest.param("label = (Inner := None)", id="assigned-value"),
            pytest.param("def configure(arg=0 and (Inner := None)): pass", id="guarded"),
        ],
    )
    def test_definition_time_write_replaces_nested_class(
        self, probe_package: Callable[..., Path], statement: str
    ) -> None:
        """A walrus run while a class body defines a member leaves a gap for the nested class it may replace.

        A service class nests an ``Inner`` class with an expired ``old`` method, and a later statement in the same
        body writes ``Inner`` through an assignment expression in an assigned value or a short-circuited default. The
        source read does not settle whether ``Inner`` still holds the class, so it must not list ``Outer.Inner.old``
        and must name ``Inner`` in a gap.
        """
        pkg = probe_package({"__init__.py": f"{_NESTED_INNER}    {statement}\n"})
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("`Inner` may be rebound" in detail for detail in details)

    @pytest.mark.parametrize(
        "files",
        [
            pytest.param(
                {
                    "__init__.py": "class Api:\n    if True:\n        from .impl import _old as old\n",
                    "impl.py": _PRIVATE_WRAPPER,
                },
                id="class-import-in-if",
            ),
            pytest.param(
                {
                    "__init__.py": "class Api:\n    try:\n        from .impl import _old as old\n"
                    "    except ImportError:\n        old = None\n",
                    "impl.py": _PRIVATE_WRAPPER,
                },
                id="class-import-in-try",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_DEP}class Outer:\n    class _Base:\n        @{_EXPIRED}\n"
                    "        def old(self): pass\n    class Inner(_Base):\n        old = None\n        del old\n",
                },
                id="deleted-override-of-inherited",
            ),
            pytest.param(
                {
                    "__init__.py": "from deprecate import TargetMode, deprecated, deprecated_class\n"
                    "class Outer:\n    @deprecated_class(deprecated_in='1', remove_in='2')\n    class Inner:\n"
                    f"        @{_EXPIRED}\n        def old(self): pass\nInner = Outer.Inner\n",
                },
                id="nested-proxy-also-exported",
            ),
        ],
    )
    def test_uncommon_shape_matches_import_scan(
        self, probe_package: Callable[..., Path], files: dict[str, str]
    ) -> None:
        """An unusual but legal shape gives the import scan's rows, or fewer with a gap saying why.

        A library writes its compatibility names in ways the source read does not follow step by step: an import inside
        an ``if`` or ``try`` of a class body, a ``del`` that uncovers an inherited method, or a nested class proxy
        exported a second time at module level. A strict static audit
        must not pass by silently missing a row the import scan reports, nor fail on a row it does not have.
        """
        pkg = probe_package(files)
        _assert_rows_or_gap(pkg, dynamic=False)

    @pytest.mark.parametrize(
        "files",
        [
            pytest.param(
                {
                    "__init__.py": "class _Clean:\n    _old = None\nclass Api:\n    from . import sibling\n"
                    "    vars()['sibling'] = _Clean\n    old = sibling._old\n",
                    "sibling.py": _PRIVATE_WRAPPER,
                },
                id="namespace-write-over-class-import",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_DEP}class _Base:\n    @{_EXPIRED}\n    def old(self): pass\n"
                    "enabled = bool(0)\nclass Service(_Base):\n    if enabled:\n        locals()['old'] = None\n"
                },
                id="skipped-namespace-write-over-inherited",
            ),
            pytest.param(
                {"__init__.py": f"{_PRIVATE_WRAPPER}class Api:\n    locals()['old'] = _old\n"},
                id="published-through-locals",
            ),
            pytest.param(
                {"__init__.py": f"{_PRIVATE_WRAPPER}class Api:\n    vars().update(old=_old)\n"},
                id="published-through-update",
            ),
            pytest.param(
                {
                    "__init__.py": "from .helper import *\n",
                    "helper.py": f"import sys\n{_DEP}@{_EXPIRED}\ndef old(): pass\nenabled = bool(0)\n"
                    "cache = {False: 0}\ndel cache[enabled and delattr(sys.modules[__name__], 'old')]\n",
                },
                id="skipped-delattr-in-del-target",
            ),
            pytest.param(
                {"__init__.py": _STAR_FACADE, "helper.py": "old = None\na = b = globals()\na.pop('old')\n"},
                id="chained-namespace-alias",
            ),
            pytest.param(
                {"__init__.py": _STAR_FACADE, "helper.py": "old = None\na: dict = globals()\na.pop('old')\n"},
                id="annotated-namespace-alias",
            ),
            pytest.param(
                {"__init__.py": _STAR_FACADE, "helper.py": "old = None\na = globals()\nb = a\nb.pop('old')\n"},
                id="copied-namespace-alias",
            ),
            pytest.param(
                {"__init__.py": f"{_PRIVATE_WRAPPER}ns: dict = globals()\nns['old'] = _old\n"},
                id="publish-through-annotated-alias",
            ),
            pytest.param(
                {"__init__.py": _STAR_FACADE, "helper.py": "old = None\ng = globals\ng().pop('old')\n"},
                id="builtin-alias",
            ),
            pytest.param(
                {
                    "__init__.py": _STAR_FACADE,
                    "helper.py": "import sys as s\nold = None\ndel s.modules[__name__].old\n",
                },
                id="sys-alias",
            ),
            pytest.param(
                {"__init__.py": _STAR_FACADE, "helper.py": "old = None\ndel old\nif bool(0):\n    old = None\n"},
                id="conditional-rebinding-after-del",
            ),
            pytest.param(
                {"__init__.py": _STAR_FACADE, "helper.py": "old = None\n__all__ = list(('old',))\n"},
                id="unread-star-over-wrapper",
            ),
        ],
    )
    def test_reported_shape_matches_import_scan(
        self, probe_package: Callable[..., Path], files: dict[str, str]
    ) -> None:
        """A shape that changes a name behind the source read gives no extra row and no silent miss.

        A library rebinds, deletes or publishes a deprecated name through a namespace builtin, an alias of one or a
        star import whose list cannot be read. The static audit may report fewer rows than the import
        scan when a gap says why, but never a row the import scan does not have.
        """
        pkg = probe_package(files)
        imported = _rows(find_deprecation_wrappers(_PKG))
        wrappers, gaps = _read_package(pkg)
        assert set(_rows(wrappers)) <= set(imported)
        assert _rows(wrappers) == imported or gaps
