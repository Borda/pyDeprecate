"""Integration tests for ``deprecated_module()`` — module-level deprecation via ``__class__`` reassignment.

Tests cover all three operation modes, audit discoverability, reload survival, and warning
stack-level correctness.  Fixture modules live in ``tests/collections/modules/``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import inspect
import pickle
import sys
import threading
import time
import types
import warnings
from collections import UserList
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Callable

import pytest

import tests.collections.modules.auto_math as auto_math
import tests.collections.modules.new_sinks as new_sinks
import tests.collections.modules.new_utils as new_utils
import tests.collections.modules.old_math as old_math
import tests.collections.modules.old_sinks as old_sinks
import tests.collections.modules.old_sinks_lazy as old_sinks_lazy
import tests.collections.modules.old_sinks_mixed as old_sinks_mixed
import tests.collections.modules.old_utils as old_utils
from deprecate import (
    DeprecatedError,
    TargetMode,
    assert_no_warnings,
    deprecated_instance,
    find_deprecation_wrappers,
    validate_deprecation_expiry,
    validate_deprecation_wrapper,
)
from deprecate._types import DeprecationConfig
from deprecate.audit._wrappers import _format_report_symbol
from deprecate.module import _STREAM_DEFAULT, _redirect_guard, _RedirectResolution, deprecated_module
from tests._helpers import captured_warnings, run_isolated_python
from tests.collections.api_current.core import (
    ContextCapturingLookup,
    InheritedContextLookup,
    ModuleRaisingGetattributeMeta,
    _SlottedModuleType,
    make_module_raising_class,
    refuse_module_attribute,
)
from tests.collections.streams import FlakyTypeErrorStream, KeywordTypeErrorStream, RecordingStream

# Shared version kwargs for module deprecation call sites (see AGENTS.md Unification pattern).
_DEPRS_CASE_MOD_ARGS: dict[str, Any] = {"deprecated_in": "1.0", "remove_in": "2.0"}


class TestMode1InPlaceWarn:
    """``deprecated_module()`` with no target and no attrs_mapping emits warning on every public attr access."""

    def test_deprecated_attr_is_set(self) -> None:
        """The ``__deprecation_config__`` attribute must be a ``DeprecationConfig`` on the module.

        When ``deprecated_module()`` runs it writes ``__deprecation_config__`` directly to the module
        ``__dict__`` so that audit tools can discover the metadata without triggering the
        ``__getattribute__`` warning path; ``__deprecated__`` mirrors it as a plain message string.
        """
        dep = getattr(old_math, "__deprecation_config__", None)
        assert isinstance(dep, DeprecationConfig)
        assert dep.deprecated_in == "1.0"
        assert dep.remove_in == "2.0"
        assert dep.target is TargetMode.NOTIFY
        msg = getattr(old_math, "__deprecated__", None)
        assert isinstance(msg, str)
        assert "1.0" in msg
        assert "2.0" in msg

    def test_missing_attr_warns(self) -> None:
        """Accessing a name absent from ``__dict__`` emits exactly one ``FutureWarning``.

        ``_DeprecatedModuleWrapper.__getattribute__`` fires for every public name, real or missing.
        ``nonexistent_attr`` is never defined in ``old_math``, so the warning fires and
        the hook then raises ``AttributeError`` (caught by ``getattr``'s default).
        """
        with captured_warnings() as w:
            _ = getattr(old_math, "nonexistent_attr", None)
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)

    def test_missing_attr_warning_content(self) -> None:
        """The warning message includes ``deprecated``, version strings, and the custom message.

        Users rely on the warning text to understand what has changed and where to migrate.
        The message must include the deprecation version, the removal version, and any
        caller-supplied custom text.
        """
        with captured_warnings() as w:
            _ = getattr(old_math, "nonexistent_attr", None)
        msg = str(w[0].message).lower()
        assert "deprecated" in msg
        assert "1.0" in msg
        assert "2.0" in msg
        assert "new_math" in msg

    def test_real_attr_warns(self) -> None:
        """Accessing a real attribute (one already in ``__dict__``) emits a ``FutureWarning``.

        Because the module is deprecated and will be removed, every public attribute access
        must warn — including ``square``, which is a real function defined in the module body.
        ``_DeprecatedModuleWrapper.__getattribute__`` intercepts all public attribute lookups,
        not just missing ones, so callers always receive the deprecation notice.
        """
        with captured_warnings() as w:
            result = old_math.square(4)
        assert result == 16
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)

    def test_legacy_metadata_layout_warns_and_redirects(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Honor module metadata stored only under the pre-v0.13 attribute.

        A rolling process can retain a module wrapper installed by an older pyDeprecate version while current code
        performs attribute access. The wrapper must still warn and resolve a missing name through its replacement.
        """
        mod_name = "_test_legacy_metadata_module_tmp"
        mod = make_tmp_module(mod_name)
        target = make_tmp_module(f"{mod_name}_target")
        target.answer = 42  # type: ignore[attr-defined]
        deprecated_module(mod_name, target=target, **_DEPRS_CASE_MOD_ARGS)
        legacy_config = vars(mod).pop("__deprecation_config__")
        vars(mod)["__deprecated__"] = legacy_config

        with captured_warnings() as caught:
            result = mod.answer  # type: ignore[attr-defined]

        assert result == 42
        assert len(caught) == 1
        assert issubclass(caught[0].category, FutureWarning)

    def test_missing_attr_raises_attribute_error(self) -> None:
        """In-place warn mode re-raises ``AttributeError`` after the warning.

        Mode 1 has no forwarding target, so after emitting the warning the hook raises
        ``AttributeError`` — the same error Python would raise for a missing attribute on a
        plain module.  Callers using ``getattr(mod, name, default)`` receive the default.
        The ``FutureWarning`` must still be emitted even when the lookup ultimately fails.
        """
        with captured_warnings() as w, pytest.raises(AttributeError):
            _ = old_math.truly_missing_attr  # type: ignore[attr-defined]
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)

    def test_dir_does_not_warn(self) -> None:
        """``dir(mod)`` lists the module's real attributes without emitting any warning.

        A developer exploring a deprecated module interactively (e.g. in a REPL, via
        ``dir()``, or via IDE autocompletion) should not be bombarded with warnings just
        for introspecting what is available.  ``dir()`` resolves via ``__dir__``/``__dict__``
        machinery, which the wrapper's ``__getattribute__`` override does not intercept, so no
        ``FutureWarning`` fires and ``square`` is still listed.
        """
        with captured_warnings() as w:
            names = dir(old_math)
        assert "square" in names
        assert len(w) == 0

    def test_repr_does_not_warn(self) -> None:
        """``repr(mod)`` renders the standard module repr without emitting any warning.

        ``repr()`` on a module resolves via the type's ``__repr__``, not through attribute
        lookup on public names, so the deprecation wrapper's ``__getattribute__`` override
        never fires and no ``FutureWarning`` is emitted.
        """
        with captured_warnings() as w:
            text = repr(old_math)
        assert "old_math" in text
        assert len(w) == 0

    def test_vars_does_not_warn(self) -> None:
        """``vars(mod)`` returns the module's ``__dict__`` without emitting any warning.

        Audit tooling and ``find_deprecation_wrappers`` rely on reading ``__deprecation_config__`` via
        ``vars()``/``__dict__`` access specifically so that metadata introspection does not
        trigger the deprecation warning machinery.  ``vars()`` must therefore stay silent.
        """
        with captured_warnings() as w:
            mapping = vars(old_math)
        assert "square" in mapping
        assert len(w) == 0

    def test_hasattr_warns_even_on_success(self) -> None:
        """``hasattr(mod, "square")`` for a real attribute still emits a ``FutureWarning``.

        ``hasattr()`` is implemented in terms of ``getattr()``, which goes through
        ``_DeprecatedModuleWrapper.__getattribute__``.  That hook emits the warning
        unconditionally for every public name *before* checking whether the name resolves,
        so a successful probe still warns exactly once.
        """
        with captured_warnings() as w:
            result = hasattr(old_math, "square")
        assert result is True
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)

    def test_hasattr_warns_even_on_failed_probe(self) -> None:
        """``hasattr(mod, "missing_name")`` for a nonexistent attribute still emits a ``FutureWarning``.

        This is the documented, intentional asymmetry versus ``deprecated_instance()``: because
        ``_DeprecatedModuleWrapper.__getattribute__`` warns unconditionally before resolving the
        name, a *failed* ``hasattr()`` probe still triggers the warning even though it ultimately
        returns ``False``.  This is expected behavior for the module-wrapper design, not a bug.
        """
        with captured_warnings() as w:
            result = hasattr(old_math, "definitely_not_a_real_attr")
        assert result is False
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)


class TestStarImport:
    """``from old_math import *`` still triggers the deprecation warning for each pulled name."""

    def test_emits_future_warning(self) -> None:
        """A star-import of a deprecated module emits a ``FutureWarning`` for each public name pulled in.

        ``from tests.collections.modules.old_math import *`` binds every public name from the module's
        namespace (here, ``deprecate`` and ``square``) into the importing scope.  CPython implements the
        star-import via the ``IMPORT_STAR`` bytecode, which calls ``getattr(module, name)`` for each name
        being copied — routing through ``_DeprecatedModuleWrapper.__getattribute__`` exactly like any other
        attribute access — so the warning still fires, once per pulled-in public name.  This is the shipped,
        intended behavior for this design, not an omission.  The statement is executed via ``exec()`` into a
        throwaway namespace (rather than a literal ``import *`` in this function body) so it stays compliant
        with the project's "no local imports inside test functions" rule while still exercising the real
        ``IMPORT_STAR`` bytecode path.
        """
        namespace: dict[str, object] = {}
        with captured_warnings() as caught:
            exec("from tests.collections.modules.old_math import *", namespace)  # noqa: S102 -- star-import under test, not arbitrary code execution
        pulled = [name for name in namespace if not name.startswith("_")]
        assert sorted(pulled) == ["deprecate", "square"]
        assert [w.category for w in caught] == [FutureWarning] * len(pulled)
        square_fn: Any = namespace["square"]
        assert square_fn(4) == 16


#: Repository root, put on ``sys.path`` of a fresh interpreter so it can import the ``tests`` fixture modules.
_REPO_ROOT = Path(__file__).resolve().parents[2]


class TestDerivedAll:
    """A redirect shim without its own ``__all__`` exports exactly the target's names."""

    @pytest.mark.parametrize(
        "shim", [pytest.param(old_sinks, id="star-import"), pytest.param(old_sinks_lazy, id="type-checking-import")]
    )
    def test_star_import_of_shim_binds_target_names(self, shim: types.ModuleType) -> None:
        """``from old_path import *`` binds the target's ``__all__`` names, identical to the new objects.

        A user script written before the move still does ``from old_sinks import *``. The shim's own namespace also
        holds ``deprecated_module`` and the ``new_sinks`` module it imported, and the ``TYPE_CHECKING`` shim holds no
        copied names at all, so a star import driven by the shim's ``__dict__`` would hand the script the wrong
        names. The derived ``__all__`` makes both shim shapes export the target's names, and each bound name is the
        object the new module holds.
        """
        namespace: dict[str, object] = {}
        with captured_warnings() as caught:
            exec(f"from {shim.__name__} import *", namespace)  # noqa: S102 -- star-import under test, not arbitrary code execution
        bound = sorted(name for name in namespace if not (name.startswith("__") and name.endswith("__")))
        assert bound == sorted(new_sinks.__all__)
        assert all(namespace[name] is getattr(new_sinks, name) for name in bound)
        assert [w.category for w in caught] == [FutureWarning] * len(bound)

    def test_shim_keeps_its_own_names_next_to_target_names(self) -> None:
        """A shim that still defines names of its own exports them after the target's names, without tooling imports.

        ``old_sinks_mixed`` keeps ``legacy_writer`` and ``DEFAULT_DELIMITER``, which have no replacement. Before the
        derived ``__all__`` existed, a star import of the shim bound them, so dropping them would break scripts that
        still use them. Its other names are tooling (``annotations``, ``TYPE_CHECKING``, ``deprecated_module`` and
        the imported ``new_sinks`` module) and are left out, as Python itself would export them.
        """
        exported = vars(old_sinks_mixed)["__all__"]
        assert exported == [*new_sinks.__all__, "DEFAULT_DELIMITER", "legacy_writer"]
        namespace: dict[str, object] = {}
        with captured_warnings():
            exec("from tests.collections.modules.old_sinks_mixed import *", namespace)  # noqa: S102 -- star-import under test, not arbitrary code execution
        legacy: Any = namespace["legacy_writer"]
        assert legacy([[1, 2]]) == ["1;2"]

    def test_shim_all_copies_target_all(self) -> None:
        """The derived ``__all__`` equals the target's ``__all__``, as a separate list.

        The shim must not share the target's list object: a later edit to one module's ``__all__`` would otherwise
        change the other module's exports as well.
        """
        # `__all__` is set at runtime by deprecated_module, so type checkers do not know it.
        assert old_sinks.__all__ == new_sinks.__all__  # type: ignore[attr-defined]
        assert old_sinks.__all__ is not new_sinks.__all__  # type: ignore[attr-defined]

    def test_target_without_all_exports_its_public_names(self) -> None:
        """A target without ``__all__`` gives the shim its public names, mirroring a star import of the target.

        ``new_utils`` defines no ``__all__``, so Python's own star import of it would bind its public names. The
        shim exports the same set, so the old path and the new path agree on what ``import *`` binds.
        """
        assert sorted(old_utils.__all__) == ["add", "multiply"]  # type: ignore[attr-defined]

    def test_reading_derived_all_does_not_warn(self) -> None:
        """Reading ``__all__`` stays silent; only the names a star import then fetches warn.

        Tools such as IDE indexers and ``pydoc`` read ``__all__`` on every module they visit. A warning for that
        read would blame the tool instead of the caller that still uses the old path.
        """
        with captured_warnings() as caught:
            exported = old_sinks.__all__  # type: ignore[attr-defined]
        assert exported
        assert caught == []

    def test_own_all_is_kept(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A shim that defines its own ``__all__`` keeps it unchanged.

        A maintainer who lists the old names by hand, for example to drop a name that has no replacement, has made
        an explicit choice; ``deprecated_module`` must not replace that list with the target's.
        """
        mod = make_tmp_module("_test_derived_all_own_tmp")
        mod.__all__ = ["CSVSink"]  # type: ignore[attr-defined]
        deprecated_module(mod.__name__, target=new_sinks, **_DEPRS_CASE_MOD_ARGS)
        assert vars(mod)["__all__"] == ["CSVSink"]

    def test_non_module_target_gets_no_all(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A class passed as ``target`` only names the replacement, so the module gets no ``__all__``.

        Some callers pass the replacement class instead of its module to get "in favor of `CSVSink`" in the warning.
        Such a target is never forwarded to and has no export list, so deriving one from it would invent exports;
        the install must also not fail on objects without a ``__dict__``.
        """
        mod = make_tmp_module("_test_derived_all_class_target_tmp")
        class_target: Any = new_sinks.CSVSink
        deprecated_module(mod.__name__, target=class_target, **_DEPRS_CASE_MOD_ARGS)
        assert "__all__" not in vars(mod)

    def test_in_place_module_gets_no_all(self) -> None:
        """A deprecation without ``target`` leaves the module without ``__all__``.

        An in-place deprecation has no replacement module to derive names from; its star import keeps exporting
        the module's own public names, as ``TestStarImport`` shows.
        """
        assert "__all__" not in vars(old_math)

    def test_explicit_exports_skip_in_place_removal(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A module can omit a removed name from star imports while retaining its binding.

        During migration the module still defines both names. An explicit export list lets users import the
        remaining public API without Python fetching the removed attribute.
        """
        mod = make_tmp_module("_test_in_place_removal")
        vars(mod).update(gone=1, kept=2, __all__=["kept"])
        deprecated_module(mod.__name__, attrs_mapping={"gone": None}, num_warns=0, **_DEPRS_CASE_MOD_ARGS)
        namespace: dict[str, object] = {}
        exec(f"from {mod.__name__} import *", namespace)  # noqa: S102 -- exercise Python's import protocol
        assert {k: v for k, v in namespace.items() if k != "__builtins__"} == {"kept": 2}
        assert not hasattr(mod, "gone")

    @pytest.mark.parametrize(
        ("hidden", "mapping"),
        [
            pytest.param("removed", {"removed": None}, id="removed-by-mapping"),
            pytest.param("__version__", {}, id="target-only-dunder"),
        ],
    )
    def test_skips_unavailable_exports(
        self, make_tmp_module: Callable[..., types.ModuleType], hidden: str, mapping: dict[str, str | None]
    ) -> None:
        """Unavailable exports do not abort a redirect shim's star import.

        A replacement may still export a name deliberately removed from the shim or a dunder that describes the
        replacement alone. A consumer importing the old module's public surface still needs the remaining names.
        """
        shim = make_tmp_module("_test_unavailable_export_old")
        target = make_tmp_module("_test_unavailable_export_new")
        vars(target).update({"__all__": [hidden, "live"], hidden: 1, "live": 2})
        vars(shim)["legacy"] = 3
        deprecated_module(shim.__name__, target=target, attrs_mapping=mapping, num_warns=0, **_DEPRS_CASE_MOD_ARGS)

        namespace: dict[str, object] = {}
        exec(f"from {shim.__name__} import *", namespace)  # noqa: S102 -- exercise Python's import protocol
        assert {k: v for k, v in namespace.items() if k != "__builtins__"} == {"live": 2, "legacy": 3}
        assert not hasattr(shim, hidden)

    def test_loads_declared_package_child(
        self, make_tmp_module: Callable[..., types.ModuleType], tmp_path: Path
    ) -> None:
        """A plain shim can star-import an unloaded child from its replacement package.

        Package authors can list submodules without importing them in the package body. Redirect registration
        should stay lazy, and the first star import through the old module should load the declared child.
        """
        shim = make_tmp_module("_test_package_export_old")
        target = make_tmp_module("_test_package_export_new")
        vars(target).update(__path__=[str(tmp_path)], __all__=["child"])
        (tmp_path / "child.py").write_text("value = 42\n", encoding="utf-8")
        child_name = f"{target.__name__}.child"
        deprecated_module(shim.__name__, target=target, num_warns=0, **_DEPRS_CASE_MOD_ARGS)
        assert child_name not in sys.modules

        namespace: dict[str, object] = {}
        try:
            exec(f"from {shim.__name__} import *", namespace)  # noqa: S102 -- exercise Python's import protocol
            assert namespace["child"] is sys.modules[child_name]
            assert getattr(namespace["child"], "value") == 42
        finally:
            sys.modules.pop(child_name, None)

    def test_child_error_does_not_fall_back_to_shim(
        self, make_tmp_module: Callable[..., types.ModuleType], tmp_path: Path
    ) -> None:
        """An error inside a declared child remains visible to the caller.

        A faulty replacement child can raise AttributeError during import. Returning a stale value from the shim's
        own fallback hook would hide the actual failure and make the result depend on which path the caller used.
        """
        shim = make_tmp_module("_test_package_error_old")
        target = make_tmp_module("_test_package_error_new")
        vars(target).update(__path__=[str(tmp_path)], __all__=["child"])
        vars(shim)["__getattr__"] = new_sinks.LazyExports(child="stale")
        (tmp_path / "child.py").write_text('raise AttributeError("child initialization failed")\n', encoding="utf-8")
        with pytest.warns(UserWarning, match="chaining"):
            deprecated_module(shim.__name__, target=target, num_warns=0, **_DEPRS_CASE_MOD_ARGS)

        with pytest.raises(AttributeError, match="child initialization failed"):
            getattr(shim, "child")
        assert f"{target.__name__}.child" not in sys.modules

    def test_defers_the_target_export_hook(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A replacement's dynamic export list participates when the shim is used.

        Some modules use PEP 562 to delay loading exports. Registering the redirect does not run that hook.
        An explicitly exported private name can still be resolved before anyone reads the shim's export list.
        """
        shim = make_tmp_module("_test_lazy_target_old")
        target = make_tmp_module("_test_lazy_target_new")
        lookup = new_sinks.LazyExports(_private=42)
        vars(target)["__getattr__"] = lookup
        deprecated_module(shim.__name__, target=target, **_DEPRS_CASE_MOD_ARGS)
        assert lookup.lookups == []

        with pytest.warns(FutureWarning, match=shim.__name__):
            assert getattr(shim, "_private") == 42
        assert getattr(shim, "__all__") == ["_private"]
        assert lookup.lookups == ["__all__", "_private"]

    def test_preserves_the_shims_export_hook(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A shim that provides its own export list dynamically keeps that list.

        A module may serve just its legacy value through an export hook even when the replacement offers more
        names. No hook needs to run during installation. A star import should honor the explicit list.
        """
        shim = make_tmp_module("_test_lazy_source_old")
        target = make_tmp_module("_test_lazy_source_new")
        lookup = new_sinks.LazyExports(legacy=42)
        vars(shim)["__getattr__"] = lookup
        vars(target)["live"] = 3
        with pytest.warns(UserWarning, match="chaining"):
            deprecated_module(shim.__name__, target=target, num_warns=0, **_DEPRS_CASE_MOD_ARGS)
        assert lookup.lookups == []

        namespace: dict[str, object] = {}
        exec(f"from {shim.__name__} import *", namespace)  # noqa: S102 -- exercise Python's import protocol
        assert {k: v for k, v in namespace.items() if k != "__builtins__"} == {"legacy": 42}

    def test_export_hook_can_read_private_storage(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """An export hook can read the shim's private export-list storage.

        A module may return a list stored on itself from its dynamic export hook. Resolving those private storage
        attributes must not call that same hook again to decide which names are public.
        """
        shim = make_tmp_module("_test_export_storage_old")
        target = make_tmp_module("_test_export_storage_new")
        exports = ["legacy"]
        vars(shim).update(__getattr__=new_sinks.LocalExportList(shim), _export_names=exports, legacy=42)
        with pytest.warns(UserWarning, match="chaining"):
            deprecated_module(shim.__name__, target=target, num_warns=0, **_DEPRS_CASE_MOD_ARGS)

        assert getattr(shim, "__all__") is exports
        assert getattr(shim, "_export_names") is exports

    def test_derives_index_only_target_exports(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Derived exports follow Python's index-based star-import protocol.

        The replacement uses an export sequence with an indexing method but no iterator. Python can import its
        declared public name, and the redirect shim should expose the same value.
        """
        shim = make_tmp_module("_test_index_only_target_old")
        target = make_tmp_module("_test_index_only_target_new")
        vars(target).update(__all__=new_sinks.IndexedExports(["live"]), live=42)
        deprecated_module(shim.__name__, target=target, num_warns=0, **_DEPRS_CASE_MOD_ARGS)

        namespace: dict[str, object] = {}
        exec(f"from {shim.__name__} import *", namespace)  # noqa: S102 -- exercise Python's import protocol
        assert namespace["live"] == 42

    def test_keeps_legacy_values_without_probing_them(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Legacy values remain exportable even when origin lookup would execute code.

        The old module still owns a class with a metaclass that refuses dynamic origin lookups and a deprecated
        constant proxy. Both remain accessible through a star import while the imported factory stays hidden.
        """
        shim = make_tmp_module("_test_legacy_exports_old")
        target = make_tmp_module("_test_legacy_exports_new")
        legacy_class = make_module_raising_class(ModuleRaisingGetattributeMeta)
        legacy_proxy = deprecated_instance(["row"], **_DEPRS_CASE_MOD_ARGS)
        vars(shim).update(Legacy=legacy_class, LEGACY=legacy_proxy, deprecated_module=deprecated_module)
        deprecated_module(shim.__name__, target=target, num_warns=0, **_DEPRS_CASE_MOD_ARGS)

        namespace: dict[str, object] = {}
        exec(f"from {shim.__name__} import *", namespace)  # noqa: S102 -- exercise Python's import protocol
        assert namespace["Legacy"] is legacy_class
        assert namespace["LEGACY"] is legacy_proxy
        assert "deprecated_module" not in namespace

    def test_chaining_warning_error_leaves_shim_unmodified(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """A failed installation leaves the module ready for a clean retry.

        Treat the advisory about chaining an existing hook as an error. The original module class and dictionary
        should still be intact so a caller can retry with the intended warning policy.
        """
        shim = make_tmp_module("_test_chain_error_old")
        target = make_tmp_module("_test_chain_error_new")
        vars(shim)["__getattr__"] = new_sinks.LazyExports(legacy=42)
        before = vars(shim).copy()
        with warnings.catch_warnings():
            warnings.simplefilter("error", UserWarning)
            with pytest.raises(UserWarning, match="chaining"):
                deprecated_module(shim.__name__, target=target, **_DEPRS_CASE_MOD_ARGS)
        assert type(shim) is types.ModuleType
        assert vars(shim) == before

        with pytest.warns(UserWarning, match="chaining"):
            deprecated_module(shim.__name__, target=target, **_DEPRS_CASE_MOD_ARGS)
        assert isinstance(vars(shim)["__deprecation_config__"], DeprecationConfig)


class TestPrivateNamesListedInAll:
    """A private name is forwarded and warns only when the shim's ``__all__`` lists it."""

    @pytest.mark.parametrize(
        "sequence",
        [pytest.param(UserList, id="user-list"), pytest.param(new_sinks.IndexedExports, id="index-only")],
    )
    def test_preserves_explicit_sequences(
        self, make_tmp_module: Callable[..., types.ModuleType], sequence: Callable[[list[str]], object]
    ) -> None:
        """Private routing honors the sequence protocols that Python accepts for star import.

        A module can expose a sequence wrapper or an index-only object instead of using a built-in list. The
        redirect should keep the exact sequence and still warn and forward the listed private name.
        """
        shim = make_tmp_module("_test_sequence_exports_old")
        target = make_tmp_module("_test_sequence_exports_new")
        exported = sequence(["_helper"])
        vars(shim)["__all__"] = exported
        vars(target)["_helper"] = 42
        deprecated_module(shim.__name__, target=target, **_DEPRS_CASE_MOD_ARGS)
        assert getattr(shim, "__all__") is exported

        namespace: dict[str, object] = {}
        with pytest.warns(FutureWarning, match=shim.__name__):
            exec(f"from {shim.__name__} import *", namespace)  # noqa: S102 -- exercise Python's import protocol
        assert namespace["_helper"] == 42

    def test_listed_private_name_forwards_and_warns(self) -> None:
        """``old_sinks_lazy._format_row`` resolves on the target and warns like a public name.

        ``new_sinks.__all__`` lists ``_format_row``, so it is part of the module's exported surface. Code that still
        imports it from the old path must keep working and must be told about the move.
        """
        with captured_warnings() as caught:
            helper = old_sinks_lazy._format_row  # type: ignore[attr-defined]
        assert helper is new_sinks._format_row
        assert [w.category for w in caught] == [FutureWarning]

    def test_listed_private_name_copied_by_star_import_warns(self) -> None:
        """A listed private name that the star import copied into the shim still warns on access.

        The star-import shim already holds ``_format_row`` in its namespace, so no forwarding is needed, but the
        access is still a use of the old path and must be reported like any public name.
        """
        with captured_warnings() as caught:
            helper = old_sinks._format_row  # type: ignore[attr-defined]
        assert helper is new_sinks._format_row
        assert [w.category for w in caught] == [FutureWarning]

    @pytest.mark.parametrize(
        "shim", [pytest.param(old_sinks, id="star-import"), pytest.param(old_sinks_lazy, id="type-checking-import")]
    )
    def test_unlisted_private_name_is_not_forwarded(self, shim: types.ModuleType) -> None:
        """``_escape_cell`` is not in ``__all__``, so the shim raises ``AttributeError`` without a warning.

        A private name outside ``__all__`` was never part of the module's exported surface. Forwarding it would
        silently extend the old path's contract, so the lookup fails exactly as it would on a plain module.
        """
        with captured_warnings() as caught, pytest.raises(AttributeError):
            _ = shim._escape_cell
        assert caught == []

    def test_unlisted_private_name_survives_failing_export_derivation(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """An unlisted private read keeps its local value when the target's export list cannot be read.

        A redirect shim without ``__all__`` derives its export list from the target on demand. When the target's
        module ``__getattr__`` raises something other than ``AttributeError`` for ``__all__``, the shim has no usable
        list, so no private name is listed: ``shim._cache`` must keep the ordinary lookup it had before the shim
        derived exports. A star import still needs the list and still reports the failure.
        """
        shim = make_tmp_module("_test_failing_exports_old")
        target = make_tmp_module("_test_failing_exports_new")
        vars(shim)["_cache"] = 7
        vars(target)["__getattr__"] = refuse_module_attribute
        deprecated_module(shim.__name__, target=target, **_DEPRS_CASE_MOD_ARGS)

        with captured_warnings() as caught:
            assert shim._cache == 7  # type: ignore[attr-defined]
        assert caught == []
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with pytest.raises(RuntimeError, match="__all__"):
                exec(f"from {shim.__name__} import *", {})  # noqa: S102 -- exercise Python's import protocol

    def test_dunder_lookups_stay_silent(self) -> None:
        """Dunder lookups never warn and never reach the target.

        Import machinery and introspection read ``__name__``, ``__spec__`` and ``__file__`` on every module; those
        must describe the shim itself and must not report a deprecation.
        """
        with captured_warnings() as caught:
            name = old_sinks_lazy.__name__
            spec = old_sinks_lazy.__spec__
        assert name == "tests.collections.modules.old_sinks_lazy"
        assert spec is not None
        assert spec.name == name
        assert caught == []


@pytest.mark.subprocess
class TestOldPathPickles:
    """A pickle that names a class by its old module path loads through the shim."""

    @staticmethod
    def _load_old_path_pickle(filter_action: str) -> str:
        """Unpickle a ``CSVSink`` instance saved under ``old_sinks`` in a fresh interpreter and report the outcome."""
        blob = pickle.dumps(new_sinks.CSVSink("rows.csv"), protocol=2).replace(
            b"tests.collections.modules.new_sinks", b"tests.collections.modules.old_sinks"
        )
        code = (
            "import pickle, sys, warnings\n"
            f"sys.path.insert(0, {str(_REPO_ROOT)!r})\n"
            f"warnings.simplefilter({filter_action!r}, FutureWarning)\n"
            "try:\n"
            f"    obj = pickle.loads({blob!r})\n"
            "except FutureWarning:\n"
            "    print('FutureWarning')\n"
            "else:\n"
            "    print(type(obj).__module__, obj.file_name)\n"
        )
        return run_isolated_python(code)

    def test_loads_in_fresh_process(self) -> None:
        """A pickle saved before the move loads as the new class, importing the shim on the way.

        Long-lived data, such as cached results on disk, still names ``old_sinks.CSVSink``. A fresh process loading
        it imports the old path first, so the shim must resolve the class and the state must survive.
        """
        assert self._load_old_path_pickle("ignore") == "tests.collections.modules.new_sinks rows.csv"

    def test_error_filter_blocks_load(self) -> None:
        """With ``FutureWarning`` turned into an error, loading an old-path pickle raises the deprecation warning.

        Test suites often run with warnings as errors. Unpickling reads the class from the old path, which is a use
        of the deprecated module, so the load fails until the caller filters the warning or re-saves the data under
        the new path. This test records that documented behaviour.
        """
        assert self._load_old_path_pickle("error") == "FutureWarning"


class TestMode2Redirect:
    """``deprecated_module()`` with a target module forwards attribute lookups to that module."""

    def test_add_warns_and_returns(self) -> None:
        """``old_utils.add`` warns and returns the result forwarded from ``new_utils.add``.

        The deprecated module emits a ``FutureWarning`` and then transparently delegates the
        attribute lookup to ``new_utils``, so ``old_utils.add(2, 3)`` must return ``5``.
        """
        with captured_warnings() as w:
            result = old_utils.add(2, 3)  # type: ignore[attr-defined]
        assert result == 5
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)

    def test_multiply_warns_and_returns(self) -> None:
        """``old_utils.multiply`` warns and delegates to ``new_utils.multiply``.

        Every attribute access on the deprecated redirect module emits a warning, regardless
        of which attribute is requested.  The forwarded call must produce the correct result.
        """
        with captured_warnings() as w:
            result = old_utils.multiply(3, 4)  # type: ignore[attr-defined]
        assert result == 12
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)

    def test_missing_on_target_raises(self) -> None:
        """Accessing a name absent from the target module raises ``AttributeError``.

        ``new_utils`` defines only ``add`` and ``multiply``.  Any other name should raise
        ``AttributeError`` after emitting the warning.  The ``FutureWarning`` must be issued
        before the ``AttributeError`` propagates.
        """
        with captured_warnings() as w, pytest.raises(AttributeError):
            _ = old_utils.not_on_new_utils  # type: ignore[attr-defined]
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)

    def test_target_stored_as_module_object(self) -> None:
        """``DeprecationConfig.target`` is the redirect module object when one is provided.

        Mode 2 stores the actual ``types.ModuleType`` in ``__deprecation_config__.target`` so that
        audit tools and report generators can render the redirect destination by name directly
        from the metadata.
        """
        dep = getattr(old_utils, "__deprecation_config__", None)
        assert isinstance(dep, DeprecationConfig)
        assert dep.target is new_utils


class TestAttrsMapping:
    """``deprecated_module()`` with ``attrs_mapping`` redirects listed names selectively."""

    @pytest.fixture(autouse=True)
    def _mapped_module(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Register a fresh temporary module with an ``old_fn`` -> ``new_fn`` mapping before each test."""
        self._mod_name = "_test_attrs_map_tmp"
        mod = make_tmp_module(self._mod_name)
        mod.new_fn = lambda x: x * 10  # type: ignore[attr-defined]
        deprecated_module(self._mod_name, attrs_mapping={"old_fn": "new_fn"}, **_DEPRS_CASE_MOD_ARGS)

    def test_mapped_attr_warns_and_returns(self) -> None:
        """Accessing a mapped attribute emits a ``FutureWarning`` and returns the redirected value.

        ``attrs_mapping={"old_fn": "new_fn"}`` means ``mod.old_fn`` should warn and then
        return whatever ``mod.new_fn`` is.  The value ``new_fn(5)`` should therefore be ``50``.
        """
        mod = sys.modules[self._mod_name]
        with captured_warnings() as w:
            fn = mod.old_fn  # type: ignore[attr-defined]
        result = fn(5)
        assert result == 50
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)

    def test_unmapped_attr_raises(self) -> None:
        """Accessing an attribute not in ``attrs_mapping`` raises ``AttributeError``.

        Per-attribute mapping mode only forwards names explicitly listed in the mapping.
        All other names are treated as missing and raise ``AttributeError`` after warning.
        The ``FutureWarning`` must be issued even when the lookup ultimately fails.
        """
        mod = sys.modules[self._mod_name]
        with captured_warnings() as w, pytest.raises(AttributeError):
            _ = mod.not_mapped  # type: ignore[attr-defined]
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)

    def test_none_value_in_mapping_raises(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A ``None`` value in ``attrs_mapping`` signals "warn but do not redirect".

        When the mapping value is ``None`` the hook emits the warning and then raises
        ``AttributeError``, giving the caller no forwarded object.
        """
        mod_name = "_test_none_val_tmp"
        make_tmp_module(mod_name)
        deprecated_module(mod_name, attrs_mapping={"gone_fn": None}, **_DEPRS_CASE_MOD_ARGS)
        mod = sys.modules[mod_name]
        with captured_warnings() as w, pytest.raises(AttributeError):
            _ = mod.gone_fn  # type: ignore[attr-defined]
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)


class TestAuditDiscoversModule:
    """``find_deprecation_wrappers()`` must detect a deprecated module."""

    def test_finds_one_result(self) -> None:
        """Scanning a deprecated module with ``recursive=False`` returns exactly one result.

        ``find_deprecation_wrappers`` should discover the ``__deprecation_config__`` attribute set by
        ``deprecated_module()`` and return a single ``DeprecationWrapperInfo`` for the module
        itself, without scanning callable members.
        """
        results = find_deprecation_wrappers(old_math, recursive=False)
        assert len(results) == 1

    def test_result_deprecated_in(self) -> None:
        """The discovered result carries the correct ``deprecated_in`` version string."""
        results = find_deprecation_wrappers(old_math, recursive=False)
        assert results[0].deprecated_info.deprecated_in == "1.0"

    def test_result_remove_in(self) -> None:
        """The discovered result carries the correct ``remove_in`` version string."""
        results = find_deprecation_wrappers(old_math, recursive=False)
        assert results[0].deprecated_info.remove_in == "2.0"

    def test_result_api_type(self) -> None:
        """The discovered result has ``api_type == "module"`` so report tools can identify it."""
        results = find_deprecation_wrappers(old_math, recursive=False)
        assert results[0].api_type == "module"

    def test_result_target_is_notify_for_inplace(self) -> None:
        """``DeprecationConfig.target`` is ``TargetMode.NOTIFY`` when no redirect module is given."""
        results = find_deprecation_wrappers(old_math, recursive=False)
        assert results[0].deprecated_info.target is TargetMode.NOTIFY

    def test_tmp_module_discovered(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A dynamically created deprecated module is also discovered by the audit scanner."""
        mod_name = "_test_audit_discover_tmp"
        mod = make_tmp_module(mod_name)
        deprecated_module(mod_name, deprecated_in="2.0", remove_in="3.0")
        results = find_deprecation_wrappers(mod, recursive=False)
        assert len(results) == 1
        assert results[0].deprecated_info.deprecated_in == "2.0"


class TestModuleReportLabel:
    """A deprecated module renders as its bare module name — never a ``(module)`` sentinel.

    Regression guard for the audit rendering bug where ``_scan_module_meta`` stored the sentinel
    ``function="(module)"``.  Because ``_format_report_symbol`` concatenates ``module.function`` and
    the expiry error formatters inlined ``Callable `{info.function}``, a deprecated module surfaced as
    the malformed ``tests.collections.modules.old_math.(module)`` in report rows and as
    ``Callable `(module)``` in expiry messages.  A real CI audit gate that reports an expired module
    must name the module cleanly so a maintainer can find and delete it, and must call it a *Module*
    rather than a *Callable*.  These tests pin the fixture module ``old_math``
    (``deprecated_in="1.0"``, ``remove_in="2.0"``) to the clean fully-qualified rendering across the
    report symbol, the generated report table, and both the batch and single-wrapper expiry paths.
    """

    _MODULE_LABEL = "tests.collections.modules.old_math"

    def test_report_symbol_is_bare_module_name(self) -> None:
        """``_format_report_symbol`` renders the module name with no ``(module)`` suffix or trailing dot."""
        info = find_deprecation_wrappers(old_math, recursive=False)[0]
        assert _format_report_symbol(info) == self._MODULE_LABEL

    def test_wrapper_function_field_is_empty(self) -> None:
        """The module's ``function`` field is the empty sentinel, so nothing can concatenate ``(module)``."""
        info = find_deprecation_wrappers(old_math, recursive=False)[0]
        assert info.function == ""

    def test_batch_expiry_message_names_module(self) -> None:
        """``validate_deprecation_expiry`` reports the expired module as ``Module `<name>```.

        Running the batch CI gate at a version at or past ``remove_in="2.0"`` must flag the module and
        phrase the message with the ``Module`` noun and the clean fully-qualified name — never the
        ``Callable `(module)``` form that the sentinel produced before the fix.
        """
        expired = validate_deprecation_expiry(old_math, "2.0", recursive=False)
        assert expired == [
            f"Module `{self._MODULE_LABEL}` was scheduled for removal in version 2.0"
            " but still exists in version 2.0. Please delete this deprecated code."
        ]


class TestReloadSurvival:
    """Reloading a deprecated module must preserve ``__deprecation_config__`` and the ``__class__``-based wrapper."""

    def test_deprecated_survives_reload(self) -> None:
        """After ``importlib.reload()``, the module still has ``__deprecation_config__``.

        ``importlib.reload()`` reuses the same module object; ``__deprecation_config__`` and ``__class__``
        survive unchanged because ``deprecated_module(__name__, ...)`` is called again at the bottom
        of the module body.  The idempotency guard short-circuits that second call — config is NOT
        re-installed.  Note: editing ``deprecated_in``/``remove_in``/``message`` and reloading keeps the
        stale config because the guard exits before overwriting it, but a mismatched second call now
        emits a ``UserWarning`` rather than dropping the reconfiguration silently.
        """
        importlib.reload(old_math)
        assert isinstance(getattr(old_math, "__deprecation_config__", None), DeprecationConfig)

    def test_attr_access_survives_reload(self) -> None:
        """After ``importlib.reload()``, any public attribute access still emits ``FutureWarning``."""
        importlib.reload(old_math)
        with captured_warnings() as w:
            _ = getattr(old_math, "nonexistent_after_reload", None)
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)


class TestStacklevel:
    """The warning ``filename`` must point at the call site, not at ``module.py`` internals."""

    def test_warning_filename_points_to_test(self) -> None:
        """``w[0].filename`` should reference this test file, not ``deprecate/module.py``.

        When a user accesses any attribute on a deprecated module the warning location displayed
        by Python must be the user's source line — not a line inside pyDeprecate's implementation.
        The level is measured when the warning fires, so the helper frame between
        ``__getattribute__`` and ``warnings.warn`` is skipped like every other pyDeprecate frame.
        """
        with captured_warnings() as w:
            _ = getattr(old_math, "stacklevel_check_attr", None)
        assert len(w) == 1
        # The filename must be this test file, not the deprecate implementation module.
        assert "test_module_deprecation" in w[0].filename
        assert "module.py" not in w[0].filename


class TestGuard:
    """``deprecated_module()`` raises ``ValueError`` for unknown module names."""

    def test_raises_for_unknown_module(self) -> None:
        """Passing a name not in ``sys.modules`` raises ``ValueError`` immediately.

        This guard prevents silent misuse where a typo in the module name would install the
        hook on nothing, leaving the real module undeprecated.
        """
        with pytest.raises(ValueError, match="not in `sys.modules`"):
            deprecated_module("_definitely_not_registered_xyz", **_DEPRS_CASE_MOD_ARGS)

    def test_raises_for_self_target(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Passing the module itself as ``target`` raises ``ValueError`` before any wrapper is installed.

        A caller may mistakenly pass ``target=sys.modules[__name__]`` (for example after copy-pasting
        a redirect recipe).  A self-redirect would make every missing-attribute lookup forward back
        into the same wrapper, recursing until the interpreter hits its recursion limit.  The guard
        must reject this up front with a ``ValueError`` naming the offending module, so the mistake
        surfaces at decoration time rather than as an obscure runtime ``RecursionError``.
        """
        mod_name = "_test_self_target_tmp"
        mod = make_tmp_module(mod_name)
        with pytest.raises(ValueError, match=rf"`target`.*{mod_name}.*itself"):
            deprecated_module(mod_name, target=mod, **_DEPRS_CASE_MOD_ARGS)


class TestMessageTemplateValidation:
    """``deprecated_module()`` validates ``message_template`` at decoration time, matching the other 4 factories.

    Before this validation existed, a bare ``%``-conversion crashed with a raw ``TypeError`` or silently
    dumped the whole substitution mapping into the warning text, and an unknown ``%(name)s`` placeholder
    raised a cryptic ``KeyError`` at the first warn emit rather than a clear, immediate error.
    """

    def test_bare_percent_conversion_raises_value_error(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A literal ``%`` not part of a ``%(name)s`` placeholder raises ``ValueError`` at decoration time.

        Before validation, ``"migrate now, 50% faster" % args`` crashed with a raw ``TypeError`` at the
        first warn emit — long after the mistake was made — instead of failing loudly where the caller
        can see it.
        """
        mod_name = "_test_bare_percent_tmp"
        make_tmp_module(mod_name)
        with pytest.raises(ValueError, match="bare `%`-conversion"):
            deprecated_module(mod_name, message_template="migrate now, 50% faster", **_DEPRS_CASE_MOD_ARGS)

    def test_unknown_placeholder_raises_value_error(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """An unknown ``%(name)s`` placeholder raises ``ValueError``, not a raw ``KeyError``.

        Before validation, ``"%(bad_key)s" % args`` raised a bare ``KeyError('bad_key')`` at the first
        warn emit, with no indication of which placeholders were actually available.
        """
        mod_name = "_test_bad_placeholder_tmp"
        make_tmp_module(mod_name)
        with pytest.raises(ValueError, match="Invalid message_template"):
            deprecated_module(mod_name, message_template="%(bad_key)s", **_DEPRS_CASE_MOD_ARGS)

    @pytest.mark.parametrize("with_target", [pytest.param(False, id="notify"), pytest.param(True, id="redirect")])
    def test_valid_cross_mode_placeholders_render(
        self, make_tmp_module: Callable[..., types.ModuleType], with_target: bool
    ) -> None:
        """Render every globally valid placeholder for either module warning shape.

        Module deprecation shares the public custom-template vocabulary with callable and proxy factories. A
        placeholder that does not apply to the chosen mode must therefore render empty rather than raise ``KeyError``.
        """
        mod_name = f"_test_cross_placeholder_{with_target}"
        mod = make_tmp_module(mod_name)
        target = make_tmp_module(f"{mod_name}_target") if with_target else None

        deprecated_module(
            mod_name,
            target=target,
            message_template="%(target_path)s|%(argument_map)s",
            **_DEPRS_CASE_MOD_ARGS,
        )

        expected_target = target.__name__ if target is not None else ""
        assert mod.__deprecated__ == f"{expected_target}|"  # type: ignore[attr-defined]


class TestMissingDeprecatedIn:
    """The missing-``deprecated_in`` notice of ``deprecated_module()`` follows the other factories.

    A custom ``message_template`` supplies the notice and suppresses the missing-version warning at installation.
    An explicit ``remove_in`` still sets the deadline for expiry audits.
    """

    def test_empty_deprecated_in_warns(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """An empty ``deprecated_in`` emits one ``UserWarning`` at the call so the gap surfaces while developing."""
        mod_name = "_test_missing_version_tmp"
        make_tmp_module(mod_name)
        with pytest.warns(UserWarning, match=r"no `deprecated_in` set") as caught:
            deprecated_module(mod_name, remove_in="2.0")
        assert len([w for w in caught if issubclass(w.category, UserWarning)]) == 1

    def test_message_template_silences_notice_and_keeps_expiry(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """A custom notice suppresses the missing-version warning and preserves an explicit removal deadline.

        Maintainers can explain the migration in their own words and still rely on CI to flag the module
        once the package reaches its removal version.
        """
        mod_name = "_test_missing_version_template_tmp"
        mod = make_tmp_module(mod_name)
        with captured_warnings() as caught:
            deprecated_module(mod_name, message_template="`%(source_name)s` moved, see the guide.", remove_in="2.0")
        assert not caught
        assert validate_deprecation_expiry(mod, "1.9", recursive=False) == []
        assert validate_deprecation_expiry(mod, "2.0", recursive=False) == [
            f"Module `{mod_name}` was scheduled for removal in version 2.0"
            " but still exists in version 2.0. Please delete this deprecated code."
        ]

    def test_stream_none_still_notices(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """``stream=None`` does not silence the notice, because a module keeps delivering its warning until v1.0.

        Other factories read ``stream=None`` as silence; the module factory announces its own meaning with a
        ``FutureWarning``, so it still warns about the missing version next to it.
        """
        mod_name = "_test_missing_version_stream_tmp"
        make_tmp_module(mod_name)
        with captured_warnings() as caught:
            deprecated_module(mod_name, stream=None, remove_in="2.0")
        actual = sorted((w.category.__name__, "no `deprecated_in` set" in str(w.message)) for w in caught)
        expected = [("FutureWarning", False), ("UserWarning", True)]
        assert actual == expected


class TestSlotsGuard:
    """``deprecated_module()`` raises ``TypeError`` when the module's type declares ``__slots__``."""

    def test_raises_type_error_for_slotted_module_type(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A module whose ``__class__`` declares ``__slots__`` raises ``TypeError`` on deprecation.

        A maintainer might wrap a module in a custom ``types.ModuleType`` subclass — for example a
        lazy-loader or a memory-optimized module shim — that declares ``__slots__`` for a smaller
        instance layout.  ``deprecated_module()`` deprecates by reassigning ``mod.__class__`` to
        :class:`~deprecate.module._DeprecatedModuleWrapper`, which CPython only permits when the old
        and new types share the same C-level instance layout.  A ``__slots__`` type has a different
        layout than the plain ``_DeprecatedModuleWrapper`` (which has no ``__slots__``), so the
        assignment must fail with ``TypeError`` — exactly as documented in ``deprecated_module``'s
        ``Raises:`` section — rather than silently corrupting the module object or crashing later.
        """
        mod_name = "_test_slots_guard_tmp"

        make_tmp_module(mod_name, module_type=_SlottedModuleType)
        with warnings.catch_warnings():
            # A UserWarning fires first because `type(mod) is not types.ModuleType`;
            # this test asserts only the documented TypeError, not that warning.
            warnings.simplefilter("ignore")
            with pytest.raises(TypeError, match="__class__ assignment"):
                deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS)

    def test_failed_install_leaves_no_metadata_and_retry_succeeds(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """A ``TypeError`` during the ``__class__`` swap rolls back cleanly and a later retry still works.

        A maintainer deprecates a module whose subclass declares ``__slots__``; the ``__class__``
        reassignment raises ``TypeError``.  Because the install is atomic — the class swap happens before any
        ``__deprecation_config__`` metadata is attached — the module must be left pristine.  If instead the metadata
        lingered, the idempotency guard would treat the module as already deprecated and silently swallow the
        retry that follows the documented fix (wrap in a plain ``types.ModuleType``), leaving the module
        flagged deprecated for audit tools yet never emitting a runtime warning: the worst kind of silent
        half-deprecation.  This test pins both halves: no metadata residue, and a retry that installs the
        wrapper.
        """
        mod_name = "_test_slots_rollback_tmp"

        slotted = make_tmp_module(mod_name, module_type=_SlottedModuleType)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with pytest.raises(TypeError):
                deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS)
        assert "__deprecation_config__" not in vars(slotted)
        assert "__deprecated__" not in vars(slotted)
        assert "__deprecated_stream__" not in vars(slotted)
        plain = make_tmp_module(mod_name)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS)
        assert type(plain).__name__ == "_DeprecatedModuleWrapper"


class TestAttrsMappingWithTarget:
    """``attrs_mapping`` plus ``target`` — listed names redirect via mapping; unlisted fall to target."""

    @pytest.fixture(autouse=True)
    def _mapped_module_with_target(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Register fresh temporary modules with a mapped ``old_mapped`` name plus a redirect target."""
        self._mod_name = "_test_attrs_target_tmp"
        self._target_name = "_test_attrs_target_new_tmp"
        target = make_tmp_module(self._target_name)
        target.unmapped_fn = lambda x: x * 2  # type: ignore[attr-defined]
        target.mapped_fn = lambda x: x * 3  # type: ignore[attr-defined]
        make_tmp_module(self._mod_name)
        deprecated_module(
            self._mod_name,
            target=target,
            attrs_mapping={"old_mapped": "mapped_fn"},
            deprecated_in="1.0",
            remove_in="2.0",
        )

    def test_unmapped_falls_through_to_target(self) -> None:
        """Names absent from ``attrs_mapping`` fall through to ``target`` after warning.

        When both ``target`` and ``attrs_mapping`` are supplied, the hook first checks the
        mapping dict.  An attribute NOT present in the mapping is forwarded directly to the
        target module, so the call produces the correct result from the target.
        """
        mod = sys.modules[self._mod_name]
        with captured_warnings() as w:
            fn = mod.unmapped_fn  # type: ignore[attr-defined]
        assert fn(5) == 10
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)

    def test_mapped_attr_uses_mapping_key(self) -> None:
        """Attributes in ``attrs_mapping`` are redirected via the mapped name, not the original.

        ``old_mapped`` maps to ``"mapped_fn"`` so accessing ``mod.old_mapped`` should return
        ``target.mapped_fn``, which multiplies by 3.
        """
        mod = sys.modules[self._mod_name]
        with captured_warnings() as w:
            fn = mod.old_mapped  # type: ignore[attr-defined]
        assert fn(5) == 15
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)

    def test_mapped_value_missing_from_both_raises(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A mapped name whose value is absent from both the deprecated module and ``target`` raises.

        A maintainer may write ``attrs_mapping={"old_fn": "renamed_fn"}`` and then rename or remove
        ``renamed_fn`` on the replacement module without updating the mapping — a stale-migration
        mistake.  ``_resolve_mapped`` (module.py:149-165) does not fall back to the deprecated
        module's own ``__dict__`` when a ``target`` is supplied; it only calls
        ``getattr(target, mapped)``.  When the mapped name exists on neither side, that lookup must
        propagate a plain ``AttributeError`` naming the *target* module (not the deprecated source
        module), distinct from ``test_unmapped_falls_through_to_target`` (name absent from the
        mapping, successfully falls through) and ``test_mapped_attr_uses_mapping_key`` (mapped name
        present on the target, resolves successfully).  The ``FutureWarning`` must still fire before
        the ``AttributeError`` propagates.
        """
        target_name = "_test_attrs_missing_both_target_tmp"
        mod_name = "_test_attrs_missing_both_mod_tmp"
        make_tmp_module(target_name)  # target has no attributes at all
        make_tmp_module(mod_name)
        deprecated_module(
            mod_name,
            target=sys.modules[target_name],
            attrs_mapping={"old_fn": "missing_on_both"},
            deprecated_in="1.0",
            remove_in="2.0",
        )
        mod = sys.modules[mod_name]
        with captured_warnings() as w, pytest.raises(AttributeError, match=target_name):
            _ = mod.old_fn  # type: ignore[attr-defined]
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)


class TestStream:
    """Custom ``stream`` callable receives the warning message string."""

    @pytest.fixture(autouse=True)
    def _streamed_module(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Register a deprecated module that uses a custom stream callable."""
        self._mod_name = "_test_stream_tmp"
        self._calls: list[str] = []
        make_tmp_module(self._mod_name)
        deprecated_module(self._mod_name, **_DEPRS_CASE_MOD_ARGS, stream=lambda msg, **_kw: self._calls.append(msg))

    def test_called_on_attr_access(self) -> None:
        """Accessing a missing attribute invokes the ``stream`` callable instead of ``warnings.warn``.

        When a ``stream`` callable is provided, the hook delegates warning emission to it
        rather than calling ``warnings.warn``.  The callable must be invoked exactly once
        per attribute access, and the first positional argument is the formatted warning
        message string (matching the contract of ``deprecation.py``'s ``_raise_warn``).
        """
        mod = sys.modules[self._mod_name]
        getattr(mod, "some_attr", None)
        assert len(self._calls) == 1
        assert isinstance(self._calls[0], str)

    def test_fallback_when_no_stacklevel(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A ``stream`` callable that does not accept ``stacklevel`` does not crash.

        The hook inspects the stream's signature once: a callable with no ``stacklevel`` parameter and no
        ``**kwargs`` (e.g. a ``lambda msg: ...``) is called with ``stream(msg)`` only, in a single call.  The
        warning must still reach the stream.
        """
        mod_name = "_test_stream_no_sl_tmp"
        make_tmp_module(mod_name)
        calls: list[str] = []
        deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS, stream=lambda msg: calls.append(msg))
        getattr(sys.modules[mod_name], "some_attr", None)
        assert len(calls) == 1
        assert isinstance(calls[0], str)

    @pytest.mark.parametrize(
        "stream_cls",
        [
            pytest.param(KeywordTypeErrorStream, id="typeerror-mentions-keyword"),
            pytest.param(FlakyTypeErrorStream, id="unrelated-typeerror"),
        ],
    )
    def test_typeerror_propagates_after_one_call(
        self, make_tmp_module: Callable[..., types.ModuleType], stream_cls: type[RecordingStream]
    ) -> None:
        """A ``TypeError`` raised inside a ``stacklevel``-accepting stream reaches the importer after one call.

        A package routes its module deprecation notice through a logging handler that fails with its own
        ``TypeError`` — either one mentioning "keyword" or an unrelated one on the first access only. The module hook
        must neither retry the handler (doubling its side effects) nor swallow the error and carry on as if the
        warning had been delivered.
        """
        mod_name = "_test_stream_typeerror_tmp"
        make_tmp_module(mod_name)
        stream = stream_cls()
        deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS, stream=stream)
        with pytest.raises(TypeError):
            getattr(sys.modules[mod_name], "some_attr", None)
        assert len(stream.calls) == 1


class TestStreamDefault:
    """Omitted ``stream`` versus an explicit ``stream=None`` during the transition to v1.0 semantics."""

    def test_default_is_the_warnings_sentinel(self) -> None:
        """The ``stream`` default is a sentinel that renders as ``<warnings.warn>``, not ``None``.

        Generated API docs and ``help(deprecated_module)`` show the default; it must name the behaviour an
        omitted ``stream`` selects, and it must differ from ``None`` so an explicit ``None`` can be announced.
        """
        default = inspect.signature(deprecated_module).parameters["stream"].default
        assert (default is _STREAM_DEFAULT, repr(default)) == (True, "<warnings.warn>")

    def test_omitted_stream_warns_only_on_access(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """An omitted ``stream`` adds no warning at the call and keeps one ``FutureWarning`` per access.

        The common spelling must not change at all: library authors who never passed ``stream`` get no new
        announcement, and their importers keep receiving the module warning through ``warnings.warn``.
        """
        mod = make_tmp_module("_test_stream_default_omitted_tmp")
        with assert_no_warnings(FutureWarning):
            deprecated_module(mod.__name__, **_DEPRS_CASE_MOD_ARGS)
        with pytest.warns(FutureWarning, match="_test_stream_default_omitted_tmp") as caught:
            getattr(mod, "some_attr", None)
        assert len(caught) == 1

    def test_explicit_none_announces_the_v1_change(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """``stream=None`` emits one ``FutureWarning`` at the call announcing the v1.0 meaning and default.

        Every other entry point treats ``stream=None`` as silence, so a module author who wrote it expecting
        silence must learn that the module warning is still delivered today and will be silenced in v1.0, and
        that the ``num_warns`` default changes in the same release.
        """
        mod = make_tmp_module("_test_stream_default_none_tmp")
        with pytest.warns(FutureWarning, match=r"stream=None.*v1\.0.*num_warns") as caught:
            deprecated_module(mod.__name__, stream=None, **_DEPRS_CASE_MOD_ARGS)
        assert len(caught) == 1

    def test_explicit_none_still_delivers_through_warnings(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """After the announcement, ``stream=None`` keeps delivering the access warning through ``warnings.warn``.

        The transition only announces the change; until v1.0 an importer of a module deprecated with
        ``stream=None`` still sees the module ``FutureWarning`` on every access.
        """
        mod = make_tmp_module("_test_stream_default_none_access_tmp")
        with pytest.warns(FutureWarning, match="stream=None"):
            deprecated_module(mod.__name__, stream=None, **_DEPRS_CASE_MOD_ARGS)
        with pytest.warns(FutureWarning, match="_test_stream_default_none_access_tmp") as caught:
            getattr(mod, "some_attr", None)
        assert len(caught) == 1

    def test_repeat_call_with_none_warns_again_and_keeps_config(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """A repeated ``stream=None`` call announces again and leaves the original configuration in place.

        ``importlib.reload`` re-runs the module body, so the call repeats; the announcement fires before the
        idempotency guard, which still keeps the first configuration.
        """
        mod = make_tmp_module("_test_stream_default_repeat_tmp")
        with pytest.warns(FutureWarning, match="stream=None"):
            deprecated_module(mod.__name__, stream=None, **_DEPRS_CASE_MOD_ARGS)
        first = mod.__deprecation_config__  # type: ignore[attr-defined]
        with pytest.warns(FutureWarning, match="stream=None") as caught:
            deprecated_module(mod.__name__, stream=None, **_DEPRS_CASE_MOD_ARGS)
        assert (len(caught), mod.__deprecation_config__ is first) == (1, True)  # type: ignore[attr-defined]

    def test_callable_stream_gives_no_notice(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A callable ``stream`` adds no ``FutureWarning`` at the call: only an explicit ``None`` is announced.

        A library author who routes the module warning to a logging sink already chose the delivery path; telling
        them about a v1.0 change to ``stream=None`` semantics would be noise about an argument they never wrote.
        """
        mod = make_tmp_module("_test_stream_default_callable_tmp")
        with assert_no_warnings(FutureWarning):
            deprecated_module(mod.__name__, stream=RecordingStream(), **_DEPRS_CASE_MOD_ARGS)

    def test_explicit_none_with_fatal_mode_announces_and_raises_on_access(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """``stream=None`` with ``as_exception=True`` still announces at the call and raises on access.

        A fatal module deprecation does not depend on ``stream``, so the access raises ``DeprecatedError`` whatever
        ``stream`` holds; the call-time notice is about the argument's v1.0 meaning and is emitted regardless.
        """
        mod = make_tmp_module("_test_stream_default_fatal_tmp")
        with pytest.warns(FutureWarning, match="stream=None") as caught:
            deprecated_module(mod.__name__, stream=None, as_exception=True, **_DEPRS_CASE_MOD_ARGS)
        with pytest.raises(DeprecatedError, match="_test_stream_default_fatal_tmp"):
            getattr(mod, "some_attr", None)
        assert len(caught) == 1

    @pytest.mark.parametrize(
        ("message_template", "target_is_module", "error"),
        [
            pytest.param("bad %d template", False, "Invalid message_template", id="invalid-message-template"),
            pytest.param(None, True, "pointing at", id="target-is-the-module-itself"),
        ],
    )
    def test_rejected_call_with_none_gives_no_notice(
        self,
        make_tmp_module: Callable[..., types.ModuleType],
        message_template: str | None,
        target_is_module: bool,
        error: str,
    ) -> None:
        """A ``deprecated_module(stream=None)`` call that raises ``ValueError`` emits no ``stream=None`` notice.

        A module author whose call is rejected must fix the call first; a migration notice about an installation
        that never happened would bury the actual error. The rejection has to win over the announcement, so this
        test depends on the fix that moves the notice behind validation.
        """
        mod = make_tmp_module("_test_stream_default_rejected_tmp")
        target = mod if target_is_module else None
        with assert_no_warnings(FutureWarning, match="stream=None"), pytest.raises(ValueError, match=error):
            deprecated_module(
                mod.__name__, stream=None, target=target, message_template=message_template, **_DEPRS_CASE_MOD_ARGS
            )


@pytest.fixture
def make_tmp_module() -> Iterator[Callable[..., types.ModuleType]]:
    """Factory fixture: create and register named temp modules; auto-removes each after the test."""
    created: list[str] = []

    def _factory(name: str, module_type: type[types.ModuleType] = types.ModuleType) -> types.ModuleType:
        mod = module_type(name)
        sys.modules[name] = mod
        created.append(name)
        return mod

    yield _factory
    for name in created:
        sys.modules.pop(name, None)


class TestNumWarns:
    """``num_warns`` caps the number of warnings a deprecated module emits (Ft-11)."""

    def test_default_is_unlimited(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Omitting ``num_warns`` preserves the pre-Ft-11 behaviour: every access warns.

        A user upgrading pyDeprecate without touching their ``deprecated_module()`` calls must see
        identical behaviour to before ``num_warns`` existed — otherwise adding the parameter would be a
        silent breaking change. Three accesses must produce three warnings.
        """
        mod_name = "_test_num_warns_default_tmp"
        make_tmp_module(mod_name)
        deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS)
        mod = sys.modules[mod_name]
        with captured_warnings() as w:
            getattr(mod, "a", None)
            getattr(mod, "b", None)
            getattr(mod, "c", None)
        assert len(w) == 3
        assert all(issubclass(x.category, FutureWarning) for x in w)

    def test_one_caps_to_single_warning(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """``num_warns=1`` warns on the first access only; later accesses stay silent.

        A worker service that touches a deprecated module's attributes in a hot loop would otherwise
        flood logs with one ``FutureWarning`` per access. ``num_warns=1`` mirrors ``@deprecated``'s
        default, giving operators exactly one signal per process.
        """
        mod_name = "_test_num_warns_one_tmp"
        make_tmp_module(mod_name)
        deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS, num_warns=1)
        mod = sys.modules[mod_name]
        with captured_warnings() as w:
            getattr(mod, "a", None)
            getattr(mod, "b", None)
            getattr(mod, "c", None)
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)

    def test_zero_never_warns(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """``num_warns=0`` suppresses every warning while attribute access keeps working.

        Matches ``@deprecated``'s documented ``0`` semantics ("never") — a caller can silence a
        deprecated module entirely without removing the deprecation metadata audit tools rely on.
        """
        mod_name = "_test_num_warns_zero_tmp"
        mod = make_tmp_module(mod_name)
        mod.value = 42  # type: ignore[attr-defined]
        deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS, num_warns=0)
        with captured_warnings() as w:
            result = sys.modules[mod_name].value  # type: ignore[attr-defined]
        assert result == 42
        assert len(w) == 0

    def test_n_emits_exactly_n(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """``num_warns=2`` emits exactly two warnings across five accesses, then goes silent.

        Guards the general ``N`` case, not just the ``0``/``1`` edges, and confirms the budget applies
        across DIFFERENT attribute names — the counter is module-global, not per-attribute.
        """
        mod_name = "_test_num_warns_n_tmp"
        make_tmp_module(mod_name)
        deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS, num_warns=2)
        mod = sys.modules[mod_name]
        with captured_warnings() as w:
            for attr_name in ["a", "b", "c", "d", "e"]:
                getattr(mod, attr_name, None)
        assert len(w) == 2

    def test_budget_is_independent_per_module(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Two separately deprecated modules each get their own ``num_warns=1`` budget.

        The counter lives on the module object (``__deprecated_state__``), not on shared process-global
        state, so deprecating a second module must not exhaust or share the first module's budget.
        """
        mod_a_name = "_test_num_warns_indep_a_tmp"
        mod_b_name = "_test_num_warns_indep_b_tmp"
        make_tmp_module(mod_a_name)
        make_tmp_module(mod_b_name)
        deprecated_module(mod_a_name, **_DEPRS_CASE_MOD_ARGS, num_warns=1)
        deprecated_module(mod_b_name, **_DEPRS_CASE_MOD_ARGS, num_warns=1)
        with captured_warnings() as w:
            getattr(sys.modules[mod_a_name], "a", None)
            getattr(sys.modules[mod_b_name], "b", None)
        assert len(w) == 2

    def test_differing_value_is_not_a_reconfiguration(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A second call changing only ``num_warns`` is a silent no-op and retains the first budget.

        ``num_warns`` is a runtime delivery knob, not part of a module's deprecation identity — mirrors
        the documented exclusion of ``stream`` from ``_config_identity``. Without this exclusion, an
        ``importlib.reload()`` that happens to pass a different ``num_warns`` would spuriously warn about
        a "different configuration" even though nothing about WHAT is deprecated changed. A service can therefore
        reload the same deprecation declaration without accidentally expanding its original one-warning budget.
        """
        mod_name = "_test_num_warns_identity_tmp"
        make_tmp_module(mod_name)
        deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS, num_warns=1)
        mod = sys.modules[mod_name]
        with captured_warnings() as w:
            deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS, num_warns=5)
            getattr(mod, "a", None)
            getattr(mod, "b", None)
        assert [x for x in w if issubclass(x.category, UserWarning)] == []
        assert len([x for x in w if issubclass(x.category, FutureWarning)]) == 1

    def test_quota_holds_under_concurrent_access(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """16 threads released together against ``num_warns=1`` produce exactly one emission.

        Mirrors ``TestWarnQuotaThreadSafety`` in ``tests/unittests/test__dispatch.py`` for the callable
        path: without the lock guarding the check-then-act sequence, concurrent first accesses could all
        read the counter as unexhausted and each emit a warning.
        """
        previous_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        try:
            mod_name = "_test_num_warns_concurrent_tmp"
            make_tmp_module(mod_name)
            emissions: list[int] = []
            emit_lock = threading.Lock()

            def _counting_stream(message: str, *args: object, **kwargs: object) -> None:
                """Record one stream delivery while widening the budget race window."""
                time.sleep(0.001)
                with emit_lock:
                    emissions.append(1)

            deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS, num_warns=1, stream=_counting_stream)
            mod = sys.modules[mod_name]
            n_threads = 16
            barrier = threading.Barrier(n_threads)

            def _worker(_ignored: int) -> None:
                """Synchronize one public attribute access with the other test workers."""
                barrier.wait()
                getattr(mod, "a", None)

            with concurrent.futures.ThreadPoolExecutor(max_workers=n_threads) as pool:
                list(pool.map(_worker, range(n_threads)))
            assert len(emissions) == 1
        finally:
            sys.setswitchinterval(previous_interval)


class TestIdempotency:
    """Second call to ``deprecated_module()`` with the SAME configuration is a silent no-op."""

    def test_double_call_same_config_is_silent_no_op(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Re-deprecating a module with identical arguments leaves config unchanged and warns nothing.

        This is the ``importlib.reload()`` case: the module body re-runs ``deprecated_module(...)`` with
        exactly the same arguments.  The idempotency guard finds an existing ``DeprecationConfig`` whose
        user-facing identity matches the incoming one, so it short-circuits without re-installing a second
        wrapper and without emitting any warning.  The ``is`` identity of the original ``DeprecationConfig``
        object must be preserved so that repeated reloads stay cheap and side-effect free.
        """
        mod_name = "_test_idempotency_same_tmp"
        make_tmp_module(mod_name)
        deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS)
        config_before = vars(sys.modules[mod_name]).get("__deprecation_config__")
        with captured_warnings() as w:
            deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS)
        config_after = vars(sys.modules[mod_name]).get("__deprecation_config__")
        assert config_before is config_after
        assert config_after is not None
        assert config_after.deprecated_in == "1.0"
        assert [x for x in w if issubclass(x.category, UserWarning)] == []


class TestReconfigurationWarns:
    """Second call with a DIFFERENT configuration warns and keeps the original config."""

    @pytest.mark.parametrize(
        ("original", "incoming"),
        [
            pytest.param(None, True, id="default-to-fatal"),
            pytest.param(False, True, id="warning-to-fatal"),
            pytest.param(True, False, id="fatal-to-warning"),
        ],
    )
    def test_fatal_mode_warns_and_keeps_original(
        self, make_tmp_module: Callable[..., types.ModuleType], original: bool | None, incoming: bool
    ) -> None:
        """Report a repeated module registration that changes only fatal mode.

        Two registrations disagree about warning versus exception delivery. The second must report
        that disagreement and retain the first configuration so import order stays deterministic.
        """
        mod_name = "_test_fatal_reconfiguration_tmp"
        make_tmp_module(mod_name)
        deprecated_module(mod_name, as_exception=original, **_DEPRS_CASE_MOD_ARGS)
        config = vars(sys.modules[mod_name])["__deprecation_config__"]
        with pytest.warns(UserWarning, match="different configuration.*second call ignored"):
            deprecated_module(mod_name, as_exception=incoming, **_DEPRS_CASE_MOD_ARGS)
        assert vars(sys.modules[mod_name])["__deprecation_config__"] is config
        assert config.as_exception is original

    def test_different_mode_warns_and_keeps_original(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Switching from Mode 1 (in-place warn) to Mode 2 (redirect) on a second call is reported, not dropped.

        A maintainer first marks a module deprecated in-place, then later edits the call to add a redirect
        ``target`` (Mode 1 -> Mode 2) but leaves the original ``deprecated_module`` call in place — a common
        copy-paste-and-tweak mistake, or two conflicting registrations landing in one process.  The
        idempotency guard must not silently swallow this reconfiguration the way it safely swallows an
        identical reload: the second call's redirect would never take effect and the maintainer would have
        no signal.  The guard therefore emits a ``UserWarning`` naming the module and stating the second call
        was ignored, while retaining the ORIGINAL config so behaviour stays deterministic — the redirect is
        NOT installed (``target`` remains ``TargetMode.NOTIFY``), so no ``_DeprecatedModuleWrapper`` change is
        applied for the second call.
        """
        target = make_tmp_module("_test_reconfig_target_tmp")
        target.add = lambda a, b: a + b  # type: ignore[attr-defined]
        mod_name = "_test_reconfig_tmp"
        make_tmp_module(mod_name)
        deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS)
        config_before = vars(sys.modules[mod_name]).get("__deprecation_config__")
        with captured_warnings() as w:
            deprecated_module(mod_name, target=target, **_DEPRS_CASE_MOD_ARGS)
        config_after = vars(sys.modules[mod_name]).get("__deprecation_config__")
        user_warns = [x for x in w if issubclass(x.category, UserWarning)]
        assert len(user_warns) == 1
        assert "different configuration" in str(user_warns[0].message)
        assert "second call ignored" in str(user_warns[0].message)
        # Original config retained: same object identity, redirect NOT installed.
        assert config_after is config_before
        assert config_after is not None
        assert config_after.target is TargetMode.NOTIFY


class TestGetAttrChaining:
    """Pre-existing ``__getattr__`` on the module is preserved and chained after deprecation."""

    def test_install_emits_user_warning(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Installing on a module that already has ``__getattr__`` emits a ``UserWarning``.

        When ``deprecated_module()`` detects a pre-existing ``__getattr__`` in the module
        ``__dict__``, it chains it by storing the original under ``__deprecated_existing_getattr__``
        and emits a one-time ``UserWarning`` to signal the chaining so the developer is aware.
        """
        mod_name = "_test_chain_warn_tmp"
        mod = make_tmp_module(mod_name)
        mod.__getattr__ = lambda name: f"dynamic_{name}"  # type: ignore[attr-defined,method-assign]
        with captured_warnings() as w:
            deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS)
        user_warns = [x for x in w if issubclass(x.category, UserWarning)]
        assert len(user_warns) == 1
        assert "chaining" in str(user_warns[0].message).lower()

    def test_chained_getattr_resolves_value(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Accessing a name resolved by the chained ``__getattr__`` returns the correct value.

        After chaining, missing-attribute lookups that are not handled by ``attrs_mapping`` or
        a redirect ``target`` fall through to the preserved ``__deprecated_existing_getattr__``.
        The ``FutureWarning`` must still fire, and the returned value must come from the original hook.
        """
        mod_name = "_test_chain_resolve_tmp"
        mod = make_tmp_module(mod_name)
        mod.__getattr__ = lambda name: f"resolved_{name}"  # type: ignore[attr-defined,method-assign]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS)
        with captured_warnings() as w:
            result = sys.modules[mod_name].dynamic_key  # type: ignore[attr-defined]
        assert result == "resolved_dynamic_key"
        future_warns = [x for x in w if issubclass(x.category, FutureWarning)]
        assert len(future_warns) == 1

    def test_target_miss_falls_back_to_chained_getattr(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A name absent from the redirect ``target`` falls back to the preserved ``__getattr__``.

        Redirect mode and a bespoke PEP 562 ``__getattr__`` can coexist: names living on the
        replacement module resolve via the target, while dynamically computed names still route
        through the module's own hook.  When ``getattr(target, name)`` raises ``AttributeError``
        the resolver must consult the preserved ``__deprecated_existing_getattr__`` before giving
        up, rather than short-circuiting to ``AttributeError``.  The ``FutureWarning`` must still fire.
        """
        target = make_tmp_module("_test_target_miss_new_tmp")
        target.on_target = lambda: "from_target"  # type: ignore[attr-defined]
        mod_name = "_test_target_miss_tmp"
        mod = make_tmp_module(mod_name)
        mod.__getattr__ = lambda name: f"fallback_{name}"  # type: ignore[attr-defined,method-assign]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            deprecated_module(mod_name, target=target, **_DEPRS_CASE_MOD_ARGS)
        with captured_warnings() as w:
            result = sys.modules[mod_name].only_dynamic  # type: ignore[attr-defined]
        assert result == "fallback_only_dynamic"
        future_warns = [x for x in w if issubclass(x.category, FutureWarning)]
        assert len(future_warns) == 1


class TestValidateWrapper:
    """``validate_deprecation_wrapper()`` handles module objects correctly."""

    def test_returns_wrapper_info_for_deprecated_module(self) -> None:
        """Passing a deprecated module returns ``DeprecationWrapperInfo`` with ``api_type="module"``.

        ``validate_deprecation_wrapper`` dispatches on ``inspect.ismodule`` and calls
        ``_scan_module_meta``, which returns a ``DeprecationWrapperInfo`` with safe defaults
        (no invalid args, no misconfig) and ``api_type="module"``.
        """
        info = validate_deprecation_wrapper(old_math)
        assert info.api_type == "module"
        assert info.no_effect is False
        assert info.invalid_args == []

    def test_deprecated_in_propagated(self) -> None:
        """The returned info carries the correct ``deprecated_in`` from the module's config."""
        info = validate_deprecation_wrapper(old_math)
        assert info.deprecated_info.deprecated_in == "1.0"

    def test_raises_for_plain_module(self) -> None:
        """Passing a plain module without ``__deprecation_config__`` raises ``ValueError``.

        ``validate_deprecation_wrapper`` must not silently return a default result for an
        unconfigured module — it must raise to force the caller to fix the setup.
        """
        plain_mod = types.ModuleType("_plain_test_mod")
        with pytest.raises(ValueError, match="missing or invalid"):
            validate_deprecation_wrapper(plain_mod)


class TestAttrsMappingShadowsDict:
    """A mapped name must honor ``attrs_mapping`` even when the old body still exists in ``__dict__``."""

    def test_none_mapping_raises_even_when_name_still_defined(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """``{"old": None}`` must raise ``AttributeError`` even if ``old`` is still defined locally.

        The realistic case: a maintainer marks ``helper`` for removal with ``attrs_mapping={"helper": None}``
        but has not yet deleted the ``helper`` body from the module (a mid-migration state).  The removal
        marker must still win — ``mod.helper`` has to raise, not quietly return the stale live function —
        otherwise the "this attribute is gone" contract is a silent no-op and callers keep binding to code
        the maintainer believes they blocked.
        """
        mod_name = "_test_none_shadow_tmp"
        mod = make_tmp_module(mod_name)
        mod.helper = lambda: "STALE"  # type: ignore[attr-defined]
        deprecated_module(mod_name, attrs_mapping={"helper": None}, **_DEPRS_CASE_MOD_ARGS)
        with captured_warnings() as w, pytest.raises(AttributeError):
            _ = sys.modules[mod_name].helper  # type: ignore[attr-defined]
        assert len(w) == 1
        assert issubclass(w[0].category, FutureWarning)

    def test_rename_no_target_returns_new_not_stale_local(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """``{"old": "new"}`` returns the ``new`` value even when both ``old`` and ``new`` exist locally.

        During a rename window both the legacy ``old_fn`` and its replacement ``new_fn`` typically coexist in
        the module body so nothing breaks abruptly.  Accessing ``mod.old_fn`` must resolve through the mapping
        to ``new_fn``'s value — not short-circuit to the stale local ``old_fn`` via the fast path — so alias
        callers and direct ``new_fn`` callers observe identical behavior.  Exactly one warning must fire,
        proving the mapped-read does not re-enter ``__getattribute__``.
        """
        mod_name = "_test_rename_shadow_tmp"
        mod = make_tmp_module(mod_name)
        mod.old_fn = lambda: "STALE_LOCAL"  # type: ignore[attr-defined]
        mod.new_fn = lambda: "NEW_BODY"  # type: ignore[attr-defined]
        deprecated_module(mod_name, attrs_mapping={"old_fn": "new_fn"}, **_DEPRS_CASE_MOD_ARGS)
        with captured_warnings() as w:
            fn = sys.modules[mod_name].old_fn  # type: ignore[attr-defined]
        assert fn() == "NEW_BODY"
        assert len(w) == 1

    def test_rename_with_target_returns_target_over_stale_local(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """A mapped name with a redirect ``target`` resolves on the target, not the stale local body.

        The old module keeps ``old_fn`` defined during the deprecation window while the real implementation
        moves to ``new_mod.new_fn``.  ``attrs_mapping={"old_fn": "new_fn"}`` with ``target=new_mod`` must
        forward to the target's ``new_fn`` so bug fixes there reach alias callers — the local stale body must
        never shadow the mapping.
        """
        target_name = "_test_shadow_target_tmp"
        target = make_tmp_module(target_name)
        target.new_fn = lambda: "TARGET_NEW"  # type: ignore[attr-defined]
        mod_name = "_test_shadow_src_tmp"
        mod = make_tmp_module(mod_name)
        mod.old_fn = lambda: "STALE_LOCAL"  # type: ignore[attr-defined]
        deprecated_module(mod_name, target=target, attrs_mapping={"old_fn": "new_fn"}, **_DEPRS_CASE_MOD_ARGS)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            fn = sys.modules[mod_name].old_fn  # type: ignore[attr-defined]
        assert fn() == "TARGET_NEW"

    def test_unmapped_real_attr_still_returns_real_value(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """An unmapped real attribute is unaffected — the mapping only diverts names it lists.

        With a mapping present for other names, an unlisted real attribute must still return its own local
        value via the fast path, confirming the precedence fix diverts selectively and does not funnel every
        public access through the redirect machinery.
        """
        mod_name = "_test_unmapped_kept_tmp"
        mod = make_tmp_module(mod_name)
        mod.kept = lambda: "REAL"  # type: ignore[attr-defined]
        mod.other = lambda: "O"  # type: ignore[attr-defined]
        deprecated_module(mod_name, attrs_mapping={"other": "other"}, **_DEPRS_CASE_MOD_ARGS)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            fn = sys.modules[mod_name].kept  # type: ignore[attr-defined]
        assert fn() == "REAL"


class TestRedirectCycle:
    """Redirect cycles longer than the trivial self-target must fail cleanly, not recurse forever."""

    @pytest.mark.parametrize("fail_first", [False, True])
    @pytest.mark.parametrize("nested", [False, True])
    def test_copied_context_releases_completed_resolution(
        self, make_tmp_module: Callable[..., types.ModuleType], fail_first: bool, nested: bool
    ) -> None:
        """A context captured by a redirect target can resolve the same name after the lookup finishes.

        A lazy target may capture a context when scheduling later work. Both successful and failed lookups must
        release every completed redirect in that snapshot, including ancestors in a multi-module redirect chain.
        """
        source = make_tmp_module("_test_captured_source_tmp")
        target = make_tmp_module("_test_captured_target_tmp")
        lookup = ContextCapturingLookup(fail_first)
        target.__getattr__ = lookup  # type: ignore[method-assign]
        if nested:
            intermediate = make_tmp_module("_test_captured_intermediate_tmp")
            deprecated_module(intermediate.__name__, target=target, **_DEPRS_CASE_MOD_ARGS)
            target = intermediate
        deprecated_module(source.__name__, target=target, **_DEPRS_CASE_MOD_ARGS)

        if fail_first:
            with pytest.warns(FutureWarning), pytest.raises(AttributeError, match="answer"):
                getattr(source, "answer")
        else:
            with pytest.warns(FutureWarning):
                assert getattr(source, "answer") == 42
        captured = lookup.contexts[0]
        for _ in range(2):
            with pytest.warns(FutureWarning):
                assert captured.run(getattr, source, "answer") == 42
        assert _redirect_guard.get() is None

    def test_async_tasks_keep_active_resolutions_separate(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """Suspended task contexts do not mistake another task's redirect for a cycle.

        Attribute lookup is synchronous, so seed each task's in-flight outer resolution explicitly before an
        await. Each task then resolves the other module through the public redirect path while its peer still
        holds that same key. Nested lookups must preserve the outer set, and finishing must restore None.
        """
        target = make_tmp_module("_test_async_guard_target_tmp")
        target.answer = 42  # type: ignore[attr-defined]
        modules = [make_tmp_module(f"_test_async_guard_{index}_tmp") for index in range(2)]
        for mod in modules:
            deprecated_module(mod.__name__, target=target, **_DEPRS_CASE_MOD_ARGS)

        async def _run_tasks() -> list[int]:
            """Keep both simulated outer resolutions alive until both nested lookups finish."""
            ready = [asyncio.Event(), asyncio.Event()]
            resolved = [asyncio.Event(), asyncio.Event()]

            async def _resolve(index: int) -> int:
                """Resolve the peer's module without inheriting its active guard entries."""
                assert _redirect_guard.get() is None
                own_key = (modules[index].__name__, "answer", threading.get_ident())
                resolution = _RedirectResolution(own_key)
                active = (resolution,)
                token = _redirect_guard.set(active)
                try:
                    ready[index].set()
                    await asyncio.wait_for(ready[1 - index].wait(), timeout=10)
                    value = getattr(modules[1 - index], "answer")
                    assert _redirect_guard.get() is active
                    assert resolution.active
                    assert resolution.key == own_key
                    resolved[index].set()
                    await asyncio.wait_for(resolved[1 - index].wait(), timeout=10)
                finally:
                    _redirect_guard.reset(token)
                assert _redirect_guard.get() is None
                return value

            return list(await asyncio.gather(_resolve(0), _resolve(1)))

        with pytest.warns(FutureWarning) as caught:
            assert asyncio.run(_run_tasks()) == [42, 42]
        assert len(caught) == 2
        assert _redirect_guard.get() is None

    def test_thread_with_inherited_context_sees_no_cycle(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """A thread started in a copy of a resolving context makes its own lookup instead of reporting a cycle.

        Free-threaded CPython 3.14 starts each new thread with a copy of the creating thread's context, so a thread
        started while a redirect is in flight inherits the guard state. The target's ``__getattr__`` here hands the
        lookup to such a thread, which resolves the same deprecated name again; that is a separate resolution, not a
        re-entry of the outer one, and must return the target's answer rather than raise ``AttributeError``.
        """
        source = make_tmp_module("_test_guard_thread_source_tmp")
        target = make_tmp_module("_test_guard_thread_target_tmp")
        deprecated_module(source.__name__, target=target, **_DEPRS_CASE_MOD_ARGS)
        target.__getattr__ = InheritedContextLookup(source)  # type: ignore[method-assign]
        with pytest.warns(FutureWarning, match="_test_guard_thread_source_tmp") as caught:
            assert getattr(source, "value") == 7
        assert len(caught) == 2  # the outer lookup and the worker's own lookup each warn
        assert _redirect_guard.get() is None

    @pytest.fixture
    def redirected_source(self, make_tmp_module: Callable[..., types.ModuleType]) -> types.ModuleType:
        """Return a deprecated module that redirects missing attributes to a target holding ``answer = 42``."""
        target = make_tmp_module("_test_guard_cleanup_target_tmp")
        target.answer = 42  # type: ignore[attr-defined]
        source = make_tmp_module("_test_guard_cleanup_source_tmp")
        deprecated_module(source.__name__, target=target, **_DEPRS_CASE_MOD_ARGS)
        return source

    def test_guard_released_after_redirect(self, redirected_source: types.ModuleType) -> None:
        """A successful redirected lookup leaves no guard set behind in the calling context.

        The next lookup from the same context must start from a fresh guard; a leftover set would make a later,
        unrelated redirect of the same name look like a cycle.

        """
        with pytest.warns(FutureWarning):
            assert getattr(redirected_source, "answer") == 42
        assert _redirect_guard.get() is None

    def test_guard_released_after_failed_redirect(self, redirected_source: types.ModuleType) -> None:
        """A redirected lookup missing from the target raises the plain ``AttributeError`` and releases the guard.

        The failing path exits through an exception, so the guard reset must run in the ``finally`` branch, and the
        public message must name the deprecated module and the missing attribute exactly.

        """
        with (
            pytest.warns(FutureWarning),
            pytest.raises(AttributeError, match="^module '_test_guard_cleanup_source_tmp' has no attribute 'missing'$"),
        ):
            getattr(redirected_source, "missing")
        assert _redirect_guard.get() is None

    def test_mutual_redirect_raises_attribute_error(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """``A`` redirecting to ``B`` and ``B`` back to ``A`` yields ``AttributeError``, not ``RecursionError``.

        Two modules can end up pointing at each other — e.g. a rename that is later reverted, or two teams
        each deprecating toward the other.  A lookup missing from both would otherwise bounce A→B→A→…  until
        the interpreter hits its recursion limit, emitting a warning on every frame.  The resolution-time
        cycle guard must instead surface the documented ``AttributeError`` after a bounded number of hops.
        """
        a = make_tmp_module("_test_cycle_a_tmp")
        b = make_tmp_module("_test_cycle_b_tmp")
        deprecated_module("_test_cycle_a_tmp", target=b, **_DEPRS_CASE_MOD_ARGS)
        deprecated_module("_test_cycle_b_tmp", target=a, **_DEPRS_CASE_MOD_ARGS)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with pytest.raises(AttributeError):
                _ = sys.modules["_test_cycle_a_tmp"].ghost  # type: ignore[attr-defined]

    @pytest.mark.parametrize("name", ["helper", "_helper"])
    def test_mutual_mapped_redirect_raises_attribute_error(
        self, make_tmp_module: Callable[..., types.ModuleType], name: str
    ) -> None:
        """Two shims whose ``attrs_mapping`` points the same name at each other raise ``AttributeError``.

        Each module lists the name in ``__all__`` and maps it onto the other module, as two teams might when each
        renames toward the other. A mapped lookup used to bounce between the shims until ``RecursionError``; it
        must hit the same cycle guard as an unmapped redirect, for a public name and for a listed private one.
        """
        a = make_tmp_module(f"_test_mapped_cycle_a{name}_tmp")
        b = make_tmp_module(f"_test_mapped_cycle_b{name}_tmp")
        vars(a)["__all__"] = [name]
        vars(b)["__all__"] = [name]
        deprecated_module(a.__name__, target=b, attrs_mapping={name: name}, **_DEPRS_CASE_MOD_ARGS)
        deprecated_module(b.__name__, target=a, attrs_mapping={name: name}, **_DEPRS_CASE_MOD_ARGS)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with pytest.raises(AttributeError, match=name):
                getattr(a, name)

    def test_normal_redirect_unaffected_by_cycle_guard(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """A non-cyclic redirect still forwards correctly after the guard clears its context-local state.

        The cycle guard tracks in-flight ``(module, name)`` resolutions and must discard them once a lookup
        completes, so an ordinary redirect to a live target returns the target's value on every call — the
        guard must not leave stale entries that poison later lookups.
        """
        target = make_tmp_module("_test_cycle_target_tmp")
        target.real = lambda: "REAL"  # type: ignore[attr-defined]
        make_tmp_module("_test_cycle_src_tmp")
        deprecated_module("_test_cycle_src_tmp", target=target, **_DEPRS_CASE_MOD_ARGS)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            first = sys.modules["_test_cycle_src_tmp"].real  # type: ignore[attr-defined]
            second = sys.modules["_test_cycle_src_tmp"].real  # type: ignore[attr-defined]
        assert first() == "REAL"
        assert second() == "REAL"


class TestModuleLevelCallGuard:
    """Zero-arg ``deprecated_module()`` is only valid at module top level, never from a nested scope."""

    def test_function_scope_autodetect_raises_type_error(self) -> None:
        """Auto-detecting the module name from inside a function body raises ``TypeError``.

        A developer refactors a bottom-of-module ``deprecated_module()`` call into a helper (e.g. a
        ``_setup_deprecations()`` function) and forgets to pass ``module_name``.  The caller frame's
        ``__name__`` still resolves to the enclosing module, so a naive auto-detect would deprecate that
        entire module the moment the helper runs — a silent, action-at-a-distance foot-gun.  The
        ``f_locals is not f_globals`` guard must reject this with a ``TypeError`` naming the fix before any
        module is touched.
        """

        def _inner() -> None:
            deprecated_module(**_DEPRS_CASE_MOD_ARGS)

        with pytest.raises(TypeError, match="module top level"):
            _inner()

    def test_module_level_autodetect_installs_wrapper(self) -> None:
        """A top-level zero-arg call auto-detects the module and installs the wrapper.

        ``auto_math`` calls ``deprecated_module(deprecated_in=..., remove_in=...)`` with no ``module_name``
        from its own module body; at that scope ``f_locals`` IS ``f_globals``, so the guard passes and the
        module's own ``__name__`` is detected.  The imported module must therefore already be wrapped.
        """
        assert type(auto_math).__name__ == "_DeprecatedModuleWrapper"

    def test_explicit_module_name_from_function_scope_allowed(
        self, make_tmp_module: Callable[..., types.ModuleType]
    ) -> None:
        """Passing ``module_name`` explicitly bypasses the guard even when called from a function body.

        The guard only fires on the auto-detect path.  A caller that supplies ``module_name`` — as this
        test method (itself a function scope) does — knows exactly which module it means, so the call must
        succeed and install the wrapper regardless of the calling frame.
        """
        mod_name = "_test_explicit_fn_scope_tmp"
        make_tmp_module(mod_name)
        deprecated_module(mod_name, **_DEPRS_CASE_MOD_ARGS)
        assert type(sys.modules[mod_name]).__name__ == "_DeprecatedModuleWrapper"


class TestMissingVersion:
    """``deprecated_module()`` treats the version strings as optional but flags a missing ``deprecated_in``."""

    def test_missing_deprecated_in_warns(self, make_tmp_module: Callable[..., types.ModuleType]) -> None:
        """Omitting ``deprecated_in`` installs the wrapper but fires a ``UserWarning`` about the missing version.

        A maintainer deprecating a whole module but forgetting the ``deprecated_in`` version gets a vaguer
        notice and cannot gate the module with expiry audits. ``deprecated_module`` now defaults both version
        strings to ``""`` (consistent with ``@deprecated`` and the other factories, which do not require them
        either) and surfaces the omission immediately with a ``UserWarning`` instead of silently accepting a
        version-less deprecation.

        """
        mod_name = "_test_missing_deprecated_in_tmp"
        make_tmp_module(mod_name)
        with pytest.warns(UserWarning, match="no `deprecated_in`"):
            deprecated_module(mod_name, remove_in="2.0")
        assert type(sys.modules[mod_name]).__name__ == "_DeprecatedModuleWrapper"
