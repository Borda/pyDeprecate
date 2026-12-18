"""Unit tests for private helpers in :mod:`deprecate.audit._scan`."""

import dataclasses
import gc
import importlib
import os
import pkgutil
import py_compile
import sys
import types
import warnings
import weakref
import zipfile
import zipimport
from collections.abc import Callable, Iterator
from enum import Enum
from functools import cached_property, lru_cache, partialmethod, singledispatchmethod, wraps
from importlib.machinery import EXTENSION_SUFFIXES, ModuleSpec
from pathlib import Path
from typing import Any, Optional, TextIO, Union
from unittest.mock import MagicMock, patch

import pytest

import tests.collections.api_current.core as targets_module
import tests.collections.api_deprecated.core as col
import tests.collections.conditional as conditional_module
import tests.collections.misconfigured as clean_module
import tests.collections.pep702 as pep702_module
from deprecate import (
    TargetMode,
    assert_no_warnings,
    deprecated,
    validate_mapping_compatibility,
)
from deprecate._gaps import _NAMESPACE_CHILD
from deprecate._types import DeprecationConfig
from deprecate.audit import (
    DeprecationWrapperInfo,
    find_deprecation_wrappers,
    validate_deprecation_wrapper,
)
from deprecate.audit._scan import (
    _SKIPPED_MODULES,
    _UNREADABLE,
    _collect_skipped_modules,
    _inner_schedules,
    _member_has_deprecation_meta,
    _nested_class_names,
    _scan_class,
)
from deprecate.proxy import _DeprecatedProxy, _ProxySpec, deprecated_class, deprecated_instance
from tests.unittests.static._helpers import _DEP, _EXPIRED, _PKG, _refusing
from tests.unittests.static._helpers import probe_package as probe_package


def _schedules(row: DeprecationWrapperInfo) -> list[tuple[str, str]]:
    """Return the ``(deprecated_in, remove_in)`` pair of each inner schedule the scan kept on *row*, outermost first."""
    return [(config.deprecated_in, config.remove_in) for config in row._inner_schedules]


class _SideEffectScanModule:
    """Test double that mimics module-level dynamic attribute side effects."""

    def __init__(self, proxy: _DeprecatedProxy) -> None:
        """Store proxy and expose a module-like name."""
        self.__name__ = "fake_scan_mod"
        self.scan_proxy = proxy

    def __dir__(self) -> list[str]:
        """Expose one dynamic name that would trigger __getattr__ under getmembers()."""
        return ["__name__", "scan_proxy", "trigger_side_effect"]

    def __getattr__(self, name: str) -> str:
        """Trigger proxy access when dynamic attr lookup is attempted."""
        if name == "trigger_side_effect":
            self.scan_proxy.get("x")
            return "triggered"
        raise AttributeError(name)


class _DictGuardedModule(types.ModuleType):
    """Module subclass whose attribute hook refuses ``__dict__``, as a lazily loading module can."""

    def __init__(self, name: str, bindings: dict[str, Any]) -> None:
        """Store *bindings* in the module namespace without going through the hook below."""
        super().__init__(name)
        self.namespace_reads: list[str] = []
        super().__getattribute__("__dict__").update(bindings)

    def __getattribute__(self, name: str) -> Any:  # noqa: ANN401
        """Refuse namespace reads through the attribute hook; answer every other name as usual."""
        if name == "__dict__":
            self.namespace_reads.append(name)
            raise AttributeError(name)
        return super().__getattribute__(name)


class TestFindDeprecationWrappersWarningBudget:
    """Scanning must not consume proxy warning budgets."""

    def test_find_deprecation_wrappers_does_not_consume_warning_budget(self) -> None:
        """Scanning must avoid dynamic attribute access paths that burn warn budget.

        ``inspect.getmembers()`` triggers ``getattr()`` for names from ``__dir__``, which can execute module-level
        ``__getattr__`` side effects. This fixture reproduces that pattern: a dynamic name touches the proxy during
        lookup. Static inspection must avoid consuming the proxy warning budget.

        """
        proxy = _DeprecatedProxy(
            obj={},
            spec=_ProxySpec(name="scan_test", deprecated_in="1.0", remove_in="2.0", num_warns=1),
        )
        fake_mod = _SideEffectScanModule(proxy)

        find_deprecation_wrappers(fake_mod, recursive=False)

        # Budget should be untouched — scanning must not consume it
        with pytest.warns(FutureWarning):
            proxy.get("x")  # triggers __getattr__ → _warn() → should still fire


class TestScanSkipCondition:
    """Auditing a conditional proxy must not evaluate its ``skip_if``."""

    @patch.dict(conditional_module.APP_CONTEXT, {"available": False})
    def test_raising_condition_keeps_wrapper_in_scan(self) -> None:
        """Report a proxy whose ``skip_if`` raises outside the running application.

        A CI job audits a package whose legacy settings object is skipped only inside a live app, so the condition
        raises anywhere else. The scan must still list the wrapper instead of failing on a condition it never needs.
        """
        found = find_deprecation_wrappers(conditional_module)

        assert {info.function for info in found} == {"app_settings", "counted_settings"}

    def test_scan_and_validation_never_evaluate_condition(self) -> None:
        """Leave a counting ``skip_if`` untouched through a module scan and a single-wrapper validation.

        Type checks the audit runs on a proxy (``isinstance``, ``inspect.isclass``) consult its ``__class__``. While
        auditing, that lookup must read the configuration statically, so no user condition runs during a scan.
        """
        conditional_module.SKIP_CALLS.clear()

        find_deprecation_wrappers(conditional_module)
        validate_deprecation_wrapper(conditional_module.counted_settings)

        assert conditional_module.SKIP_CALLS == []


class TestFindDeprecationWrappersPep702:
    """Opt-in discovery of objects deprecated only with the PEP 702 decorator (``include_pep702=True``)."""

    def test_default_scan_reports_only_pydeprecate_wrappers(self) -> None:
        """Without the opt-in, PEP 702-only objects stay out of the report and every gate built on it.

        A project mixing pyDeprecate and ``warnings.deprecated`` must see no change in ``check``/``expiry``/``policy``
        results: PEP 702-only objects carry no version schedule, so reporting them by default would flip
        ``empty_deprecated_in`` and ``message-required`` gates for code that was never scheduled with pyDeprecate.

        """
        infos = find_deprecation_wrappers(pep702_module, recursive=False)
        actual = {(info.function, info.pep702_message) for info in infos}
        expected = {
            ("stacked_callable", None),
            ("StackedAlias", None),
            ("StackedMembers.legacy_method", None),
            ("StackedMembers.legacy_value", None),
            ("StackedMembers.legacy_static", None),
            ("Pep702MixedMembers.old_wrapped", None),
            ("Pep702AliasFirst.old_wrapped", None),
        }
        assert actual == expected

    def test_opt_in_reports_pep702_only_objects(self) -> None:
        """With ``include_pep702=True`` every PEP 702-only symbol is listed, its ``api_type`` naming its shape.

        A maintainer wants one audit listing of every live deprecation, including symbols that only carry the
        stdlib-style decorator, grouped by shape like any other row (a report groups ``class`` and ``class method``
        rows, whatever decorator produced them); ``pep702_message`` alone marks the mechanism. A subclass that merely
        inherits ``__deprecated__`` through the MRO is not itself deprecated and must not appear.

        """
        infos = find_deprecation_wrappers(pep702_module, recursive=False, include_pep702=True)
        actual = {(info.function, info.api_type) for info in infos if info.pep702_message is not None}
        expected = {
            ("pep702_only_function", "callable"),
            ("pep702_empty_message", "callable"),
            ("Pep702OnlyClass", "class"),
            ("Pep702DefaultCategoryClass", "class"),
            ("Pep702ExplicitHooks", "class"),
            ("Pep702ExplicitHooks.__init_subclass__", "classmethod"),
            ("Pep702ExplicitHooks.__new__", "staticmethod"),
            ("Pep702ForeignMember.local_old", "class method"),
            ("Pep702CallableClass", "class"),
            ("Pep702OnlyMembers.old_method", "class method"),
            ("Pep702OnlyMembers._old_method", "class method"),
            ("Pep702OnlyMembers._old_value", "class method"),
            ("Pep702OnlyMembers.old_value", "class method"),
            ("Pep702OnlyMembers.old_static", "staticmethod"),
            ("Pep702OnlyMembers.old_total", "class method"),
            ("Pep702MixedMembers.old_pep702", "class method"),
        }
        assert actual == expected

    @pytest.mark.parametrize(
        "marker",
        [
            None,
            pytest.param(b"Use `pep702_target` instead.", id="bytes"),
        ],
    )
    def test_non_string_marker_is_not_reported(self, marker: object, monkeypatch: pytest.MonkeyPatch) -> None:
        """A ``__deprecated__`` that is not a string is not a PEP 702 marker and yields no row.

        PEP 702 records the message as a string. Code that clears the marker by assigning ``None``, or a tool that
        stores some other object under the same name, must not make the symbol look deprecated to an opt-in audit.

        """
        monkeypatch.setattr(pep702_module.pep702_only_function, "__deprecated__", marker)
        infos = find_deprecation_wrappers(pep702_module, recursive=False, include_pep702=True)
        assert [info.function for info in infos if info.function == "pep702_only_function"] == []

    @pytest.mark.parametrize(
        ("class_name", "expected"),
        [
            pytest.param("Pep702DefaultCategoryClass", ["Pep702DefaultCategoryClass"], id="default-category-class"),
            pytest.param("Pep702DefaultCategorySubclass", [], id="default-category-subclass"),
            pytest.param("Pep702LibrarySubclass", [], id="library-base-subclass"),
        ],
    )
    def test_class_reports_only_its_own_markers(self, class_name: str, expected: list[str]) -> None:
        """A class contributes rows only for PEP 702 markers it defines itself.

        The decorator's default category installs ``__new__`` and ``__init_subclass__`` on the class it decorates and
        stamps both with the class's message, so a naive member walk lists one deprecated class three times, and its
        undecorated subclass twice. A project model built on a library base (pydantic's ``BaseModel`` is the real-world
        case) inherits every PEP 702-deprecated method of that base, public and private; those are the library's
        deprecations and must not be repeated once per project subclass.

        """
        infos = find_deprecation_wrappers(pep702_module, recursive=False, include_pep702=True)
        assert [info.function for info in infos if info.function.split(".")[0] == class_name] == expected

    def test_explicit_hook_markers_are_reported(self) -> None:
        """A class that deprecates its own ``__new__`` and ``__init_subclass__`` keeps a row for each hook.

        With the decorator's default category those two hooks are installed by the decorator and only repeat the class's
        message, so the scan leaves them out. A ``category=None`` class gets no installed hooks: any hook it carries was
        deprecated on purpose, with its own message, and dropping it would hide a live deprecation from the audit.

        """
        infos = find_deprecation_wrappers(pep702_module, recursive=False, include_pep702=True)
        rows = {info.function: info.pep702_message for info in infos if info.function.startswith("Pep702ExplicitHooks")}
        assert rows == {
            "Pep702ExplicitHooks": "Use `Pep702StaticTarget` instead.",
            "Pep702ExplicitHooks.__new__": "Build through `Pep702StaticTarget` instead.",
            "Pep702ExplicitHooks.__init_subclass__": "Do not subclass; use `Pep702StaticTarget`.",
        }

    def test_foreign_member_alias_not_reported(self) -> None:
        """A dependency's PEP 702 callable exposed as a class member is left to that dependency.

        A project class that keeps ``alias = staticmethod(dependency_helper)`` re-exposes someone else's deprecation. As
        with a module-level import, a row for it is noise the project can neither expire nor remove, while a method the
        project deprecates itself on the same class keeps its row.

        """
        infos = find_deprecation_wrappers(pep702_module, recursive=False, include_pep702=True)
        assert [info.function for info in infos if info.function.startswith("Pep702ForeignMember")] == [
            "Pep702ForeignMember.local_old"
        ]

    @pytest.mark.parametrize(
        ("suffix", "expected"),
        [
            pytest.param(".old_method", ["Pep702OnlyMembers.old_method"], id="class-alias-reports-members-once"),
            pytest.param(
                ".old_pep702", ["Pep702MixedMembers.old_pep702"], id="class-alias-sorting-first-does-not-take-rows"
            ),
        ],
    )
    def test_class_alias_member_rows_listed_once(self, suffix: str, expected: list[str]) -> None:
        """A class bound under two names lists each PEP 702-deprecated member once, under the name that owns it.

        A package can expose a shorter alias for a class while CI reports its deprecated methods by name.
        A single row per method keeps both the report totals and the canonical search term useful.

        - Members reported once: a library that exposes ``ShortName = LongName`` still has one class and one set of
          members, listed under the canonical class name. Top-level PEP 702 symbols are already de-duplicated by
          identity; without the same treatment of class members the opt-in audit would list every deprecated method
          twice, once per name, and inflate any count a CI gate builds on it.
        - Alias sorting first: the binding named like the class owns its PEP 702 member rows, even when an alias sorts
          before it. A library exposes ``Report = CsvReportWriter``: scan order is alphabetical, so the short alias is
          met first. Someone searching the report for ``CsvReportWriter.*`` must still find the rows, so the class's
          own name wins.

        """
        infos = find_deprecation_wrappers(pep702_module, recursive=False, include_pep702=True)
        names = [info.function for info in infos if info.function.endswith(suffix)]
        assert names == expected

    def test_class_alias_keeps_pydeprecate_member_rows_under_each_name(self) -> None:
        """A class bound under two names reports its pyDeprecate member rows once per binding, as it always has.

        Only the PEP 702 rows are claimed once per class. Skipping the whole member scan for an already-claimed class
        would silently drop the second binding's pyDeprecate rows and shift every gate built on the default scan.

        """
        infos = find_deprecation_wrappers(pep702_module, recursive=False)
        names = sorted(info.function for info in infos if info.function.endswith(".old_wrapped"))
        assert names == ["Pep702AliasFirst.old_wrapped", "Pep702MixedMembers.old_wrapped"]

    def test_instance_of_deprecated_class_not_reported(self) -> None:
        """A module-level instance of a PEP 702-deprecated callable class is not a deprecation of its own.

        Libraries often expose a ready-made callable object (a default parser, a shared client) built from a class.
        When only the class is deprecated, the instance reaches ``__deprecated__`` through its type alone; reporting it
        would list the same deprecation twice, once under a name nobody decorated.

        """
        infos = find_deprecation_wrappers(pep702_module, recursive=False, include_pep702=True)
        names = [
            info.function for info in infos if info.function in ("Pep702CallableClass", "pep702_callable_instance")
        ]
        assert names == ["Pep702CallableClass"]

    @pytest.mark.parametrize(
        "module_attrs",
        [
            pytest.param({}, id="module"),
            pytest.param({"__path__": []}, id="package-non-recursive"),
        ],
    )
    def test_foreign_package_import_not_reported(self, module_attrs: dict[str, list[str]]) -> None:
        """A PEP 702-only symbol imported from another top-level package is left to that package.

        Importing a deprecated helper from a dependency (``from pydantic.deprecated.tools import parse_obj_as``) is
        routine; a row for it under the importing module is noise the project can neither expire nor remove. The filter
        holds even when re-exports are not being attributed elsewhere (a package scanned with ``recursive=False``), and
        it covers PEP 702 rows only: a pyDeprecate wrapper imported the same way keeps its row, as before.

        """
        consumer = types.ModuleType("consumer_app")
        vars(consumer).update(
            module_attrs,
            pep702_only_function=pep702_module.pep702_only_function,
            Pep702OnlyClass=pep702_module.Pep702OnlyClass,
            stacked_callable=pep702_module.stacked_callable,
        )
        infos = find_deprecation_wrappers(consumer, recursive=False, include_pep702=True)
        assert [(info.module, info.function) for info in infos] == [("consumer_app", "stacked_callable")]

    @patch.object(pep702_module.pep702_only_function, "__module__", None)
    def test_unknown_defining_module_is_kept(self) -> None:
        """A PEP 702-only symbol with no known defining module stays in the report of the module exposing it.

        Callables built dynamically (``exec``, some extension modules) can carry ``__module__ = None``. The scanner
        then cannot tell a foreign import from a local definition, so it keeps the row rather than silently drop a live
        deprecation.

        """
        consumer = types.ModuleType("consumer_app")
        consumer.pep702_only_function = pep702_module.pep702_only_function  # type: ignore[attr-defined]
        infos = find_deprecation_wrappers(consumer, include_pep702=True)
        assert [(info.module, info.function) for info in infos] == [("consumer_app", "pep702_only_function")]

    def test_inherited_markers_reported_on_defining_class(self) -> None:
        """PEP 702 methods of a base class are reported once, on the base, in the module that defines it.

        Moving the rows off the subclass must not lose them: an audit of the library's own module still lists each
        deprecated method, private ones included, under the class that owns it.

        """
        infos = find_deprecation_wrappers(targets_module, recursive=False, include_pep702=True)
        assert sorted(info.function for info in infos if info.pep702_message is not None) == [
            "Pep702LibraryBase._iter_legacy",
            "Pep702LibraryBase.export_legacy",
        ]

    def test_empty_pep702_message_is_reported(self) -> None:
        """An empty PEP 702 message remains a real marker in the audit report.

        A library can use the empty string with the standard decorator. The scanner must retain that row even though
        the message is false in a Boolean context.

        """
        infos = find_deprecation_wrappers(pep702_module, recursive=False, include_pep702=True)
        rows = [info for info in infos if info.function == "pep702_empty_message"]
        assert [(info.api_type, info.pep702_message) for info in rows] == [("callable", "")]

    def test_pep702_row_carries_message_and_no_schedule(self) -> None:
        """A PEP 702 row exposes the decorator's message and reports the missing version schedule.

        The message is the only metadata a PEP 702 decorator records; the empty ``deprecated_in`` tells a CI filter
        that this symbol has no removal plan pyDeprecate could enforce.

        """
        infos = find_deprecation_wrappers(pep702_module, recursive=False, include_pep702=True)
        row = next(info for info in infos if info.function == "pep702_only_function")
        assert (row.module, row.pep702_message, row.empty_deprecated_in) == (
            "tests.collections.pep702",
            "Use `pep702_target` instead.",
            True,
        )

    def test_stacked_wrapper_stays_a_pydeprecate_row(self) -> None:
        """A pyDeprecate wrapper with a PEP 702 decorator stacked on top is reported once, with its full schedule.

        Stacking is the documented static-checker pattern; it must not demote the wrapper to a schedule-less PEP 702
        row or report it twice.

        """
        infos = find_deprecation_wrappers(pep702_module, recursive=False, include_pep702=True)
        rows = [info for info in infos if info.function == "stacked_callable"]
        assert [(row.api_type, row.deprecated_info.remove_in, row.pep702_message) for row in rows] == [
            ("callable", "2.0", None)
        ]


class TestFindDeprecationWrappersReexport:
    """Re-exported wrappers are attributed to their defining module and never double-counted."""

    def test_reexport_dropped_in_importing_module(self) -> None:
        """A same-package re-export is skipped in the importing module to avoid double-counting.

        A library commonly surfaces a deprecated shim from a private submodule through its package
        ``__init__``. A recursive audit must attribute that wrapper to the module that defines it, not
        report it once per importing module — inflated counts break any CI gate summing ``len(results)``.

        The attribution filter only fires when the defining module shares the same top-level package
        (``_same_top_package`` guard). Wrappers from a wholly different package (e.g. an external
        library re-exposed) are never skipped — they will not be visited elsewhere and must be reported
        where they appear.
        """
        importer = types.ModuleType("importer_mod")

        @deprecated(deprecated_in="1.0", remove_in="2.0")
        def defined_elsewhere() -> None:
            """Wrapper defined in a sibling submodule of the same package."""

        # Simulate a same-package re-export: __module__ points to a submodule of the same top
        # package so _same_top_package("importer_mod.sub", "importer_mod") → True → skip fires.
        defined_elsewhere.__module__ = "importer_mod.sub"
        importer.defined_elsewhere = defined_elsewhere  # type: ignore[attr-defined]

        results = find_deprecation_wrappers(importer)

        assert [r for r in results if r.function == "defined_elsewhere"] == []

    def test_aliased_object_counted_once(self) -> None:
        """The same wrapper object bound under two names in one module is reported once.

        Mirrors the real ``self_ref_typed = cast(..., self_referencing_deprecation)`` alias in the
        misconfigured collection: two names, one underlying object — id-based dedup must collapse them
        so the wrapper is counted exactly once rather than inflating the scan by every extra binding.
        """
        mod = types.ModuleType("alias_mod")

        @deprecated(deprecated_in="1.0", remove_in="2.0")
        def canonical() -> None:
            """Single wrapper object exposed under two names."""

        canonical.__module__ = mod.__name__
        mod.canonical = canonical  # type: ignore[attr-defined]
        mod.alias = canonical  # type: ignore[attr-defined]  # same object, second binding

        results = find_deprecation_wrappers(mod)

        assert len([r for r in results if r.function in ("canonical", "alias")]) == 1

    @pytest.mark.parametrize(
        ("symbol", "also_bound_to_class_name", "no_effect"),
        [
            pytest.param("Color", False, False, id="rename-alias"),
            pytest.param("ThemeColor", False, True, id="in-place-self-reference"),
            pytest.param("Color", True, True, id="alias-before-original"),
            pytest.param("ZColor", True, True, id="alias-after-original"),
        ],
    )
    def test_self_target_class_proxy_is_no_effect_only_without_a_rename(
        self, symbol: str, also_bound_to_class_name: bool, no_effect: bool
    ) -> None:
        """A class proxy that targets its own wrapped class is a rename alias unless it keeps the class's own name.

        A maintainer renames ``ThemeColor`` and keeps the old name working as ``Color = deprecated_class(target=
        ThemeColor, ...)(ThemeColor)``: callers of ``Color`` get the warning, so the audit must not call it a no-op.
        Binding the proxy back to ``ThemeColor`` itself warns callers to use the very name they already use, which is
        the real self-reference.
        """

        class ThemeColor(Enum):
            RED = "red"

        ThemeColor.__module__ = "alias_rename_mod"
        mod = types.ModuleType("alias_rename_mod")
        proxy = deprecated_class(target=ThemeColor, deprecated_in="1.0", remove_in="2.0")(ThemeColor)
        bindings = dict.fromkeys(("ThemeColor", symbol) if also_bound_to_class_name else (symbol,), proxy)
        vars(mod).update(bindings)

        (info,) = find_deprecation_wrappers(mod)

        assert (info.function, info.self_reference, info.no_effect) == (min(bindings), no_effect, no_effect)

    def test_self_target_instance_never_reads_wrapped_name(self) -> None:
        """An application object's dynamic name lookup is outside audit discovery.

        A self-targeting instance still has no effect, and its raising ``__name__`` property must never run
        during the check for a renamed class alias.
        """

        class Payload:
            """Track accidental name reads by raising."""

            @property
            def __name__(self) -> str:
                """Fail whenever a caller treats this instance as a named class."""
                raise RuntimeError("name was accessed")

        payload = Payload()
        module = types.ModuleType("legacy")
        vars(module)["alias"] = deprecated_instance(
            payload, name="alias", target=payload, deprecated_in="1.0", remove_in="2.0"
        )

        (info,) = find_deprecation_wrappers(module)

        assert (info.function, info.self_reference, info.no_effect) == ("alias", True, True)

    def test_class_rename_does_not_use_metaclass_name_hook(self) -> None:
        """A renamed class can customize attribute access without affecting scan classification.

        Arm the application hook after constructing the proxy so this tests only the auditor's name lookup. The hook
        records every dynamic read of the class name and then answers it unchanged, so nothing in the scan can swallow
        the detection; the stored type name remains available without invoking the hook.
        """
        name_reads: list[str] = []

        class NameGuard(type):
            """Record name access once the proxy has been built."""

            guard_name = False

            def __getattribute__(cls, name: str) -> object:
                """Record dynamic reads of the class name after setup, then answer them as usual."""
                if name == "__name__" and cls.guard_name:
                    name_reads.append(name)
                return super().__getattribute__(name)

        class ThemeColor(metaclass=NameGuard):
            """Stand in for a renamed framework class."""

        module = types.ModuleType("legacy")
        vars(module)["Color"] = deprecated_class(target=ThemeColor, deprecated_in="1.0", remove_in="2.0")(ThemeColor)
        ThemeColor.guard_name = True

        (info,) = find_deprecation_wrappers(module)

        assert (info.function, info.self_reference, info.no_effect, name_reads) == ("Color", False, False, [])

    @pytest.mark.parametrize(
        "aliases",
        [
            pytest.param((), id="no-alias"),
            pytest.param(("a_alias",), id="alias-sorting-before"),
            pytest.param(("z_alias",), id="alias-sorting-after"),
            pytest.param(("a_alias", "b_alias", "z_alias"), id="aliases-on-both-sides"),
        ],
    )
    def test_alias_keeps_the_binding_named_like_the_wrapper(self, aliases: tuple[str, ...]) -> None:
        """A wrapper bound under its own name and extra aliases is reported under its own name, whatever sorts first.

        A library keeps ``old_name = new_name``-style shorthands while a rename settles. Scan order is alphabetical, so
        an alias that sorts before the real name used to claim the wrapper and rename its row, and with it the finding
        id every ``--ignore`` entry and baseline matches on. The binding named like the wrapper must win.

        """
        mod = types.ModuleType(col.__name__)
        vars(mod).update(dict.fromkeys(aliases, col.decorated_sum), decorated_sum=col.decorated_sum)
        results = find_deprecation_wrappers(mod, recursive=False)
        assert [r.function for r in results] == ["decorated_sum"]

    def test_alias_leaves_the_rows_of_other_wrappers_unchanged(self) -> None:
        """Aliasing one wrapper changes nothing about the rows of the wrappers that have no alias.

        The preference only decides between bindings of the same object, so a module's other wrappers keep their name
        and their position in the scan.

        """
        plain = types.ModuleType(col.__name__)
        vars(plain).update(decorated_sum=col.decorated_sum, decorated_sum_calls_2=col.decorated_sum_calls_2)
        aliased = types.ModuleType(col.__name__)
        vars(aliased).update(vars(plain), a_alias=col.decorated_sum)
        assert [r.function for r in find_deprecation_wrappers(aliased, recursive=False)] == [
            r.function for r in find_deprecation_wrappers(plain, recursive=False)
        ]

    def test_aliases_only_fall_back_to_the_first_name_scanned(self) -> None:
        """A wrapper with no binding named like itself is reported under the first public alias in scan order.

        ``old = deprecated(...)(_impl)`` binds the wrapper only under names unlike its own ``__name__``, so there is no
        canonical binding to prefer; the long-standing alphabetical choice stays, and a private name never counts as
        the canonical one.

        """
        mod = types.ModuleType("fallback_mod")

        @deprecated(deprecated_in="1.0", remove_in="2.0")
        def _impl() -> None:
            """Wrapper whose own name is private, bound only under public aliases."""

        _impl.__module__ = mod.__name__
        vars(mod).update(_impl=_impl, z_old=_impl, a_old=_impl)
        assert [r.function for r in find_deprecation_wrappers(mod, recursive=False)] == ["a_old"]

    def test_proxy_alias_falls_back_to_the_first_name_scanned(self) -> None:
        """A deprecated-class proxy bound under its own name and an earlier-sorting alias keeps the alphabetical choice.

        A proxy has no reliable name of its own (reading ``__name__`` forwards to the wrapped or target class), so it
        never owns a canonical binding and the first public name in scan order reports it, as it always has.

        """
        mod = types.ModuleType(col.__name__)
        vars(mod).update(AliasedDataClass=col.DeprecatedDataClass, DeprecatedDataClass=col.DeprecatedDataClass)
        assert [r.function for r in find_deprecation_wrappers(mod, recursive=False)] == ["AliasedDataClass"]

    def test_pep702_reexport_attributed_to_defining_module(self) -> None:
        """A PEP 702-only function or class re-exported by a sibling module is reported once, where it is defined.

        A package commonly surfaces its deprecated helpers through ``__init__``. An opt-in audit must list each one
        under the module that defines it and skip the re-export, or a recursive scan counts it twice and the row
        points at a module whose source does not contain the decorator.

        """
        importer = types.ModuleType("tests.pep702_reexport")
        vars(importer).update(
            pep702_only_function=pep702_module.pep702_only_function,
            Pep702OnlyClass=pep702_module.Pep702OnlyClass,
        )
        reexported = find_deprecation_wrappers(importer, include_pep702=True)
        defining = find_deprecation_wrappers(pep702_module, recursive=False, include_pep702=True)
        names = ("pep702_only_function", "Pep702OnlyClass")
        assert (reexported, [(r.module, r.function) for r in defining if r.function in names]) == (
            [],
            [("tests.collections.pep702", "Pep702OnlyClass"), ("tests.collections.pep702", "pep702_only_function")],
        )

    def test_pep702_alias_counted_once(self) -> None:
        """One PEP 702-only object bound under two names in its own module is reported once.

        ``old_name = new_name``-style aliases are common while a rename settles. Identity-based dedup must collapse
        both bindings on the PEP 702 path exactly as it does for pyDeprecate wrappers.

        """
        mod = types.ModuleType(pep702_module.__name__)
        vars(mod).update(
            pep702_only_function=pep702_module.pep702_only_function,
            pep702_only_alias=pep702_module.pep702_only_function,
        )
        infos = find_deprecation_wrappers(mod, include_pep702=True)
        assert len(infos) == 1

    @pytest.mark.parametrize(
        ("files", "expected"),
        [
            pytest.param(
                {
                    "__init__.py": "from deprecate import deprecated, deprecated_class\n"
                    "class _Catalog:\n    class Product:\n"
                    f"        @{_EXPIRED}\n        def lookup(self): pass\n"
                    "Product = _Catalog.Product\n"
                    "Catalog = deprecated_class(deprecated_in='1', remove_in='4')(_Catalog)\n"
                },
                [(_PKG, "Catalog"), (_PKG, "Product.lookup")],
                id="local-alias-of-proxied-nested-class",
            ),
            pytest.param(
                {
                    "__init__.py": f"from {_PKG}.base import _Base\n"
                    "class Catalog(_Base): pass\nProduct = _Base.Product\n",
                    "base.py": "from deprecate import deprecated\nclass _Base:\n    class Product:\n"
                    f"        @{_EXPIRED}\n        def old(self): pass\n",
                },
                [(_PKG, "Catalog.Product.old")],
                id="foreign-alias-of-inherited-nested-class",
            ),
        ],
    )
    def test_nested_class_alias_reported_once(
        self, probe_package: Callable[..., Path], files: dict[str, str], expected: list[tuple[str, str]]
    ) -> None:
        """A nested class with a public module-level alias is reported exactly once, never twice and never not at all.

        A library exposes ``Catalog.Product`` also as plain ``Product``. When ``Product`` is defined in the scanned
        module, its direct scan owns the methods, so a deprecated ``Catalog`` proxy must not repeat them under a second
        finding id that a baseline would not match. When the alias points into a private base of another module, the
        direct scan skips it as foreign, so the descent from ``Catalog`` is the only place the expired method appears.
        """
        probe_package(files)
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(_PKG)

        assert ([(row.module, row.function) for row in rows], skipped) == (expected, {})

    @pytest.mark.parametrize("namespace", [None, pytest.param(_UNREADABLE, id="unreadable")])
    def test_missing_class_namespace_reports_omission(self, namespace: object) -> None:
        """Report a missing owner dictionary without treating it as a collection.

        A nested class appears in the static member listing, but the scanner cannot verify the owning binding.
        The audit must record the gap instead of silently ignoring the candidate or aborting the scan.
        """

        class Catalog:
            class Product:
                pass

        with (
            patch("deprecate.audit._scan._own_namespace", return_value=namespace),
            _collect_skipped_modules() as skipped,
        ):
            names = _nested_class_names(Catalog, [("Product", Catalog.Product)], _PKG, ())

        assert names == {}
        assert list(skipped) == [f"{_PKG}.Catalog"]
        assert "namespace" in skipped[f"{_PKG}.Catalog"]

    def test_rebound_nested_class_uses_declared_name_once(self) -> None:
        """Find a private base's nested API under its public subclass.

        A catalog republishes a product class under two names. It also references a supplier with a deprecated
        method, but the supplier belongs to a different owner and must stay outside the catalog's rows.
        """

        class _Base:
            class Product:
                old = col.decorated_sum

        class Supplier:
            old = col.decorated_sum

        class Catalog(_Base):
            Alias = _Base.Product
            Product = _Base.Product
            partner = Supplier

        module = types.ModuleType(__name__)
        vars(module)["Catalog"] = Catalog
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert ([row.function for row in rows], skipped) == (["Catalog.Product.old"], {})


class TestCollectSkippedModules:
    """_collect_skipped_modules records the parts of a recursive scan left unaudited, bypassing :mod:`warnings`."""

    @pytest.fixture
    def make_package(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str, dict[str, str]], None]:
        """Return a factory writing an importable package from ``{submodule name: source}`` and making it importable.

        Each test passes its own package name, so a module cached in ``sys.modules`` by one test never leaks into
        another; ``monkeypatch.syspath_prepend`` drops the import caches that would hide the new directory.
        """

        def _make(name: str, modules: dict[str, str]) -> None:
            pkg = tmp_path / name
            pkg.mkdir()
            (pkg / "__init__.py").write_text("")
            for module, source in modules.items():
                (pkg / f"{module}.py").write_text(source)
            monkeypatch.syspath_prepend(str(tmp_path))

        return _make

    def test_inner_schedule_without_copied_metadata(self) -> None:
        """Carry an inner schedule across a decorator that preserves only the wrapped link.

        A tracing decorator can omit the function dictionary when applying functools.wraps. The public wrapper
        still has a later deadline, so the row must keep the earlier schedule for the gates to check, with no gap.
        """
        inner = col.depr_target_mode_whole_executes_original_body

        @deprecated(target=TargetMode.NOTIFY, deprecated_in="3.0", remove_in="4.0")
        @wraps(inner, updated=())
        def traced(x: int) -> int:
            return inner(x)

        module = types.ModuleType(col.__name__)
        vars(module)["traced"] = traced
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert [(row.function, row.deprecated_info.remove_in, _schedules(row)) for row in rows] == [
            ("traced", "4.0", [("1.2", "2.0")])
        ]
        assert skipped == {}

    @pytest.mark.parametrize("readable", [True, False])
    def test_wrapped_metadata_avoids_application_hooks(self, readable: bool) -> None:
        """Read stored schedules and report inaccessible ones without starting application code.

        A tracing wrapper points to a lazy object whose attribute hook exits before configuration loads. A stored
        schedule remains available unless the object also hides its dictionary behind a property.
        """
        reads: list[str] = []

        class Lazy:
            def __getattribute__(self, name: str) -> object:
                reads.append(name)
                raise SystemExit(name)

        class Hidden(Lazy):
            @property  # type: ignore[misc]
            def __dict__(self) -> dict[str, Any]:  # type: ignore[override]
                reads.append("__dict__")
                raise AttributeError("__dict__")

        inner = DeprecationConfig(remove_in="2.0")
        source = Lazy() if readable else Hidden()
        object.__setattr__(source, "__deprecation_config__", inner)
        wrapper = types.SimpleNamespace(__wrapped__=source)
        with _collect_skipped_modules() as skipped:
            layers = _inner_schedules(wrapper, DeprecationConfig(), "pkg.trace")

        assert reads == []
        assert layers == ((inner,) if readable else ())
        assert skipped == ({} if readable else {"pkg.trace": "inner deprecation not audited"})

    @pytest.mark.parametrize("with_dictionary", [False, True])
    def test_slots_hold_inner_schedules(self, with_dictionary: bool) -> None:
        """Keep the deadlines that a tracing wrapper without an instance dictionary passes on.

        A memory-saving tracer declares its wrapped link and the copied schedule as slots. A later outer deadline
        must not hide the earlier ones, also when a subclass of the tracer adds a dictionary that lacks both.
        """

        class Tracer:
            __slots__ = ("__deprecation_config__", "__wrapped__")
            __deprecation_config__: DeprecationConfig
            __wrapped__: Any

        class Extended(Tracer):
            """Gain an instance dictionary while both values stay in the inherited slots."""

        own = DeprecationConfig(remove_in="3.0")
        inner = col.depr_target_mode_whole_executes_original_body
        tracer, unset = (Extended(), Extended()) if with_dictionary else (Tracer(), Tracer())
        tracer.__deprecation_config__, tracer.__wrapped__ = own, inner
        with _collect_skipped_modules() as skipped:
            layers = [_inner_schedules(obj, DeprecationConfig(), "pkg.trace") for obj in (tracer, unset)]

        assert layers == [(own, vars(inner)["__deprecation_config__"]), ()]
        assert skipped == {}

    @pytest.mark.parametrize("hook", [property, cached_property])
    def test_computed_wrapped_link_is_a_gap(self, hook: Callable[[Callable[..., Any]], Any]) -> None:
        """Report a wrapper whose link to the traced function exists only as application code.

        A lazy tracer computes ``__wrapped__`` on access. Discovery must not run that code, so it cannot see the
        deadlines below and says so, while a schedule the tracer stores itself is still checked.
        """
        reads: list[object] = []

        class Tracer:
            __wrapped__ = hook(reads.append)

        tracer = Tracer()
        own = vars(tracer)["__deprecation_config__"] = DeprecationConfig(remove_in="3.0")
        with _collect_skipped_modules() as skipped:
            layers = _inner_schedules(tracer, DeprecationConfig(), "pkg.trace")

        assert (layers, reads) == ((own,), [])
        assert skipped == {"pkg.trace": "inner deprecation not audited"}

    def test_computed_schedule_is_a_gap_and_keeps_wrapped_link(self) -> None:
        """Report a schedule that only application code knows and still follow the link below it.

        A tracer builds its own schedule in a property and compares by value through a remote client. Discovery runs
        neither of them, reports the hidden schedule and still checks the deadline of the function underneath.
        """
        reads: list[object] = []

        class Tracer:
            __slots__ = ("__wrapped__",)
            __wrapped__: Any
            __deprecation_config__ = property(reads.append)
            __hash__ = None  # type: ignore[assignment]

            def __eq__(self, other: object) -> bool:
                reads.append(other)
                return True

        inner = col.depr_target_mode_whole_executes_original_body
        outer, tracer = Tracer(), Tracer()
        outer.__wrapped__, tracer.__wrapped__ = tracer, inner
        with _collect_skipped_modules() as skipped:
            layers = _inner_schedules(outer, DeprecationConfig(), "pkg.trace")

        assert (layers, reads) == ((vars(inner)["__deprecation_config__"],), [])
        assert skipped == {"pkg.trace": "inner deprecation not audited"}

    def test_slot_wins_over_stale_dictionary_entry(self) -> None:
        """Read the deadline that callers of a tracer see, not a leftover copy in its dictionary.

        ``functools.update_wrapper`` copies the traced function's schedule into the dictionary of a tracer that keeps
        its own schedule in an inherited slot. Attribute access returns the slot, so the audit checks that one.
        """

        class Tracer:
            __slots__ = ("__deprecation_config__",)
            __deprecation_config__: DeprecationConfig

        class Extended(Tracer):
            """Gain an instance dictionary beside the inherited slot."""

        current = DeprecationConfig(remove_in="1.0")
        tracer = Extended()
        tracer.__deprecation_config__ = current
        vars(tracer)["__deprecation_config__"] = DeprecationConfig(remove_in="9.0")
        with _collect_skipped_modules() as skipped:
            layers = _inner_schedules(tracer, DeprecationConfig(), "pkg.trace")

        assert (layers, skipped) == ((current,), {})

    @pytest.mark.parametrize(
        ("name", "stale"),
        [
            pytest.param("__wrapped__", col.depr_target_mode_whole_executes_original_body, id="link"),
            pytest.param("__deprecation_config__", DeprecationConfig(remove_in="2.0"), id="schedule"),
        ],
    )
    @pytest.mark.parametrize("assigned", [pytest.param(False, id="unset"), pytest.param(True, id="none")])
    def test_empty_inherited_slot_masks_stale_dictionary_entry(self, name: str, stale: object, assigned: bool) -> None:
        """Ignore obsolete deadlines hidden by an inherited slot.

        A tracer copies a function's dictionary but keeps its active link and schedule in slots. A fresh tracer
        and one that explicitly cleared a slot must both ignore the copied value.
        """

        class Tracer:
            __slots__ = ("__wrapped__", "__deprecation_config__")

        class Extended(Tracer):
            """Keep the copied dictionary alongside the inherited slots."""

        tracer = Extended()
        vars(tracer)[name] = stale
        if assigned:
            setattr(tracer, name, None)
        with _collect_skipped_modules() as skipped:
            layers = _inner_schedules(tracer, DeprecationConfig(), "pkg.trace")

        assert (layers, skipped) == ((), {})

    def test_deletable_link_masks_stale_dictionary_entry(self) -> None:
        """Report a computed link even when only deletion is supported.

        A tracer lets callers clear its link but computes it on every read. A stale copy in the dictionary
        cannot reveal the active link and discovery must leave the getter alone.
        """

        class Link:
            def __get__(self, instance: object, owner: type) -> object:
                raise AssertionError("audit ran the link getter")

            def __delete__(self, instance: object) -> None:
                vars(instance).pop("__wrapped__", None)

        class Tracer:
            __wrapped__ = Link()

        tracer = Tracer()
        vars(tracer)["__wrapped__"] = col.depr_target_mode_whole_executes_original_body
        with _collect_skipped_modules() as skipped:
            layers = _inner_schedules(tracer, DeprecationConfig(), "pkg.trace")

        assert (layers, skipped) == ((), {"pkg.trace": "inner deprecation not audited"})

    def test_cached_empty_values_are_no_gap(self) -> None:
        """Accept that a lazy tracer already found no schedule and no link.

        The tracer computes both values once and caches ``None``. Nothing is hidden any more, so the audit reports no
        gap and still reads the schedule stored under the key used before v0.13.
        """

        class Tracer:
            __deprecation_config__ = cached_property(lambda self: None)
            __wrapped__ = cached_property(lambda self: None)

        tracer, legacy = Tracer(), DeprecationConfig(remove_in="2.0")
        vars(tracer).update(__deprecation_config__=None, __wrapped__=None, __deprecated__=legacy)
        with _collect_skipped_modules() as skipped:
            layers = _inner_schedules(tracer, DeprecationConfig(), "pkg.trace")

        assert (layers, skipped) == ((legacy,), {})

    @pytest.mark.parametrize("namespace", [None, pytest.param(property(vars), id="property")])
    def test_hidden_dictionary_is_a_gap_and_keeps_slot_link(self, namespace: object) -> None:
        """Follow a slot even when the class hides the instance dictionary that may hold a schedule.

        A tracer blocks access to its dictionary but declares the link to the traced function as a slot. The audit
        cannot rule out a schedule in the dictionary and says so, and still checks the deadline below the link.
        """
        tracer_type = type("Tracer", (), {"__slots__": ("__wrapped__",), "__dict__": namespace})
        inner = col.depr_target_mode_whole_executes_original_body
        tracer = tracer_type()
        tracer.__wrapped__ = inner
        with _collect_skipped_modules() as skipped:
            layers = _inner_schedules(tracer, DeprecationConfig(), "pkg.trace")

        assert layers == (vars(inner)["__deprecation_config__"],)
        assert skipped == {"pkg.trace": "inner deprecation not audited"}

    @pytest.mark.parametrize(
        "wrapped",
        [
            pytest.param(col.depr_target_mode_whole_executes_original_body, id="function"),
            pytest.param(lru_cache(targets_module.base_sum_kwargs), id="lru-cache"),
            pytest.param(str.upper, id="method-descriptor"),
            pytest.param(classmethod(callable), id="classmethod"),
            pytest.param(staticmethod(callable), id="staticmethod"),
            pytest.param(partialmethod(callable), id="partialmethod"),
            pytest.param(singledispatchmethod(callable), id="singledispatchmethod"),
        ],
    )
    def test_class_level_wrapped_link_is_no_gap(self, wrapped: Any) -> None:  # noqa: ANN401
        """Leave an instance alone when only its class records what it was made from.

        ``functools.wraps`` on a class stores the wrapped callable as a class attribute. The instance itself wraps
        nothing, so no deadline is hidden and a strict audit stays green.
        """

        @wraps(wrapped, updated=())
        class Tracer:
            pass

        with _collect_skipped_modules() as skipped:
            layers = _inner_schedules(Tracer(), DeprecationConfig(), "pkg.trace")

        assert (layers, skipped) == ((), {})

    def test_stored_dictionary_lookup_stays_inert(self) -> None:
        """Read a wrapped object's stored metadata without invoking its dictionary hooks.

        A framework installs a dictionary subclass to track reads of application state. Discovery must leave
        that tracking untouched even when a schedule is present.
        """
        reads: list[str] = []

        class Tracked(dict[str, Any]):
            def __getattribute__(self, name: str) -> Any:  # noqa: ANN401
                reads.append(name)
                return super().__getattribute__(name)

        class Client:
            pass

        inner = DeprecationConfig(remove_in="2.0")
        source = Client()
        source.__dict__ = Tracked(__deprecation_config__=inner)
        wrapper = types.SimpleNamespace(__wrapped__=source)
        assert _inner_schedules(wrapper, DeprecationConfig(), "pkg.trace") == (inner,)
        assert reads == []

    def test_bound_method_keeps_legacy_schedule_and_wrapped_link(self) -> None:
        """Keep both deadlines when a decorator wraps an older bound method.

        An integration built before v0.13 stores its schedule on the method function under the old key. The method
        also wraps a newer function with its own deadline.
        """

        class Client:
            def fetch(self) -> None:
                """Stand in for an older decorated method."""

        legacy = DeprecationConfig(remove_in="3.0")
        inner = col.depr_target_mode_whole_executes_original_body
        vars(Client.fetch).update(__deprecated__=legacy, __wrapped__=inner)
        wrapper = types.SimpleNamespace(__wrapped__=Client().fetch)
        with _collect_skipped_modules() as skipped:
            layers = _inner_schedules(wrapper, DeprecationConfig(), "pkg.fetch")

        assert layers == (legacy, vars(inner)["__deprecation_config__"])
        assert skipped == {}

    @pytest.mark.parametrize(
        ("mode", "expected", "reason"),
        [
            pytest.param("single", ["Catalog", "Catalog.buy", "Catalog.sell"], "", id="single-in-place"),
            pytest.param("stack", ["Catalog", "Catalog.buy", "Catalog.sell"], "", id="stacked-in-place"),
            pytest.param("inner", ["Catalog", "Catalog.buy"], "", id="inner-fallback"),
            pytest.param("outer", ["Catalog", "Catalog.sell"], "", id="outer-fallback"),
            pytest.param("disjoint", ["Catalog"], "", id="disjoint-fallbacks"),
            pytest.param(
                "dynamic", ["Catalog"], "a dynamic skip_if may expose additional source members", id="dynamic-skip"
            ),
            pytest.param("dynamic-inside", ["Catalog"], "", id="dynamic-skip-behind-replacement"),
            pytest.param("dynamic-outside", ["Catalog"], "", id="dynamic-skip-before-replacement"),
        ],
    )
    def test_proxy_members_require_access_through_every_layer(
        self, mode: str, expected: list[str], reason: str
    ) -> None:
        """List only methods reachable through every proxy under the first public binding.

        A catalog migrates in stages. Each replacement can leave a different subset of retired methods available
        through warn-only keys. A runtime condition must stay unevaluated and leave a visible audit gap, unless another
        layer replaces the catalog for good and the condition can expose nothing.
        """

        class Legacy:
            buy = col.decorated_sum
            sell = col.decorated_sum

        class Buyer:
            sell = None

        class Seller:
            buy = None

        condition = MagicMock(return_value=False)
        inner = deprecated_class(
            target=Buyer if mode in {"inner", "disjoint"} or mode.startswith("dynamic") else None,
            attrs_mapping={"buy": None} if mode in {"inner", "disjoint"} else None,
            skip_if=condition if mode in {"dynamic", "dynamic-inside"} else False,
            deprecated_in="1.1",
            remove_in="2.1",
        )(Legacy)
        outer = deprecated_class(
            target=Seller if mode in {"outer", "disjoint", "dynamic-inside", "dynamic-outside"} else None,
            attrs_mapping={"sell": None} if mode in {"outer", "disjoint"} else None,
            skip_if=condition if mode == "dynamic-outside" else False,
            deprecated_in="2.1",
            remove_in="3.1",
        )
        proxy = inner if mode == "single" else outer(inner)
        module = types.ModuleType(__name__)
        vars(module).update(Catalog=proxy, Other=proxy)
        condition.reset_mock()
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        condition.assert_not_called()
        assert [row.function for row in rows] == expected
        assert skipped == ({f"{__name__}.Catalog": reason} if reason else {})

    def test_nested_proxy_members_stop_after_one_level(self) -> None:
        """Read a deprecated nested class without asking its metaclass for members.

        A catalog still exposes a retired product lookup. A deeper class belongs outside the one-level scan,
        and discovering the lookup must leave the application's directory hook untouched.
        """
        reads: list[str] = []

        class Meta(type):
            def __dir__(cls) -> list[str]:
                reads.append("dir")
                return []

        class Catalog:
            @deprecated_class(deprecated_in="1.2", remove_in="3.2")
            class Product(metaclass=Meta):
                lookup = staticmethod(col.decorated_sum)

                class Details:
                    hidden = col.decorated_sum

        module = types.ModuleType(__name__)
        vars(module)["Catalog"] = Catalog
        reads.clear()
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert [(row.function, row.deprecated_info.remove_in) for row in rows] == [
            ("Catalog.Product", "3.2"),
            ("Catalog.Product.lookup", "0.5"),
        ]
        assert (reads, skipped) == ([], {})

    @pytest.mark.parametrize(
        ("binding", "expected"),
        [
            pytest.param("proxy", ["Product", "Product.lookup"], id="public-proxy"),
            pytest.param("source", ["Catalog.Product", "Product.lookup"], id="public-source"),
        ],
    )
    def test_nested_proxy_module_binding_owns_members(self, binding: str, expected: list[str]) -> None:
        """Report a nested proxy's members once under their public module binding.

        A library exports the product class independently of its catalog. The export can be the deprecated
        proxy itself or the original class kept for direct use.
        """

        class Catalog:
            @deprecated_class(deprecated_in="1.2", remove_in="3.2")
            class Product:
                lookup = col.decorated_sum

        module = types.ModuleType(__name__)
        product = vars(Catalog)["Product"]
        vars(module).update(Catalog=Catalog, Product=product if binding == "proxy" else product.wrapped)
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert ([row.function for row in rows], skipped) == (expected, {})

    @pytest.mark.parametrize("rename_first", [pytest.param(True, id="inner"), pytest.param(False, id="outer")])
    @pytest.mark.parametrize(
        ("mode", "members", "is_gap"),
        [
            pytest.param("active", [], True, id="active"),
            pytest.param("dynamic", [], True, id="dynamic"),
            pytest.param("disabled", ["Catalog.run"], False, id="disabled"),
        ],
    )
    def test_rename_beside_replacement_is_a_gap(
        self, rename_first: bool, mode: str, members: list[str], is_gap: bool
    ) -> None:
        """Report a gap when a stacked proxy renames attributes of a catalog that another layer replaced.

        The replacement still serves the retired ``run`` from the old catalog, and a second deprecation redirects
        attribute names. Which name reaches which method depends on the whole stack, so strict CI must fail instead of
        passing over the method or naming one that nobody can call. The condition must stay unevaluated.
        """

        class Legacy:
            run = staticmethod(col.decorated_sum)
            start = None

        class Replacement:
            start = None

        condition = MagicMock(return_value=False)
        replace = deprecated_class(target=Replacement, attrs_mapping={"run": None}, deprecated_in="1", remove_in="2.3")
        rename = deprecated_class(
            attrs_mapping={"run": "start"},
            skip_if=condition if mode == "dynamic" else mode == "disabled",
            deprecated_in="1.3",
            remove_in="3.3",
        )
        module = types.ModuleType(__name__)
        vars(module)["Catalog"] = replace(rename(Legacy)) if rename_first else rename(replace(Legacy))
        condition.reset_mock()
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        condition.assert_not_called()
        assert [row.function for row in rows] == ["Catalog", *members]
        reason = "a stacked proxy renames attributes of a replaced source"
        assert skipped == ({f"{__name__}.Catalog": reason} if is_gap else {})

    def test_own_attribute_of_the_proxy_hides_the_source_member(self) -> None:
        """Leave out a source method that the proxy's own attribute of the same name hides.

        A decorator library has a retired method called ``wrapped``, and its replacement serves no such name. The proxy
        answers ``wrapped`` with the original class, so no caller reaches the method and CI must not ask to remove it.
        """

        class Legacy:
            wrapped = run = staticmethod(col.decorated_sum)

        class Replacement:
            pass

        proxy = deprecated_class(
            target=Replacement, attrs_mapping={"wrapped": None, "run": None}, deprecated_in="1.3", remove_in="2.3"
        )(Legacy)
        module = types.ModuleType(__name__)
        vars(module)["Catalog"] = proxy
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert vars(module)["Catalog"].wrapped is Legacy
        assert ([row.function for row in rows], skipped) == (["Catalog", "Catalog.run"], {})

    def test_dynamic_condition_without_hidden_member_is_no_gap(self) -> None:
        """Pass strict mode when both outcomes of a condition expose the same deprecated methods.

        A feature flag switches between a catalog and its replacement, which still serves the only retired method. The
        report already lists that method, so the unread flag leaves nothing unaudited.
        """

        class Legacy:
            run = staticmethod(col.decorated_sum)

            def start(self) -> None:
                """Stand in for a current method."""

        class Replacement:
            pass

        condition = MagicMock(return_value=False)
        proxy = deprecated_class(
            target=Replacement, attrs_mapping={"run": None}, skip_if=condition, deprecated_in="1.3", remove_in="2.3"
        )(Legacy)
        module = types.ModuleType(__name__)
        vars(module)["Catalog"] = proxy
        condition.reset_mock()
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        condition.assert_not_called()
        assert ([row.function for row in rows], skipped) == (["Catalog", "Catalog.run"], {})

    @pytest.mark.parametrize("skip", [pytest.param(False, id="in-place"), pytest.param(True, id="skipped-replacement")])
    def test_source_member_named_like_proxy_attribute_stays_reported(self, skip: bool) -> None:
        """Report a retired method that instances still reach although the proxy owns its name.

        A catalog keeps a retired ``wrapped`` method. On the proxy, ``Catalog.wrapped`` answers the original class, but
        ``Catalog()`` still builds the original class, whose instances reach the retired method, so CI keeps asking to
        remove it.
        """

        class Legacy:
            wrapped = staticmethod(col.decorated_sum)

        # Both routes build the original class: in place, or with a replacement the condition skips.
        proxy = deprecated_class(
            target=object if skip else None, skip_if=skip, deprecated_in="1.1", remove_in="3.1", stream=None
        )(Legacy)
        module = types.ModuleType(__name__)
        vars(module)["Catalog"] = proxy
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert (proxy.wrapped, proxy().wrapped) == (Legacy, col.decorated_sum)
        assert ([row.function for row in rows], skipped) == (["Catalog", "Catalog.wrapped"], {})

    @pytest.mark.parametrize("nested", [False, True])
    def test_failing_metaclass_hook_is_a_gap(self, nested: bool) -> None:
        """Report a class whose metaclass refuses the static member lookup and keep auditing the rest.

        A lazily configured registry raises its own error type when its namespace is read. One such class must not end
        the audit of the package around it.
        """

        class Meta(type):
            def __getattribute__(cls, name: str) -> Any:  # noqa: ANN401
                if name == "__dict__":
                    raise ValueError("registry is not configured")
                return super().__getattribute__(name)

        class Registry(metaclass=Meta):
            __qualname__ = "Catalog.Registry" if nested else "Registry"

        class Catalog:
            Registry: Any
            run = staticmethod(col.decorated_sum)

        Catalog.__qualname__ = "Catalog"
        module = types.ModuleType(__name__)
        vars(module)["Catalog"] = Catalog
        if nested:
            Catalog.Registry = Registry
        else:
            vars(module)["Registry"] = Registry
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert [row.function for row in rows] == ["Catalog.run"]
        subject = f"{__name__}.Catalog.Registry" if nested else f"{__name__}.Registry"
        assert skipped == {subject: "cannot inspect class members: ValueError('registry is not configured')"}

    def test_failing_replacement_hook_is_a_gap(self) -> None:
        """Report a proxy whose replacement refuses the static lookup and keep auditing the rest.

        The replacement registry goes offline after the deprecation was declared and raises its own error type when its
        namespace is read. The other deprecations of the package must still be listed.
        """
        online = [True]

        class Meta(type):
            def __getattribute__(cls, name: str) -> Any:  # noqa: ANN401
                if name == "__dict__" and not online[0]:
                    raise ValueError("offline")
                return super().__getattribute__(name)

        class Legacy:
            run = staticmethod(col.decorated_sum)

        class Replacement(metaclass=Meta):
            pass

        class Other:
            run = staticmethod(col.decorated_sum)

        proxy = deprecated_class(target=Replacement, attrs_mapping={"run": None}, deprecated_in="1.3", remove_in="2.3")(
            Legacy
        )
        online[0] = False
        module = types.ModuleType(__name__)
        vars(module).update(Catalog=proxy, Other=Other)
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert [row.function for row in rows] == ["Catalog", "Other.run"]
        assert skipped == {f"{__name__}.Catalog": "cannot inspect replacement members: ValueError('offline')"}

    def test_proxy_cycle_reports_unreachable_source(self) -> None:
        """Stop at a repeated proxy and record the missing source.

        A damaged proxy chain points back to its public alias. No class can be reached, so an audit cannot
        establish which members have been deprecated.
        """
        proxy = _DeprecatedProxy(object, _ProxySpec(name="Catalog", deprecated_in="2.2", remove_in="3.2"))
        proxy._cfg.obj = proxy
        module = types.ModuleType(__name__)
        vars(module)["Catalog"] = proxy
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert rows == []
        assert skipped == {f"{__name__}.Catalog": "cannot resolve proxy source"}

    def test_inner_schedule_of_stacked_class_proxy(self) -> None:
        """Carry the inner schedule of a class deprecated in place twice.

        A maintainer deprecates a class for an early removal and later stacks a second in-place deprecation with a
        later deadline. Calling the public class still reaches the inner layer, so the row must keep the earlier
        schedule for the expiry gate, with no gap.
        """

        class Legacy:
            """Stand in for a class deprecated in place twice."""

        inner = deprecated_class(deprecated_in="1.0", remove_in="2.0")(Legacy)
        module = types.ModuleType("stacked_class_mod")
        vars(module)["Legacy"] = deprecated_class(deprecated_in="1.0", remove_in="4.0")(inner)
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert [(row.function, row.deprecated_info.remove_in, _schedules(row)) for row in rows] == [
            ("Legacy", "4.0", [("1.0", "2.0")])
        ]
        assert skipped == {}

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            pytest.param("depr_pow_self_twice", [("0.4", "0.7")], id="two-layer-function"),
            pytest.param("depr_pow_skip_if_true_false", [("0.1", "0.2")], id="earlier-inner-deadline"),
            pytest.param("depr_target_mode_whole_executes_original_body", [], id="single-layer"),
        ],
    )
    def test_inner_schedules_of_collection_wrappers(self, name: str, expected: list[tuple[str, str]]) -> None:
        """List each distinct inner schedule of a stacked collection wrapper, outermost first.

        A library stacks a second ``@deprecated`` over a function that already had one, each with its own deadline.
        The scan keeps both schedules on the one public row, so the gates can check the inner deadline too.
        """
        with _collect_skipped_modules() as skipped:
            rows = {row.function: row for row in find_deprecation_wrappers(col, recursive=False)}

        assert (_schedules(rows[name]), skipped) == (expected, {})

    def test_inner_schedules_follow_every_layer(self) -> None:
        """Collect all inner layers of a three-deep stack and skip a decorator that only copies the outer metadata.

        A cache decorator over a stacked deprecation copies the outer configuration onto its own wrapper. That copy is
        no schedule of its own, while each deeper ``@deprecated`` layer still warns callers and keeps its deadline.
        """

        @lru_cache
        @deprecated(TargetMode.ARGS_REMAP, args_mapping={"first": "second"}, deprecated_in="3.0", remove_in="4.0")
        @deprecated(TargetMode.ARGS_REMAP, args_mapping={"second": "third"}, deprecated_in="2.0", remove_in="3.0")
        @deprecated(target=TargetMode.NOTIFY, deprecated_in="1.0", remove_in="2.0")
        def layered(first: Any = None, second: Any = None, third: Any = None) -> None:  # noqa: ANN401
            """Stand in for a function deprecated three times."""

        module = types.ModuleType("layered_mod")
        vars(module)["layered"] = layered
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert [(row.deprecated_info.remove_in, _schedules(row)) for row in rows] == [
            ("4.0", [("2.0", "3.0"), ("1.0", "2.0")])
        ]
        assert skipped == {}

    @pytest.mark.parametrize("cycle_length", [1, 2])
    def test_inner_schedules_stop_at_wrapped_cycle(self, cycle_length: int) -> None:
        """End the walk over ``__wrapped__`` links that loop back, reporting each schedule once.

        A hand-written decorator can set ``__wrapped__`` to the function itself, or two wrappers can point at each
        other. The scan must still finish and list only the schedules it actually met.
        """

        @deprecated(target=TargetMode.NOTIFY, deprecated_in="3.0", remove_in="4.0")
        def looped() -> None:
            """Stand in for a wrapper whose wrapped link loops back."""

        @deprecated(target=TargetMode.NOTIFY, deprecated_in="1.0", remove_in="2.0")
        def partner() -> None:
            """Stand in for the other end of a two-wrapper loop."""

        # the undecorated functions the wrappers link to, rewired so the links loop
        inner = vars(looped)["__wrapped__"]
        if cycle_length == 1:
            vars(inner)["__wrapped__"] = inner
        else:
            vars(inner)["__wrapped__"] = partner
            vars(vars(partner)["__wrapped__"])["__wrapped__"] = inner
        module = types.ModuleType("looped_mod")
        vars(module)["looped"] = looped
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert [_schedules(row) for row in rows] == [[] if cycle_length == 1 else [("1.0", "2.0")]]
        assert skipped == {}

    def test_inner_schedule_check_never_runs_source_hook(self) -> None:
        """Look for an inner schedule behind an instance proxy without touching the wrapped object's lookup hook.

        A legacy settings object loads its values lazily on the first unknown attribute read. Auditing the proxy
        that deprecates it must not trigger that load just to learn that the object carries no schedule of its own.
        """
        reads: list[str] = []

        class LazySettings:
            """Record every dynamic attribute read, as a lazily loading settings object would load on it."""

            def __getattr__(self, name: str) -> Any:  # noqa: ANN401
                """Record the read and report the attribute as missing."""
                reads.append(name)
                raise AttributeError(name)

        module = types.ModuleType("lazy_settings_mod")
        vars(module)["settings"] = deprecated_instance(
            obj=LazySettings(), name="settings", deprecated_in="1.0", remove_in="2.0"
        )
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert ([row.function for row in rows], skipped, reads) == (["settings"], {}, [])

    def test_inner_schedule_check_never_runs_namespace_hook(self) -> None:
        """Record an inspection gap instead of running a ``__dict__`` property of the deprecated object.

        A legacy state object computes its ``__dict__`` through a property that fails until the application loads it.
        Auditing the instance proxy that deprecates it must neither run that property nor abort the scan: the row
        stays, and the inner schedule it could not read is reported as a gap.
        """
        reads: list[str] = []

        class GuardedState:
            """Stand in for an object whose namespace a failing property computes."""

            @property  # type: ignore[misc]
            def __dict__(self) -> dict[str, Any]:  # type: ignore[override]
                """Record the read and fail, as the unloaded application object would."""
                reads.append("__dict__")
                raise AttributeError("__dict__")

        module = types.ModuleType("guarded_state_mod")
        vars(module)["state"] = deprecated_instance(
            obj=GuardedState(), name="state", deprecated_in="1.0", remove_in="2.0"
        )
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert ([row.function for row in rows], reads) == (["state"], [])
        assert skipped == {"guarded_state_mod.state": "inner deprecation not audited"}

    @pytest.mark.parametrize("include_pep702", [False, True])
    def test_namespace_properties_stay_inert(self, include_pep702: bool) -> None:
        """Read a nested class through the stored namespaces without invoking application properties.

        A lazy module exposes a class that inherits a nested API. Its owner and module both intercept dictionary
        access before initialization, but the retired method is already stored and must be audited.
        """
        reads: list[str] = []

        def _unavailable(owner: object) -> dict[str, Any]:
            reads.append(type(owner).__name__)
            raise ValueError("not initialized")

        class LazyModule(types.ModuleType):
            Catalog: type
            __dict__ = property(_unavailable)

        class LazyMeta(type):
            __dict__ = property(_unavailable)  # type: ignore[misc]
            __mro__ = property(_unavailable)

        class Base(metaclass=LazyMeta):
            class Product:
                old = col.decorated_sum

        class Catalog(Base):
            pass

        module = LazyModule(__name__)
        module.Catalog = Catalog
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module=module, recursive=False, include_pep702=include_pep702)

        assert ([row.function for row in rows], reads, skipped) == (["Catalog.Product.old"], [], {})

    def test_metaclass_member_is_found_without_listing_hook(self) -> None:
        """Keep a retired helper that a metaclass offers on each of its classes.

        A registry metaclass lists its own helpers next to the class members. Discovery does not run that listing,
        so it reads the stored helpers of the metaclass, and the class's own binding wins for a shared name.
        """
        listings: list[str] = []

        class Registry(type):
            lookup = staticmethod(col.decorated_sum)
            shared = staticmethod(col.decorated_sum)

            def __dir__(cls) -> list[str]:
                listings.append(cls.__name__)
                return ["lookup", "shared"]

        class Catalog(metaclass=Registry):
            shared = None

        module = types.ModuleType(__name__)
        vars(module)["Catalog"] = Catalog
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert ([row.function for row in rows], listings, skipped) == (["Catalog.lookup"], [], {})

    @pytest.mark.parametrize("holder", ["class", "metaclass", "module"])
    def test_dead_weak_reference_does_not_stop_scan(self, holder: str) -> None:
        """Audit a catalog although a session it once pointed to is gone.

        A registry keeps a weak proxy of the active session. After the session ends, every look at the proxy raises
        ``ReferenceError``. The proxy can hide no deprecation, so the retired method beside it is still reported.
        """

        class Registry(type):
            def __dir__(cls) -> list[str]:
                return []

        class Catalog(metaclass=Registry):
            old = col.decorated_sum

        module = types.ModuleType(__name__)
        session = {"user"}
        setattr({"class": Catalog, "metaclass": Registry, "module": module}[holder], "active", weakref.proxy(session))
        del session
        gc.collect()
        vars(module)["Catalog"] = Catalog
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert ([row.function for row in rows], skipped) == (["Catalog.old"], {})

    @pytest.mark.parametrize("holder", ["module", "unserved-member"])
    def test_lazy_object_behind_unread_weak_proxy_stays_asleep(self, holder: str) -> None:
        """Audit a catalog that keeps a weak proxy of an optional backend it never loaded.

        The backend loads itself on its first attribute lookup, which fails on this machine. The scan reads neither a
        private module name nor a member the replacement took over, so it must not wake the backend there. The retired
        method beside it is still reported, without a gap.
        """

        class Backend:
            def __getattribute__(self, name: str) -> Any:  # noqa: ANN401
                raise ImportError(name)

        class Replacement:
            pass

        class Catalog:
            run = col.decorated_sum

        backend = Backend()
        module = types.ModuleType(__name__)
        if holder == "module":
            vars(module).update(_backend=weakref.proxy(backend), Catalog=Catalog)
        else:
            type.__setattr__(Catalog, "backend", weakref.proxy(backend))
            vars(module)["Catalog"] = deprecated_class(
                target=Replacement, attrs_mapping={"run": None}, deprecated_in="1", remove_in="2.3"
            )(Catalog)
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert ("Catalog.run" in [row.function for row in rows], skipped) == (True, {})

    @pytest.mark.parametrize("holder", ["class", "module"])
    def test_weak_proxy_is_not_read_before_earlier_names(self, holder: str) -> None:
        """Audit a catalog whose weakly held plugin loads only after its configuration.

        Both objects load themselves on their first attribute lookup, and the plugin needs the driver that the
        configuration registers. The scan reads names in order, so it must not read the plugin ahead of its turn to
        learn whether the weak proxy is still alive.
        """
        registry: dict[str, str] = {}

        class Config:
            def __getattribute__(self, name: str) -> Any:  # noqa: ANN401
                registry["driver"] = "sqlite"
                return object.__getattribute__(self, name)

        class Plugin:
            def __getattribute__(self, name: str) -> Any:  # noqa: ANN401
                if "driver" not in registry:
                    raise ImportError("driver")
                return object.__getattribute__(self, name)

        class Catalog:
            run = col.decorated_sum

        plugin = Plugin()
        module = types.ModuleType(__name__)
        vars(module)["Catalog"] = Catalog
        for name, value in (("config", Config()), ("plugin", weakref.proxy(plugin))):
            setattr({"class": Catalog, "module": module}[holder], name, value)
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert ([row.function for row in rows], skipped) == (["Catalog.run"], {})

    def test_module_namespace_read_without_attribute_hook(self) -> None:
        """Scan a module whose attribute hook refuses its namespace dictionary.

        A lazily loading module subclass can raise when asked for ``__dict__`` through its own hook. Its bindings
        are already stored, so the scan must read them through the built-in module dictionary and report the wrapper
        instead of skipping the whole module.
        """
        module = _DictGuardedModule(name=col.__name__, bindings={"decorated_sum": col.decorated_sum})
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module=module, recursive=False)

        assert ([row.function for row in rows], skipped, module.namespace_reads) == (["decorated_sum"], {}, [])

    @pytest.mark.parametrize(
        ("operation", "blocked"),
        [
            pytest.param("iterdir", "extra", id="path-listing"),
            pytest.param("stat", "extra", id="path-stat"),
            pytest.param("stat", "denied", id="child-stat"),
            pytest.param("stat", "plugins/access", id="entry-stat"),
            pytest.param("iterdir", "denied", id="child-listing"),
            pytest.param("stat", "denied/api.py", id="module-stat"),
        ],
    )
    def test_unreadable_path_preserves_sibling_gaps_and_regular_modules(
        self, probe_package: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, operation: str, blocked: str
    ) -> None:
        """Report a filesystem error and keep auditing readable directories and regular modules.

        A plugin distribution extends a package path. One location or child refuses inspection, but a separate
        namespace child still needs a gap and a regular module still exports an expired function. The check uses
        ``stat``, because the ``pathlib`` predicates hide an access error since Python 3.14.
        """
        package = probe_package(
            {
                "__init__.py": "",
                "plugins/api.py": "",
                "plugins/access": "",
                "regular.py": f"from deprecate import deprecated\n@{_EXPIRED}\ndef old(): pass\n",
            }
        )
        extra = package.parent / "extra"
        extra.mkdir()
        module = importlib.import_module(_PKG)
        module.__path__.insert(0, str(extra))
        denied = package / "denied"
        denied.mkdir()
        (denied / "api.py" if blocked == "denied/api.py" else denied / "data.txt").touch()
        refused = package.parent / blocked if blocked.startswith("extra") else package / blocked
        monkeypatch.setattr(Path, operation, _refusing(getattr(Path, operation), refused))
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert [(row.module, row.function) for row in rows] == [(f"{_PKG}.regular", "old")]
        plugins_reason = skipped.pop(f"{_PKG}.plugins")
        assert plugins_reason == "namespace child has Python files but no __init__.py"
        ((subject, reason),) = skipped.items()
        detail = f"{subject}: {reason}"
        assert str(refused.parent if refused.suffix else refused) in detail
        assert "PermissionError" in detail

    @pytest.mark.parametrize("child", ["", "plugins"])
    def test_each_unreadable_package_path_reports_separate_omission(
        self, probe_package: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, child: str
    ) -> None:
        """Keep both paths when two plugin directories cannot be listed.

        A split package can span several unavailable drives. The first error must not hide a second directory
        that the maintainer also needs to restore.
        """
        package = probe_package({"__init__.py": ""})
        extra = package.parent / "extra"
        extra.mkdir()
        module = importlib.import_module(_PKG)
        module.__path__.append(str(extra))
        first = package / child
        second = extra / child
        first.mkdir(exist_ok=True)
        second.mkdir(exist_ok=True)
        monkeypatch.setattr(Path, "iterdir", _refusing(_refusing(Path.iterdir, first), second))
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module)

        details = [f"{name}: {reason}" for name, reason in skipped.items()]
        assert len(details) == 2
        assert str(first) in details[0]
        assert str(second) in details[1]

    def test_regular_child_on_other_path_entry_shadows_namespace_directory(
        self, tmp_path: Path, make_package: Callable[[str, dict[str, str]], None]
    ) -> None:
        """A regular module found anywhere on a split package path wins over a same-named namespace directory.

        A package extends its ``__path__`` with a second directory, as plugin layouts do. Import resolves a child to
        the regular module or package in any entry before it falls back to a namespace directory, so that
        directory's files are unreachable and must not raise a gap, while a genuine namespace child still does.
        """
        make_package("collskip_split_pkg", {})
        package = tmp_path / "collskip_split_pkg"
        extra = tmp_path / "split_portion" / "collskip_split_pkg"
        extra.mkdir(parents=True)
        (package / "__init__.py").write_text(f"__path__.append({str(extra)!r})\n", encoding="utf-8")
        # a namespace directory in the first entry, shadowed by a regular module in the second
        (package / "child").mkdir()
        (package / "child" / "api.py").touch()
        (extra / "child.py").write_text(
            "from deprecate import deprecated\n@deprecated(deprecated_in='1.0', remove_in='2.0')\ndef old(): pass\n",
            encoding="utf-8",
        )
        # a regular module in the first entry, shadowing a namespace directory in the second
        (package / "support.py").touch()
        (extra / "support").mkdir()
        (extra / "support" / "helper.py").touch()
        (package / "plugins").mkdir()
        (package / "plugins" / "api.py").touch()
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module="collskip_split_pkg", recursive=True)

        assert [(row.module, row.function) for row in rows] == [("collskip_split_pkg.child", "old")]
        assert skipped == {"collskip_split_pkg.plugins": "namespace child has Python files but no __init__.py"}

    @pytest.mark.parametrize(
        ("member", "setup", "outcome"),
        [
            pytest.param("plugins.py", "", "zip-module", id="source-module"),
            pytest.param(f"plugins{EXTENSION_SUFFIXES[0]}", "", "namespace", id="extension-zip-cannot-load"),
            pytest.param("plugins.py", "preloaded", "namespace", id="namespace-already-imported"),
            pytest.param("plugins.py", "path-object", "namespace", id="archive-as-path-object"),
            pytest.param("plugins.py", "refused", "gap", id="archive-refused-by-import"),
            pytest.param("plugins.py", "replaced", "gap", id="archive-replaced-after-caching"),
        ],
    )
    @patch.dict("sys.path_importer_cache")
    @patch.dict("zipimport._zip_directory_cache")
    def test_zip_module_shadows_namespace_directory(
        self, probe_package: Callable[..., Path], tmp_path: Path, member: str, setup: str, outcome: str
    ) -> None:
        """Audit whatever import returns for a name a zip archive also offers, and report a folder nothing reaches.

        A plugin distribution supplies ``plugins`` in a zip archive, beside a disk directory of that name without an
        initializer. Import picks a source module from the archive. It returns the disk namespace instead when it
        cannot load an extension module from the archive, when that namespace was imported earlier, or when the
        archive is a path object, and the scan then goes into that namespace. When import already refused the archive,
        or cached an importer before the archive changed, the scan never meets the name and reports the folder.
        """
        package = probe_package({"__init__.py": "", "plugins/api.py": "", "extras/api.py": ""})
        archive = tmp_path / "extensions.zip"
        if setup == "replaced":
            # a plugin host cached the importer of an older archive, which it then replaced in place
            with zipfile.ZipFile(archive, mode="w") as bundle:
                bundle.writestr("other.py", "")
            sys.path_importer_cache[str(archive)] = zipimport.zipimporter(str(archive))
        with zipfile.ZipFile(archive, mode="w") as bundle:
            bundle.writestr(member, f"from deprecate import deprecated\n@{_EXPIRED}\ndef old(): pass\n")
        module = importlib.import_module(package.name)
        if setup == "preloaded":
            importlib.import_module(f"{_PKG}.plugins")
        if setup == "refused":
            # import found no importer for the entry before the archive appeared, and keeps that answer
            sys.path_importer_cache[str(archive)] = None
        vars(module)["__path__"].append(archive if setup == "path-object" else str(archive))
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        gaps = {f"{_PKG}.extras": _NAMESPACE_CHILD}
        if outcome == "gap":
            gaps[f"{_PKG}.plugins"] = _NAMESPACE_CHILD
        assert ([(row.module, row.function) for row in rows], skipped) == (
            [(f"{_PKG}.plugins", "old")] if outcome == "zip-module" else [],
            gaps,
        )

    @patch.dict("sys.path_importer_cache")
    def test_package_listed_as_module_is_entered(self, probe_package: Callable[..., Path], tmp_path: Path) -> None:
        """Audit the package import returns, even when the walk first meets its name as a plain module.

        A plugin host puts a wheel holding a ``plugins`` module in front of the package path as a path object, which
        ``pkgutil`` reads but import skips. Import returns the disk package, so its retired helper is audited.
        """
        package = probe_package(
            {"__init__.py": "", "plugins/__init__.py": "", "plugins/api.py": f"{_DEP}@{_EXPIRED}\ndef old(): pass\n"}
        )
        archive = tmp_path / "extensions.zip"
        with zipfile.ZipFile(archive, mode="w") as bundle:
            bundle.writestr("plugins.py", "")
        module = importlib.import_module(package.name)
        vars(module)["__path__"].insert(0, archive)
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert ([(row.module, row.function) for row in rows], skipped) == ([(f"{_PKG}.plugins.api", "old")], {})

    def test_child_that_changes_package_path_keeps_namespace_gap(self, probe_package: Callable[..., Path]) -> None:
        """Report a namespace child although a sibling module replaces the package path while it is imported.

        A plugin loader module rewrites its package's search path when imported. The namespace folder it drops stays
        reachable through import's cache, so its unaudited modules are still reported.
        """
        package = probe_package(
            {"__init__.py": "", "plugins/api.py": "", "late.py": f"import {_PKG}\n{_PKG}.__path__ = []\n"}
        )
        module = importlib.import_module(package.name)
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module)

        assert skipped == {f"{_PKG}.plugins": _NAMESPACE_CHILD}

    def test_walk_stopped_below_keeps_namespace_gap(self, probe_package: Callable[..., Path]) -> None:
        """Report a namespace child although the walk stops in a sibling package with an unreadable search path.

        A plugin package exposes a search path that fails when read. The walk stops there, and the namespace folder
        beside it must still be named, not only the stopped walk.
        """
        broken = "class _Paths:\n    def __iter__(self):\n        raise OSError('denied')\n__path__ = _Paths()\n"
        package = probe_package({"__init__.py": "", "plugins/api.py": "", "child/__init__.py": broken})
        module = importlib.import_module(package.name)
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module)

        assert sorted(skipped) == [f"{_PKG}.*", f"{_PKG}.plugins"]

    def test_path_entry_added_during_walk_is_scanned(self, probe_package: Callable[..., Path], tmp_path: Path) -> None:
        """Audit a module that a plugin loader makes importable while the walk runs.

        Importing the loader appends a plugin folder to the package path. Import finds the retired helper there, so
        the scan must find it too.
        """
        plugins = tmp_path / "registered"
        plugins.mkdir()
        (plugins / "legacy.py").write_text(f"{_DEP}@{_EXPIRED}\ndef old(): pass\n", encoding="utf-8")
        loader = f"import {_PKG}\n{_PKG}.__path__.append({str(plugins)!r})\n"
        package = probe_package({"__init__.py": "", "loader.py": loader})
        module = importlib.import_module(package.name)
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert ([(row.module, row.function) for row in rows], skipped) == ([(f"{_PKG}.legacy", "old")], {})

    @pytest.mark.parametrize(
        "target", [pytest.param("parent", id="alias-of-parent"), pytest.param("sibling", id="alias-of-sibling")]
    )
    def test_module_alias_of_package_is_not_entered(self, probe_package: Callable[..., Path], target: str) -> None:
        """Audit each package once, under its own name, although a compatibility alias points a module name at it.

        A library keeps an old module name importable by binding it in ``sys.modules`` to the parent package or to the
        package that replaced it. Going into the alias would loop back into the parent or audit the sibling twice.
        """
        legacy = f"{_DEP}@{_EXPIRED}\ndef old(): pass\n"
        package = probe_package(
            {"__init__.py": "", "compat.py": "", "modern/__init__.py": "", "modern/legacy.py": legacy}
        )
        module = importlib.import_module(package.name)
        aliased = module if target == "parent" else importlib.import_module(f"{_PKG}.modern")
        sys.modules[f"{_PKG}.compat"] = aliased
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert ([(row.module, row.function) for row in rows], skipped) == ([(f"{_PKG}.modern.legacy", "old")], {})

    @pytest.mark.parametrize(
        "path_value",
        [pytest.param(f"{_PKG}.__path__", id="parent-path"), pytest.param("None", id="none")],
    )
    def test_module_with_own_path_attribute_is_not_entered(
        self, probe_package: Callable[..., Path], path_value: str
    ) -> None:
        """Treat a plain module that sets ``__path__`` itself as the module import made it.

        A helper module copies its package's search path, or clears it to ``None``. Import made it a module, so the
        walk must not go into it and loop or fail on the value.
        """
        package = probe_package({"__init__.py": "", "plug.py": f"import {_PKG}\n__path__ = {path_value}\n"})
        module = importlib.import_module(package.name)
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert (rows, skipped) == ([], {})

    def test_working_directory_change_keeps_relative_namespace_gap(
        self, probe_package: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Check a relative package path where it pointed when the walk began.

        A package path holds a relative entry, and a module changes the working directory when imported. The namespace
        folder under the original directory stays reachable through import's cache and is still reported.
        """
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        package = probe_package(
            {"__init__.py": "", "plugins/api.py": "", "late.py": f"import os\nos.chdir({str(elsewhere)!r})\n"}
        )
        monkeypatch.chdir(package.parent)
        module = importlib.import_module(package.name)
        vars(module)["__path__"] = [_PKG]
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module)

        assert skipped == {f"{_PKG}.plugins": _NAMESPACE_CHILD}

    def test_scan_keeps_warning_memory_of_caller(self, probe_package: Callable[..., Path]) -> None:
        """Leave the caller's record of shown warnings alone when the scan has no gap to report.

        An application shows each warning once per location. A scan between two identical warnings must not make the
        second one show again.
        """
        package = probe_package({"__init__.py": ""})
        module = importlib.import_module(package.name)

        def _emit() -> None:
            warnings.warn("same", UserWarning)

        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("default")
            _emit()
            find_deprecation_wrappers(module)
            _emit()

        assert len(seen) == 1

    def test_scan_keeps_warning_memory_of_scanned_module(self, probe_package: Callable[..., Path]) -> None:
        """Leave a scanned module's record of shown warnings alone when it changed the warning filters.

        A plugin module silences one warning category and shows a warning once when imported. Calling it again after
        the scan must not show that warning a second time.
        """
        plugin = (
            "import warnings\nwarnings.simplefilter('ignore', FutureWarning)\ndef emit():\n    warnings.warn('once')\n"
        )
        package = probe_package({"__init__.py": "", "plugin.py": f"{plugin}emit()\n"})
        module = importlib.import_module(package.name)
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("default")
            find_deprecation_wrappers(module)
            importlib.import_module(f"{_PKG}.plugin").emit()

        assert len(seen) == 1

    def test_scan_keeps_filter_set_by_warning_handler(self, probe_package: Callable[..., Path]) -> None:
        """Keep a warning filter that the caller's warning handler adds while the scan reports a gap.

        An application handler silences ``RuntimeWarning`` the first time it shows a warning, and a scanned module
        changes the filters when imported. The handler's filter must outlast the scan.
        """
        package = probe_package(
            {
                "__init__.py": "",
                "plugins/api.py": "",
                "late.py": "import warnings\nwarnings.simplefilter('ignore', FutureWarning)\n",
            }
        )
        module = importlib.import_module(package.name)
        shown: list[str] = []

        def _handler(
            message: Union[Warning, str],
            category: type[Warning],
            filename: str,
            lineno: int,
            file: Optional[TextIO] = None,
            line: Optional[str] = None,
        ) -> None:
            shown.append(str(message))
            warnings.simplefilter("ignore", RuntimeWarning)

        with warnings.catch_warnings():
            warnings.simplefilter("always")
            warnings.showwarning = _handler
            find_deprecation_wrappers(module)
            warnings.warn("after the scan", RuntimeWarning)

        assert shown == [f"audit: skipped {_PKG}.plugins: {_NAMESPACE_CHILD}"]

    @pytest.mark.parametrize(
        "case",
        [
            pytest.param("missing-folder", id="parent-of-missing-folder"),
            pytest.param(
                "link",
                id="parent-through-link",
                marks=pytest.mark.skipif(sys.platform == "win32", reason="creating a link needs extra rights"),
            ),
        ],
    )
    def test_path_entry_with_parent_step_is_read_like_import(
        self, probe_package: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
    ) -> None:
        """Read a package path entry holding ``..`` the way the file system resolves it, as import does.

        A path entry goes up from a folder that does not exist, which import cannot follow, so the namespace folder
        beside it is unreachable. Another entry goes up from a link, and import follows the link first, so the
        namespace folder it reaches holds unaudited modules.
        """
        package = probe_package({"__init__.py": "", "plugins/api.py": ""})
        module = importlib.import_module(package.name)
        if case == "missing-folder":
            monkeypatch.chdir(package)
            entry, expected = os.path.join("missing", ".."), {}
        else:
            inner = tmp_path / "real" / "inner"
            inner.mkdir(parents=True)
            (tmp_path / "real" / "ns" / "plugins").mkdir(parents=True)
            (tmp_path / "real" / "ns" / "plugins" / "api.py").write_text("", encoding="utf-8")
            (tmp_path / "link").symlink_to(inner, target_is_directory=True)
            entry, expected = str(tmp_path / "link" / ".." / "ns"), {f"{_PKG}.plugins": _NAMESPACE_CHILD}
        vars(module)["__path__"] = [entry]
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module)

        assert skipped == expected

    @pytest.mark.parametrize(
        "initializer",
        [
            pytest.param(
                f"import sys, {_PKG}.modern\nsys.modules[__name__ + '.compat'] = {_PKG}.modern\n", id="alias-of-sibling"
            ),
            pytest.param("import sys\nsys.modules[__name__ + '.compat'] = sys.modules[__name__]\n", id="alias-of-self"),
            pytest.param(f"import {_PKG}\n__path__ = {_PKG}.__path__\n", id="path-of-parent"),
            pytest.param("del __path__\n", id="path-removed"),
        ],
    )
    @patch.dict("sys.path_importer_cache")
    def test_package_listed_as_module_is_entered_once(
        self, probe_package: Callable[..., Path], tmp_path: Path, initializer: str
    ) -> None:
        """Audit each package once when the walk goes into a package it first met as a plain module.

        A plugin host puts a wheel holding a ``plugins`` module in front of the package path, and import returns the
        disk package. That package binds a compatibility alias to a sibling or to itself, takes its parent's search
        path, or drops its own, and the scan must neither audit a package twice nor loop nor fail.
        """
        legacy = f"{_DEP}@{_EXPIRED}\ndef old(): pass\n"
        package = probe_package(
            {
                "__init__.py": "",
                "modern/__init__.py": "",
                "modern/legacy.py": legacy,
                "plugins/__init__.py": initializer,
                "plugins/compat/__init__.py": "",
            }
        )
        archive = tmp_path / "extensions.zip"
        with zipfile.ZipFile(archive, mode="w") as bundle:
            bundle.writestr("plugins.py", "")
        module = importlib.import_module(package.name)
        vars(module)["__path__"].insert(0, archive)
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert ([row.function for row in rows], skipped) == (["old"], {})

    def test_custom_module_spec_runs_no_class_hook(self, probe_package: Callable[..., Path]) -> None:
        """Decide whether to go into a module without running hooks of its module spec class.

        A framework preloads a module whose spec is an instance of its own spec class, whose metaclass runs code on
        attribute access. The scan must not run that code, and the module stays a plain module.
        """

        class _HookedMeta(type):
            def __getattribute__(cls, name: str) -> Any:  # noqa: ANN401
                if name == "__dict__":
                    raise RuntimeError("application hook")
                return super().__getattribute__(name)

        class _HookedSpec(ModuleSpec, metaclass=_HookedMeta):
            pass

        package = probe_package({"__init__.py": "", "inject.py": ""})
        module = importlib.import_module(package.name)
        stub = types.ModuleType(f"{_PKG}.inject")
        stub.__spec__ = _HookedSpec(f"{_PKG}.inject", None)
        sys.modules[f"{_PKG}.inject"] = stub
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert (rows, skipped) == ([], {})

    def test_alias_hiding_namespace_folder_is_no_gap(self, probe_package: Callable[..., Path], tmp_path: Path) -> None:
        """Report no gap for a namespace folder that import cannot reach, because an alias holds its name.

        A plugin folder without an initializer sits on an earlier path entry, and a later entry holds a module of the
        same name, which a compatibility alias replaces with a sibling package. Import never reaches the folder.
        """
        package = probe_package({"__init__.py": "", "modern/__init__.py": "", "plugins.py": ""})
        extra = tmp_path / "extra"
        (extra / "plugins").mkdir(parents=True)
        (extra / "plugins" / "api.py").write_text(f"{_DEP}@{_EXPIRED}\ndef old(): pass\n", encoding="utf-8")
        module = importlib.import_module(package.name)
        vars(module)["__path__"].insert(0, str(extra))
        sys.modules[f"{_PKG}.plugins"] = importlib.import_module(f"{_PKG}.modern")
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module)

        assert (rows, skipped) == ([], {})

    def test_broken_zip_module_is_a_failed_import(self, probe_package: Callable[..., Path], tmp_path: Path) -> None:
        """Keep scanning when a module in a zip archive does not compile.

        A plugin archive ships a ``plugins`` module with a syntax error beside a disk directory of that name. Import
        picks the module and fails, so the scan reports the failed import, not the directory, and goes on.
        """
        package = probe_package({"__init__.py": "", "plugins/api.py": ""})
        archive = tmp_path / "extensions.zip"
        with zipfile.ZipFile(archive, mode="w") as bundle:
            bundle.writestr("plugins.py", "bad syntax !\n")
        module = importlib.import_module(package.name)
        module.__path__.append(str(archive))
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module)

        assert list(skipped) == [f"{_PKG}.plugins"]
        assert skipped[f"{_PKG}.plugins"].startswith("SyntaxError")

    def test_path_object_on_package_path_is_read_like_text(
        self, probe_package: Callable[..., Path], tmp_path: Path
    ) -> None:
        """Accept a ``pathlib.Path`` that an application adds to a package path, as import does.

        A plugin host appends an optional folder as a ``Path`` object, and the folder does not exist yet. Import and
        ``pkgutil`` read such an entry as its text, so the scan finishes without a gap.
        """
        package = probe_package({"__init__.py": "", "plugins/api.py": ""})
        module = importlib.import_module(package.name)
        vars(module)["__path__"].append(tmp_path / "optional")
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module)

        assert skipped == {f"{_PKG}.plugins": _NAMESPACE_CHILD}

    @patch.dict("sys.path_importer_cache")
    def test_namespace_check_calls_no_importer_of_path_entry(
        self, probe_package: Callable[..., Path], tmp_path: Path
    ) -> None:
        """Leave a plugin host's own importer to the walk, which asks it once for the package's modules.

        A plugin host serves a virtual path entry with an importer that hands out its module names only once. The
        namespace check must not ask that importer first, or the walk finds nothing to audit.
        """
        prefixes: list[str] = []

        class _Host:
            def find_spec(self, fullname: str, target: object = None) -> None:
                return None

            def iter_modules(self, prefix: str) -> Iterator[tuple[str, bool]]:
                prefixes.append(prefix)
                return iter(())

        package = probe_package({"__init__.py": "", "plugins/api.py": ""})
        virtual = str(tmp_path / "virtual")
        sys.path_importer_cache[virtual] = _Host()
        module = importlib.import_module(package.name)
        module.__path__.append(virtual)
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module)

        assert (prefixes, skipped) == ([f"{_PKG}."], {f"{_PKG}.plugins": _NAMESPACE_CHILD})

    @patch("deprecate.audit._scan._MAX_NAMESPACE_DIRECTORIES", 1)
    def test_shadowed_namespace_directory_is_not_searched(
        self, probe_package: Callable[..., Path], tmp_path: Path
    ) -> None:
        """Skip the search of a namespace directory that a regular module on a later path entry shadows.

        A deep data folder named ``plugins`` sits beside a ``plugins`` module that another path entry supplies.
        Import picks the module, so the folder needs no search and its size must not raise the listing-limit gap.
        """
        package = probe_package({"__init__.py": "", "plugins/a/b/data.txt": ""})
        other = tmp_path / "other"
        other.mkdir()
        (other / "plugins.py").write_text("", encoding="utf-8")
        module = importlib.import_module(package.name)
        module.__path__.append(str(other))
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module)

        assert skipped == {}

    @pytest.mark.parametrize(
        "locked_first", [pytest.param(False, id="locked-last"), pytest.param(True, id="locked-first")]
    )
    def test_unlistable_package_copy_beside_readable_one_is_no_gap(
        self, probe_package: Callable[..., Path], tmp_path: Path, locked_first: bool
    ) -> None:
        """Ignore an unreadable copy of a package that import does not hand to the scan.

        An old deployment leaves a locked ``plugins`` package on one path entry and a readable copy on another. Import
        picks the readable copy because it comes first, or because it was imported before the locked entry was put in
        front of it, so nothing stays unaudited.
        """
        package = probe_package({"__init__.py": "", "plugins/__init__.py": ""})
        locked = tmp_path / "old" / "plugins"
        locked.mkdir(parents=True)
        (locked / "__init__.py").write_text("", encoding="utf-8")
        module = importlib.import_module(package.name)
        if locked_first:
            importlib.import_module(f"{_PKG}.plugins")
            module.__path__.insert(0, str(locked.parent))
        else:
            module.__path__.append(str(locked.parent))
        mode = locked.stat().st_mode
        try:
            locked.chmod(0o111)
        except OSError:
            pytest.skip("the platform does not allow changing directory permissions")
        try:
            if os.access(locked, os.R_OK):
                pytest.skip("the platform does not enforce search-only directory permissions")
            with _collect_skipped_modules() as skipped:
                find_deprecation_wrappers(module)
        finally:
            locked.chmod(mode)

        assert skipped == {}

    @pytest.mark.parametrize(
        ("module_path", "is_directory", "reported"),
        [
            pytest.param("empty.py", False, True, id="source"),
            pytest.param("api.pyc", False, True, id="bytecode"),
            pytest.param(f"api{EXTENSION_SUFFIXES[0]}", False, True, id="extension"),
            pytest.param("empty.py", True, False, id="directory-named-like-source"),
            pytest.param("__pycache__/api.cpython-39.pyc", False, False, id="stale-cache-only"),
        ],
    )
    def test_namespace_child_reported_only_for_module_file(
        self, probe_package: Callable[..., Path], module_path: str, is_directory: bool, reported: bool
    ) -> None:
        """A namespace child is reported once it holds a module file of any kind, and only then.

        A distribution can ship a plugin directory with source, bytecode or extension modules and no initializer.
        Regular traversal never reaches them, so the scan must report the directory instead of passing over it
        silently. A directory that merely holds an empty folder named like a source file, or nothing but a stale
        bytecode cache, has no importable module and stays quiet.
        """
        package = probe_package({"__init__.py": ""})
        entry = package / "plugins" / module_path
        entry.parent.mkdir(parents=True)
        if is_directory:
            entry.mkdir()
        else:
            entry.touch()
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module=_PKG, recursive=True)

        expected = {f"{_PKG}.plugins": "namespace child has Python files but no __init__.py"} if reported else {}
        assert skipped == expected

    @pytest.mark.parametrize("has_module", [True, False])
    def test_namespace_child_follows_directory_links(
        self, probe_package: Callable[..., Path], has_module: bool
    ) -> None:
        """Report a namespace child whose only module sits behind a directory link.

        A plugin folder without an initializer links to a checkout kept elsewhere, which links back to the folder.
        Import follows the link, so the module is reachable and unaudited. The way back must not loop forever, and
        a linked folder without any module stays quiet.
        """
        package = probe_package({"__init__.py": ""})
        plugins, checkout = package / "plugins", package.parent / "checkout"
        plugins.mkdir()
        checkout.mkdir()
        (checkout / ("api.py" if has_module else "data.txt")).touch()
        try:
            (plugins / "linked").symlink_to(checkout, target_is_directory=True)
            (checkout / "back").symlink_to(plugins, target_is_directory=True)
        except OSError:
            pytest.skip("the platform does not allow symbolic links")
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module=_PKG, recursive=True)

        expected = {f"{_PKG}.plugins": "namespace child has Python files but no __init__.py"} if has_module else {}
        assert skipped == expected

    @patch("deprecate.audit._scan._MAX_NAMESPACE_DIRECTORIES", 3)
    @patch.object(Path, "iterdir", autospec=True, side_effect=Path.iterdir)
    def test_sibling_links_stop_at_directory_limit(
        self, listing: MagicMock, probe_package: Callable[..., Path], tmp_path: Path
    ) -> None:
        """Report a child whose linked directories exceed the listing limit.

        Two aliases per level give seven paths to check across just three physical directories. An ordinary
        three-directory tree in the same package fits exactly and must stay quiet.
        """
        package = probe_package({"__init__.py": "", "plugins/data.txt": "", "regular/one/two/data.txt": ""})
        plugins, middle, leaf = package / "plugins", tmp_path / "middle", tmp_path / "leaf"
        middle.mkdir()
        leaf.mkdir()
        try:
            (plugins / "first").symlink_to(middle, target_is_directory=True)
            (plugins / "second").symlink_to(middle, target_is_directory=True)
            (middle / "first").symlink_to(leaf, target_is_directory=True)
            (middle / "second").symlink_to(leaf, target_is_directory=True)
        except OSError:
            pytest.skip("the platform does not allow symbolic links")
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module=_PKG, recursive=True)

        assert skipped == {f"{_PKG}.plugins": "namespace search exceeded the limit of 3 directories"}
        assert sum(call.args[0].is_relative_to(plugins) for call in listing.call_args_list) == 3

    def test_link_back_to_namespace_child_keeps_exclusion(self, probe_package: Callable[..., Path]) -> None:
        """Honour an exclusion although a link leads back to the excluded folder's parent.

        A plugin folder links to itself. Its only module is excluded, and reading the folder again through the link
        would find the same module under a second name that no exclusion mentions.
        """
        package = probe_package({"__init__.py": "", "plugins/api.py": ""})
        try:
            (package / "plugins" / "back").symlink_to(package / "plugins", target_is_directory=True)
        except OSError:
            pytest.skip("the platform does not allow symbolic links")
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module=_PKG, recursive=True, exclude=[f"{_PKG}.plugins.api"])

        assert skipped == {}

    def test_bytecode_package_is_scanned_without_namespace_gap(
        self, tmp_path: Path, make_package: Callable[[str, dict[str, str]], None]
    ) -> None:
        """A bytecode-only initializer still makes the child a regular package.

        A distribution may ship a compiled initializer alongside source modules. Recursive discovery must reach
        those modules without reporting the package as an omitted namespace.
        """
        make_package("collskip_bytecode_pkg", {})
        child = tmp_path / "collskip_bytecode_pkg" / "compiled"
        child.mkdir()
        py_compile.compile(str(child.parent / "__init__.py"), cfile=str(child / "__init__.pyc"), doraise=True)
        (child / "api.py").write_text(
            "from deprecate import deprecated\n@deprecated(deprecated_in='1.0', remove_in='2.0')\ndef old(): pass\n",
            encoding="utf-8",
        )
        with _collect_skipped_modules() as skipped:
            rows = find_deprecation_wrappers(module="collskip_bytecode_pkg", recursive=True)

        assert [(row.module, row.function) for row in rows] == [("collskip_bytecode_pkg.compiled.api", "old")]
        assert skipped == {}

    def test_bytecode_module_shadows_namespace_directory(
        self, tmp_path: Path, make_package: Callable[[str, dict[str, str]], None]
    ) -> None:
        """A module shipped as bytecode takes precedence over a same-named namespace directory.

        A distribution may include a support directory next to a module. Its Python files are unreachable through
        that module and must not trigger a gap, while a genuine namespace sibling still needs reporting.
        """
        make_package("collskip_shadow_pkg", {})
        package = tmp_path / "collskip_shadow_pkg"
        py_compile.compile(str(package / "__init__.py"), cfile=str(package / "support.pyc"), doraise=True)
        (package / "support").mkdir()
        (package / "support" / "helper.py").touch()
        (package / "plugins").mkdir()
        (package / "plugins" / "api.py").touch()
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(module="collskip_shadow_pkg", recursive=True)

        assert skipped == {"collskip_shadow_pkg.plugins": "namespace child has Python files but no __init__.py"}

    def test_records_every_failing_submodule_with_repr(
        self, make_package: Callable[[str, dict[str, str]], None]
    ) -> None:
        """Two submodules failing with different exceptions are both recorded under their dotted name with ``repr``.

        A package with several optional-dependency submodules loses more than one at a time. The CLI prints one gap
        line per entry, so every skipped module must appear, each carrying the exception type and message
        (``repr``) rather than a bare message that hides the error class.

        """
        make_package(
            "collskip_pair_pkg",
            {"bad_a": 'raise RuntimeError("boom a")\n', "bad_b": 'raise OSError("boom b")\n', "good": "x = 1\n"},
        )

        with (
            _collect_skipped_modules() as skipped,
            pytest.warns(UserWarning, match=r"audit: skipped collskip_pair_pkg"),
        ):
            find_deprecation_wrappers("collskip_pair_pkg", recursive=True)

        assert skipped == {
            "collskip_pair_pkg.bad_a": "RuntimeError('boom a')",
            "collskip_pair_pkg.bad_b": "OSError('boom b')",
        }

    @patch.object(pkgutil, "iter_modules", side_effect=OSError("no walk"))
    def test_stopped_walk_recorded_under_package_wildcard(
        self, mock_iter_modules: MagicMock, make_package: Callable[[str, dict[str, str]], None]
    ) -> None:
        """A walk that stops early is recorded as ``<package>.*``, never as the package itself.

        An unreadable package directory makes the recursive walk stop after the package's own wrappers were scanned,
        leaving its submodules unaudited. The record must say so, but under the package name it would read as if the
        package itself was not audited, so the key carries a ``.*`` suffix and the reason names the stopped walk.

        """
        make_package("collskip_walkstop_pkg", {})

        with (
            _collect_skipped_modules() as skipped,
            pytest.warns(UserWarning, match=r"audit: submodule walk of collskip_walkstop_pkg stopped early"),
        ):
            find_deprecation_wrappers("collskip_walkstop_pkg", recursive=True)

        assert skipped == {"collskip_walkstop_pkg.*": "submodule walk stopped early: OSError('no walk')"}

    def test_keeps_first_reason_for_a_repeated_module(
        self, make_package: Callable[[str, dict[str, str]], None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A module skipped twice in one block keeps the reason of its first failure.

        A CLI run scans the package once, but a library caller can scan the same package twice inside one block. The
        first failure is the root cause worth reporting; a later, possibly different error from the same module must
        not overwrite it. The submodule reads its message from the environment, so the two imports fail differently.

        """
        make_package(
            "collskip_repeat_pkg", {"bad": 'import os\nraise RuntimeError(os.environ["COLLSKIP_REPEAT_REASON"])\n'}
        )

        with _collect_skipped_modules() as skipped:
            monkeypatch.setenv("COLLSKIP_REPEAT_REASON", "first")
            with pytest.warns(UserWarning, match=r"audit: skipped collskip_repeat_pkg"):
                find_deprecation_wrappers("collskip_repeat_pkg", recursive=True)
            monkeypatch.setenv("COLLSKIP_REPEAT_REASON", "second")
            with pytest.warns(UserWarning, match=r"audit: skipped collskip_repeat_pkg"):
                find_deprecation_wrappers("collskip_repeat_pkg", recursive=True)

        assert skipped == {"collskip_repeat_pkg.bad": "RuntimeError('first')"}

    def test_nothing_recorded_outside_the_block(self, make_package: Callable[[str, dict[str, str]], None]) -> None:
        """A scan outside any block records nothing, and a finished block's mapping no longer grows.

        The collector is installed only for the duration of a CLI run; library users scanning on their own must not
        accumulate state in a module-level container, and a mapping handed out earlier must stay frozen once its
        block has exited.

        """
        make_package("collskip_outside_pkg", {"bad": 'raise RuntimeError("boom")\n'})
        with _collect_skipped_modules() as finished:
            pass

        with pytest.warns(UserWarning, match=r"audit: skipped collskip_outside_pkg"):
            find_deprecation_wrappers("collskip_outside_pkg", recursive=True)

        assert finished == {}
        assert _SKIPPED_MODULES.get() is None

    @patch.object(pkgutil, "iter_modules", side_effect=OSError("no walk"))
    def test_stopped_walk_outside_the_block_is_not_recorded(
        self, mock_iter_modules: MagicMock, make_package: Callable[[str, dict[str, str]], None]
    ) -> None:
        """A walk that stops early outside any block only warns; nothing is recorded and nothing raises.

        The ``<package>.*`` record is written only when a collector is active, so library callers keep the plain
        warning-only behavior.

        """
        make_package("collskip_outside_walk_pkg", {})

        with pytest.warns(UserWarning, match=r"audit: submodule walk of collskip_outside_walk_pkg stopped early"):
            find_deprecation_wrappers("collskip_outside_walk_pkg", recursive=True)

        assert _SKIPPED_MODULES.get() is None

    def test_collector_removed_after_an_exception(self) -> None:
        """An exception escaping the block still removes the collector.

        The CLI catches a crashing subcommand and keeps going to print the skipped modules; if the collector leaked
        out of the failed block, a later scan in the same process would write into a dead run's mapping.

        """
        with pytest.raises(RuntimeError, match="inside the block"), _collect_skipped_modules():
            raise RuntimeError("inside the block")

        assert _SKIPPED_MODULES.get() is None

    def test_nested_blocks_record_separately(self, make_package: Callable[[str, dict[str, str]], None]) -> None:
        """Each block collects only what was skipped while it was the innermost one.

        A package whose import runs the CLI again (the nested-run case) opens a block inside the outer run's block.
        The inner scan's skips belong to the inner run, and the outer run's mapping must not pick them up, nor lose
        its own skips recorded after the inner block exits.

        """
        make_package("collskip_inner_pkg", {"bad": 'raise RuntimeError("inner")\n'})
        make_package("collskip_outer_pkg", {"bad": 'raise RuntimeError("outer")\n'})

        with _collect_skipped_modules() as outer:
            with _collect_skipped_modules() as inner, pytest.warns(UserWarning, match=r"collskip_inner_pkg"):
                find_deprecation_wrappers("collskip_inner_pkg", recursive=True)
            with pytest.warns(UserWarning, match=r"collskip_outer_pkg"):
                find_deprecation_wrappers("collskip_outer_pkg", recursive=True)

        assert inner == {"collskip_inner_pkg.bad": "RuntimeError('inner')"}
        assert outer == {"collskip_outer_pkg.bad": "RuntimeError('outer')"}


class TestFindDeprecationWrappersClassScan:
    """find_deprecation_wrappers discovers @deprecated on class members, peeking through descriptors."""

    def test_finds_deprecated_regular_method(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Deprecated regular method on a class is discovered by find_deprecation_wrappers.

        A maintainer deprecates an ordinary method of a class and later runs the audit over the module that holds
        the class.  The scan must look inside the class, not only at module-level functions, and list the method
        among the discovered wrappers.  The class is attached to a fake module and re-labelled as living there,
        because the scan only reports members whose ``__module__`` matches the scanned module.

        """
        mod = types.ModuleType("test_mod_method")

        @deprecated(deprecated_in="1.0", remove_in="2.0")
        def _new(self: object) -> int:
            return 1

        class OldCls:
            old_method = _new

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        names = [r.function for r in results]
        assert any("old_method" in n for n in names)

    def test_finds_deprecated_classmethod(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Deprecated classmethod (correct @classmethod @deprecated order) is discovered.

        A maintainer deprecates a class method with the recommended stacking, ``@classmethod`` on the outside and
        ``@deprecated`` directly on the function.  The class attribute is then a ``classmethod`` descriptor around
        the wrapper, and the audit scan must see through that descriptor and list the wrapper, otherwise the method
        would silently escape every lifecycle check.  The class is attached to a fake module for the scan.

        """
        mod = types.ModuleType("test_mod_cm")

        class OldCls:
            @classmethod
            @deprecated(deprecated_in="1.0", remove_in="2.0")
            def old_cm(cls: type) -> int:
                """Old classmethod."""
                return 1

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        names = [r.function for r in results]
        assert any("old_cm" in n for n in names)

    def test_finds_deprecated_staticmethod(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Deprecated staticmethod (correct @staticmethod @deprecated order) is discovered.

        A maintainer deprecates a static method with the recommended stacking, ``@staticmethod`` on the outside and
        ``@deprecated`` directly on the function.  The class attribute is a ``staticmethod`` descriptor around the
        wrapper, and the audit scan must see through that descriptor and list the wrapper, otherwise the method
        would silently escape every lifecycle check.  The class is attached to a fake module for the scan.

        """
        mod = types.ModuleType("test_mod_sm")

        class OldCls:
            @staticmethod
            @deprecated(deprecated_in="1.0", remove_in="2.0")
            def old_sm() -> int:
                """Old staticmethod."""
                return 1

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        names = [r.function for r in results]
        assert any("old_sm" in n for n in names)

    def test_finds_deprecated_property(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Deprecated property (correct @property @deprecated order) is discovered.

        A maintainer deprecates a read-only attribute with ``@property`` on the outside and ``@deprecated`` directly
        on the getter.  The class attribute is a ``property`` object whose getter is the wrapper, and the audit scan
        must look inside the property and list that getter, otherwise the attribute would silently escape every
        lifecycle check.  The class is attached to a fake module for the scan.

        """
        mod = types.ModuleType("test_mod_prop")

        class OldCls:
            @property
            @deprecated(deprecated_in="1.0", remove_in="2.0")
            def old_prop(self: object) -> int:
                """Old property."""
                return 1

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        names = [r.function for r in results]
        assert any("old_prop" in n for n in names)

    def test_finds_deprecated_cached_property(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Deprecated cached_property (correct @cached_property @deprecated order) is discovered.

        A maintainer deprecates a lazily computed attribute with ``@cached_property`` on the outside and
        ``@deprecated`` directly on the function.  The class attribute is a ``cached_property`` object around the
        wrapper, and the audit scan must look inside it and list the wrapper, otherwise the attribute would silently
        escape every lifecycle check.  The class is attached to a fake module for the scan.

        """
        mod = types.ModuleType("test_mod_cp")

        class OldCls:
            @cached_property
            @deprecated(deprecated_in="1.0", remove_in="2.0")
            def old_cp(self: object) -> int:
                """Old cached_property."""
                return 1

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        names = [r.function for r in results]
        assert any("old_cp" in n for n in names)

    def test_finds_outer_deprecated_classmethod(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Outer @deprecated @classmethod order: wrapper is discovered by audit scan.

        A maintainer writes the stacking the other way round, with ``@deprecated`` on the outside of
        ``@classmethod``.  The library supports that order too, so the class attribute is the deprecation wrapper
        itself with a ``classmethod`` inside, and the audit scan must still list it among the discovered wrappers.
        The class is attached to a fake module for the scan.

        """
        mod = types.ModuleType("test_mod_outer_cm")

        class OldCls:
            @deprecated(deprecated_in="1.0", remove_in="2.0")  # type: ignore[arg-type]
            @classmethod
            def old_cm(cls: type) -> int:
                """Old classmethod."""
                return 1

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        names = [r.function for r in results]
        assert any("old_cm" in n for n in names)

    def test_finds_outer_deprecated_staticmethod(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Outer @deprecated @staticmethod order: wrapper is discovered by audit scan.

        A maintainer writes the stacking the other way round, with ``@deprecated`` on the outside of
        ``@staticmethod``.  The library supports that order too, so the class attribute is the deprecation wrapper
        itself with a ``staticmethod`` inside, and the audit scan must still list it among the discovered wrappers.
        The class is attached to a fake module for the scan.

        """
        mod = types.ModuleType("test_mod_outer_sm")

        class OldCls:
            @deprecated(deprecated_in="1.0", remove_in="2.0")  # type: ignore[arg-type]
            @staticmethod
            def old_sm() -> int:
                """Old staticmethod."""
                return 1

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        names = [r.function for r in results]
        assert any("old_sm" in n for n in names)

    def test_finds_outer_deprecated_property(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Outer @deprecated @property order: wrapper is discovered by audit scan.

        A maintainer writes the stacking the other way round, with ``@deprecated`` on the outside of ``@property``.
        The library supports that order too, so the class attribute is the deprecation wrapper itself with a
        ``property`` inside, and the audit scan must still list it among the discovered wrappers.  The class is
        attached to a fake module for the scan.

        """
        mod = types.ModuleType("test_mod_outer_prop")

        class OldCls:
            @deprecated(deprecated_in="1.0", remove_in="2.0")  # type: ignore[prop-decorator]
            @property
            def old_prop(self: object) -> int:
                """Old property."""
                return 1

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        names = [r.function for r in results]
        assert any("old_prop" in n for n in names)

    def test_finds_outer_deprecated_cached_property(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Outer @deprecated @cached_property order: wrapper is discovered by audit scan.

        A maintainer writes the stacking the other way round, with ``@deprecated`` on the outside of
        ``@cached_property``.  The library supports that order too, so the class attribute is the deprecation wrapper
        itself with a ``cached_property`` inside, and the audit scan must still list it among the discovered
        wrappers.  The class is attached to a fake module for the scan.

        """
        mod = types.ModuleType("test_mod_outer_cp")

        class OldCls:
            @deprecated(deprecated_in="1.0", remove_in="2.0")  # type: ignore[prop-decorator]
            @cached_property
            def old_cp(self: object) -> int:
                """Old cached_property."""
                return 1

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        names = [r.function for r in results]
        assert any("old_cp" in n for n in names)

    def test_finds_setter_only_property(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Explicit property(fget=None, fset=deprecated_fset) is discovered by audit scan.

        A maintainer builds a write-only attribute with ``property(None, fset)`` and deprecates the whole property
        object.  Such a property has no getter to inspect, so the audit scan must still find the deprecated setter
        and list the attribute, instead of skipping properties whose ``fget`` is ``None``.  The class is attached to
        a fake module for the scan.

        """
        mod = types.ModuleType("test_mod_setter_only")

        def _fset(self: object, v: int) -> None:
            pass

        class OldCls:
            write_only: property = deprecated(deprecated_in="1.0", remove_in="2.0")(property(None, _fset))  # type: ignore[assignment,arg-type]

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        names = [r.function for r in results]
        assert any("write_only" in n for n in names)

    def test_finds_explicit_construction_fset_deprecated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Explicit property(plain_fget, deprecated_fset): fset accessor is discovered.

        A maintainer keeps a read-write attribute readable but deprecates only assigning to it, by building the
        property explicitly from an undecorated getter and a ``@deprecated`` setter.  The audit scan must look at
        the setter as well as the getter, and list the attribute because its ``fset`` accessor is a deprecation
        wrapper.  The class is attached to a fake module for the scan.

        """
        mod = types.ModuleType("test_mod_explicit_fset")

        def _plain_fget(self: object) -> int:
            return 1

        def _fset(self: object, v: int) -> None:
            pass

        _deprecated_fset = deprecated(deprecated_in="1.0", remove_in="2.0")(_fset)

        class OldCls:
            rw_prop: property = property(_plain_fget, _deprecated_fset)

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        names = [r.function for r in results]
        assert any("rw_prop" in n for n in names)

    def test_finds_deleter_only_property(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Explicit property(None, None, deprecated_fdel) is discovered by audit scan.

        Symmetric to :meth:`test_finds_setter_only_property` for the fdel accessor: when the only
        deprecation-wrapped accessor on a property is ``fdel``, :func:`find_deprecation_wrappers`
        must traverse the deleter and surface the wrapper.
        """
        mod = types.ModuleType("test_mod_deleter_only")

        def _fdel(self: object) -> None:
            pass

        _deprecated_fdel = deprecated(deprecated_in="1.0", remove_in="2.0")(_fdel)

        class OldCls:
            delete_only: property = property(None, None, _deprecated_fdel)

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        names = [r.function for r in results]
        assert any("delete_only" in n for n in names)

    @pytest.mark.parametrize(
        ("members", "wrap", "no_effect"),
        [
            pytest.param(("Color",), {}, {"Host.Color": False}, id="rename-only"),
            pytest.param(("ThemeColor",), {}, {"Host.ThemeColor": True}, id="in-place"),
            pytest.param(
                ("Color", "ThemeColor"), {}, {"Host.Color": True, "Host.ThemeColor": True}, id="both-bindings"
            ),
            pytest.param(
                ("Color", "ThemeColor"),
                {"ThemeColor": staticmethod},
                {"Host.Color": True, "Host.ThemeColor": True},
                id="own-name-in-staticmethod",
            ),
            pytest.param(
                ("Color", "ThemeColor"),
                {"Color": staticmethod},
                {"Host.Color": True, "Host.ThemeColor": True},
                id="alias-in-staticmethod",
            ),
            pytest.param(
                ("Color", "ThemeColor"),
                {"ThemeColor": classmethod},
                {"Host.Color": True, "Host.ThemeColor": True},
                id="own-name-in-classmethod",
            ),
            pytest.param(("Color",), {"Color": staticmethod}, {"Host.Color": False}, id="rename-in-staticmethod"),
        ],
    )
    def test_self_target_class_proxy_member_is_no_effect_only_without_a_rename(
        self, members: tuple[str, ...], wrap: dict[str, Callable[[Any], Any]], no_effect: dict[str, bool]
    ) -> None:
        """A self-targeting class proxy on a class attribute keeps the finding while the class's own name holds it too.

        A framework exposes its enums as class attributes and renames ``ThemeColor``, keeping ``Host.Color`` as a
        deprecated alias of the proxy. A ``Host.Color`` binding alone is a real rename: callers get the warning and
        the audit must not call it a no-op. Once the same proxy also sits on ``Host.ThemeColor``, every binding warns
        callers to use a name that is itself the deprecated proxy, so ``Host.Color`` must keep the self-reference
        finding exactly as a module-level alias does. Wrapping either binding in a ``staticmethod`` or ``classmethod``
        changes nothing: the descriptor only carries the proxy, so the own-name binding still counts.

        """

        class ThemeColor(Enum):
            RED = "red"

        mod = types.ModuleType("test_mod_member_alias")
        proxy = deprecated_class(target=ThemeColor, deprecated_in="1.0", remove_in="2.0")(ThemeColor)
        # the scan only descends into classes whose ``__module__`` matches the scanned module
        namespace = {name: wrap.get(name, lambda value: value)(proxy) for name in members}
        vars(mod)["Host"] = type("Host", (), {"__module__": mod.__name__, **namespace})

        results = find_deprecation_wrappers(mod)

        assert {r.function: (r.self_reference, r.no_effect) for r in results} == {
            name: (flag, flag) for name, flag in no_effect.items()
        }


class TestValidateMappingCompatibility:
    """``validate_mapping_compatibility`` surfaces positional-only incompatibilities."""

    def test_finds_positional_only_wrapper(self) -> None:
        """``DepPositionalOnly`` appears in ``validate_mapping_compatibility`` results.

        The wrapper remaps ``old_val``→``new_val`` which is POSITIONAL_ONLY on
        ``PositionalOnlyTarget``; the validator must surface it.
        """
        results = validate_mapping_compatibility(col, recursive=False)
        names = [r.function for r in results]
        assert "DepPositionalOnly" in names

    @pytest.mark.parametrize(
        ("include_members", "expected"),
        [
            pytest.param(True, True, id="members-scanned"),
            pytest.param(False, False, id="members-skipped"),
        ],
    )
    def test_include_members_controls_class_attribute_proxies(self, include_members: bool, expected: bool) -> None:
        """A positional-only proxy bound as a class attribute is reported only when class members are scanned.

        ``PositionalOnlyProxyHolder.LegacyTarget`` is reachable only through its holder class. The default scan
        reports it like the module-level ``DepPositionalOnly``; ``include_members=False`` keeps the check on
        module-level wrappers, the same scope the other validators give with that switch.

        """
        results = validate_mapping_compatibility(col, recursive=False, include_members=include_members)
        names = {r.function for r in results}
        assert ("PositionalOnlyProxyHolder.LegacyTarget" in names) is expected
        assert "DepPositionalOnly" in names

    def test_dataclass_auto_expanded_visible_in_audit(self) -> None:
        """``find_deprecation_wrappers`` populates ``args_mapping_auto_expanded`` for ``DepAutoExpandDC``.

        After auto-expand the ``DeprecationConfig`` stores the auto-copied keys; the
        ``DeprecationWrapperInfo`` returned by the audit walk must reflect this.
        """
        results = find_deprecation_wrappers(col, recursive=False)
        dc_results = [r for r in results if r.function == "DepAutoExpandDC"]
        assert dc_results, "DepAutoExpandDC not found by find_deprecation_wrappers"
        assert "old_field" in dc_results[0].args_mapping_auto_expanded

    def test_returns_empty_list_for_module_without_positional_only_wrappers(self) -> None:
        """``validate_mapping_compatibility`` returns [] when no wrapper targets POSITIONAL_ONLY params.

        ``tests.collections.misconfigured`` contains only ``@deprecated``-decorated functions
        (not ``deprecated_class`` proxies with ``args_mapping`` to positional-only constructor
        params), so the validator must return an empty list — no false positives.
        """
        results = validate_mapping_compatibility(clean_module, recursive=False)
        assert results == [], (
            f"Expected no positional-only incompatibilities in misconfigured; got: {[r.function for r in results]}"
        )

    def test_none_value_in_args_mapping_is_not_false_positive(self) -> None:
        """A ``deprecated_class`` with ``args_mapping={old: None}`` must NOT appear in results.

        ``args_mapping`` values of ``None`` denote warn-only (drop) entries — the proxy never
        attempts to forward the key as a kwarg, so there is no positional-only incompatibility
        to report.  ``deprecate.proxy._detect_proxy_positional_only`` correctly skips ``None`` values;
        this test pins that behaviour so a future refactor cannot introduce a false positive.
        """
        # Construct the proxy with a warn-only (None) mapping to the positional-only param name.
        # Suppress the decoration-time UserWarning that fires when a real remap key is positional-only;
        # here "old_val" maps to None (drop), so no UserWarning fires — but wrap defensively.
        with assert_no_warnings():
            proxy = deprecated_class(
                args_mapping={"old_val": None},
                deprecated_in="1.0",
                remove_in="2.0",
            )(targets_module.PositionalOnlyTarget)

        info = validate_deprecation_wrapper(proxy)
        assert info.args_mapping_positional_only == [], (
            f"args_mapping={{old_val: None}} must not produce args_mapping_positional_only; "
            f"got: {info.args_mapping_positional_only}"
        )


class TestInnerOrderPropertyAudit:
    """``find_deprecation_wrappers`` flags inner-order ``@property @deprecated`` definitions.

    Inner-order means ``@property`` sits outermost and ``@deprecated`` closer to ``def``, so only ``fget`` gets
    wrapped.  Any setter or deleter rebound afterwards is built from the plain :class:`property` base class and is
    therefore silently unprotected — writes and deletes never warn.  A library author who adopts the inner order by
    habit (mirroring how ``@property`` is normally placed outermost) creates a silent gap that an audit must surface.
    The ``inner_order_property`` flag lets CI pipelines reject this configuration and steer authors toward the
    canonical outer order ``@deprecated(...) @property``.
    """

    def test_inner_order_property_flagged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A class using inner-order property with setter/deleter is flagged ``inner_order_property=True``.

        The shared ``InnerOrderDeprecatedPropCls`` fixture wraps only ``fget`` while exposing a plain setter and
        deleter; scanning the module that holds it must mark the discovered wrapper so maintainers can see at a
        glance that the write and delete paths are unprotected.
        """
        mod = types.ModuleType("test_mod_inner_order_prop")
        monkeypatch.setattr(col.InnerOrderDeprecatedPropCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.InnerOrderDeprecatedPropCls = col.InnerOrderDeprecatedPropCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        prop_results = [r for r in results if r.function.endswith(".value")]
        assert prop_results, f"property 'value' not discovered; got {[r.function for r in results]}"
        assert all(r.inner_order_property for r in prop_results)

    def test_outer_order_property_not_flagged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An outer-order ``_DeprecatedProperty`` is NOT flagged ``inner_order_property``.

        The canonical order ``@deprecated(...) @property`` produces a :class:`_DeprecatedProperty` whose setter and
        deleter re-wrap every rebound accessor, so all paths warn.  This configuration is correct and the audit flag
        must stay ``False`` to avoid false positives that would punish the recommended usage.
        """
        mod = types.ModuleType("test_mod_outer_order_prop")

        class OldCls:
            @deprecated(deprecated_in="1.0", remove_in="2.0")  # type: ignore[prop-decorator]
            @property
            def value(self) -> int:
                """Outer-order deprecated property."""
                return 42

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        prop_results = [r for r in results if r.function.endswith(".value")]
        assert prop_results, f"property 'value' not discovered; got {[r.function for r in results]}"
        assert not any(r.inner_order_property for r in prop_results)

    def test_getter_only_inner_order_flagged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A getter-only inner-order property is ALSO flagged, not just ones carrying a setter.

        The stance is that outer order is canonical: any plain :class:`property` whose ``fget`` is deprecated was
        almost certainly written with the decorators in the wrong order.  Even without a setter the author has
        signalled intent to deprecate the attribute and should migrate to the order that survives future setter or
        deleter additions, so the flag fires for the getter-only shape too.
        """
        mod = types.ModuleType("test_mod_getter_only_inner")

        class OldCls:
            @property
            @deprecated(deprecated_in="1.0", remove_in="2.0")
            def value(self) -> int:
                """Inner-order deprecated getter-only property."""
                return 42

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(OldCls, "__module__", mod.__name__)
        # inject into mod.__dict__ so inspect.getmembers() finds it
        mod.OldCls = OldCls  # type: ignore[attr-defined]

        with assert_no_warnings():
            results = find_deprecation_wrappers(mod)

        prop_results = [r for r in results if r.function.endswith(".value")]
        assert prop_results, f"property 'value' not discovered; got {[r.function for r in results]}"
        assert all(r.inner_order_property for r in prop_results)

    def test_inner_order_flag_survives_dataclass_replace(self) -> None:
        """``dataclasses.replace`` on a flagged info preserves ``inner_order_property``.

        Audit results flow through several ``replace`` calls during scanning and report assembly; a regular field
        (not ``init=False``) must round-trip through ``replace`` unchanged so downstream consumers that copy the
        info to adjust an unrelated field do not silently lose the flag.
        """
        info = DeprecationWrapperInfo(
            function="OldCls.value",
            deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="2.0"),
            inner_order_property=True,
        )
        replaced = dataclasses.replace(info, module="some.module")
        assert replaced.inner_order_property is True
        assert replaced.module == "some.module"


def _aud_new_impl() -> int:
    """Replacement callable used as a deprecation target for the private-member scan fixture."""
    return 1


class _AudPrivateMembers:
    """Fixture class carrying deprecated private members across all descriptor kinds."""

    @deprecated(target=_aud_new_impl, deprecated_in="1.0", remove_in="2.0")
    def _legacy(self) -> int:
        return 0

    @classmethod
    @deprecated(target=TargetMode.NOTIFY, deprecated_in="1.0", remove_in="2.0")
    def _cls_legacy(cls) -> int:
        return 0

    @staticmethod
    @deprecated(target=TargetMode.NOTIFY, deprecated_in="1.0", remove_in="2.0")
    def _static_legacy() -> int:
        return 0

    @cached_property
    @deprecated(target=TargetMode.NOTIFY, deprecated_in="1.0", remove_in="2.0")
    def _cached_legacy(self) -> int:
        return 0


class TestScanClassPrivateDeprecated:
    """Deprecated private/dunder members carry ``__deprecation_config__`` and must be surfaced so they can expire."""

    @pytest.mark.parametrize(
        "member",
        [
            pytest.param("_legacy", id="method"),
            pytest.param("_cls_legacy", id="classmethod"),
            pytest.param("_static_legacy", id="staticmethod"),
            pytest.param("_cached_legacy", id="cached_property"),
        ],
    )
    def test_member_meta_peeks_through_descriptor(self, member: str) -> None:
        """The helper detects deprecation metadata stored on the callable underneath each kind of class member.

        ``classmethod`` and ``staticmethod`` objects keep the wrapped function in ``__func__`` and ``cached_property``
        in ``.func``; ``_member_has_deprecation_meta`` must unwrap each to find ``__deprecation_config__`` rather than
        inspecting the descriptor itself, or a deprecated member of that kind would never be audited.

        """
        assert _member_has_deprecation_meta(_AudPrivateMembers.__dict__[member]) is True

    @pytest.mark.parametrize(
        "member",
        [
            pytest.param("_legacy", id="method"),
            pytest.param("_cls_legacy", id="classmethod"),
            pytest.param("_static_legacy", id="staticmethod"),
            pytest.param("_cached_legacy", id="cached_property"),
        ],
    )
    def test_scan_surfaces_deprecated_private_member(self, member: str) -> None:
        """A deprecated private member of each kind is included in the scan even though it starts with an underscore.

        Previously ``_scan_class`` skipped every ``_*`` member except ``__init__``, so a deprecated private or
        dunder member could never be flagged as expired — a zombie that outlived its ``remove_in`` unnoticed. The
        classmethod, staticmethod and cached_property kinds are reached through ``__func__`` / ``.func``.

        """
        results = _scan_class(_AudPrivateMembers, "tests.unittests.audit.test__scan", "_AudPrivateMembers")
        functions = [info.function for info in results]
        assert any(fn.rsplit(".", 1)[-1] == member for fn in functions)


def test_imports_use_live_proxy_type_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Root and recursive imports observe live proxy behavior while audit inspection stays static.

    A package computes type-dependent settings at import time. Auditing it by name must not change those settings,
    including settings computed by a submodule imported during the recursive walk.
    """
    package = tmp_path / "audit_live_view_case"
    package.mkdir()
    code = (
        "from deprecate import deprecated_instance\n"
        "proxy = deprecated_instance('source', target=42, name='old', skip_if=True, "
        "deprecated_in='1.0', remove_in='2.0')\n"
        "is_source = isinstance(proxy, str)\n"
    )
    (package / "__init__.py").write_text(code, encoding="utf-8")
    (package / "child.py").write_text(code, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    find_deprecation_wrappers("audit_live_view_case")

    assert importlib.import_module("audit_live_view_case").is_source is True
    assert importlib.import_module("audit_live_view_case.child").is_source is True


def test_dir_hook_import_uses_live_proxy_type_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A module's directory hook imports application code with its normal proxy behavior.

    A lazy package may import a child from its PEP 562 directory hook when an audit lists members.
    The child's initialization must see the same type as an ordinary import.
    """
    package = tmp_path / "audit_dir_view_case"
    package.mkdir()
    (package / "__init__.py").write_text(
        "def __dir__():\n    from . import child\n    return list(globals())\n", encoding="utf-8"
    )
    (package / "child.py").write_text(
        "from deprecate import deprecated_instance\n"
        "proxy = deprecated_instance('source', target=42, skip_if=True, stream=None)\n"
        "is_source = isinstance(proxy, str)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    find_deprecation_wrappers("audit_dir_view_case", recursive=False)

    assert importlib.import_module("audit_dir_view_case.child").is_source is True
