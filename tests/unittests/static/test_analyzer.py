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

_SUPPRESS = "from contextlib import suppress\ndef fail(): raise ValueError\n"

_SERVICE = f"{_DEP}class Service:\n    @{_EXPIRED}\n    def old(self): pass\n"

_PRIVATE_WRAPPER = f"{_DEP}@{_EXPIRED}\ndef _old(): pass\n"

_HELPER = f"{_DEP}class Helper:\n    @{_EXPIRED}\n    def old(self): pass\n"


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
