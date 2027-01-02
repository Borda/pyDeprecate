"""Unit tests for the rows a static run builds over proxies and classes, and the gaps it leaves beside them."""

import sys
from pathlib import Path
from typing import Callable, Optional
from unittest.mock import patch

import pytest

from deprecate._cli.static import _static_policy_findings
from deprecate._gaps import _STACKED_RENAME, _GapKind
from deprecate._static.checks import _unresolved
from deprecate._static.consts import _INNER_START
from deprecate.audit import DeprecationWrapperInfo, find_deprecation_wrappers, validate_deprecation_expiry
from deprecate.audit._lifecycle import _expiry_findings
from deprecate.audit._policy import _build_policy_spec, _policy_findings
from deprecate.audit._scan import _collect_skipped_modules
from tests.unittests.static._helpers import _DEP, _EXPIRED, _PKG, _read_module, _read_package, _rows
from tests.unittests.static._helpers import probe_package as probe_package

_HEADER = _DEP + "from deprecate import deprecated_class, deprecated_instance\n"
_WIDGET_CLASS = f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n"
_SCHEDULE = "deprecated_in='1', remove_in='9'"
_EXPIRED_GETITEM = f"    @{_EXPIRED}\n    def __getitem__(self, key): pass\n"
_FIELD_HEADER = _HEADER + "from dataclasses import dataclass\nfrom deprecate import deprecated_fields\n"
_RENAME = f"deprecated_fields({{'amount': 'total'}}, {_SCHEDULE})"
_MODEL = f"@{_RENAME}\nclass C:\n    total: int\n"
_PRIVATE_BASE = f"@{_RENAME}\nclass _B:\n    total: int\n"
_GETTER = f"    @deprecated({_SCHEDULE}, message_template='Read total')\n    @property\n    def amount(self): pass\n"
_DISPLAY = f"    @{_EXPIRED}\n    def display(self): pass\n"
_PROXY = f"@deprecated_class({_SCHEDULE})\n"
#: A replacement by ``New`` that a runtime condition can switch off, so callers may still reach the old class.
_SWITCHED = f"@deprecated_class(target=New, {_SCHEDULE}, skip_if=lambda: False)\n"
_PUBLIC_CHILD = _MODEL + "class D(C): pass\n"
_ACCEPTING_BASE = "class Shape:\n" + _GETTER + f"@{_RENAME}\nclass Box(Shape):\n    total: int\n"
#: The rows the import scan lists for a nested class proxy ``Inner`` over a class with one renamed field.
_INNER_RENAMES = ("Inner", "Inner.__init__", "Inner.__setstate__", "Inner.amount")
#: Schedules of a wrapper that is due at version 2.0 and of one stacked over it that stays longer.
_DUE, _LATER = "deprecated_in='1.0', remove_in='2.0'", "deprecated_in='1.0', remove_in='3.0'"
#: A private class, not deprecated itself, with a deprecated method that is due.
_PRIVATE_CLASS = f"{_HEADER}class _Base:\n    @deprecated({_DUE})\n    def old(self): pass\n"
_PRIVATE_OLD = f"{_HEADER}@{_EXPIRED}\ndef _old(): pass\n"
#: A descriptor and a metaclass whose attribute hooks raise, as those of an object that waits for its configuration.
_HOOKED = (
    "class Task(staticmethod):\n    def __getattribute__(self, name): raise RuntimeError('queue is not configured')\n"
)
_METACLASS = (
    "class Meta(type):\n    armed = False\n    def __getattribute__(cls, name):\n"
    "        if type.__getattribute__(Meta, 'armed') and name in ('__module__', '__qualname__'):\n"
    "            raise RuntimeError('not configured')\n        return super().__getattribute__(name)\n"
)
#: The same metaclass, which refuses every read.
_LOCKED = _METACLASS.replace(" and name in ('__module__', '__qualname__')", "")
_NESTED = f"class Shop:\n    @{_RENAME}\n    class Order:\n        total: int\n"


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
        ("source", "expected", "gapped"),
        [
            pytest.param(
                _PRIVATE_BASE + _SWITCHED + "class Parcel(_B): pass\n",
                ["Parcel", "_B.__init__", "_B.__setstate__", "_B.amount"],
                "Parcel",
                id="private-base",
            ),
            pytest.param(
                _PRIVATE_BASE + "class _Middle(_B): pass\n" + _SWITCHED + "class Parcel(_Middle): pass\n",
                ["Parcel", "_B.__init__", "_B.__setstate__", "_B.amount"],
                "Parcel",
                id="distant-private-base",
            ),
            pytest.param(
                _MODEL + _SWITCHED + "class Parcel(C): pass\ndel C\n",
                ["Parcel"],
                "Parcel",
                id="base-no-longer-exported",
            ),
            pytest.param(
                _PRIVATE_BASE + "class Shop:\n    " + _SWITCHED + "    class Parcel(_B): pass\n",
                ["Shop.Parcel", "_B.__init__", "_B.__setstate__", "_B.amount"],
                "Shop.Parcel",
                id="nested-in-class",
            ),
            pytest.param(
                _MODEL + _SWITCHED + "class Parcel(C): pass\n",
                ["C.__init__", "C.__setstate__", "C.amount", "Parcel"],
                None,
                id="public-base",
            ),
            pytest.param(
                _PRIVATE_BASE + _SWITCHED + "class Parcel(_B): pass\nclass Sibling(_B): pass\n",
                ["Parcel", "Sibling.__init__", "Sibling.__setstate__", "Sibling.amount"],
                None,
                id="listed-by-later-sibling",
            ),
            pytest.param(
                _PRIVATE_BASE
                + "class Shop:\n    "
                + _SWITCHED
                + "    class Parcel(_B): pass\nclass Sibling(_B): pass\n",
                ["Shop.Parcel", "Sibling.__init__", "Sibling.__setstate__", "Sibling.amount"],
                None,
                id="nested-listed-by-sibling",
            ),
            pytest.param(
                _PRIVATE_BASE + _SWITCHED.replace("lambda: False", "True") + "class Parcel(_B): pass\n",
                ["Parcel", "Parcel.__init__", "Parcel.__setstate__", "Parcel.amount"],
                None,
                id="always-skipped",
            ),
            pytest.param(
                "class _B: pass\n" + _SWITCHED + "class Parcel(_B): pass\n", ["Parcel"], None, id="plain-base"
            ),
        ],
    )
    def test_dynamic_skip_gaps_inherited_renames(
        self, probe_package: Callable[..., Path], source: str, expected: list[str], gapped: Optional[str]
    ) -> None:
        """Report an unsettled routing gap for field renames a replaced class inherits from an unlisted base.

        A model with a renamed field is being replaced and keeps a rollback switch that a runtime condition controls.
        The rename sits on a base without a public name, so the replaced model is the only class that could list its
        deadline. While the switch decides whether callers still reach it, both scans must say so. A public base or
        another public subclass lists the renames, and a switch that is always on exposes them under the model, so none
        of these needs a gap.

        """
        static, gaps = _read_package(probe_package({"__init__.py": _FIELD_HEADER + "class New: pass\n" + source}))
        with _collect_skipped_modules() as skipped:
            live = find_deprecation_wrappers(_PKG)
        assert _rows(live) == [f"{_PKG}:{name}" for name in expected]
        assert _rows(static) == _rows(live)
        reason = "a dynamic skip_if may expose additional source members"
        assert skipped == ({f"{_PKG}.{gapped}": reason} if gapped else {})
        # the static scan words the gap of a nested proxy differently, so only the named class is compared
        assert [gap.subject for gap in gaps] == ([(_PKG, gapped)] if gapped else [])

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
        assert _rows(static) == ([f"{_PKG}:_Impl.old"] if include_members else [])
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
                    "core.py": _FIELD_HEADER + "class _Base:\n"
                    f"    @deprecated_class({_SCHEDULE})\n    @{_RENAME}\n    class Inner:\n        total: int\n",
                    "__init__.py": f"from {_PKG}.core import _Base\nclass Outer(_Base): pass\n",
                },
                [f"{_PKG}:Outer.{name}" for name in _INNER_RENAMES],
                [f"{_PKG}:Outer.Inner"],
                True,
                id="decorated-source-inherited-from-other-module",
            ),
            pytest.param(
                {
                    "__init__.py": _HEADER + f"class _Base:\n    @{_EXPIRED}\n    def old(self): pass\n"
                    f"class Outer:\n    @deprecated_class({_SCHEDULE})\n    class Inner(_Base): pass\n"
                },
                [f"{_PKG}:Outer.Inner", f"{_PKG}:Outer.Inner.old"],
                [f"{_PKG}:Outer.Inner", f"{_PKG}:_Base.old"],
                True,
                id="decorated-source-inherits-from-private-base",
            ),
            pytest.param(
                {
                    "__init__.py": _HEADER + f"class Outer:\n    @deprecated_class({_SCHEDULE})\n    class Inner:\n"
                    "        def new(self): pass\n"
                },
                [f"{_PKG}:Outer.Inner"],
                [f"{_PKG}:Outer.Inner"],
                False,
                id="decorated-source-without-deprecations",
            ),
            pytest.param(
                {
                    "__init__.py": _HEADER + f"class _Impl:\n    @{_EXPIRED}\n    def old(self): pass\n"
                    f"class Outer:\n    Inner = deprecated_class({_SCHEDULE})(_Impl)\nInner = Outer.Inner\n"
                },
                [f"{_PKG}:Inner", f"{_PKG}:Inner.old", f"{_PKG}:Outer.Inner"],
                [f"{_PKG}:Inner", f"{_PKG}:Inner.old", f"{_PKG}:Outer.Inner"],
                False,
                id="proxy-bound-at-module-level",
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
        a private base in another module of the package, when a decorator deprecates the inner class in place, and when
        the inner class inherits the method. When the source class or the proxy itself is also bound at module level,
        here or in another module, that binding already lists the method and no gap is due, and neither is one for an
        inner class without any deprecated member.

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
                marks=pytest.mark.filterwarnings("ignore:.*got an empty mapping:UserWarning"),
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
                _MODEL.replace("amount", "__old").replace(
                    "total: int", "__slots__ = ('__old', 'total')\n    total: int"
                ),
                True,
                3,
                id="private-slot-distinct-from-alias",
            ),
            pytest.param(
                _MODEL.replace("total: int", "__slots__ = ('total',)\n    total: int"), True, 3, id="declared-slots"
            ),
            pytest.param(
                _ACCEPTING_BASE + "class Tagged(Shape):\n" + _GETTER + "class Card(Box, Tagged): pass\n",
                True,
                6,
                id="override-from-independent-base",
            ),
            pytest.param(
                _PRIVATE_BASE + "class Y:\n" + _GETTER + "class P(_B, Y): pass\n",
                True,
                4,
                id="alias-hides-later-getter",
            ),
            pytest.param(
                _PRIVATE_BASE + "class Y:\n" + _GETTER.replace("'9'", "'5'") + "class P(_B, Y): pass\n",
                True,
                4,
                id="later-getter-on-other-schedule",
            ),
            pytest.param(
                _PRIVATE_BASE + f"class Y:\n    @{_EXPIRED}\n    def amount(self): pass\nclass P(_B, Y): pass\n",
                True,
                4,
                id="alias-hides-later-method",
            ),
            pytest.param(
                _ACCEPTING_BASE + "class Plain(Shape):\n    amount = 1\nclass Card(Box, Plain): pass\n",
                True,
                4,
                id="plain-override-from-independent-base",
            ),
            pytest.param(
                _ACCEPTING_BASE + f"@{_RENAME}\nclass _Crate(Shape):\n    total: int\nclass Card(Box, _Crate): pass\n",
                True,
                6,
                id="getter-accepted-by-two-bases",
            ),
            pytest.param(
                _MODEL + f"@{_RENAME}\nclass D:\n    total: int\nclass E(C, D): pass\n",
                True,
                6,
                id="same-rename-on-independent-bases",
            ),
            pytest.param(
                "from abc import ABCMeta\n" + _MODEL.replace("C:", "C(metaclass=ABCMeta):"),
                True,
                3,
                id="abstract-metaclass",
            ),
            pytest.param(
                _PRIVATE_BASE + "    def __init_subclass__(cls, tag): pass\nclass P(_B, tag='p'): pass\n",
                True,
                3,
                id="subclass-keyword",
            ),
            pytest.param(
                _PRIVATE_BASE + "class P(_B):\n    __slots__ = ()\nclass Q(P):\n    __slots__ = ['note']\n",
                True,
                3,
                id="unrelated-subclass-slots",
            ),
            pytest.param(
                "class Base:\n    def __init__(self, *, total): pass\n"
                f"@{_RENAME}\n@dataclass(init=False)\nclass C(Base): pass\n",
                True,
                3,
                id="dataclass-keeps-inherited-constructor",
            ),
            pytest.param(
                "class Base:\n    def __init__(self, total, /): pass\n"
                f"@{_RENAME}\n@dataclass\n@dataclass(init=False)\nclass C(Base):\n    total: int\n",
                True,
                3,
                id="outer-dataclass-generates-constructor",
            ),
            pytest.param(_MODEL + "class D(C):\n    amount: int\n", True, 3, id="annotation-on-plain-subclass"),
            pytest.param(
                _MODEL.replace("C:", "Order:") + _NESTED + "    setattr(Order, 'note', 0)\nOrder.note = 0\n",
                True,
                6,
                id="writes-to-other-attributes",
            ),
            pytest.param(
                "from dataclasses import field\nfrom typing import NewType, Optional, TypeVar\n"
                + _PRIVATE_BASE
                + "    size = 0\nclass _Child(_B): pass\n_alias = _B\n_item: Optional[_B] = _B()\n_size = _B.size\n"
                "T = TypeVar('T', bound=_B)\nKey = NewType('Key', _B)\n_many = [_B(), _alias()]\n"
                f"_known = isinstance(_item, _B)\nItems = Optional[_B]\n"
                f"@deprecated_class({_SCHEDULE})\nclass _Hidden(_B): pass\n"
                f"class _Shop:\n    @{_RENAME}\n    class _Item:\n        total: int\n_shops = [_Shop]\n"
                "class Shop:\n    kind = _B\n    item: _B = field(default_factory=_B)\n    class _Part(_B): pass\n"
                "    if True:\n        spare = [_B]\n"
                "def read(item: _B = _B(), kind=_B) -> _B:\n    class Local(_B): pass\n    return kind\n",
                True,
                4,  # ``_Hidden`` with the rename its proxy still serves
                id="private-class-used-internally",
            ),
            pytest.param(
                "from abc import ABCMeta\nclass C(metaclass=ABCMeta):\n" + _DISPLAY,
                True,
                1,
                id="metaclass-without-renames",
            ),
            pytest.param(f"@{_RENAME}\nclass Z:\n    total: int\nclass A(Z): pass\n", True, 3, id="child-sorts-first"),
            pytest.param(
                _MODEL + "class Shop:\n    class Order(C):\n        amount = 0\n",
                True,
                3,
                id="nested-subclass-shadows-public-alias",
            ),
            pytest.param(_MODEL + "class D(C):\n" + _GETTER, True, 4, id="subclass-replaces-alias-with-property"),
            pytest.param(
                _PRIVATE_BASE + f"@deprecated_fields({{'code': 'currency'}}, {_SCHEDULE})\n"
                "class C(_B):\n    currency: str\n",
                True,
                6,
                id="own-schedule-before-private-base",
            ),
            pytest.param(
                _PRIVATE_BASE + "class Shop:\n    class Order(_B): pass\n    class Refund(_B): pass\n",
                True,
                3,
                id="nested-models-share-private-base",
            ),
            pytest.param(
                _PRIVATE_BASE + _PROXY + "class C(_B): pass\nclass E(_B): pass\n",
                True,
                4,
                id="proxied-child-leaves-private-base",
            ),
            pytest.param(
                _PRIVATE_BASE + _PROXY + "class C(_B): pass\n" + _PROXY + "class E(_B): pass\n",
                True,
                5,
                id="first-proxied-child-lists-private-base",
            ),
            pytest.param(
                _PRIVATE_BASE + _PROXY + f"@deprecated_fields({{'code': 'currency'}}, {_SCHEDULE})\n"
                "class C(_B):\n    currency: str\n" + _DISPLAY,
                True,
                8,
                id="proxied-child-with-own-schedule",
            ),
            pytest.param(
                _PRIVATE_BASE + f"class Shop:\n    {_PROXY}    class Order(_B): pass\n",
                True,
                4,
                id="nested-proxied-child-lists-private-base",
            ),
            pytest.param(
                _PRIVATE_BASE + _PROXY + f"class Shop:\n    {_PROXY}    class Order(_B): pass\n",
                True,
                5,
                id="proxied-child-inside-proxied-class",
            ),
            pytest.param(
                _PRIVATE_BASE + _PROXY + "class Shop:\n    class Order(_B): pass\n",
                True,
                4,
                id="plain-child-inside-proxied-class",
            ),
            pytest.param(
                f"@dataclass\nclass _Base:\n    total: int\n@{_RENAME}\nclass C(_Base): pass\n",
                True,
                3,
                id="destination-from-dataclass-base",
            ),
            pytest.param(
                f"from typing import overload\n@{_RENAME}\nclass C:\n"
                "    @overload\n    def __init__(self, *, text): pass\n"
                "    @overload\n    def __init__(self, *, blob): pass\n"
                "    def __init__(self, *, total=0, text='', blob=b''): pass\n",
                True,
                3,
                id="overloaded-constructor",
            ),
            pytest.param(
                f"@{_RENAME}\nclass C:\n    def __init__(self, /, total): pass\n",
                True,
                3,
                id="positional-only-receiver",
            ),
            pytest.param(
                "class _Base:\n    @property\n    def amount(self): pass\n"
                + _MODEL.replace("class C:", "class C(_Base):")
                + _GETTER,
                True,
                3,
                id="getter-overrides-plain-property",
            ),
            pytest.param(
                _MODEL + _GETTER + "    @amount.setter\n    def amount(self, value): pass\n",
                True,
                3,
                id="getter-with-plain-setter",
            ),
            pytest.param(
                "from typing import TYPE_CHECKING\n" + _MODEL + "if TYPE_CHECKING:\n    C.amount = 0\n",
                True,
                3,
                id="write-seen-only-by-type-checkers",
            ),
            pytest.param(
                "from typing import TYPE_CHECKING\n"
                + _MODEL
                + "class D:\n    if TYPE_CHECKING:\n        C.amount = 0\n",
                True,
                3,
                id="class-body-write-for-type-checkers",
            ),
            pytest.param(
                f"EMPTY = {{}}\n@deprecated_fields(EMPTY, {_SCHEDULE})\nclass C:\n" + _DISPLAY,
                True,
                1,
                marks=pytest.mark.filterwarnings("ignore:.*got an empty mapping:UserWarning"),
                id="empty-mapping-constant",
            ),
        ],
    )
    def test_schedules_match_import(
        self, probe_package: Callable[..., Path], source: str, include_members: bool, count: int
    ) -> None:
        """Report each migration on the same binding and in the same order as an import scan.

        A library retires constructor keywords and stored field names while retaining older methods. The two scans
        must agree on which bindings own each schedule, including the original locations of handwritten getters. A
        schedule on a private base belongs to an ordinary subclass first, and to one deprecated in place only when no
        ordinary subclass serves it.

        """
        pkg = probe_package({"__init__.py": _FIELD_HEADER + source})
        static, gaps = _read_package(pkg, include_members=include_members)
        live = find_deprecation_wrappers(_PKG, include_members=include_members)
        assert len(live) == count
        assert _field_rows(static) == _field_rows(live)
        assert not gaps

    @pytest.mark.parametrize(
        ("files", "count", "gaps"),
        [
            pytest.param(
                {"__init__.py": "", "a.py": _PRIVATE_BASE + "class R(_B): pass\n", "b.py": "class P(_B): pass\n"},
                3,
                [],
                id="claimed-in-own-module",
            ),
            pytest.param(
                {"__init__.py": "", "a.py": _PRIVATE_BASE + "Base = _B\n", "b.py": "class P(_B): pass\n"},
                3,
                [],
                id="public-alias-in-own-module",
            ),
            pytest.param(
                {
                    "__init__.py": _ACCEPTING_BASE.replace("Box", "_Box")
                    + "class Tagged(Shape):\n"
                    + _GETTER
                    + "class Card(_Box, Tagged): pass\n"
                },
                5,  # the getter on three classes, and the hooks of ``_Box`` under its private name
                [f"{_PKG}.Card: shadowed field aliases on _Box"],
                id="accepted-getter-overridden",
            ),
            pytest.param(
                {"__init__.py": _PRIVATE_BASE + _PRIVATE_BASE.replace("_B", "_D") + "class P(_B, _D): pass\n"},
                6,  # three for each base, the shadowed one under its private name
                [f"{_PKG}.P: shadowed field aliases on _D"],
                id="same-rename-on-private-bases",
            ),
        ],
    )
    def test_private_base_matches_import(
        self, probe_package: Callable[..., Path], files: dict[str, str], count: int, gaps: list[str]
    ) -> None:
        """Name a private base only when another class hides its aliases, never when its rows are already listed.

        Models share private bases, within one module or across the package, and a public model may combine two of
        them. Both scans claim each private schedule once. A base whose alias another class overrides stays out of
        both, and each names it as an omission.

        """
        header = {"b.py": "from .a import _B\n"}
        pkg = probe_package({name: header.get(name, _FIELD_HEADER) + source for name, source in files.items()})
        static, found = _read_package(pkg)
        with _collect_skipped_modules() as skipped:
            live = find_deprecation_wrappers(_PKG)
        assert len(live) == count
        # where a gap names a shadowed private base, only the import scan can also list that base
        public = [row for row in live if not (gaps and row.function.startswith("_"))]
        assert _field_rows(static) == _field_rows(public)
        assert [gap.detail for gap in found] == gaps
        assert len(skipped) == len(gaps)

    @pytest.mark.parametrize(
        "source",
        [
            pytest.param("P = _B if _B else None\n", id="conditional-expression"),
            pytest.param("P = None or _B\n", id="boolean-operand"),
            pytest.param("_KINDS = {'b': _B}\nP = _KINDS['b']\n", id="registry"),
            pytest.param("for P in (_B,): pass\n", id="loop-target"),
            pytest.param("P, count = _B, 1\n", id="unpacking"),
            pytest.param("P = dataclass(_B)\n", id="standard-library-call"),
            pytest.param("P = type('P', (_B,), {})\n", id="type-call"),
            pytest.param("from contextlib import nullcontext\nwith nullcontext(_B) as P: pass\n", id="context-target"),
            pytest.param("if _B:\n    class P(_B): pass\n", id="base-under-if"),
            pytest.param("try:\n    class P(_B): pass\nexcept TypeError: pass\n", id="base-under-try"),
            pytest.param("class P:\n    if _B:\n        class Q(_B): pass\n", id="base-under-if-in-class-body"),
            pytest.param("class _Child(_B): pass\nP = _Child or None\n", id="private-subclass"),
            pytest.param("class _Shop:\n    class Item(_B): pass\nP = _Shop or None\n", id="base-of-nested-class"),
            pytest.param(
                "from pytest import MonkeyPatch\nclass _Child(MonkeyPatch, _B): pass\nP = _Child or None\n",
                id="private-subclass-of-unread-base",
            ),
            pytest.param(
                f"class _Child(_B): pass\nOld = deprecated_class({_SCHEDULE})(_Child)\nP = _Child or None\n",
                id="private-subclass-behind-proxy",
            ),
            pytest.param("_alias = _B\nP = _alias or None\nQ = [_B][0]\n", id="reported-once"),
        ],
    )
    def test_unfollowed_publication_names_private_class(self, probe_package: Callable[..., Path], source: str) -> None:
        """Name a private model once when module-level code can publish it in a way the source scan does not follow.

        A package picks its public model from private candidates with an expression, a registry or a conditional
        subclass. The import scan then finds the renames under the public name, so a source scan that lists no row for
        them must say so instead of passing a strict run.

        """
        static, gaps = _read_package(probe_package({"__init__.py": _FIELD_HEADER + _PRIVATE_BASE + source}))
        assert {row._field_aliases for row in find_deprecation_wrappers(_PKG)} == {("amount",), ()}
        assert not any(row._field_aliases for row in static)
        assert [gap.subject for gap in gaps] == [(_PKG, "_B")]

    @pytest.mark.parametrize(
        ("source", "gap"),
        [
            pytest.param("(P := _B)\n", "`P` may be rebound by this", id="assignment-expression"),
            pytest.param("def keep(cls): return cls\nP = keep(_B)\n", "`keep` receives a deprecation", id="helper"),
            pytest.param("class P(_B if _B else object): pass\n", f"{_PKG}.P: members inherited", id="base-expression"),
        ],
    )
    def test_reported_publication_adds_no_gap(self, probe_package: Callable[..., Path], source: str, gap: str) -> None:
        """Keep the one gap a statement already has when it also reads a private model.

        A release check counts the gap lines of a strict run. A binding the scan already reports as unsettled must not
        appear a second time under the name of the private class it reads.

        """
        static, gaps = _read_package(probe_package({"__init__.py": _FIELD_HEADER + _PRIVATE_BASE + source}))
        assert _rows(static) == [f"{_PKG}:{name}" for name in ("_B.__init__", "_B.__setstate__", "_B.amount")]
        assert len(gaps) == 1
        assert gap in gaps[0].detail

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
                {"__init__.py": _MODEL + "class D(C):\n    __slots__ = 'amount'\n"}, "D", id="subclass-slot-string"
            ),
            pytest.param(
                {"__init__.py": _MODEL + "class D(C):\n    __slots__ = names()\n"}, "D", id="computed-subclass-slots"
            ),
            pytest.param(
                {"__init__.py": _MODEL + "class D(C):\n    __slots__ = ('note', NAME)\n"},
                "D",
                id="partly-computed-subclass-slots",
            ),
            pytest.param({"__init__.py": _MODEL.replace("C:", "C(metaclass=Meta):")}, "C", id="other-metaclass"),
            pytest.param({"__init__.py": _MODEL.replace("C:", "C(**options):")}, "C", id="unpacked-class-keywords"),
            pytest.param({"__init__.py": _NESTED + "    Order.amount = 0\n"}, "Shop.Order", id="nested-overwrite"),
            pytest.param({"__init__.py": _NESTED + "    del Order.amount\n"}, "Shop.Order", id="nested-delete"),
            pytest.param(
                {
                    "__init__.py": _MODEL.replace("C:", "Order:")
                    + "class Shop:\n    class Order: pass\n    class Audit:\n        Order.amount = 0\n"
                },
                "Order",
                id="overwrite-past-enclosing-body",
            ),
            pytest.param(
                {"__init__.py": _NESTED + "    setattr(Order, 'amount', 0)\n"}, "Shop.Order", id="nested-setattr"
            ),
            pytest.param(
                {"__init__.py": _NESTED + "    if flag:\n        Order.amount = 0\n"},
                "Shop.Order",
                id="conditional-nested-overwrite",
            ),
            pytest.param(
                {"__init__.py": "import builtins\n" + _MODEL + "builtins.setattr(C, 'amount', 0)\n"},
                "C",
                id="builtins-setattr",
            ),
            pytest.param(
                {"__init__.py": "import builtins\n" + _MODEL + "builtins.delattr(C, 'amount')\n"},
                "C",
                id="builtins-delattr",
            ),
            pytest.param({"__init__.py": _MODEL + "type.__setattr__(C, 'amount', 0)\n"}, "C", id="type-setattr"),
            pytest.param({"__init__.py": _MODEL + "type.__delattr__(C, 'amount')\n"}, "C", id="type-delattr"),
            pytest.param(
                {
                    "__init__.py": _PRIVATE_BASE
                    + f"@deprecated_fields({{'amount': 'cost'}}, {_SCHEDULE})\nclass _D:\n    cost: int\n"
                    "class P(_B, _D): pass\n"
                },
                "P",
                id="alias-with-two-destinations",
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
            pytest.param(
                {"__init__.py": _MODEL + "for _name in ['amount']:\n    setattr(C, _name, 0)\n"},
                "C",
                id="computed-name-write",
            ),
            pytest.param(
                {
                    "__init__.py": f"class Shop:\n    @{_RENAME}\n    class Order:\n        total: int\n"
                    "Shop.Order.amount = 0\n"
                },
                "Shop.Order",
                id="nested-class-overwrite",
            ),
            pytest.param(
                {
                    "__init__.py": f"@deprecated_fields({{'cost': 'amount'}}, {_SCHEDULE})\n@{_RENAME}\n"
                    "class C:\n    def __init__(self, *, amount, total): pass\n"
                },
                "C",
                id="alias-is-keyword-destination",
            ),
            pytest.param(
                {
                    "__init__.py": "class _Meta(type):\n    def __new__(mcs, name, bases, body):\n"
                    "        return super().__new__(mcs, name, bases, {**body, 'amount': 0})\n"
                    + _MODEL.replace("class C:", "class C(metaclass=_Meta):")
                },
                "C",
                id="metaclass-adds-alias",
            ),
            pytest.param(
                {
                    "__init__.py": _MODEL.replace("class C:", "@dataclass\nclass C:")
                    + "    def __init__(self, total, /): pass\n"
                },
                "C",
                id="positional-only-field",
            ),
            pytest.param(
                {
                    "__init__.py": "class _Base:\n    def __init__(self, *, total): pass\n"
                    f"@{_RENAME}\n@dataclass\nclass C(_Base):\n    count: int = 0\n"
                },
                "C",
                id="generated-constructor-hides-base",
            ),
            pytest.param(
                {
                    "__init__.py": "class _Base:\n    def __init__(self, *, total): pass\ndef _init(self): pass\n"
                    f"@{_RENAME}\nclass C(_Base):\n    __init__ = _init\n"
                },
                "C",
                id="assigned-constructor-hides-base",
            ),
            pytest.param(
                {"__init__.py": _MODEL.replace("'amount'", "'mro'")},
                "C",
                id="alias-of-type-method",
            ),
            pytest.param(
                {"__init__.py": _MODEL + _GETTER + "    amount = 0\n"}, "C", id="rebound-handwritten-property"
            ),
            pytest.param(
                {"__init__.py": _MODEL + _GETTER.replace("deprecated_in='1'", "deprecated_in='2'")},
                "C",
                id="getter-starts-in-another-release",
            ),
            pytest.param(
                {"__init__.py": _MODEL + _GETTER.replace("remove_in='9'", "remove_in='8'")},
                "C",
                id="getter-ends-in-another-release",
            ),
            pytest.param(
                {
                    "__init__.py": _MODEL + _GETTER + "    @amount.setter\n    def amount(self, value): pass\n"
                    f"    @amount.deleter\n    @{_EXPIRED}\n    def amount(self): pass\n"
                },
                "C",
                id="mismatched-deleter-after-plain-setter",
            ),
            pytest.param(
                {"__init__.py": "from typing import ClassVar as CV\n" + _MODEL.replace(": int", ": CV[int]")},
                "C",
                id="aliased-class-variable",
            ),
            pytest.param(
                {"__init__.py": "from typing import ClassVar\n" + _MODEL.replace(": int", ": 'ClassVar[int]'")},
                "C",
                id="quoted-class-variable",
            ),
            pytest.param(
                {"__init__.py": _MODEL.replace("deprecated_in=", "remove=1, deprecated_in=")},
                "C",
                id="unknown-setting",
            ),
            pytest.param(
                {
                    "__init__.py": "def _options():\n    return {'remove_in': '9'}\n"
                    + _MODEL.replace("remove_in='9'", "**_options()")
                },
                "C",
                id="computed-splat",
            ),
            pytest.param(
                {"__init__.py": _MODEL.replace("'total'}, ", "'total'}, '0', ")}, "C", id="extra-positional-argument"
            ),
            pytest.param({"__init__.py": _MODEL.replace("{'amount': 'total'}", "None")}, "C", id="none-mapping"),
            pytest.param(
                {"__init__.py": _MODEL.replace("remove_in='9'", "remove_in='9', **{'remove_in': '9'}")},
                "C",
                id="keyword-repeated-by-splat",
            ),
            pytest.param(
                {
                    "__init__.py": "MAPPING = {'amount': 'total'}\n"
                    f"def _expose():\n    return deprecated_instance(MAPPING, {_SCHEDULE})\n"
                    "_expose()['cost'] = 'total'\n"
                    f"@deprecated_fields(MAPPING, {_SCHEDULE})\nclass C:\n    total: int\n"
                },
                "C",
                id="mapping-shared-with-instance-proxy",
            ),
            pytest.param(
                {
                    "__init__.py": f"@{_RENAME}\nclass C:\n    __slots__ = ('amount', 'total')\n"
                    "    def __init__(self, total): self.total = total\n"
                },
                "C",
                id="old-name-in-slots",
            ),
            pytest.param(
                {
                    "__init__.py": "class _Base:\n    __slots__ = '__old'\n"
                    + _MODEL.replace("class C:", "class C(_Base):").replace("amount", "_Base__old")
                },
                "C",
                id="mangled-base-slot-conflicts-with-alias",
            ),
            pytest.param(
                {
                    "__init__.py": "class _Base:\n    __slots__ = ('amount',)\n"
                    + _MODEL.replace("class C:", "class C(_Base):")
                },
                "C",
                id="old-name-in-base-slots",
            ),
            pytest.param(
                {"models.py": _MODEL, "__init__.py": "from .models import C\nC.amount = 0\n"},
                "models.C",
                id="alias-overwritten-by-sibling",
            ),
            pytest.param(
                {"models.py": _MODEL, "__init__.py": "from . import models\ndelattr(models.C, 'amount')\n"},
                "models.C",
                id="alias-deleted-by-sibling",
            ),
        ],
    )
    def test_unsettled_declaration_names_class(
        self, probe_package: Callable[..., Path], files: dict[str, str], owner: str
    ) -> None:
        """Name the affected class without inventing schedules for aliases that may never be installed.

        A package can change its field descriptors while loading plugins, from the module that declares them or from
        another one, or combine declarations rejected at import.
        A source audit must flag the uncertainty while preserving schedules already confirmed on a public base.

        """
        pkg = probe_package({name: _FIELD_HEADER + source for name, source in files.items()})
        rows, gaps = _read_package(pkg)
        expected = ["C.__init__", "C.__setstate__", "C.amount"] if owner == "D" else []
        assert [row.function for row in rows] == expected
        assert any(
            gap.kind is _GapKind.STATIC_UNRESOLVED and gap.detail.startswith(f"{_PKG}.{owner}:") for gap in gaps
        ), gaps

    @pytest.mark.parametrize(
        ("files", "count"),
        [
            pytest.param(
                {"base.py": _MODEL, "__init__.py": "from .base import C\nclass D(C): pass\n"},
                3,
                id="subclass-of-public-class-in-sibling",
            ),
            pytest.param(
                {"_impl.py": _MODEL, "__init__.py": f"from ._impl import C\nOld = deprecated_class({_SCHEDULE})(C)\n"},
                7,
                id="class-proxy-call-over-imported-class",
            ),
            pytest.param(
                {
                    "__init__.py": _MODEL
                    + f"old = deprecated_instance(C, target={{}}, attrs_mapping={{'amount': None}}, {_SCHEDULE})\n"
                },
                5,
                id="instance-proxy-serves-one-alias",
            ),
            pytest.param(
                {
                    "__init__.py": _PRIVATE_BASE
                    + f"class _C(_B): pass\nold = deprecated_instance(_C, {_SCHEDULE})\n"
                    + f"Old = deprecated_class({_SCHEDULE}, target=int)(_C)\n"
                },
                5,
                id="instance-proxy-lists-private-base",
            ),
            pytest.param({"__init__.py": _MODEL + "C.amount: int\n"}, 3, id="bare-annotation-stores-nothing"),
            pytest.param(
                {"models.py": _MODEL, "__init__.py": "from .models import C\ndef reset():\n    C.amount = 0\n"},
                3,
                id="uncalled-sibling-write",
            ),
        ],
    )
    def test_bindings_match_import(self, probe_package: Callable[..., Path], files: dict[str, str], count: int) -> None:
        """List each schedule under the same public names as an import scan, with nothing left unresolved.

        A package re-exports a migrated model or keeps it behind a proxy during a second migration. A strict release
        gate must neither lose the schedules reachable through the old name nor fail on a gap for a settled layout.
        Only names are compared, since a proxy built by a call has no source line in a static row.

        """
        pkg = probe_package({name: _FIELD_HEADER + source for name, source in files.items()})
        static, gaps = _read_package(pkg)
        live = find_deprecation_wrappers(_PKG)
        assert len(live) == count
        assert _rows(static) == _rows(live)
        assert not gaps

    @pytest.mark.parametrize(
        ("getter_end", "mapping_end", "unresolved"),
        [
            pytest.param("str(9)", "'9'", [set(), set(), {"remove_in"}], id="computed-on-getter"),
            pytest.param("'9'", "str(9)", [{"remove_in"}, {"remove_in"}, set()], id="computed-on-mapping"),
        ],
    )
    def test_computed_deadline_keeps_getter(
        self,
        probe_package: Callable[..., Path],
        getter_end: str,
        mapping_end: str,
        unresolved: list[set[str]],
    ) -> None:
        """Keep a handwritten getter beside its rename when only one of their removal releases is computed.

        A release tool supplies the removal release on either the field rename or the handwritten getter. The import
        scan accepts the pair, so the static scan cannot call the computed value a schedule conflict.

        """
        source = _MODEL.replace("remove_in='9'", f"remove_in={mapping_end}")
        source += _GETTER.replace("remove_in='9'", f"remove_in={getter_end}")
        rows, gaps = _read_package(probe_package({"__init__.py": _FIELD_HEADER + source}))
        assert [row.function for row in rows] == ["C.__init__", "C.__setstate__", "C.amount"]
        assert [set(_unresolved(row)) for row in rows] == unresolved
        assert not gaps

    @pytest.mark.parametrize(
        ("source", "expected", "reason"),
        [
            pytest.param(
                f"rename = {_RENAME}\n@rename\ndef old(): pass\n",
                [],
                "unrecognized use of `rename`",
                id="field-rename-on-function",
            ),
            pytest.param(
                f"dep = deprecated({_SCHEDULE})\n" + _PROXY + "@dep\nclass C:\n    total: int\n",
                ["C"],
                "unrecognized use of `dep`",
                id="function-decorator-under-class-proxy",
            ),
            pytest.param(
                "def register(obj): return obj\nFLAG = True\n" + _MODEL + "Alias = register(C) if FLAG else None\n",
                ["C.__init__", "C.__setstate__", "C.amount"],
                "`register` receives a deprecation wrapper or a class",
                id="migrated-class-passed-to-unknown-call",
            ),
            pytest.param(
                f"class Shop:\n    {_PROXY}    @{_RENAME}\n    class Order:\n        total: int\n",
                ["Shop.Order"],
                "Shop.Order: members of a nested class proxy are not audited",
                id="nested-class-proxy",
            ),
            pytest.param(
                f"class New: pass\n@deprecated_class({_SCHEDULE}, target=New, skip_if=lambda: False)\n" + _MODEL,
                ["C"],
                "C: a dynamic skip_if may expose additional source members",
                id="renames-behind-dynamic-skip",
            ),
            pytest.param(
                _PRIVATE_BASE + _PROXY + "class C(_B):\n    amount = 0\n",
                ["C"],
                "C: shadowed field aliases on _B",
                id="proxied-child-shadows-private-base",
            ),
            pytest.param(
                _PRIVATE_BASE + f"class Shop:\n    {_PROXY}    class Order(_B): pass\n_B.amount = 0\n",
                ["Shop.Order"],
                "Shop.Order: a field alias may have been overwritten or deleted",
                id="nested-proxied-child-with-overwritten-alias",
            ),
        ],
    )
    def test_gap_beside_listed_rows(
        self, probe_package: Callable[..., Path], source: str, expected: list[str], reason: str
    ) -> None:
        """Name what stays unaudited beside the rows the source does settle.

        A migrated model is routed through a decorator, helper or proxy that the source cannot follow to the end.
        Listing the settled rows alone would let a release gate pass while a field rename goes unchecked.

        """
        rows, gaps = _read_package(probe_package({"__init__.py": _FIELD_HEADER + source}))
        assert _rows(rows) == [f"{_PKG}:{name}" for name in expected]
        assert any(reason in gap.detail for gap in gaps), gaps

    def test_shared_mapping_keeps_declaring_rows(self, probe_package: Callable[..., Path]) -> None:
        """Keep the renames of the module that owns a mapping another module reuses.

        A package declares one mapping beside its base model and imports it for a second model. The static reader
        does not follow the imported mapping, so the second model is a gap, but passing it on must not make the
        declaring module's own literal look changed and drop the base model's schedule too.

        """
        rename = f"@deprecated_fields(MAPPING, {_SCHEDULE})\n"
        files = {
            "settings.py": f"MAPPING = {{'amount': 'total'}}\n{rename}class Base:\n    total: int\n",
            "__init__.py": f"from .settings import MAPPING\n{rename}class C:\n    total: int\n",
        }
        pkg = probe_package({name: _FIELD_HEADER + source for name, source in files.items()})
        rows, gaps = _read_package(pkg)
        assert _rows(rows) == [f"{_PKG}.settings:Base.{name}" for name in ("__init__", "__setstate__", "amount")]
        assert [gap.subject for gap in gaps] == [(_PKG, "C")]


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

    @pytest.mark.parametrize(
        "outer",
        [
            pytest.param("", id="undated-outer"),
            pytest.param(", deprecated_in='1.1'", id="outer-start-only"),
            pytest.param(", deprecated_in='1.1', remove_in='9.0'", id="dated-outer"),
        ],
    )
    @pytest.mark.parametrize("remove_in", ["1.2", None], ids=["inner-window", "inner-start-only"])
    def test_unsettled_kind_leaves_inner_window_unchecked(
        self,
        probe_package: Callable[..., Path],
        capsys: pytest.CaptureFixture[str],
        outer: str,
        remove_in: Optional[str],
    ) -> None:
        """Report an inner window that the static scan cannot choose, whatever dates the outer layer has.

        A package wraps a shared object twice. Its policy gives instances a longer window than functions, and the source
        does not settle which kind the object is. The import scan flags the short inner window, so a strict static run
        must say that it left the window unchecked, even when the outer layer has no window of its own. A wrapper none
        of whose layers has both dates has no window to check, so it needs no gap.

        """
        inner = "deprecated_in='1.0'" + (f", remove_in='{remove_in}'" if remove_in else "")
        source = f"class C: pass\n_x = deprecated_instance(C(), {inner})\nold = deprecated_instance(_x{outer})\n"
        static, gaps = _read_package(probe_package({"__init__.py": _HEADER + source}))
        spec = _build_policy_spec({"instance": "1.0"}, False)
        assert not gaps
        assert _static_policy_findings(static, spec) == []
        has_window = bool(remove_in) or "remove_in" in outer
        assert bool(_policy_findings(find_deprecation_wrappers(_PKG), spec)) == bool(remove_in)
        assert ("wrapper kind is not statically resolvable" in capsys.readouterr().err) is has_window

    @pytest.mark.parametrize("start", ["release()", "START"], ids=["call", "computed-name"])
    def test_computed_inner_start_blocks_only_grace(
        self, probe_package: Callable[..., Path], capsys: pytest.CaptureFixture[str], start: str
    ) -> None:
        """Leave a gap for a computed inner start only where the grace window reads it.

        A release helper supplies the start of an inner deprecation whose removal release is a literal. Expiry and the
        migration guidance do not read the start, so they must stay clean as they do after an import; only the grace
        window has to say that it could not check the layer.

        """
        source = (
            _DEP + "def release(): return '1.0'\nSTART = release()\ndef new(): pass\n"
            "@deprecated(new, deprecated_in='1.0', remove_in='9.0')\n"
            f"@deprecated(new, deprecated_in={start}, remove_in='9.0')\ndef old(): pass\n"
        )
        static, gaps = _read_package(probe_package({"__init__.py": source}))
        (row,) = static
        assert not gaps
        assert [layer.remove_in for layer in row._inner_schedules] == ["9.0"]
        assert set(_unresolved(row)) == {_INNER_START}
        assert _expiry_findings(static, current_version="5.0") == []
        assert _static_policy_findings(static, _build_policy_spec(None, True)) == []
        assert not capsys.readouterr().err
        assert _static_policy_findings(static, _build_policy_spec("0.3", True)) == []
        (line,) = capsys.readouterr().err.splitlines()
        assert "inner deprecation: " in line
        assert f"`deprecated_in` is `{start}`" in line

    @pytest.mark.parametrize(
        ("inner", "named"),
        [
            pytest.param("@early\n@late\n", ["first()", "second()"], id="two-decorators"),
            pytest.param("@early\n@early\n", ["first()"], id="same-decorator-twice"),
        ],
    )
    def test_computed_starts_of_stack_are_all_named(
        self, probe_package: Callable[..., Path], inner: str, named: list[str]
    ) -> None:
        """Name every computed start of a stack at once, and one that two layers share only once.

        A function was deprecated three times, and release helpers supply the start of both inner deprecations. A
        maintainer clears a strict run by spelling the starts out, so the gap has to name each of them; naming the
        first alone brings the next one up only after another run.

        """
        source = (
            _DEP + "def first(): return '1.0'\ndef second(): return '1.1'\ndef new(): pass\n"
            "early = deprecated(new, deprecated_in=first(), remove_in='9.0')\n"
            "late = deprecated(new, deprecated_in=second(), remove_in='9.0')\n"
            f"@deprecated(new, deprecated_in='1.2', remove_in='9.0')\n{inner}def old(): pass\n"
        )
        ((row,), gaps) = _read_package(probe_package({"__init__.py": source}))
        assert not gaps
        reason = _unresolved(row)[_INNER_START]
        assert [part for part in reason.split("`") if part.endswith("()")] == named


class TestPrivateBindings:
    """A deprecated wrapper bound only under a private module-level name is audited by both scans."""

    @pytest.mark.parametrize(
        ("files", "expected"),
        [
            pytest.param({"__init__.py": _PRIVATE_OLD}, ["_old"], id="function"),
            pytest.param(
                {"__init__.py": f"{_HEADER}_LIMITS = deprecated_instance({{}}, {_DUE})\n"}, ["_LIMITS"], id="instance"
            ),
            pytest.param(
                {
                    "__init__.py": f"{_HEADER}@deprecated_class({_DUE})\nclass _Parcel:\n"
                    f"    @deprecated({_DUE})\n    def weigh(self): pass\n"
                },
                ["_Parcel", "_Parcel.weigh"],
                id="class-with-deprecated-method",
            ),
            pytest.param({"__init__.py": f"{_PRIVATE_OLD}_alias = _old\n"}, ["_old"], id="own-name-before-alias"),
            pytest.param({"__init__.py": f"{_PRIVATE_OLD}public = _old\n"}, ["public"], id="public-alias"),
            pytest.param(
                {"__init__.py": "from .core import _old\n", "core.py": _PRIVATE_OLD},
                ["core:_old"],
                id="imported-privately-elsewhere",
            ),
            pytest.param(
                {"__init__.py": "", "api.py": "from .core import _old as old\n", "core.py": _PRIVATE_OLD},
                ["api:old"],
                id="published-by-another-module",
            ),
            pytest.param(
                {
                    "__init__.py": "",
                    "api.py": f"{_HEADER}from .core import run\n_run = deprecated({_DUE})(run)\n",
                    "core.py": "def run(): pass\n",
                },
                ["api:_run"],
                id="wraps-function-of-another-module",
            ),
            pytest.param(
                {"__init__.py": f"{_PRIVATE_OLD}public = deprecated({_LATER})(_old)\n"},
                ["public"],
                id="inner-layer-of-public-wrapper",
            ),
            pytest.param(
                {"__init__.py": f"{_PRIVATE_OLD}_outer = deprecated({_LATER})(_old)\n"},
                ["_outer"],
                id="inner-layer-of-private-wrapper",
            ),
            pytest.param(
                {"__init__.py": f"{_PRIVATE_OLD}class Service:\n    run = _old\n"}, ["Service.run"], id="class-member"
            ),
            pytest.param(
                {"__init__.py": f"{_PRIVATE_OLD}@deprecated(target=_old, {_LATER})\ndef older(): pass\n"},
                ["older", "_old"],
                id="target-of-another-wrapper",
            ),
            pytest.param(
                {"__init__.py": f"{_HEADER}class _Base:\n    @deprecated({_DUE})\n    def old(self): pass\n"},
                ["_Base.old"],
                id="method-of-private-class",
            ),
            pytest.param(
                {"__init__.py": f"{_PRIVATE_CLASS}class Service(_Base): pass\n"},
                ["Service.old"],
                id="private-class-with-public-subclass",
            ),
            pytest.param(
                {"__init__.py": f"{_PRIVATE_CLASS}class _Child(_Base): pass\n"},
                ["_Base.old"],
                id="private-subclass-repeats-nothing",
            ),
            pytest.param(
                {"__init__.py": f"{_PRIVATE_CLASS}class Service(_Base):\n    def old(self): pass\n"},
                ["_Base.old"],
                id="public-subclass-overrides-method",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_PRIVATE_CLASS}class New: pass\n"
                    f"Service = deprecated_class(target=New, {_LATER})(_Base)\n"
                },
                ["Service"],
                id="private-class-behind-replacing-proxy",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_HEADER}class Service:\n    class _State:\n"
                    f"        @deprecated({_DUE})\n        def old(self): pass\n"
                },
                [],
                id="private-class-nested-in-public-one",
            ),
            pytest.param(
                {"__init__.py": "from .core import _Base\n", "core.py": _PRIVATE_CLASS},
                ["core:_Base.old"],
                id="private-class-imported-elsewhere",
            ),
            pytest.param(
                {"__init__.py": f"import functools\n{_PRIVATE_OLD}_cached = functools.lru_cache(_old)\n"},
                ["_old"],
                id="copied-by-functools-wrapper",
            ),
            pytest.param(
                {
                    "__init__.py": f"import functools\n{_HEADER}class _Base:\n    @functools.lru_cache(maxsize=None)\n"
                    f"    @deprecated({_DUE})\n    def old(self): pass\n"
                },
                ["_Base.old"],
                id="cached-method-of-private-class",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_PRIVATE_OLD}class _Base:\n    run = _old\n"
                    f"_Parcel = deprecated_class({_LATER})(_Base)\n"
                },
                ["_Parcel", "_Parcel.run"],
                id="member-behind-private-proxy",
            ),
            pytest.param(
                {"__init__.py": f"{_PRIVATE_OLD}class _Base:\n    run = deprecated({_LATER})(_old)\n"},
                ["_Base.run"],
                id="inner-layer-of-private-class-member",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_PRIVATE_OLD}class _A:\n    run = _old\n"
                    f"class _Z:\n    run = deprecated({_LATER})(_old)\n"
                },
                ["_Z.run"],
                id="stack-in-later-private-class",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_PRIVATE_OLD}class _A:\n    run = deprecated({_LATER})(_old)\n"
                    "class _Z:\n    run = _old\n"
                },
                ["_A.run"],
                id="stack-in-earlier-private-class",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_PRIVATE_OLD}class _A:\n    run = deprecated({_LATER})(_old)\n"
                    f"class _Z:\n    run = deprecated({_LATER})(_old)\n"
                },
                ["_A.run", "_Z.run"],
                id="two-stacks-over-one-function",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_PRIVATE_CLASS}class Service(_Base): pass\n"
                    f"_Parcel = deprecated_class({_LATER})(_Base)\n"
                },
                ["Service.old", "_Parcel"],
                id="private-proxy-beside-public-subclass",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_HEADER}@deprecated_class({_LATER})\nclass Service:\n    class _State:\n"
                    f"        @deprecated({_DUE})\n        def old(self): pass\n"
                },
                ["Service"],
                id="private-class-nested-in-deprecated-one",
            ),
            pytest.param(
                {
                    "__init__.py": "from .core import Service as _Service\n",
                    "core.py": f"{_HEADER}@deprecated_class({_LATER})\nclass Service:\n    class _State:\n"
                    f"        @deprecated({_DUE})\n        def old(self): pass\n",
                },
                ["core:Service"],
                id="private-import-of-public-proxy",
            ),
            pytest.param(
                {
                    "__init__.py": "from deprecate import deprecated_class, deprecated_fields\n"
                    f"@deprecated_fields({{'old': 'new'}}, {_DUE})\nclass Base:\n"
                    f"    def __init__(self, new=1): self.new = new\n_Old = deprecated_class({_LATER})(Base)\n"
                },
                ["Base.__init__", "Base.__setstate__", "Base.old", "_Old"],
                id="private-proxy-of-class-with-renamed-field",
            ),
            pytest.param(
                {"__init__.py": f"{_HEADER}class _Base:\n    @deprecated({_DUE})\n    def __old(self): pass\n"},
                ["_Base._Base__old"],
                id="mangled-method-of-private-class",
            ),
            pytest.param(
                {
                    "__init__.py": "from deprecate import deprecated_fields\n"
                    f"@deprecated_fields({{'old': 'new'}}, {_DUE})\nclass _Base:\n"
                    "    def __init__(self, new=1): self.new = new\nclass _Child(_Base):\n    old = 3\n"
                },
                ["_Base.__init__", "_Base.__setstate__", "_Base.old"],
                id="private-subclass-shadows-renamed-field",
            ),
        ],
    )
    def test_listed_once_under_best_name(
        self, probe_package: Callable[..., Path], files: dict[str, str], expected: list[str]
    ) -> None:
        """Every wrapper has one row: a public name wins, then the private name in its defining module.

        A library deprecates an internal helper that plugins still call. Nothing but the underscore tells it from a
        public one, so its deadline must be checked too. Where a listed wrapper already answers for it, as the outer
        layer of a stack or as a class member, a second row would only repeat the same finding.
        """
        pkg = probe_package(files)
        rows, gaps = _read_package(pkg)
        names = [f"{_PKG}.{name}" if ":" in name else f"{_PKG}:{name}" for name in expected]
        assert (_rows(rows), gaps) == (names, [])
        assert _rows(find_deprecation_wrappers(_PKG)) == names

    @pytest.mark.parametrize(
        ("holder", "expected"),
        [
            pytest.param("class Service:\n    backend = _Parcel\n", ["Service.backend"], id="public-class"),
            pytest.param(
                f"@deprecated_class({_LATER})\nclass Service:\n    backend = _Parcel\n",
                ["Service", "Service.backend"],
                id="public-proxy",
            ),
            pytest.param(
                f"@deprecated_class({_LATER})\nclass _Box:\n    content = _Parcel\n",
                ["_Box", "_Box.content"],
                id="private-proxy-that-sorts-first",
            ),
            pytest.param(
                f"@deprecated_class({_LATER})\nclass _Tray:\n    content = _Parcel\n",
                ["_Parcel", "_Tray"],
                id="private-proxy-that-sorts-last",
            ),
            pytest.param(
                f"class Service:\n    backend = deprecated_class({_LATER})(_Parcel)\n",
                ["Service.backend"],
                id="wrapped-once-more",
            ),
        ],
    )
    def test_method_of_proxy_held_by_another_class(
        self, probe_package: Callable[..., Path], holder: str, expected: list[str]
    ) -> None:
        """A deprecated method keeps its deadline when its private class is an attribute of another class.

        A service keeps its old backend class as an attribute, the usual way to make it replaceable. The row of that
        attribute answers for the class alone, so the earlier deadline of a method must be listed beside it, whatever
        the holder is called.
        """
        pkg = probe_package(
            {
                "__init__.py": f"{_HEADER}@deprecated_class({_LATER})\nclass _Parcel:\n"
                f"    @deprecated({_DUE})\n    def weigh(self): pass\n{holder}"
            }
        )
        names = sorted(f"{_PKG}:{name}" for name in [*expected, "_Parcel.weigh"])
        assert sorted(_rows(find_deprecation_wrappers(_PKG))) == names
        rows, gaps = _read_package(pkg)
        assert sorted(_rows(rows)) == names
        assert gaps == []

    @pytest.mark.parametrize(
        ("proxy", "holder", "gaps"),
        [
            pytest.param("Parcel", "_backend = Parcel", [], id="private-attribute"),
            pytest.param("Parcel", "backend = Parcel", [], id="public-attribute"),
            pytest.param("_Parcel", "_backend = _Parcel", [], id="private-proxy"),
            pytest.param(
                "Parcel",
                f"backend = deprecated_class({_LATER})(_Source)",
                [f"{_PKG}.Service.backend: members of a nested class proxy are not audited"],
                id="another-proxy-of-the-same-class",
            ),
        ],
    )
    def test_gap_of_proxy_held_by_another_class(
        self, probe_package: Callable[..., Path], proxy: str, holder: str, gaps: list[str]
    ) -> None:
        """A strict static run passes when a class merely holds a proxy whose methods are listed at module level.

        A service keeps the deprecated class as its replaceable backend. Nothing is left unread, so a gap would fail a
        CI gate for no reason. A proxy built inside the service is another deprecation of the same class: no
        module-level name leads to it, so its gap stays.
        """
        pkg = probe_package(
            {
                "__init__.py": f"{_HEADER}class _Source:\n    @deprecated({_DUE})\n    def weigh(self): pass\n"
                f"{proxy} = deprecated_class({_LATER})(_Source)\nclass Service:\n    {holder}\n"
            }
        )
        rows, found = _read_package(pkg)
        assert f"{_PKG}:{proxy}.weigh" in _rows(rows)
        assert [gap.detail for gap in found] == gaps

    @pytest.mark.parametrize(
        ("files", "expected"),
        [
            pytest.param(
                {"__init__.py": f"{_PRIVATE_OLD}{_HOOKED}_task = Task(_old)\ndel _old\n"}, ["_task"], id="static-method"
            ),
            pytest.param(
                {
                    "__init__.py": f"{_HEADER}import privdep\nfrom json import dumps\n"
                    f"_dumps = deprecated({_DUE})(dumps)\n",
                    "../privdep.py": f"{_HOOKED}task = Task(len)\n",
                },
                ["_dumps"],
                id="static-method-in-another-package",
            ),
            pytest.param(
                {
                    "__init__.py": "from privdep import Old as _Old\n",
                    "../privdep.py": f"{_HEADER}{_METACLASS}class Base(metaclass=Meta): pass\n"
                    f"Old = deprecated_class({_DUE})(Base)\nMeta.armed = True\n",
                },
                [],
                id="class-of-another-package",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_METACLASS}class _Old(metaclass=Meta):\n    __deprecated__ = 'Use New'\n"
                    "Meta.armed = True\n"
                },
                ["_Old"],
                id="pep702-class",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_HEADER}{_LOCKED}class _Base(metaclass=Meta): pass\n"
                    f"_Old = deprecated_class({_DUE})(_Base)\nMeta.armed = True\n"
                },
                ["_Old"],
                id="class-behind-proxy",
            ),
            pytest.param(
                {
                    "__init__.py": f"{_HEADER}{_LOCKED}class _Base(metaclass=Meta): pass\n"
                    f"@deprecated_class({_DUE})\nclass _Old:\n    settings = _Base\nMeta.armed = True\n"
                },
                ["_Old"],
                id="class-held-by-class-behind-proxy",
            ),
        ],
    )
    def test_attribute_hook_behind_private_name(
        self,
        probe_package: Callable[..., Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        files: dict[str, str],
        expected: list[str],
    ) -> None:
        """Objects that refuse an attribute read do not stop the scan of private names.

        A task queue registers functions in a ``staticmethod`` subclass that raises until the queue is configured, and a
        settings class does the same in its metaclass. Releases that skipped private names never touched them, so the
        audit of such a project must keep working.
        """
        probe_package(files)
        monkeypatch.syspath_prepend(str(tmp_path))
        # the patch drops the dependency again, so no later scan finds it among the loaded modules
        with patch.dict(sys.modules):
            rows = find_deprecation_wrappers(_PKG, include_pep702=True)
        assert _rows(rows) == [f"{_PKG}:{name}" for name in expected]

    def test_helpers_that_wrap_each_other(self, probe_package: Callable[..., Path]) -> None:
        """Two private helpers whose ``__wrapped__`` links form a loop keep their deadlines in the import scan.

        A module patches ``__wrapped__`` by hand to point a pair of helpers at each other. Each one then looks like an
        inner layer of the other, so one row must carry both schedules instead of none.
        """
        probe_package(
            {
                "__init__.py": f"{_PRIVATE_OLD}@deprecated({_LATER})\ndef _older(): pass\n"
                "_old.__wrapped__, _older.__wrapped__ = _older, _old\n"
            }
        )
        (row,) = find_deprecation_wrappers(_PKG)
        deadlines = {config.remove_in for config in (row.deprecated_info, *row._inner_schedules)}
        assert (row.function, deadlines) == ("_old", {"2.0", "3.0"})

    def test_expired_helper_is_reported(self, probe_package: Callable[..., Path]) -> None:
        """An internal helper past its removal version fails the expiry check.

        A release check runs at version 2.0, when a helper with ``remove_in="2.0"`` must be gone. Before, the audit
        passed without a word about it.
        """
        probe_package({"__init__.py": _PRIVATE_OLD})
        (message,) = validate_deprecation_expiry(_PKG, current_version="2.0")
        assert f"`{_PKG}._old` was scheduled for removal in version 2.0" in message

    def test_excluded_module_does_not_cover_helper(self, probe_package: Callable[..., Path]) -> None:
        """A helper stays listed when only an excluded module publishes it.

        A project excludes its frozen compatibility package, which re-exports a helper from the audited core. The
        exclusion covers that package alone, so the helper's own deadline is still due.
        """
        pkg = probe_package(
            {"__init__.py": "", "core.py": _PRIVATE_OLD, "compat.py": "from .core import _old as old\n"}
        )
        exclude = (f"{_PKG}.compat",)
        rows, _ = _read_package(pkg, exclude=exclude)
        assert _rows(rows) == _rows(find_deprecation_wrappers(_PKG, exclude=exclude)) == [f"{_PKG}.core:_old"]

    def test_private_import_from_excluded_module(self, probe_package: Callable[..., Path]) -> None:
        """A private import does not bring back a deprecated class that the audit excludes.

        A project excludes its frozen legacy module, and one audited module still uses a class from it internally.
        """
        pkg = probe_package(
            {
                "__init__.py": "from .legacy import Old as _Old\n",
                "legacy.py": f"{_HEADER}@deprecated_class({_DUE})\nclass Old: pass\n",
            }
        )
        exclude = (f"{_PKG}.legacy",)
        assert _rows(_read_package(pkg, exclude=exclude)[0]) == []
        assert _rows(find_deprecation_wrappers(_PKG, exclude=exclude)) == []

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            pytest.param("from privdep import old as _old\n", [], id="function"),
            pytest.param("from privdep import Parcel as _Parcel\n", [], id="class-proxy"),
            pytest.param("from privdep import Base as _Base\n", [], id="class-with-deprecated-method"),
            pytest.param("from privdep import Base\n_go = Base.old\n", [], id="method"),
            pytest.param("from privdep import Rewrapped as _Rewrapped\n", [], id="class-proxy-of-another-module"),
            pytest.param("from privdep import Base\n_Inner = Base.Inner\n", [], id="nested-class-proxy"),
            pytest.param("from privdep import cached as _cached\n", [], id="cached-function"),
            pytest.param(
                "from privdep import Base\nclass _Compat:\n    go = Base.old\n", [], id="method-in-private-class"
            ),
            pytest.param(
                "from privdep import Late\nclass _Sub(Late): pass\n", [], id="private-subclass-inherits-constructor"
            ),
            pytest.param(
                f"{_HEADER}from privdep import Plain\n_Old = deprecated_class({_DUE})(Plain)\n",
                ["_Old"],
                id="own-wrapper-of-foreign-class",
            ),
            pytest.param(
                f"{_HEADER}from privdep import run\n_run = deprecated({_DUE})(run)\n",
                ["_run"],
                id="own-wrapper-of-foreign-function",
            ),
        ],
    )
    def test_private_import_of_dependency(
        self,
        probe_package: Callable[..., Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
        expected: list[str],
    ) -> None:
        """A dependency's deadline never becomes a finding of the package that imports it privately.

        A project imports a deprecated helper under an underscore alias until it can move on. Its own release check
        must not fail because the dependency is late. A wrapper the project itself puts around a foreign class counts.
        """
        root = tmp_path / "dependency"
        root.mkdir()
        (root / "privdep.py").write_text(
            f"{_HEADER}import functools\n@functools.lru_cache\n@deprecated({_DUE})\ndef cached(): pass\n"
            f"@deprecated({_DUE})\ndef old(): pass\n@deprecated_class({_DUE})\nclass Parcel: pass\n"
            f"class Base:\n    @deprecated({_DUE})\n    def old(self): pass\n"
            f"    @deprecated_class({_DUE})\n    class Inner: pass\nclass Plain: pass\ndef run(): pass\n"
            f"class Late:\n    @deprecated({_DUE})\n    def __init__(self): pass\n"
            f"from privdep_impl import Impl\nRewrapped = deprecated_class({_DUE})(Impl)\n"
        )
        (root / "privdep_impl.py").write_text("class Impl: pass\nImpl.__module__ = 'privdep.impl'\n")
        monkeypatch.syspath_prepend(str(root))
        pkg = probe_package({"__init__.py": source})
        names = [f"{_PKG}:{name}" for name in expected]
        # the patch drops the dependency again, so no later scan finds it among the loaded modules
        with patch.dict(sys.modules):
            assert _rows(find_deprecation_wrappers(_PKG)) == names
            # a pyDeprecate wrapper also carries the PEP 702 marker, which must not bring it back
            assert _rows(find_deprecation_wrappers(_PKG, include_pep702=True)) == names
        assert _rows(_read_package(pkg)[0]) == names

    def test_shim_around_dependency_wrapper(
        self, probe_package: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A shim that copies the metadata of a dependency's wrapper does not take over its deadline.

        A project adapts a deprecated function of a dependency with ``functools.wraps`` until it can move on.
        """
        root = tmp_path / "dependency"
        root.mkdir()
        (root / "privdep.py").write_text(f"{_HEADER}@deprecated({_DUE})\ndef old(): pass\n")
        monkeypatch.syspath_prepend(str(root))
        probe_package({"__init__.py": "import functools, privdep\n@functools.wraps(privdep.old)\ndef _shim(): pass\n"})
        with patch.dict(sys.modules):
            assert _rows(find_deprecation_wrappers(_PKG)) == []

    def test_wrapper_of_unknown_owner_is_gap(
        self, probe_package: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A private import of a dependency's wrapper around a third package is a gap, not a finding.

        The wrapper names the standard library, so nothing tells whether the project or its dependency created it. A
        release check must not fail on a deadline that may belong to the dependency, nor pass over it in silence.
        """
        root = tmp_path / "dependency"
        root.mkdir()
        (root / "privdep.py").write_text(f"{_HEADER}import json\nold = deprecated({_DUE})(json.dumps)\n")
        monkeypatch.syspath_prepend(str(root))
        probe_package({"__init__.py": "from privdep import old as _old\nclass _Compat:\n    go = _old\n"})
        with patch.dict(sys.modules), _collect_skipped_modules() as gaps:
            assert find_deprecation_wrappers(_PKG) == []
        reason = "package `privdep` holds the same wrapper; its owner is unknown"
        assert gaps == {f"{_PKG}._old": reason, f"{_PKG}._Compat.go": reason}

    @pytest.mark.parametrize("include_pep702", [pytest.param(False, id="default"), pytest.param(True, id="pep702")])
    def test_lazy_member_of_private_class_stays_asleep(
        self, probe_package: Callable[..., Path], include_pep702: bool
    ) -> None:
        """A lazy object kept in a private class is not loaded, and cannot stop the audit of everything else.

        A project keeps its settings in a helper class, as an object that loads them on first access and raises until
        the application is configured. An audit in CI never configures it.
        """
        probe_package(
            {
                "__init__.py": f"{_PRIVATE_OLD}class _Lazy:\n"
                "    def _load(self, *args): raise RuntimeError('settings are not configured')\n"
                "    __class__ = property(_load)\n    __getattr__ = _load\n"
                "class _Meta(type):\n    def __getattribute__(cls, name): raise RuntimeError(name)\n"
                "class _Cache:\n    settings = _Lazy()\nclass _Backend(metaclass=_Meta): pass\n"
            }
        )
        rows = find_deprecation_wrappers(_PKG, include_pep702=include_pep702)
        assert _rows(rows) == [f"{_PKG}:_old"]

    def test_property_subclass_with_hook(self, probe_package: Callable[..., Path]) -> None:
        """A custom property in a private class, which computes its getter, cannot stop the audit of everything else.

        Frameworks subclass ``property`` and resolve the getter on demand, which fails outside a running application.
        """
        probe_package(
            {
                "__init__.py": f"{_PRIVATE_OLD}class _Setting(property):\n    def __getattribute__(self, name):\n"
                "        raise RuntimeError('no application')\n"
                f"class _Store:\n    @_Setting\n    @deprecated({_DUE})\n    def value(self): pass\n"
            }
        )
        with _collect_skipped_modules() as gaps:
            assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:_old"]
        assert gaps == {f"{_PKG}._Store.value": "the object around the method is not read"}

    def test_lazy_member_hidden_by_replacement_is_no_gap(self, probe_package: Callable[..., Path]) -> None:
        """A lazy object that callers of a replaced private class can no longer reach leaves a strict audit clean."""
        probe_package(
            {
                "__init__.py": f"{_HEADER}class Lazy:\n    def __getattr__(self, name): raise RuntimeError(name)\n"
                f"class New: pass\n@deprecated_class({_DUE.replace('target=None, ', '')}, target=New)\n"
                "class _Old:\n    settings = Lazy()\n"
            }
        )
        with _collect_skipped_modules() as gaps:
            assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:_Old"]
        assert gaps == {}

    def test_lazy_member_behind_private_proxy(self, probe_package: Callable[..., Path]) -> None:
        """A lazy object in a deprecated private class is not loaded, and the gap names the members left out.

        A web project keeps its settings as an object that loads them on first use, in an internal class it deprecates.
        v0.17.0 never looked at that class, so the audit must neither stop nor open a connection now.
        """
        probe_package(
            {
                "__init__.py": f"{_HEADER}loaded = []\nclass Lazy:\n    def _load(self, *args): loaded.append(1)\n"
                f"    __class__ = property(_load)\n    __getattr__ = _load\n"
                f"@deprecated_class({_DUE})\nclass _Old:\n    backend = Lazy()\n@deprecated({_DUE})\ndef live(): pass\n"
            }
        )
        with _collect_skipped_modules() as gaps:
            rows = find_deprecation_wrappers(_PKG)
        assert _rows(rows) == [f"{_PKG}:live", f"{_PKG}:_Old"]
        assert gaps == {f"{_PKG}._Old": "member `backend` can run code when it is read; class members are not audited"}
        assert sys.modules[_PKG].loaded == []

    def test_task_object_listed_elsewhere_is_no_gap(self, probe_package: Callable[..., Path]) -> None:
        """A registered helper reused as a method is checked under its own name, so nothing is left to report."""
        probe_package(
            {
                "__init__.py": f"{_HEADER}class Task:\n    def __init__(self, func): self.__wrapped__ = func\n"
                f"@Task\n@deprecated({_DUE})\ndef _run(): pass\nclass _Jobs:\n    run = _run\n"
            }
        )
        with _collect_skipped_modules() as gaps:
            assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:_run"]
        assert gaps == {}

    def test_class_with_odd_namespace(self, probe_package: Callable[..., Path]) -> None:
        """A generated class with a key that is no string does not end the scan.

        ``type(name, bases, namespace)`` accepts such a key with a warning only, and v0.17.0 could scan the module.
        """
        probe_package({"__init__.py": f"{_PRIVATE_OLD}Odd = type('Odd', (), {{1: 2, 'label': 3}})\n"})
        assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:_old"]

    @pytest.mark.parametrize(
        "source",
        [
            pytest.param(f"{_PRIVATE_CLASS}_old = _Base().old\ndel _Base\n", id="bound-method"),
            pytest.param(
                f"{_HEADER}class Task:\n    def __init__(self, func): self.__wrapped__ = func\n"
                f"    def __call__(self): pass\n@Task\n@deprecated({_DUE})\ndef _old(): pass\n",
                id="task-object",
            ),
            pytest.param(
                f"{_HEADER}import functools\nclass Task:\n"
                "    def __init__(self, func): functools.update_wrapper(self, func)\n    def __call__(self): pass\n"
                "    def __getattribute__(self, name):\n"
                "        if name == '__module__': raise RuntimeError('no backend')\n"
                "        return object.__getattribute__(self, name)\n"
                f"@Task\n@deprecated({_DUE})\ndef _old(): pass\n",
                id="task-object-with-copied-metadata",
            ),
            pytest.param(
                f"{_HEADER}class Task:\n    __slots__ = ('__wrapped__',)\n"
                "    def __init__(self, func): self.__wrapped__ = func\n    def __call__(self): pass\n"
                f"@Task\n@deprecated({_DUE})\ndef _old(): pass\n",
                id="task-object-with-slots",
            ),
        ],
    )
    def test_wrapper_held_by_another_object(self, probe_package: Callable[..., Path], source: str) -> None:
        """A private name that holds a wrapper indirectly still lists it.

        A module exposes the method of a shared instance as an internal function, or registers a helper with a task
        queue whose decorator returns a task object. The deadline is on the function inside.
        """
        probe_package({"__init__.py": source})
        assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:_old"]

    def test_members_of_private_nested_proxy(self, probe_package: Callable[..., Path]) -> None:
        """A private nested class that is itself deprecated keeps its row, also beside a module-level alias.

        A service deprecates its internal state class and publishes it under a second name. v0.17.0 lists both names,
        and a baseline may hold either. The methods of such a class are not audited.
        """
        pkg = probe_package(
            {
                "__init__.py": f"{_HEADER}class Service:\n    @deprecated_class({_LATER})\n    class _State:\n"
                f"        @deprecated({_DUE})\n        def old(self): pass\n"
            }
        )
        assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Service._State"]
        rows, gaps = _read_package(pkg)
        assert _rows(rows) == [f"{_PKG}:Service._State"]
        # static mode names the nested proxy by a gap instead of reading its members, as for a public one
        assert ["nested class proxy" in gap.detail for gap in gaps] == [True]

    def test_published_private_nested_proxy_keeps_row(self, probe_package: Callable[..., Path]) -> None:
        """A public module-level alias does not remove the row of a private nested class.

        v0.17.0 lists the class under both names, so dropping one would make a stored baseline stop matching.
        """
        source = f"{_HEADER}class Service:\n    @deprecated_class({_LATER})\n    class _State: pass\n"
        probe_package({"__init__.py": f"{source}State = Service._State\n"})
        assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Service._State", f"{_PKG}:State"]

    @pytest.mark.parametrize(
        ("name", "rows", "gaps"),
        [
            pytest.param("Service", ["Service._old"], [], id="public-class"),
            pytest.param("_Service", [], ["_Service._old"], id="private-class"),
        ],
    )
    def test_member_behind_transparent_object(
        self, probe_package: Callable[..., Path], name: str, rows: list[str], gaps: list[str]
    ) -> None:
        """A deprecated class method under a tracing object is listed or a gap, never silently missing.

        Tracing libraries return an object that presents itself as the ``classmethod`` it wraps. v0.17.0 lists such a
        member of a public class. In a private class the scan does not read unknown objects, so it says so.
        """
        probe_package(
            {
                "__init__.py": f"{_HEADER}class Traced:\n    def __init__(self, func): self.__wrapped__ = func\n"
                "    __class__ = property(lambda self: type(self.__wrapped__))\n"
                "    def __getattr__(self, name): return getattr(self.__wrapped__, name)\n"
                f"class {name}:\n    @Traced\n    @classmethod\n    @deprecated({_DUE})\n    def _old(cls): pass\n"
            }
        )
        with _collect_skipped_modules() as found:
            assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:{row}" for row in rows]
        assert list(found) == [f"{_PKG}.{gap}" for gap in gaps]

    def test_private_class_a_decorator_may_replace(self, probe_package: Callable[..., Path]) -> None:
        """Static mode reports a private class whose decorator it cannot read, instead of staying silent.

        A registry decorator attaches a deprecated method to an internal class. The source of the class shows none, so
        the scan can only say that it did not look.
        """
        pkg = probe_package(
            {
                "__init__.py": f"{_PRIVATE_OLD}def register(cls):\n    cls.old = _old\n    return cls\n"
                "@register\nclass _Handler: pass\n"
            }
        )
        rows, gaps = _read_package(pkg)
        assert _rows(rows) == [f"{_PKG}:_old"]
        assert ["a decorator may replace the class" in gap.detail for gap in gaps] == [True]

    def test_private_pep702_symbols(self, probe_package: Callable[..., Path]) -> None:
        """Private symbols marked only with ``warnings.deprecated`` are listed when the caller asks for such markers.

        A team marks internal helpers for its type checker and audits every marker before a major release. A symbol
        imported privately from a sibling module is listed once, where it is defined.
        """
        probe_package(
            {
                "__init__.py": "from .core import _old\n",
                "core.py": "from typing_extensions import deprecated\n@deprecated('Use `new`.')\ndef _old(): pass\n"
                "@deprecated('Use `New`.')\nclass _Old: pass\n"
                "class _Base:\n    @deprecated('Use `run`.')\n    def go(self): pass\n"
                "@deprecated('Use `run`.')\ndef _start(self): pass\nclass Service:\n    start = _start\n"
                "@deprecated('Use `run`.')\ndef _stop(self): pass\nclass Outer:\n    class Inner:\n"
                "        stop = _stop\n",
            }
        )
        rows = find_deprecation_wrappers(_PKG, include_pep702=True)
        names = ("Outer.Inner.stop", "Service.start", "_Base.go", "_Old", "_old")
        assert sorted(_rows(rows)) == [f"{_PKG}.core:{name}" for name in names]
        assert find_deprecation_wrappers(_PKG) == []

    def test_unrecursive_package_scan(self, probe_package: Callable[..., Path]) -> None:
        """A scan of the package file alone lists a helper the package imports privately.

        The submodule that defines the helper is not visited, and such a scan attributes public re-exports to the
        package as well.
        """
        pkg = probe_package({"__init__.py": "from .core import _old\n", "core.py": _PRIVATE_OLD})
        rows, _ = _read_package(pkg, recursive=False)
        assert _rows(rows) == _rows(find_deprecation_wrappers(_PKG, recursive=False)) == [f"{_PKG}:_old"]
