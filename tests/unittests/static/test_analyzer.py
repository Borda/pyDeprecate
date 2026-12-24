"""Unit tests for the static module analyzer."""

import sys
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

#: The fixed text of the one gap a module gets when it changes its namespace in a way the reader does not follow.
_DYNAMIC_NAMESPACE = "dynamic namespace changes are not fully analysed"

#: A facade keeping an expired ``old`` and then star-importing every public name of its ``helper`` module.
_STAR_FACADE = f"{_DEP}@{_EXPIRED}\ndef old(): pass\nfrom .helper import *\n"

#: A class ``Outer`` nesting a class ``Inner`` with an expired ``old`` method; more of the ``Outer`` body may follow.
_NESTED_INNER = f"{_DEP}class Outer:\n    class Inner:\n        @{_EXPIRED}\n        def old(self): pass\n"

#: A call deleting ``old`` from the calling module's own namespace.
_DELETE_OLD = "delattr(sys.modules[__name__], 'old')"

#: The start of a helper that binds ``old`` and imports its sibling ``other``, so ``sys.modules`` holds that sibling.
_IMPORT_OTHER = "import sys\nfrom . import other\nold = None\n"

#: A class decorator that swaps the class it receives for one serving an expired ``old`` method.
_SWAPPING_DECORATOR = f"{_DEP}def swap(cls):\n    class Replaced:\n        @{_EXPIRED}\n        def old(self): pass\n"
_SWAPPING_DECORATOR += "    return Replaced\n"

#: Skips a case whose annotation must run when the function is defined; since Python 3.14 annotations are deferred.
_EAGER_ANNOTATIONS = pytest.mark.skipif(sys.version_info >= (3, 14), reason="annotations are deferred")


def _compare_with_import_scan(pkg: Path, imported: list[str], gapped: bool) -> None:
    """Check the static read of *pkg* against the import scan: the same rows, or none and one rebind gap of ``old``."""
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:{name}" for name in imported]
    wrappers, gaps = _read_package(pkg)
    if gapped:
        assert wrappers == []
        assert [gap.kind for gap in gaps] == [_GapKind.STATIC_UNRESOLVED]
        assert "`old` may be rebound" in gaps[0].detail
    else:
        assert (_rows(wrappers), gaps) == ([f"{_PKG}:{name}" for name in imported], [])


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

    @pytest.mark.parametrize(
        ("statement", "imported", "gapped"),
        [
            pytest.param("items = [(old := x) for x in (None,)]", [], False, id="assigned-comprehension"),
            pytest.param("items = [(old := x) for x in ()]", ["old"], True, id="assigned-empty-comprehension"),
            pytest.param(f"items = {_REBIND_OLD}", [], False, id="assigned-namespace-write"),
            pytest.param("id((old := None))", [], False, id="call-argument"),
            pytest.param(
                "_held = old\nold = None\nitems = [(old := _held) for _ in (1,)]", ["old"], True, id="published-wrapper"
            ),
            pytest.param("def helper(arg=(old := None)): pass", [], False, id="walrus-in-default"),
            pytest.param(
                "enabled = False\ndef helper(arg=enabled and (old := None)): pass",
                ["old"],
                True,
                id="guarded-walrus-in-default",
            ),
            pytest.param("((old := None) for _ in (0,))", ["old"], True, id="unconsumed-generator"),
            pytest.param("list((lambda: (old := None))() for _ in (0,))", ["old"], False, id="lambda-local-walrus"),
            pytest.param(
                "_held = old\nold = None\nitems = setattr(sys.modules[__name__], 'old', _held)",
                ["old"],
                True,
                id="assigned-namespace-write-of-wrapper",
            ),
            pytest.param(
                "_held = old\nold = None\ndef helper(arg=setattr(sys.modules[__name__], 'old', _held)): pass",
                ["old"],
                True,
                id="namespace-write-of-wrapper-in-default",
            ),
            pytest.param(f"2 < 1 < {_REBIND_OLD}", ["old"], True, id="later-comparator"),
            pytest.param(
                f"def helper(arg=1 > 2 > {_REBIND_OLD}): pass", ["old"], True, id="later-comparator-in-default"
            ),
            pytest.param(
                f"from . import other\ndef helper(arg=setattr(sys.modules['{_PKG}.other'], 'old', None)): pass",
                ["old"],
                False,
                id="other-module-entry",
            ),
        ],
    )
    def test_execution_time_write_matches_import_scan(
        self, probe_package: Callable[..., Path], statement: str, imported: list[str], gapped: bool
    ) -> None:
        """A write that runs with a statement replaces the wrapper as importing does, and an uncertain one is a gap.

        A package keeps an expired ``old`` and then runs a statement that may rebind it on the way: a walrus inside an
        assigned comprehension, a call argument or a default value, a namespace write on an assignment's right-hand
        side, a chained comparison, a generator nobody consumes, or a write into another module's ``sys.modules``
        entry. Where importing settles the outcome the static read must list the same rows; where the source alone
        cannot settle it, the read must leave a gap rather than drop or keep the wrapper silently.
        """
        pkg = probe_package({"__init__.py": f"{_OLD_WRAPPER}{statement}\n", "other.py": ""})
        _compare_with_import_scan(pkg, imported, gapped)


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
        ("write", "gapped"),
        [
            pytest.param("globals()['count'] = 1", False, id="namespace-literal"),
            pytest.param("count = 1", False, id="plain-literal"),
            pytest.param("count = _old", True, id="published-alias"),
        ],
    )
    def test_gap_only_for_possible_wrapper(self, probe_package: Callable[..., Path], write: str, gapped: bool) -> None:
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
        assert ["`count` may be rebound" in gap.detail for gap in gaps] == ([True] if gapped else [])

    @pytest.mark.parametrize(
        "block",
        [
            pytest.param("    if False:\n        tools = None\n", id="guarded-if"),
            pytest.param("    with suppress(ValueError):\n        fail()\n        tools = None\n", id="skipped-with"),
        ],
    )
    @pytest.mark.parametrize(
        "alias",
        [
            pytest.param("    tools = sibling\n", id="alias"),
            pytest.param("    from . import sibling as tools\n", id="class-local-import"),
        ],
    )
    def test_class_alias_of_rebound_module_is_gap(
        self, probe_package: Callable[..., Path], block: str, alias: str
    ) -> None:
        """A class-body alias or import of a module that a guarded or skipped statement may clear leaves a gap.

        A service class keeps a sibling module as ``tools``, through an alias or a class-local import, may set
        ``tools = None`` in a branch that never runs or after a call whose error a context manager suppresses, and then
        publishes ``tools._old``, an expired private function, as its ``old`` member. Importing the package keeps the
        module, so ``Api.old`` is listed; the source read cannot settle what ``tools`` holds, so it must name ``tools``
        in a gap rather than drop the row silently.
        """
        source = f"from . import sibling\n{_SUPPRESS}class Api:\n{alias}{block}    old = tools._old\n"
        pkg = probe_package({"__init__.py": source, "sibling.py": _PRIVATE_WRAPPER})
        assert f"{_PKG}:Api.old" in _rows(find_deprecation_wrappers(_PKG))
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("`tools` may be rebound" in detail for detail in details)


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
        ("impl", "imported", "gapped"),
        [
            pytest.param("if False:\n    old = None\n", ["old"], True, id="possibly-absent"),
            pytest.param("old = None\n", [], False, id="definite"),
        ],
    )
    def test_second_hop_keeps_absence(
        self, probe_package: Callable[..., Path], impl: str, imported: list[str], gapped: bool
    ) -> None:
        """A facade star-imports a bridge that star-imports an implementation binding ``old`` only under a guard.

        The facade defines an expired ``old`` before the star import. When the guard never runs neither star import
        copies ``old``, so the wrapper stays live; the static read must report that it cannot tell, as it does for a
        direct star import, while a definite binding replaces the wrapper without a gap.
        """
        pkg = probe_package(
            {
                "__init__.py": f"{_DEP}@{_EXPIRED}\ndef old(): pass\nfrom .bridge import *\n",
                "bridge.py": "from .impl import *\n",
                "impl.py": impl,
            }
        )
        _compare_with_import_scan(pkg, imported, gapped)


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
            pytest.param("False", "`remove_in` is `False`, not a string", id="false"),
            pytest.param("REMOVAL", "`remove_in` is `REMOVAL`, not a literal", id="unbound-name"),
            pytest.param("[]", "`remove_in` is `[]`, not a string", id="empty-list"),
            pytest.param("('3', '0')", "`remove_in` is `('3', '0')`, not a string", id="tuple"),
        ],
    )
    def test_reason_names_why_version_is_unread(self, tmp_path: Path, value: str, reason: str) -> None:
        """A number, a boolean or a container is reported as not a string; only an expression is not a literal.

        ``remove_in=3`` or ``remove_in=[]`` is a literal, so the gap that called it "not a literal" pointed the author
        at the wrong fix: the version must be written as a string such as ``"3.0"``, not moved out of a variable.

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
            pytest.param("class Service:\n    from . import sibling", "sibling._old", id="class-local-import"),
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
        ("statement", "name", "sibling"),
        [
            pytest.param(
                "class Service:\n    from .sibling import _old", "_old", _PRIVATE_WRAPPER, id="class-local-function"
            ),
            pytest.param("from .sibling import Helper\nclass Service:", "Helper", _HELPER, id="module-import-class"),
            pytest.param("class Service:\n    from .sibling import Helper", "Helper", _HELPER, id="class-local-class"),
        ],
    )
    def test_alias_of_imported_name_matches_import_scan(
        self, probe_package: Callable[..., Path], statement: str, name: str, sibling: str
    ) -> None:
        """A class body that imports a name and aliases it bare lists exactly the rows the import scan lists.

        A service class imports a private deprecated function or a helper class with an expired method from a sibling
        module, either at module level or inside its own body, and re-exposes it under a public name. An imported
        function is a class attribute twice over, under its import name and under the alias; an imported class stays
        the sibling's class, so its method is listed once, under the sibling module, and never as a nested member.
        """
        pkg = probe_package(
            {
                "__init__.py": f"{statement}\n    old = {name}\n",
                "sibling.py": sibling,
            }
        )
        wrappers, gaps = _read_package(pkg)
        assert (_rows(wrappers), gaps) == (_rows(find_deprecation_wrappers(_PKG)), [])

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
                {"__init__.py": f"import sys\n{_SERVICE}instance = Service()\n"},
                "setattr(sys.modules[__name__], 'old', instance.old)",
                True,
                id="setattr-publish",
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

    def test_constant_attribute_copy_has_no_gap(self, tmp_path: Path) -> None:
        """An attribute copied off an imported settings object holds no deprecation and needs no gap.

        A service class reads a default from a shared namespace object. No class of that module has a deprecated
        member of the same name, so a strict audit stays clean.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "from .sibling import CONFIG\nclass Api:\n    old = CONFIG.old\n",
                "sibling.py": "import types\nCONFIG = types.SimpleNamespace(old=1)\n",
            },
        )
        assert _read_package(pkg) == ([], [])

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


def _assert_rows_or_gap(pkg: Path, *, dynamic: bool) -> list[str]:
    """Check the static read of *pkg* never adds a row, and leaves a gap wherever it misses one of the import scan.

    With *dynamic*, the read must also carry exactly one gap saying the module namespace is not fully analysed. Returns
    the gap details for further checks.
    """
    imported = _rows(find_deprecation_wrappers(_PKG))
    wrappers, gaps = _read_package(pkg)
    details = [gap.detail for gap in gaps]
    # a row the import scan does not list is always wrong, and a missing one needs a gap saying why
    assert set(_rows(wrappers)) <= set(imported)
    assert _rows(wrappers) == imported or details
    assert sum(_DYNAMIC_NAMESPACE in detail for detail in details) == (1 if dynamic else 0)
    return details


class TestDynamicNamespaceGap:
    """A namespace change the reader does not follow leaves one module-level gap instead of a silent wrong row."""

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
                "import sys\nold = None\nkey = __name__\ndef _f(arg=delattr(sys.modules[key], 'old')): pass\n",
                id="unknown-entry-deletion-in-default",
            ),
            pytest.param(
                f"import sys\nold = None\ndef _f(arg=delattr(sys.modules['{_PKG}.helper'], 'old')): pass\n",
                id="own-name-entry-deletion-in-default",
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
            pytest.param(
                "import sys\nold = None\nclass _Holder:\n"
                "    def helper(self, value=delattr(sys.modules[__name__], 'old')): pass\n",
                id="module-entry-deletion-in-class-default",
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
        ],
    )
    def test_untracked_change_in_helper_is_gap(self, probe_package: Callable[..., Path], helper: str) -> None:
        """A helper that changes its namespace in an untracked way leaves the facade's star import under a gap.

        A facade keeps an expired ``old`` and star-imports a helper that first binds ``old`` and then drops it again
        through ``globals().pop``, a computed key, or a ``delattr`` run by a default value, a decorator, a class body or
        a consumed generator. A default value that deletes through a ``sys.modules`` entry the source does not settle,
        or through the helper's own literal entry, counts too. Importing the package keeps the facade's wrapper; the
        source read does not follow these changes, so it must report one module gap rather than lose the row silently.
        """
        pkg = probe_package({"__init__.py": _STAR_FACADE, "helper.py": helper})
        _assert_rows_or_gap(pkg, dynamic=True)

    @pytest.mark.parametrize(
        "change",
        [
            pytest.param("globals().pop('old')\n", id="namespace-pop"),
            pytest.param("list(delattr(sys.modules[__name__], 'old') for _ in (0,))\n", id="deletion-in-generator"),
        ],
    )
    def test_untracked_deletion_of_own_wrapper_drops_row(self, probe_package: Callable[..., Path], change: str) -> None:
        """A module dropping its own expired wrapper in an untracked way lists no row for it, and says why.

        A package defines an expired ``old`` and then removes it through ``globals().pop`` or a ``delattr`` inside a
        consumed generator. Importing the package finds no ``old``, so the source read must not list it either, and the
        module gap tells a strict audit the namespace was not followed exactly.
        """
        pkg = probe_package({"__init__.py": f"{_OLD_WRAPPER}{change}"})
        assert _rows(find_deprecation_wrappers(_PKG)) == []
        _assert_rows_or_gap(pkg, dynamic=True)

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

    def test_generator_publishing_private_wrapper_is_gap(self, probe_package: Callable[..., Path]) -> None:
        """A consumed generator that publishes a private wrapper under a public name leaves a module gap.

        A package defines an expired private function and publishes it as ``old`` through ``setattr`` on its own module
        entry, inside a generator that ``list`` consumes. Importing the package lists the published wrapper; the source
        read does not follow writes in a generator body, so it must report the module gap.
        """
        source = f"import sys\n{_PRIVATE_WRAPPER}list(setattr(sys.modules[__name__], 'old', _old) for _ in (0,))\n"
        pkg = probe_package({"__init__.py": source})
        _assert_rows_or_gap(pkg, dynamic=True)

    @pytest.mark.parametrize(
        "helper",
        [
            pytest.param("tmp = None\nif __debug__:\n    del tmp\n", id="guarded-plain-deletion"),
            pytest.param("old = None\ndel old\n", id="plain-deletion"),
            pytest.param("old = None\nglobals()['old'] = 1\n", id="literal-namespace-write"),
            pytest.param("import sys\nold = None\nsetattr(sys.modules[__name__], 'old', 1)\n", id="literal-setattr"),
            pytest.param("import sys\nold = None\ndelattr(sys.modules[__name__], 'old')\n", id="literal-delattr"),
            pytest.param("old = None\n_names = sorted(globals())\n", id="globals-read"),
            pytest.param("old = None\nglobals().update({'other': 1})\n", id="namespace-update"),
            pytest.param(
                f"{_IMPORT_OTHER}def _f(arg=delattr(sys.modules['{_PKG}.other'], 'flag')): pass\n",
                id="foreign-deletion-in-default",
            ),
            pytest.param(
                f"{_IMPORT_OTHER}key = 'flag'\ndelattr(sys.modules['{_PKG}.other'], key)\n",
                id="foreign-computed-deletion",
            ),
            pytest.param(
                f"{_IMPORT_OTHER}list(delattr(sys.modules['{_PKG}.other'], 'flag') for _ in (0,))\n",
                id="foreign-deletion-in-generator",
            ),
            pytest.param(
                f"{_IMPORT_OTHER}list(setattr(sys.modules['{_PKG}.other'], 'flag', 2) for _ in (0,))\n",
                id="foreign-write-in-generator",
            ),
            pytest.param(
                "from typing import TYPE_CHECKING\nold = None\nif TYPE_CHECKING:\n    globals().pop('old', None)\n",
                id="pop-under-type-checking",
            ),
            pytest.param(
                "import typing\nold = None\nif typing.TYPE_CHECKING:\n    globals().pop('old', None)\n",
                id="pop-under-qualified-type-checking",
            ),
            pytest.param(
                "old = None\nclass _Holder:\n    old = None\n    def helper(self, value=vars().pop('old')): pass\n",
                id="class-local-pop-in-default",
            ),
            pytest.param("locals()['old'] = None\n", id="module-locals-literal-write"),
            pytest.param("import sys\nsys.modules[__name__].__dict__['old'] = None\n", id="module-dict-literal-write"),
            pytest.param("import sys\n_this = sys.modules[__name__]\nold = _this.__name__\n", id="read-only-alias"),
        ],
    )
    def test_tracked_change_has_no_dynamic_gap(self, probe_package: Callable[..., Path], helper: str) -> None:
        """A namespace change the reader follows exactly, or one that deletes nothing here, adds no module gap.

        A helper deletes or rewrites a name with a plain statement, a literal namespace key, a literal ``setattr`` or
        ``delattr`` on its own module entry, only reads ``globals()``, or adds names through ``globals().update``. Or it
        deletes or writes a name of a sibling module through that module's literal ``sys.modules`` entry, in a default
        value, under a computed key or in a consumed generator, which leaves the helper's own namespace alone. None of
        these can drop a name of the helper unseen, so a facade star-importing it must not fail a strict audit on a
        coarse module gap.
        """
        pkg = probe_package({"__init__.py": _STAR_FACADE, "helper.py": helper, "other.py": "flag = 1\n"})
        _assert_rows_or_gap(pkg, dynamic=False)


class TestTrackedNamespaceChange:
    """Namespace changes the reader follows exactly give the import scan's rows, or a gap naming the name."""

    @pytest.mark.parametrize(
        ("helper", "gapped"),
        [
            pytest.param(
                "from contextlib import suppress\nwith suppress(ValueError):\n    int('x')\n    old = None\n",
                True,
                id="skipped-literal-binding",
            ),
            pytest.param(
                "import sys\nfrom . import other\nold = None\ndel old\n"
                f"setattr(sys.modules['{_PKG}.other'], 'old', None)\n",
                False,
                id="foreign-entry-write-after-deletion",
            ),
        ],
    )
    def test_star_import_keeps_surviving_wrapper(
        self, probe_package: Callable[..., Path], helper: str, gapped: bool
    ) -> None:
        """A helper that may not bind ``old`` at its star import leaves the facade's expired wrapper reported.

        A facade keeps an expired ``old`` and star-imports a helper. The helper binds ``old`` only after a call that
        raises inside ``with suppress(...)``, so it may export no ``old``, and the read names ``old`` in a gap. Or it
        deletes ``old`` and then writes that name into another module's entry, so it surely exports no ``old`` and the
        read lists the facade's wrapper exactly, with no gap. Neither case gets the coarse module gap.
        """
        pkg = probe_package({"__init__.py": _STAR_FACADE, "helper.py": helper, "other.py": ""})
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert [("`old`" in detail) for detail in details] == ([True] if gapped else [])

    @pytest.mark.parametrize(
        ("helper", "dynamic"),
        [
            pytest.param(
                "import sys\ndef delattr(obj, key): pass\nold = None\ndelattr(sys.modules[__name__], 'old')\n",
                False,
                id="shadowed-delattr",
            ),
            pytest.param(
                "import sys\nfrom . import other\nold = None\n"
                f"__name__ = '{_PKG}.other'\ndel sys.modules[__name__].old\n",
                True,
                id="rebound-module-name",
            ),
        ],
    )
    def test_unsettled_deletion_never_keeps_facade_row(
        self, probe_package: Callable[..., Path], helper: str, dynamic: bool
    ) -> None:
        """A helper deletion that may not remove ``old`` from the helper never lets the facade keep its wrapper.

        A facade keeps an expired ``old`` and star-imports a helper that binds ``old`` and then "deletes" it through a
        ``delattr`` the helper rebound to a no-op, or through ``sys.modules[__name__]`` after rebinding ``__name__`` to
        a sibling module, which deletes the sibling's ``old``. Either way the helper still exports ``old``, so importing
        the package lists no row; the source read must not list the facade's wrapper, and names why where it cannot
        settle the deletion.
        """
        files = {"__init__.py": _STAR_FACADE, "helper.py": helper, "other.py": "old = None\n"}
        pkg = probe_package(files)
        assert _rows(find_deprecation_wrappers(_PKG)) == []
        _assert_rows_or_gap(pkg, dynamic=dynamic)

    @pytest.mark.parametrize(
        ("change", "imported", "gapped"),
        [
            pytest.param("    def helper(self, arg=vars().pop('old')): pass\n", [], False, id="pop-in-default"),
            pytest.param("    locals().pop('old')\n", [], False, id="locals-pop-statement"),
            pytest.param("    del vars()['old']\n", [], False, id="item-deletion"),
            pytest.param(
                "    def helper(self, arg=vars().pop('other', None)): pass\n",
                ["Service.old"],
                False,
                id="pop-other-name",
            ),
            pytest.param("    vars().update(old=None)\n", [], True, id="update"),
            pytest.param("    if __debug__:\n        vars().pop('old')\n", [], True, id="guarded-pop"),
        ],
    )
    def test_class_namespace_change_matches_import_scan(
        self, probe_package: Callable[..., Path], change: str, imported: list[str], gapped: bool
    ) -> None:
        """A class body that changes its own namespace through ``vars()`` or ``locals()`` keeps no stale member.

        A service class defines an expired ``old`` method and then removes it from the class namespace while the body
        runs: through ``vars().pop`` in a method default, a ``locals().pop`` or ``del vars()[...]`` statement, a bulk
        ``vars().update`` or a pop under a condition. Importing the package finds no ``Service.old``, so the source read
        must not list it either, and names ``old`` in a gap where it cannot settle the change; a pop of another name
        leaves ``old`` exact, with no gap.
        """
        pkg = probe_package({"__init__.py": f"{_SERVICE}{change}"})
        assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:{name}" for name in imported]
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("`old`" in detail for detail in details) is gapped
        # a change the read settles stays exact, with no gap of any other kind either
        assert gapped or details == []

    def test_module_delattr_removes_own_wrapper(self, probe_package: Callable[..., Path]) -> None:
        """A bare ``delattr`` on the module's own entry removes its wrapper from the rows, as importing does.

        A package defines an expired ``old`` and then deletes it with ``delattr(sys.modules[__name__], 'old')``.
        Importing the package finds no ``old``, so the source read must not list it either.
        """
        pkg = probe_package({"__init__.py": f"{_OLD_WRAPPER}delattr(sys.modules[__name__], 'old')\n"})
        assert _rows(find_deprecation_wrappers(_PKG)) == []
        assert _read_package(pkg) == ([], [])

    @pytest.mark.parametrize(
        ("change", "imported", "gapped"),
        [
            pytest.param(f"globals()['old'] = {_DELETE_OLD}", [], False, id="namespace-item-target"),
            pytest.param(f"sys.modules[__name__].old = {_DELETE_OLD}", [], False, id="namespace-attribute-target"),
            pytest.param(f"discarded = {_DELETE_OLD}", ["old"], False, id="unrelated-target"),
            pytest.param(f"x = (old := None) or {_DELETE_OLD}", ["old"], True, id="walrus-before-deletion"),
            pytest.param(f"x = {_DELETE_OLD} or (old := None)", [], True, id="walrus-after-deletion"),
            pytest.param(f"{_DELETE_OLD} or (old := None)", [], True, id="statement-walrus-after-deletion"),
            pytest.param(f"key = 'other'\nglobals()[key] = {_DELETE_OLD}", ["old"], True, id="computed-key-target"),
            pytest.param(
                f"from . import other\nkey = other.__name__\nsys.modules[key].old = {_DELETE_OLD}",
                ["old"],
                True,
                id="unsettled-entry-target",
            ),
            pytest.param(f"old = [{_DELETE_OLD}][0] = 1", ["old"], True, id="deletion-in-later-target"),
            pytest.param(f"[{_DELETE_OLD}][0] = old = 1", [], False, id="deletion-in-earlier-target"),
            pytest.param(f"x = {_DELETE_OLD} or {_REBIND_OLD}", [], True, id="setattr-restores-in-value"),
            pytest.param(f"{_DELETE_OLD} or {_REBIND_OLD}", [], True, id="statement-setattr-restores"),
            pytest.param(
                f"key = 'old'\nx = {_DELETE_OLD} or setattr(sys.modules[__name__], key, None)",
                [],
                True,
                id="computed-key-restores-in-value",
            ),
        ],
    )
    def test_deletion_in_assigned_value_matches_import_scan(
        self, probe_package: Callable[..., Path], change: str, imported: list[str], gapped: bool
    ) -> None:
        """A helper deleting ``old`` inside a statement that also binds names is followed or names ``old`` in a gap.

        A facade keeps an expired ``old`` and star-imports a helper that binds ``old`` and then deletes it with a
        ``delattr`` inside a statement. When the deletion is the value of an assignment to ``globals()['old']`` or to
        ``sys.modules[__name__].old``, the target binds after the value ran, so the helper exports ``old`` again and
        importing the package drops the facade's row; an unrelated target leaves the deletion in force. A walrus that
        binds ``old`` in the same statement runs before or after the deletion, and a target under a computed key or in
        a ``sys.modules`` entry the source does not settle may or may not be ``old``, so the read must either match the
        import scan or say that ``old`` is not settled, and never list a row the import scan lacks. The same holds when
        the deletion sits in another target, which runs after ``old`` binds when it comes later and before when it
        comes earlier, and when the value restores ``old`` through ``setattr`` right after deleting it.
        """
        files = {"__init__.py": _STAR_FACADE, "helper.py": f"import sys\nold = None\n{change}\n", "other.py": ""}
        pkg = probe_package(files)
        assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:{name}" for name in imported]
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("`old`" in detail for detail in details) is gapped

    @pytest.mark.parametrize(
        ("source", "gapped"),
        [
            pytest.param(
                f"import sys\n{_PRIVATE_WRAPPER}key = __name__\nsetattr(sys.modules[key], 'old', _old)\n",
                True,
                id="computed-entry-setattr",
            ),
            pytest.param(
                f"{_OLD_WRAPPER}key = __name__\ndelattr(sys.modules[key], 'old')\n", True, id="computed-entry-delattr"
            ),
            pytest.param(
                f"import sys\n{_PRIVATE_WRAPPER}setattr(sys.modules['{_PKG}'], 'old', _old)\n",
                True,
                id="own-name-entry-setattr",
            ),
            pytest.param(f"{_OLD_WRAPPER}delattr(sys.modules['{_PKG}'], 'old')\n", False, id="own-name-entry-delattr"),
        ],
    )
    def test_module_entry_write_matches_import_scan_or_gap(
        self, probe_package: Callable[..., Path], source: str, gapped: bool
    ) -> None:
        """A ``setattr`` or ``delattr`` on a ``sys.modules`` entry other than ``__name__`` is followed or reported.

        A package reaches its own module through ``sys.modules[key]`` with ``key = __name__``, or through its literal
        name, and then publishes a private expired function as ``old`` or deletes its expired ``old``. Importing the
        package lists the published wrapper and drops the deleted one, so the source read must never keep the deleted
        row, and must list the published one or name ``old`` in a gap; a plain deletion from the literal entry stays
        exact, with no gap.
        """
        pkg = probe_package({"__init__.py": source})
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("`old`" in detail for detail in details) is gapped

    @pytest.mark.parametrize(
        ("rebinding", "gapped"),
        [
            pytest.param("def _f(arg=(FLAG := False)): pass", True, id="def-default"),
            pytest.param("def _f(fn=lambda arg=(FLAG := False): arg): pass", True, id="lambda-default"),
            pytest.param("def _f(fn=lambda *, arg=(FLAG := False): arg): pass", True, id="lambda-keyword-default"),
            pytest.param("def _f(fn=lambda: (FLAG := False)): pass", False, id="lambda-body"),
            pytest.param(
                "def _f(arg: (FLAG := False)): pass", True, id="parameter-annotation", marks=_EAGER_ANNOTATIONS
            ),
            pytest.param(
                "def _f(arg: (FLAG := False), /): pass", True, id="positional-annotation", marks=_EAGER_ANNOTATIONS
            ),
            pytest.param(
                "def _f(*, arg: (FLAG := False)): pass", True, id="keyword-annotation", marks=_EAGER_ANNOTATIONS
            ),
            pytest.param(
                "def _f(*args: (FLAG := False)): pass", True, id="vararg-annotation", marks=_EAGER_ANNOTATIONS
            ),
            pytest.param(
                "def _f(**kwargs: (FLAG := False)): pass", True, id="kwarg-annotation", marks=_EAGER_ANNOTATIONS
            ),
            pytest.param("def _f() -> (FLAG := False): pass", True, id="return-annotation", marks=_EAGER_ANNOTATIONS),
            pytest.param("_slot: (FLAG := False) = 1", True, id="variable-annotation", marks=_EAGER_ANNOTATIONS),
        ],
    )
    def test_definition_time_flag_unsettles_class_branch(
        self, probe_package: Callable[..., Path], rebinding: str, gapped: bool
    ) -> None:
        """A flag rebound by a walrus in a default value no longer picks a class branch from its earlier literal.

        A package sets ``FLAG = True`` and then rebinds it to ``False`` through a walrus in a function default, or in
        the default of a lambda that is itself a function default. A subclass overrides an expired inherited method
        only under ``if FLAG``, so at runtime it inherits the expired method; the source read must list that row or
        report a gap rather than drop it silently. A walrus in a lambda body binds the lambda's own local, so the flag
        keeps its literal and the read stays exact, with no gap. Without postponed annotations, a walrus in a parameter,
        return or variable annotation runs at definition time too, so it rebinds the flag like a default does.
        """
        source = (
            f"{_DEP}FLAG = True\n{rebinding}\n"
            f"class Base:\n    @{_EXPIRED}\n    def old(self): pass\n"
            "class Sub(Base):\n    if FLAG:\n        def old(self): pass\n"
        )
        pkg = probe_package({"__init__.py": source})
        assert bool(_assert_rows_or_gap(pkg, dynamic=False)) is gapped

    @pytest.mark.parametrize(
        ("bindings", "flag"),
        [
            pytest.param("__FLAG = True\n_Sub__FLAG = False", "__FLAG", id="mangled"),
            pytest.param("FLAG = False\nfrom .options import *", "FLAG", id="intervening-star"),
        ],
    )
    def test_uncertain_flag_leaves_override_unsettled(
        self, probe_package: Callable[..., Path], bindings: str, flag: str
    ) -> None:
        """A conditional override can hide an inherited deprecation.

        A subclass keeps an expired method when Python reads a mangled flag or a plugin leaves the flag
        unchanged. The scan reports a conditional override in either case.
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
    """An unrecognized call over a wrapper or a class is reported like the equivalent decorator."""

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
            pytest.param(f"{_PRIVATE_WRAPPER}old = wrap(_old) if True else _old\n", True, id="conditional-expression"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = next(wrap(_old) for _ in (0,))\n", True, id="generator-body"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = lambda: wrap(_old)\n", False, id="lambda-body"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = [wrap(_old)][0]\n", True, id="subscripted-display"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = _old and wrap(_old)\n", True, id="boolean-operand"),
            pytest.param(f"{_PRIVATE_WRAPPER}registry = [wrap(_old)]\n", False, id="unsubscripted-display"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = wrap(wrap(_old))\n", True, id="nested-call-argument"),
            pytest.param(
                f"{_SERVICE}    old = wrap(old) if True else old\n", True, id="class-body-conditional-expression"
            ),
            pytest.param(
                f"{_PRIVATE_WRAPPER}class Api:\n    _old = 1\n    old = [wrap(_old)][0]\n",
                False,
                id="class-local-shadows-nested-argument",
            ),
        ],
    )
    def test_matches_import_scan_or_gap(self, probe_package: Callable[..., Path], source: str, gapped: bool) -> None:
        """A helper that may return the wrapper or class it receives leaves its result under a gap.

        A package passes a private expired function or a class with an expired method to a home-grown ``wrap`` helper
        that returns its argument, and publishes the result at module level or as a class attribute, including over
        the expired method it wraps. Importing the package lists the published wrapper, so the source read must list
        it or name the call in a gap; a literal argument, a builtin or a recognized factory call stays exactly as
        before, with no gap.
        """
        pkg = probe_package({"__init__.py": f"def wrap(target): return target\n{source}"})
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("`wrap`" in detail for detail in details) is gapped
        # a case that needs no gap stays exact, with no gap of any other kind either
        assert gapped or details == []

    @pytest.mark.parametrize(
        ("files", "callee"),
        [
            pytest.param(
                {
                    "__init__.py": (
                        f"from typing import cast\n{_PRIVATE_WRAPPER}class Api:\n"
                        "    cast = wrap\n    old = cast(_old)\n"
                    )
                },
                "cast",
                id="class-local-shadows-stdlib-name",
            ),
            pytest.param(
                {
                    "__init__.py": (
                        f"import typing\n{_PRIVATE_WRAPPER}class Api:\n"
                        "    from . import shim as typing\n    old = typing.cast(_old)\n"
                    ),
                    "shim.py": "def cast(target): return target\n",
                },
                "typing.cast",
                id="class-import-shadows-stdlib-module",
            ),
            pytest.param(
                {"__init__.py": f"import functools\n{_PRIVATE_WRAPPER}class Api:\n    old = functools.partial(_old)\n"},
                None,
                id="unshadowed-stdlib-callee",
            ),
            pytest.param(
                {
                    "__init__.py": (
                        f"import functools\n{_PRIVATE_WRAPPER}class Api:\n"
                        "    import functools\n    old = functools.partial(_old)\n"
                    )
                },
                None,
                id="class-import-same-stdlib-module",
            ),
            pytest.param(
                {
                    "__init__.py": (
                        f"{_PRIVATE_WRAPPER}class Api:\n    from functools import partial\n    old = partial(_old)\n"
                    )
                },
                None,
                id="class-import-stdlib-name",
            ),
            pytest.param(
                {
                    "__init__.py": (
                        f"{_PRIVATE_WRAPPER}class Api:\n    from .shim import partial\n    old = partial(_old)\n"
                    ),
                    "shim.py": "def partial(target): return target\n",
                },
                "partial",
                id="class-import-project-name",
            ),
            pytest.param(
                {
                    "__init__.py": (
                        f"import functools\n{_PRIVATE_WRAPPER}class _Shim:\n    partial = staticmethod(wrap)\n"
                        "class Api:\n    import functools\n    functools = _Shim\n    old = functools.partial(_old)\n"
                    )
                },
                "functools.partial",
                id="class-import-rebound-to-project",
            ),
            pytest.param(
                {
                    "__init__.py": "class Api:\n    from . import sibling\n    old = wrap(sibling._old)\n",
                    "sibling.py": _PRIVATE_WRAPPER,
                },
                "wrap",
                id="class-import-module-argument",
            ),
            pytest.param(
                {
                    "__init__.py": "class Api:\n    from .sibling import _old\n    old = wrap(_old)\n",
                    "sibling.py": _PRIVATE_WRAPPER,
                },
                "wrap",
                id="class-import-name-argument",
            ),
            pytest.param(
                {
                    "__init__.py": "class Api:\n    from . import sibling\n    sibling = wrap(sibling._old)\n",
                    "sibling.py": _PRIVATE_WRAPPER,
                },
                "wrap",
                id="class-import-rebound-by-call",
            ),
            pytest.param(
                {
                    "__init__.py": "class Api:\n    from . import sibling\n    sibling = sibling._old\n",
                    "sibling.py": _PRIVATE_WRAPPER,
                },
                None,
                id="class-import-rebound-by-alias",
            ),
            pytest.param(
                {
                    "__init__.py": "class Api:\n    from . import sibling\n    sibling = alias = sibling._old\n",
                    "sibling.py": _PRIVATE_WRAPPER,
                },
                None,
                id="class-import-rebound-by-chained-alias",
            ),
            pytest.param(
                {
                    "__init__.py": (
                        "class _Plain:\n    _old = None\nclass Api:\n    from . import sibling\n"
                        "    @(lambda func: _Plain)\n    def sibling(self): pass\n    alias = sibling._old\n"
                    ),
                    "sibling.py": _PRIVATE_WRAPPER,
                },
                None,
                id="class-import-rebound-by-def",
            ),
            pytest.param(
                {
                    "__init__.py": (
                        "class Api:\n    from . import sibling\n    slot: (sibling := None) = sibling._old\n"
                    ),
                    "sibling.py": _PRIVATE_WRAPPER,
                },
                None,
                id="class-import-rebound-in-annotation",
                marks=_EAGER_ANNOTATIONS,
            ),
            pytest.param(
                {
                    "__init__.py": "class Api:\n    from .sibling import Helper\n    api = wrap(Helper)\n",
                    "sibling.py": _HELPER,
                },
                "wrap",
                id="class-import-class-argument",
            ),
        ],
    )
    def test_class_local_binding_matches_import_scan_or_gap(
        self, probe_package: Callable[..., Path], files: dict[str, str], callee: Optional[str]
    ) -> None:
        """A call in a class body reads its callee and arguments through the class's own bindings first.

        A package publishes an expired private function as a class attribute through a call. The class rebinds the
        callee's name, so a standard-library spelling such as ``cast`` or ``typing.cast`` runs a home-grown helper
        that returns its argument, or the argument comes from a module, a name or a class the class body imports
        itself, including a statement that reads the imported module and then rebinds its name. Importing the package
        lists the published wrapper, so the source read must list it or name the call in a gap. A standard-library
        callee the class leaves alone, or imports again from the standard library, builds a new object and stays exact,
        with no gap; once a later assignment or definition replaces such an import, the class stops reading through it.
        """
        pkg = probe_package({**files, "__init__.py": f"def wrap(target): return target\n{files['__init__.py']}"})
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any(f"`{callee}`" in detail for detail in details) is (callee is not None)
        # a case that needs no gap stays exact, with no gap of any other kind either
        assert callee is not None or details == []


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
        assert details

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
        ("source", "gapped"),
        [
            pytest.param(f"{_PRIVATE_WRAPPER}old = wrap(_old) if True else _old\n", True, id="conditional-expression"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = next(wrap(_old) for _ in (0,))\n", True, id="generator-body"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = lambda: wrap(_old)\n", False, id="lambda-body"),
            pytest.param(f"{_SERVICE}    old = wrap(old) if True else old\n", True, id="class-conditional-expression"),
            pytest.param(
                f"{_PRIVATE_WRAPPER}class Api:\n    _old = 1\n    old = [wrap(_old)][0]\n",
                False,
                id="class-local-shadows-nested-argument",
            ),
            pytest.param(f"{_PRIVATE_WRAPPER}old = [wrap(_old)][0]\n", True, id="selected-list-element"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = (wrap(_old),)[0]\n", True, id="selected-tuple-element"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = {{'k': wrap(_old)}}['k']\n", True, id="selected-dict-value"),
            pytest.param(f"{_PRIVATE_WRAPPER}old = [[wrap(_old)]][0][0]\n", True, id="nested-selected-display"),
            pytest.param(
                f"{_PRIVATE_WRAPPER}class Api:\n    old = [wrap(_old)][0]\n", True, id="class-selected-list-element"
            ),
            pytest.param(f"{_PRIVATE_WRAPPER}old = [wrap(_old)]\n", False, id="unselected-display"),
        ],
    )
    def test_call_nested_in_value_is_gap(self, probe_package: Callable[..., Path], source: str, gapped: bool) -> None:
        """An unrecognized call anywhere in an assigned value, not only the outermost one, is named in a gap.

        A package passes a private expired function to a home-grown ``wrap`` helper inside a conditional expression,
        a consumed generator or a list, tuple or dict display it indexes at once, and publishes the result, at module
        level or as a class attribute. Importing the package lists the published wrapper, so the source read must name
        the call in a gap. A lambda body runs only when called, a class local hiding the wrapper passes nothing, and a
        display nobody indexes publishes the container rather than the wrapper, so all three stay exact, with no gap.
        """
        pkg = probe_package({"__init__.py": f"def wrap(target): return target\n{source}"})
        details = _assert_rows_or_gap(pkg, dynamic=False)
        assert any("`wrap`" in detail for detail in details) is gapped
        assert gapped or details == []

    @pytest.mark.parametrize(
        ("statement", "gap"),
        [
            pytest.param("def configure(arg=(Inner := None)): pass", None, id="default"),
            pytest.param("@(Inner := (lambda func: func))\ndef configure(): pass", None, id="decorator"),
            pytest.param("def configure(arg: (Inner := None)): pass", None, id="annotation", marks=_EAGER_ANNOTATIONS),
            pytest.param("class Other((Inner := object)): pass", "members inherited from", id="base"),
            pytest.param("label = (Inner := None)", None, id="assigned-value"),
            pytest.param("def configure(arg=0 and (Inner := None)): pass", "`Inner` may be rebound", id="guarded"),
        ],
    )
    def test_definition_time_write_replaces_nested_class(
        self, probe_package: Callable[..., Path], statement: str, gap: Optional[str]
    ) -> None:
        """A walrus run while a class body defines a member replaces the nested class it names, as importing does.

        A service class nests an ``Inner`` class with an expired ``old`` method, and a later statement in the same
        body writes ``Inner`` through an assignment expression in a default value, a decorator, an eager annotation, a
        base or an assigned value. That write runs while the class body executes, so importing the package lists no
        ``Outer.Inner.old``; the source read must not list it either, and must name ``Inner`` in a gap when the write
        may be skipped.
        """
        body = "".join(f"    {line}\n" for line in statement.splitlines())
        pkg = probe_package({"__init__.py": f"{_NESTED_INNER}{body}"})
        details = _assert_rows_or_gap(pkg, dynamic=False)
        # an exact read leaves no gap at all; otherwise the named gap explains the missing row
        assert (details == []) if gap is None else any(gap in detail for detail in details)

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
                    "__init__.py": f"{_DEP}@{_EXPIRED}\ndef old(): pass\nfrom .helper import *\n",
                    "helper.py": "old = None\ndel (old,)\n",
                },
                id="tuple-deletion-in-star-source",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_DEP}@{_EXPIRED}\ndef old(): pass\nfrom .helper import *\n",
                    "helper.py": "old = None\nif True:\n    del [old]\n",
                },
                id="conditional-list-deletion-in-star-source",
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
        an ``if`` or ``try`` of a class body, a ``del`` that uncovers an inherited method, a ``del`` of a tuple or list
        in a star-imported helper, or a nested class proxy exported a second time at module level. A strict static audit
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
                {"__init__.py": f"{_SERVICE}    locals = lambda: {{}}\n    locals().pop('old', None)\n"},
                id="class-local-locals",
            ),
            pytest.param(
                {"__init__.py": f"{_SERVICE}    alias = vars().pop('old')\n"},
                id="popped-member-published",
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
                    "__init__.py": _STAR_FACADE,
                    "helper.py": "import sys\nfrom . import other\nold = None\n"
                    f"globals()['__name__'] = '{_PKG}.other'\ndel sys.modules[__name__].old\n",
                    "other.py": "old = None\n",
                },
                id="name-rebound-by-namespace-write",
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
                {
                    "__init__.py": _STAR_FACADE,
                    "helper.py": "def globals(): return {'old': None}\nold = None\ndel globals()['old']\n",
                },
                id="shadowed-globals-deletion",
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
                {"__init__.py": f"{_OLD_WRAPPER}g = globals\ng()['old'] = None\n"},
                id="builtin-alias-own-module",
            ),
            pytest.param(
                {"__init__.py": f"{_OLD_WRAPPER}import sys as s\ns.modules[__name__].old = None\n"},
                id="sys-alias-own-module",
            ),
            pytest.param(
                {
                    "__init__.py": _STAR_FACADE,
                    "helper.py": "import sys\nold = None\nenabled = bool(0)\ncache = {False: 0}\n"
                    "del cache[enabled and delattr(sys.modules[__name__], 'old')]\n",
                },
                id="skipped-delattr-behind-facade",
            ),
            pytest.param(
                {
                    "__init__.py": "from .helper import *\n",
                    "helper.py": f"import sys\n{_DEP}@{_EXPIRED}\ndef old(): pass\n"
                    "enabled = bool(0)\ncache = {False: 0}\n"
                    "del cache[enabled and delattr(sys.modules[__name__], 'old')]\n",
                },
                id="skipped-delattr-of-wrapper-behind-facade",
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
                {"__init__.py": f"{_OLD_WRAPPER}x: globals().pop('old') = 1\n"},
                id="deletion-in-annotation",
                marks=_EAGER_ANNOTATIONS,
            ),
            pytest.param(
                {"__init__.py": f"{_OLD_WRAPPER}x: setattr(sys.modules[__name__], 'old', None) = 1\n"},
                id="write-in-annotation",
                marks=_EAGER_ANNOTATIONS,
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

        A library rebinds, deletes or publishes a deprecated name through a namespace builtin, an alias of one, an
        annotation or a star import whose list cannot be read. The static audit may report fewer rows than the import
        scan when a gap says why, but never a row the import scan does not have.
        """
        pkg = probe_package(files)
        imported = _rows(find_deprecation_wrappers(_PKG))
        wrappers, gaps = _read_package(pkg)
        assert set(_rows(wrappers)) <= set(imported)
        assert _rows(wrappers) == imported or gaps
