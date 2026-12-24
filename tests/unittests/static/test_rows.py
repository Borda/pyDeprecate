"""Unit tests for the rows a static run builds over proxies and classes, and the gaps it leaves beside them."""

from pathlib import Path
from typing import Callable

import pytest

from deprecate._cli.static import _static_policy_findings
from deprecate._gaps import _STACKED_RENAME, _GapKind
from deprecate._static.checks import _unresolved
from deprecate.audit import DeprecationWrapperInfo, find_deprecation_wrappers
from deprecate.audit._policy import _build_policy_spec
from deprecate.audit._scan import _collect_skipped_modules
from tests.unittests.static._helpers import _DEP, _EXPIRED, _PKG, _read_module, _read_package, _rows
from tests.unittests.static._helpers import probe_package as probe_package

_HEADER = _DEP + "from deprecate import deprecated_class, deprecated_instance\n"
_WIDGET_CLASS = f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n"
_SCHEDULE = "deprecated_in='1', remove_in='9'"
_EXPIRED_GETITEM = f"    @{_EXPIRED}\n    def __getitem__(self, key): pass\n"
_FIELD_HEADER = _HEADER + "from dataclasses import dataclass\nfrom deprecate._fields import deprecated_fields\n"
_RENAME = f"deprecated_fields({{'amount': 'total'}}, {_SCHEDULE})"
_MODEL = f"@{_RENAME}\nclass C:\n    total: int\n"
_PRIVATE_BASE = f"@{_RENAME}\nclass _B:\n    total: int\n"
_GETTER = f"    @deprecated({_SCHEDULE}, message_template='Read total')\n    @property\n    def amount(self): pass\n"
_DISPLAY = f"    @{_EXPIRED}\n    def display(self): pass\n"
_PROXY = f"@deprecated_class({_SCHEDULE})\n"
_PUBLIC_CHILD = _MODEL + "class D(C): pass\n"


def _field_rows(rows: list[DeprecationWrapperInfo]) -> list[tuple[object, ...]]:
    """Compare ordered schedules including the source coordinates and aliases omitted by row equality."""
    return [
        (
            row.module,
            row.function,
            row.api_type,
            row.deprecated_info,
            row.source_file,
            row.source_line,
            row._field_aliases,
        )
        for row in rows
    ]


class TestProxyMembers:
    """The source members a class proxy still serves, listed as rows or named by one gap, as the import scan does."""

    @pytest.mark.parametrize(
        ("source", "expected", "gapped"),
        [
            pytest.param(
                _WIDGET_CLASS
                + f"_Inner = deprecated_instance(_Widget, target={{}}, attrs_mapping={{'old': None}}, {_SCHEDULE})\n"
                + f"Widget = deprecated_instance(_Inner, attrs_mapping={{'old': 'get'}}, {_SCHEDULE})\n",
                ["Widget"],
                True,
                id="outer-rename",
            ),
            pytest.param(
                _WIDGET_CLASS
                + "    def alias(self): pass\n"
                + f"_Inner = deprecated_instance(_Widget, attrs_mapping={{'alias': 'old'}}, {_SCHEDULE})\n"
                + f"Widget = deprecated_instance(_Inner, target={{}}, attrs_mapping={{'alias': None}}, {_SCHEDULE})\n",
                ["Widget"],
                True,
                id="inner-rename",
            ),
            pytest.param(
                _WIDGET_CLASS
                + f"_Inner = deprecated_instance(_Widget, target={{}}, attrs_mapping={{'old': None}}, {_SCHEDULE})\n"
                + f"Widget = deprecated_instance(_Inner, attrs_mapping={{'old': 'get'}}, skip_if=True, {_SCHEDULE})\n",
                ["Widget", "Widget.old"],
                False,
                id="rename-always-skipped",
            ),
        ],
    )
    def test_stacked_rename_is_gap(
        self, probe_package: Callable[..., Path], source: str, expected: list[str], gapped: bool
    ) -> None:
        """Report one stack-level gap instead of a member row when one layer renames over a replaced source.

        A library keeps a retired class behind two proxies: one forwards to a literal replacement and lets the expired
        ``old`` fall back to the source, the other renames attributes on the way. A rename can send a name anywhere,
        so the import scan lists no member and names the stack instead; the static scan listed ``Widget.old`` or
        nothing at all, so the two discovery modes gave a strict CI gate different verdicts. A rename layer that
        always skips itself renames nothing and keeps the ordinary member row.

        """
        static, gaps = _read_package(probe_package({"__init__.py": _HEADER + source}))
        with _collect_skipped_modules() as skipped:
            live = find_deprecation_wrappers(_PKG)
        assert _rows(static) == _rows(live) == [f"{_PKG}:{name}" for name in expected]
        assert [gap.detail for gap in gaps] == ([f"{_PKG}.Widget: {_STACKED_RENAME}"] if gapped else [])
        assert skipped == ({f"{_PKG}.Widget": _STACKED_RENAME} if gapped else {})

    @pytest.mark.parametrize(
        ("body", "gapped"),
        [
            pytest.param(_WIDGET_CLASS, False, id="only-member-routed"),
            pytest.param(_WIDGET_CLASS + f"    @{_EXPIRED}\n    def gone(self): pass\n", True, id="member-left-out"),
        ],
    )
    def test_dynamic_skip_gaps_only_hidden_members(
        self, probe_package: Callable[..., Path], body: str, gapped: bool
    ) -> None:
        """Report an unsettled routing gap only while a deprecated member may stay hidden behind it.

        A retired class sits behind a proxy whose runtime switch decides whether the replacement serves callers. Its
        warn-only ``old`` falls back to the source either way, so with ``old`` as the only deprecated member both values
        of the switch expose it, the row covers it and a strict run with future deadlines must pass. A second
        deprecated method that the switch may hide keeps the gap.

        """
        source = (
            _HEADER
            + body
            + "Widget = deprecated_instance(_Widget, target={}, attrs_mapping={'old': None}, skip_if=lambda: False,"
            f" {_SCHEDULE})\n"
        )
        static, gaps = _read_package(probe_package({"__init__.py": source}))
        with _collect_skipped_modules() as skipped:
            live = find_deprecation_wrappers(_PKG)
        assert _rows(static) == _rows(live) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
        assert len(gaps) == len(skipped) == int(gapped)

    @pytest.mark.parametrize(
        ("mapping", "expected"),
        [
            pytest.param("{'wrapped': None}", ["Widget"], id="proxy-owned-key"),
            pytest.param("{'wrapped': None, 'old': None}", ["Widget", "Widget.old"], id="beside-ordinary-key"),
        ],
    )
    def test_proxy_owned_fallback_key_lists_no_member(
        self, probe_package: Callable[..., Path], mapping: str, expected: list[str]
    ) -> None:
        """Leave out a warn-only key the proxy answers itself, keeping an ordinary warn-only key listed.

        A retired class defines an expired method called ``wrapped``, which is also the proxy's own attribute holding
        the original class. Reading ``Widget.wrapped`` returns that class, never the method, so the import scan lists
        no row for it; the static scan listed ``Widget.wrapped`` and failed expiry on a method no caller can reach.

        """
        source = (
            _HEADER
            + _WIDGET_CLASS
            + f"    @{_EXPIRED}\n    def wrapped(self): pass\n"
            + f"Widget = deprecated_instance(_Widget, target={{}}, attrs_mapping={mapping}, {_SCHEDULE})\n"
        )
        static, gaps = _read_package(probe_package({"__init__.py": source}))
        assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:{name}" for name in expected]
        assert not gaps

    @pytest.mark.parametrize(
        ("getitem", "target", "mapping", "expected", "gapped"),
        [
            pytest.param(_EXPIRED_GETITEM, "0", "{'__getitem__': None}", ["Widget"], True, id="protocol-dunder"),
            pytest.param(
                _EXPIRED_GETITEM,
                "0",
                "{'__getitem__': None, 'old': None}",
                ["Widget", "Widget.old"],
                True,
                id="beside-ordinary-key",
            ),
            pytest.param(
                _EXPIRED_GETITEM, "{}", "{'__getitem__': None}", ["Widget"], False, id="replacement-defines-dunder"
            ),
            pytest.param(
                f"    def __getitem__(self, key): pass\n    @{_EXPIRED}\n    def gone(self): pass\n",
                "0",
                "{'__getitem__': None, 'old': None}",
                ["Widget", "Widget.old"],
                False,
                id="dunder-without-schedule",
            ),
        ],
    )
    def test_protocol_dunder_fallback_key_is_gap(
        self,
        probe_package: Callable[..., Path],
        getitem: str,
        target: str,
        mapping: str,
        expected: list[str],
        gapped: bool,
    ) -> None:
        """Name a warn-only protocol dunder by a gap instead of a row, keeping an ordinary warn-only key listed.

        A retired generic class is subscriptable through ``__class_getitem__`` and keeps an expired ``__getitem__``.
        Its proxy forwards to a literal replacement that has no ``__getitem__`` and marks that key warn-only. The
        proxy type built at runtime carries its own ``__getitem__`` forward, so the source method never serves as a
        fallback and the import scan lists no row for it; the static scan listed ``Widget.__getitem__`` and failed a
        strict run on a method no caller reaches. The source alone cannot tell which protocol forwards the runtime
        type carries, so the key becomes a gap. A replacement that defines the dunder itself serves it and needs none,
        and a ``__getitem__`` with no schedule leaves nothing to audit, so the expired ``gone`` the replacement hides
        for good raises no gap either.

        """
        source = (
            _HEADER
            + _WIDGET_CLASS
            + "    def __class_getitem__(cls, item): return cls\n"
            + getitem
            + f"Widget = deprecated_instance(_Widget, target={target}, attrs_mapping={mapping}, {_SCHEDULE})\n"
        )
        static, gaps = _read_package(probe_package({"__init__.py": source}))
        assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:{name}" for name in expected]
        assert [(gap.kind, gap.subject) for gap in gaps] == (
            [(_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))] if gapped else []
        )


class TestClassMembers:
    """Members of the classes a module defines, read from the source or named by a gap when the source cannot tell."""

    @pytest.mark.parametrize(
        ("include_members", "gapped"),
        [
            pytest.param(True, True, id="members-audited"),
            pytest.param(False, False, id="members-not-requested"),
        ],
    )
    def test_replaced_empty_class_is_gap(
        self, probe_package: Callable[..., Path], include_members: bool, gapped: bool
    ) -> None:
        """Report a class an opaque decorator may replace even when its own body has nothing to audit.

        A plugin registry decorator returns a private implementation in place of the empty public class it
        decorates, and that implementation keeps an expired method. The import scan reports ``Widget.old``; the
        static scan cannot see the swap, and with no gap a strict run passed over the expired method. A run that
        leaves members out asked for no member audit and stays silent.

        """
        source = (
            _DEP
            + f"class _Impl:\n    @{_EXPIRED}\n    def old(self): pass\n"
            + "def register(cls): return _Impl\n@register\nclass Widget: pass\n"
        )
        pkg = probe_package({"__init__.py": source})
        static, gaps = _read_package(pkg, include_members=include_members)
        assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget.old"]
        assert static == []
        assert [(gap.kind, gap.subject) for gap in gaps] == (
            [(_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))] if gapped else []
        )

    @pytest.mark.parametrize(
        ("files", "live", "static", "gapped"),
        [
            pytest.param(
                {
                    "__init__.py": _HEADER
                    + f"class Outer:\n    class _Inner:\n        @{_EXPIRED}\n        def old(self): pass\n"
                    f"    Inner = deprecated_class({_SCHEDULE})(_Inner)\n"
                },
                [f"{_PKG}:Outer.Inner", f"{_PKG}:Outer.Inner.old"],
                [f"{_PKG}:Outer.Inner"],
                True,
                id="nested-source",
            ),
            pytest.param(
                {
                    "__init__.py": _HEADER + f"class Impl:\n    @{_EXPIRED}\n    def old(self): pass\n"
                    f"class Outer:\n    Inner = deprecated_class({_SCHEDULE})(Impl)\n"
                },
                [f"{_PKG}:Impl.old", f"{_PKG}:Outer.Inner"],
                [f"{_PKG}:Impl.old", f"{_PKG}:Outer.Inner"],
                False,
                id="source-bound-at-module-level",
            ),
            pytest.param(
                {
                    "core.py": _HEADER
                    + f"class _Base:\n    class _Inner:\n        @{_EXPIRED}\n        def old(self): pass\n"
                    f"    Inner = deprecated_class({_SCHEDULE})(_Inner)\n",
                    "__init__.py": f"from {_PKG}.core import _Base\nclass Outer(_Base): pass\n",
                },
                [f"{_PKG}:Outer.Inner", f"{_PKG}:Outer.Inner.old"],
                [f"{_PKG}:Outer.Inner"],
                True,
                id="nested-source-inherited-from-other-module",
            ),
            pytest.param(
                {
                    "core.py": _DEP + f"class Impl:\n    @{_EXPIRED}\n    def old(self): pass\n",
                    "__init__.py": _HEADER
                    + f"from {_PKG}.core import Impl\n"
                    + f"class Outer:\n    Inner = deprecated_class({_SCHEDULE})(Impl)\n",
                },
                [f"{_PKG}:Outer.Inner", f"{_PKG}.core:Impl.old"],
                [f"{_PKG}:Outer.Inner", f"{_PKG}.core:Impl.old"],
                False,
                id="source-bound-in-other-module",
            ),
        ],
    )
    def test_nested_class_proxy_members_are_gap(
        self,
        probe_package: Callable[..., Path],
        files: dict[str, str],
        live: list[str],
        static: list[str],
        gapped: bool,
    ) -> None:
        """Name a nested class proxy whose source members the static scan does not list, unless a module binding does.

        A settings class keeps a retired inner class behind a future-dated proxy, and the inner class has an expired
        method. The import scan lists ``Outer.Inner.old`` one level down; the static scan lists only the proxy, so a
        strict run passed with the expired method unseen. The same holds when the public class inherits the proxy from
        a private base in another module of the package. When the source class is also a public module-level class,
        here or in another module, its own binding already lists the method and no gap is due.

        """
        rows, gaps = _read_package(probe_package(files))
        assert _rows(find_deprecation_wrappers(_PKG)) == live
        assert _rows(rows) == static
        assert [(gap.kind, gap.subject) for gap in gaps] == (
            [(_GapKind.STATIC_UNRESOLVED, (_PKG, "Outer.Inner"))] if gapped else []
        )

    def test_decorated_nested_class_proxy_is_gap(self, probe_package: Callable[..., Path]) -> None:
        """Keep a gap for a nested class deprecated by a decorator, whose expired method the import scan lists.

        A settings class deprecates its inner class in place with ``@deprecated_class``. The import scan reports the
        inner class's expired method one level down, which the static scan does not list, so some gap must keep a
        strict run from passing.

        """
        source = (
            _HEADER + f"class Outer:\n    @deprecated_class({_SCHEDULE})\n    class Inner:\n"
            f"        @{_EXPIRED}\n        def old(self): pass\n"
        )
        static, gaps = _read_package(probe_package({"__init__.py": source}))
        assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Outer.Inner", f"{_PKG}:Outer.Inner.old"]
        assert _rows(static) == [f"{_PKG}:Outer.Inner"]
        assert gaps


class TestFieldRows:
    """Compare field schedules, ordinary members and unresolved declarations with import discovery."""

    @pytest.mark.parametrize(
        ("source", "include_members", "count"),
        [
            pytest.param(
                f"@deprecated_fields({{'cost': 'total', 'amount': 'total'}}, message_template='Total', {_SCHEDULE})\n"
                "@deprecated_fields(mapping={'code': 'currency'}, deprecated_in='2', remove_in='4')\n"
                "@dataclass\nclass C:\n    total: int\n    currency: str\n" + _DISPLAY,
                True,
                8,
                id="outer-first-sorted-aliases-before-methods",
            ),
            pytest.param(_MODEL + _GETTER, True, 3, id="handwritten-getter"),
            pytest.param(
                "class _B:\n" + _GETTER + f"@{_RENAME}\nclass C(_B):\n    total: int\n",
                True,
                3,
                id="inherited-getter",
            ),
            pytest.param(
                _MODEL + _GETTER + _DISPLAY + f"@deprecated_fields({{'code': 'currency'}}, {_SCHEDULE})\n"
                "class D(C):\n    currency: str\n",
                True,
                8,
                id="subclass-keeps-only-own-schedule-and-ordinary-methods",
            ),
            pytest.param(_MODEL + _DISPLAY + "Bill = C\n", True, 5, id="second-binding-repeats-method-only"),
            pytest.param(_MODEL + _GETTER + "Bill = C\n", True, 3, id="second-binding-skips-handwritten-alias"),
            pytest.param(_PROXY + f"@{_RENAME}\n@dataclass\nclass C:\n    total: int\n", True, 4, id="class-proxy"),
            pytest.param(_PRIVATE_BASE + "class P(_B): pass\nclass Q(_B): pass\n", True, 3, id="first-public-claim"),
            pytest.param(_MODEL + "class D(C): pass\nC = None\n", True, 3, id="base-no-longer-exported"),
            pytest.param(
                _PROXY + f"class Shop:\n    @{_RENAME}\n    class Order:\n        total: int\n",
                True,
                4,
                id="nested-in-proxy",
            ),
            pytest.param(f"class Shop:\n    @{_RENAME}\n    class Order:\n        total: int\n", True, 3, id="nested"),
            pytest.param(
                _MODEL + f"    @{_EXPIRED}\n    def __setstate__(self, state): pass\n",
                True,
                4,
                id="independently-deprecated-state-hook",
            ),
            pytest.param(
                f"rename = {_RENAME}\n@rename\nclass C:\n    total: int\n@rename\nclass D:\n    total: int\n",
                True,
                6,
                id="configured-decorator-reused",
            ),
            pytest.param(
                f"@deprecated_fields({{}}, {_SCHEDULE})\nclass C:\n" + _DISPLAY,
                True,
                1,
                marks=pytest.mark.filterwarnings("ignore:.*requires `args_mapping`:UserWarning"),
                id="empty-mapping-keeps-method",
            ),
            pytest.param(_PROXY + _MODEL + _DISPLAY, False, 1, id="members-disabled-keeps-proxy"),
            pytest.param(
                "OLD = 'amount'\nNEW = 'total'\nMAPPING = {OLD: NEW}\n"
                "OPTIONS = {'deprecated_in': '1', 'remove_in': '3'}\n"
                "@deprecated_fields(MAPPING, **OPTIONS)\nclass C:\n    total: int\n",
                True,
                3,
                id="constant-names-mapping-and-options",
            ),
            pytest.param(
                f"@{_RENAME}\nclass C:\n    def __init__(self, *, total): pass\n",
                True,
                3,
                id="constructor-parameter",
            ),
            pytest.param(
                "from abc import ABC\nfrom typing import Generic, TypeVar\nT = TypeVar('T')\n"
                + _MODEL.replace("class C:", "class C(ABC, Generic[T]):"),
                True,
                3,
                id="standard-library-bases",
            ),
            pytest.param(
                _MODEL.replace("total: int", "__slots__ = ('total',)\n    total: int"), True, 3, id="declared-slots"
            ),
        ],
    )
    def test_schedules_match_import(
        self, probe_package: Callable[..., Path], source: str, include_members: bool, count: int
    ) -> None:
        """Report each migration on the same binding and in the same order as an import scan.

        A library retires constructor keywords and stored field names while retaining older methods. The two scans
        must agree on which bindings own each schedule, including the original locations of handwritten getters.

        """
        pkg = probe_package({"__init__.py": _FIELD_HEADER + source})
        static, gaps = _read_package(pkg, include_members=include_members)
        live = find_deprecation_wrappers(_PKG, include_members=include_members)
        assert len(live) == count
        assert _field_rows(static) == _field_rows(live)
        assert not gaps

    def test_collection_matches_import(self) -> None:
        """Preserve all schedules on the invoice and receipt models.

        The collection mixes module-level dataclasses with local models built only when a helper runs. Those local
        decorators can leave independent gaps, but neither public class should need a fallback import.

        """
        module = "tests.collections.api_deprecated.field_audit"
        static, gaps = _read_module(module)
        live = find_deprecation_wrappers(module, recursive=False)
        assert len(live) == 12
        assert _field_rows(static) == _field_rows(live)
        assert not [gap for gap in gaps if gap.detail.startswith(f"{module}.")]

    @pytest.mark.parametrize(
        ("settings", "key"),
        [
            pytest.param(f"{_SCHEDULE}, message_template=read()", "message_template", id="computed-message"),
            pytest.param("deprecated_in='1', remove_in=read()", "remove_in", id="computed-removal"),
            pytest.param("deprecated_in=read(), remove_in='3'", "deprecated_in", id="computed-start"),
        ],
    )
    def test_computed_setting_keeps_members(self, probe_package: Callable[..., Path], settings: str, key: str) -> None:
        """Mark only the computed setting as unresolved on each affected member.

        A release tool supplies a version or a warning message at import time. The mapping is still literal, so rules
        that need only the remaining settings can check every surface without running the release tool.

        """
        source = _FIELD_HEADER + f"@deprecated_fields({{'amount': 'total'}}, {settings})\nclass C:\n    total: int\n"
        rows, gaps = _read_package(probe_package({"__init__.py": source}))
        assert [row.function for row in rows] == ["C.__init__", "C.__setstate__", "C.amount"]
        assert [set(_unresolved(row)) for row in rows] == [{key}] * 3
        assert not gaps

    @pytest.mark.parametrize(
        ("files", "owner"),
        [
            pytest.param(
                {"__init__.py": f"@deprecated_fields(read(), {_SCHEDULE})\nclass C:\n    total: int\n"},
                "C",
                id="mapping",
            ),
            pytest.param(
                {
                    "__init__.py": "MAPPING = {'amount': 'total'}\nMAPPING['cost'] = 'total'\n"
                    f"@deprecated_fields(MAPPING, {_SCHEDULE})\nclass C:\n    total: int\n"
                },
                "C",
                id="mutated-positional-mapping",
            ),
            pytest.param(
                {"__init__.py": f"@deprecated_fields({{read(): 'total'}}, {_SCHEDULE})\nclass C:\n    total: int\n"},
                "C",
                id="alias-key",
            ),
            pytest.param(
                {"__init__.py": f"@deprecated_fields({{'amount': read()}}, {_SCHEDULE})\nclass C:\n    total: int\n"},
                "C",
                id="destination",
            ),
            pytest.param(
                {"__init__.py": f"@deprecated_fields({{'': 'total'}}, {_SCHEDULE})\nclass C:\n    total: int\n"},
                "C",
                id="empty-alias",
            ),
            pytest.param(
                {"__init__.py": f"@deprecated_fields({{'amount': None}}, {_SCHEDULE})\nclass C:\n    total: int\n"},
                "C",
                id="non-string-destination",
            ),
            pytest.param({"__init__.py": f"@{_RENAME}\nclass C(Unknown):\n    total: int\n"}, "C", id="unread-base"),
            pytest.param({"__init__.py": _MODEL + "C.amount = 0\n"}, "C", id="alias-overwrite"),
            pytest.param(
                {"__init__.py": _MODEL + "_alias = C\n_alias.amount = 0\n_alias = None\n"}, "C", id="rebound-alias"
            ),
            pytest.param({"__init__.py": _MODEL + "setattr(C, 'amount', 0)\n"}, "C", id="setattr"),
            pytest.param({"__init__.py": _MODEL + "delattr(C, 'amount')\n"}, "C", id="delattr"),
            pytest.param(
                {"__init__.py": _MODEL + "    if flag:\n        amount = 0\n"}, "C", id="conditional-class-body"
            ),
            pytest.param(
                {
                    "settings.py": "MAPPING = {'amount': 'total'}\n",
                    "__init__.py": "from .settings import MAPPING\n"
                    f"@deprecated_fields(MAPPING, {_SCHEDULE})\nclass C:\n    total: int\n",
                },
                "C",
                id="imported-mapping",
            ),
            pytest.param(
                {"__init__.py": "@register\nclass _Base: pass\n" + _MODEL.replace("C:", "C(_Base):")},
                "C",
                id="replaceable-base",
            ),
            pytest.param(
                {"__init__.py": "from typing import ClassVar\n" + _MODEL.replace(": int", ": ClassVar[int]")},
                "C",
                id="class-variable",
            ),
            pytest.param(
                {"__init__.py": "@dataclass\nclass _Base: pass\n" + _MODEL.replace("C:", "C(_Base):")},
                "C",
                id="annotation-outside-inherited-dataclass-fields",
            ),
            pytest.param(
                {"__init__.py": _MODEL + "class D(C):\n    __slots__ = ('amount',)\n"},
                "D",
                id="subclass-slots",
            ),
            pytest.param(
                {"__init__.py": _MODEL.replace("deprecated_in=", "mapping={}, deprecated_in=")},
                "C",
                id="duplicate-mapping-argument",
            ),
            pytest.param(
                {"__init__.py": _MODEL + _GETTER + "C.amount = 0\n"}, "C", id="overwritten-handwritten-property"
            ),
            pytest.param({"__init__.py": _MODEL + "del C.amount\n"}, "C", id="alias-delete"),
            pytest.param({"__init__.py": _MODEL + "if flag: C.amount = 0\n"}, "C", id="conditional-overwrite"),
            pytest.param(
                {"__init__.py": "class _Base: pass\n_Base.amount = 0\n" + _MODEL.replace("C:", "C(_Base):")},
                "C",
                id="alias-added-on-base",
            ),
            pytest.param(
                {"__init__.py": _MODEL.replace("class C:", "@dataclass\nclass C:") + "class D(C):\n    amount: int\n"},
                "D",
                id="subclass-redeclares-alias",
            ),
            pytest.param(
                {"__init__.py": _MODEL + "class D(C):\n    if flag:\n        amount = 0\n"},
                "D",
                id="conditional-subclass-member",
            ),
            pytest.param({"__init__.py": _PUBLIC_CHILD + "D.amount = 0\n"}, "D", id="subclass-overwrite"),
            pytest.param({"__init__.py": _PUBLIC_CHILD + "del D.amount\n"}, "D", id="subclass-delete"),
            pytest.param({"__init__.py": _PUBLIC_CHILD + "if flag: D.amount = 0\n"}, "D", id="conditional-subclass"),
            pytest.param({"__init__.py": "@register\n" + _MODEL}, "C", id="replacing-decorator"),
            pytest.param({"__init__.py": f"class C:\n    total: int\nC = {_RENAME}(C)\n"}, "C", id="call-form"),
            pytest.param(
                {"base.py": _PRIVATE_BASE, "__init__.py": "from .base import _B\nclass C(_B): pass\n"},
                "C",
                id="private-base-in-sibling",
            ),
            pytest.param({"__init__.py": _PRIVATE_BASE + "class C(_B):\n    amount = 0\n"}, "C", id="shadowed-private"),
            pytest.param({"__init__.py": f"@{_RENAME}\nclass C: pass\n"}, "C", id="missing-destination"),
            pytest.param({"__init__.py": _MODEL + "    amount: int\n"}, "C", id="existing-field"),
            pytest.param({"__init__.py": _MODEL + "    amount = 1\n"}, "C", id="existing-attribute"),
            pytest.param(
                {"__init__.py": _MODEL + "    @property\n    def amount(self): pass\n"}, "C", id="plain-getter"
            ),
            pytest.param(
                {
                    "__init__.py": _MODEL + _GETTER + f"    @amount.setter\n    @{_EXPIRED}\n"
                    "    def amount(self, value): pass\n"
                },
                "C",
                id="mismatched-setter",
            ),
            pytest.param({"__init__.py": f"@{_RENAME}\n" + _MODEL}, "C", id="duplicate-alias"),
            pytest.param(
                {"__init__.py": f"@deprecated_fields({{'cost': 'amount'}}, {_SCHEDULE})\n" + _MODEL},
                "C",
                id="alias-chain",
            ),
            pytest.param(
                {"__init__.py": f"@{_RENAME}\nclass C:\n    def __init__(self, total, /): pass\n"},
                "C",
                id="positional-only",
            ),
            pytest.param(
                {"__init__.py": f"@{_RENAME}\n" + _PROXY + "class C:\n    total: int\n"}, "C", id="reverse-proxy"
            ),
        ],
    )
    def test_unsettled_declaration_names_class(
        self, probe_package: Callable[..., Path], files: dict[str, str], owner: str
    ) -> None:
        """Name the affected class without inventing schedules for aliases that may never be installed.

        A package can change its field descriptors while loading plugins or combine declarations rejected at import.
        A source audit must flag the uncertainty while preserving schedules already confirmed on a public base.

        """
        pkg = probe_package({name: _FIELD_HEADER + source for name, source in files.items()})
        rows, gaps = _read_package(pkg)
        expected = ["C.__init__", "C.__setstate__", "C.amount"] if owner == "D" else []
        assert [row.function for row in rows] == expected
        assert any(
            gap.kind is _GapKind.STATIC_UNRESOLVED and gap.detail.startswith(f"{_PKG}.{owner}:") for gap in gaps
        ), gaps


class TestPolicyGaps:
    """The ``not statically resolvable`` gaps the policy rules print for settings the source leaves open."""

    def test_shared_gap_names_both_skipped_scopes(
        self, probe_package: Callable[..., Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Name both the outer schedule and the migration guidance in the one gap a shared reason leaves.

        A package builds the outer deprecation's settings with ``**make_options()`` over a literal inner schedule.
        ``min-grace`` still checks the inner layer and skips only the outer schedule, while ``message-required`` skips
        the wrapper's guidance entirely. One gap covers both rules, so its text must say both were skipped, not only
        the outer schedule.

        """
        source = (
            _DEP
            + "def make_options(): return {}\n"
            + "@deprecated(**make_options())\n@deprecated(deprecated_in='1.0', remove_in='9.0')\ndef old(): pass\n"
        )
        static, _ = _read_package(probe_package({"__init__.py": source}))
        _static_policy_findings(static, _build_policy_spec("0.3", True))
        (line,) = [line for line in capsys.readouterr().err.splitlines() if "make_options" in line]
        assert line.endswith(
            f"arguments come from `**make_options()` (Callable `{_PKG}.old` outer schedule and migration guidance"
            " not checked)"
        )
