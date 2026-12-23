"""Runtime contract for field aliases on real classes."""

from __future__ import annotations

import copy
import dataclasses
import inspect
import os
import subprocess
import sys
import warnings
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
from typing import Any

import pytest

from deprecate import DeprecatedError, as_exceptions, assert_no_warnings, get_deprecation_config
from deprecate._fields import deprecated_fields
from tests.collections.api_current import field_construction as layouts
from tests.collections.api_current import fields as current
from tests.collections.api_deprecated import field_construction as grids
from tests.collections.api_deprecated import fields as legacy

_DEPRS_CASE_RECORD_ARGS: dict[str, Any] = {"deprecated_in": "0.17", "remove_in": "0.19"}
_REQUIRES_SLOTS = pytest.mark.skipif(sys.version_info < (3, 10), reason="Dataclass slots require Python 3.10")


@contextmanager
def _notice() -> Iterator[None]:
    """Require one rename warning on the line immediately following the context manager."""
    caller = sys._getframe(2)
    location = caller.f_code.co_filename, caller.f_lineno + 1
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        yield
    assert [item.category for item in seen] == [FutureWarning]
    assert (seen[0].filename, seen[0].lineno) == location
    assert all(word in str(seen[0].message) for word in ("Record", "data", "payload", "0.17", "0.19"))


class TestFieldUse:
    """Check alias semantics and exact user-facing diagnostics."""

    def test_property(self) -> None:
        """Redirect every access and expose metadata on the accessors.

        A consumer still mutates the field under its original spelling. Tools inspecting the class must see the
        property and the same deprecation information regardless of which accessor they examine.
        """
        record: type = legacy.Record
        alias = legacy.Record.data  # type: ignore[attr-defined]
        assert isinstance(alias, property)
        config = get_deprecation_config(alias.fget)
        assert config is not None
        assert config.attrs_mapping == {"data": "payload"}
        assert get_deprecation_config(alias.fset) is config
        assert get_deprecation_config(alias.fdel) is config
        with _notice():
            item = record(data=3, payload=4)
        with _notice():
            assert item.data == item.payload == 3
        with _notice():
            item.data = 5
        assert item.payload == 5
        with _notice():
            del item.data
        assert not hasattr(item, "payload")

    @pytest.mark.parametrize(
        "replace",
        [
            pytest.param(dataclasses.replace, id="dataclasses"),
            pytest.param(
                getattr(copy, "replace", None),
                marks=pytest.mark.skipif(not hasattr(copy, "replace"), reason="copy.replace requires Python 3.13"),
                id="copy",
            ),
        ],
    )
    def test_replace(self, replace: Callable) -> None:
        """Let the old name beat the copied destination.

        Replacement supplies the current payload automatically. The caller's edit must survive and point to this line.
        """
        item = legacy.Record(2)
        with _notice():
            changed = replace(item, data=7)
        assert changed.payload == 7
        assert item.payload == 2

    def test_canonical(self) -> None:
        """Keep current code silent.

        A migrated consumer can construct, copy and replace a record under strict warnings.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            item = legacy.Record(payload=5)
            assert copy.copy(item).payload == copy.deepcopy(item).payload == 5
            assert dataclasses.replace(item, payload=9).payload == 9

    def test_positional_collision(self) -> None:
        """Retain native binding errors.

        An argument supplied positionally and by its retired name has two values even after migration.
        """
        record: type = legacy.Record
        with _notice(), pytest.raises(TypeError, match="multiple values.*payload"):
            record(1, data=2)

    def test_ambiguous_keywords(self) -> None:
        """Reject conflicting aliases before warning.

        Legacy clients combining two different historical spellings must choose between them explicitly.
        """
        packet = legacy.fresh_packet()
        with assert_no_warnings(), pytest.raises(TypeError, match="payload"):
            packet(body=4, data=2)

    def test_non_init(self) -> None:
        """Redirect only the attribute of computed storage.

        A derived value can be changed after construction but neither spelling belongs in the constructor.
        """
        derived: type = legacy.Derived
        with pytest.raises(TypeError, match="data"):
            derived(data=2)
        item = derived()
        with pytest.warns(FutureWarning, match="payload"):
            item.data = 6
        assert item.payload == 6

    def test_existing_property(self) -> None:
        """Honor existing getter behavior and quota.

        A custom compatibility property transforms the payload and intentionally forbids mutation.
        """
        calculated: type = legacy.Calculated
        with pytest.warns(FutureWarning, match="payload"):
            item = calculated(data=4)
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always")
            assert item.data == 5
            assert item.data == 5
        assert [str(w.message) for w in seen] == ["custom read"]
        with pytest.raises(AttributeError):
            item.data = 0
        with pytest.raises(AttributeError):
            del item.data

    def test_explicit_non_init(self) -> None:
        """Keep attribute-only fields outside custom keyword remapping.

        An author accepts arbitrary options alongside a parameter that shares a computed field's name.
        """
        with assert_no_warnings():
            item = legacy.Manual(data=5)
        assert item.options == {"data": 5}
        assert item.payload == 0

    def test_stacked(self) -> None:
        """Keep release schedules separate.

        Two fields migrate on different dates, including when both are supplied to the same constructor.
        """
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always")
            stacked: type = legacy.Stacked
            item = stacked(data=5, time=7)
            assert (item.data, item.time) == (5, 7)
        messages = [str(w.message) for w in seen]
        assert len(messages) == 4
        assert sum(all(part in msg for part in ("data", "0.17", "0.19")) for msg in messages) == 2
        assert sum(all(part in msg for part in ("time", "0.16", "0.20")) for msg in messages) == 2


class TestDeclarations:
    """Check definition-time validation without changing unrelated classes."""

    @pytest.mark.parametrize(
        ("cls", "new", "problem"),
        [
            pytest.param(current.Packet, "unknown", "unknown", id="missing"),
            pytest.param(current.Packet, None, "data", id="none"),
            pytest.param(current.Packet, 4, "data", id="integer"),
            pytest.param(current.Constant, "payload", "data", id="constant"),
            pytest.param(current.Occupied, "payload", "data", id="field"),
            pytest.param(current.Computed, "payload", "data", id="property"),
            pytest.param(current.Positional, "payload", "positional", id="positional-only"),
            pytest.param(current.Unchanged, "data", "data", id="self-reference"),
            pytest.param(legacy.Scheduled, "payload", "remove_in", id="schedule"),
            pytest.param(legacy.Stacked, "timestamp", "data", id="duplicate"),
        ],
    )
    def test_invalid(self, cls: type, new: Any, problem: str) -> None:  # noqa: ANN401
        """Reject invalid declarations atomically.

        A developer trying a bad migration should be able to correct it without a partial wrapper left behind.
        """
        before = dict(vars(cls))
        with pytest.raises(TypeError, match=problem):
            deprecated_fields({"data": new}, **_DEPRS_CASE_RECORD_ARGS)(cls)
        assert dict(vars(cls)) == before

    @pytest.mark.parametrize("kind", ["default", "field", "bare"])
    def test_redeclaration(self, kind: str) -> None:
        """Reject a field even before decorators run.

        A subclass of a dataclass cannot reuse an alias for storage even if it supplies an ordinary default.
        """
        with pytest.raises(TypeError, match="data"):
            legacy.redeclare(kind)

    @pytest.mark.parametrize("kind", ["property", "constant", "classvar", "alias", "qualified"])
    def test_override(self, kind: str) -> None:
        """Allow third-party attribute overrides.

        A subclass can reuse the retired name for a class constant or computed property without replacing storage.
        """
        with pytest.warns(UserWarning, match="data") as seen:
            child = legacy.override(kind)
        assert len(seen) == 1
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            assert child(5).data == 6

    def test_base_conflict(self) -> None:
        """Detect competing destinations while defining a child.

        An application joins two libraries with incompatible migrations for the same spelling.
        """
        with pytest.raises(TypeError, match="data"):
            type("Child", (legacy.Record, legacy.Incompatible), {})

    def test_intermediate_allocator(self) -> None:
        """Preserve native forwarding errors between two decorated bases.

        A mixin forwards every keyword to object. Only a legacy call needs compatibility handling there.
        """
        cls: type = legacy.Mixed
        with pytest.raises(TypeError, match="object.__new__"):
            cls(payload=5)
        with pytest.warns(FutureWarning, match="data"):
            assert cls(data=5).payload == 5

    @pytest.mark.parametrize(
        ("cls", "args"),
        [
            pytest.param(current.Variadic, (1,), id="variadic"),
            pytest.param(current.Routed, (), id="metaclass"),
            pytest.param(current.Custom, (), id="explicit"),
            pytest.param(current.Mixed, (), id="inherited"),
        ],
    )
    def test_signature(self, cls: type, args: tuple[int, ...]) -> None:
        """Preserve signatures unusual constructors expose to frameworks.

        Tooling may read either variadic positional arguments or a signature explicitly set by the author.
        """
        before = inspect.signature(cls)
        renamed: type = deprecated_fields({"data": "payload"}, **_DEPRS_CASE_RECORD_ARGS)(cls)
        assert inspect.signature(renamed) == before
        with pytest.warns(FutureWarning, match="payload"):
            assert renamed(*args, data=2).payload == 2
        assert inspect.signature(renamed) == before


class TestFieldWarnings:
    """Exercise delivery, caller attribution and synchronized publication."""

    @pytest.mark.parametrize(
        "call",
        [
            pytest.param(lambda: legacy.Forwarding(data=2), id="forwarding-init"),
            pytest.param(legacy.assign, id="custom-setattr"),
        ],
    )
    def test_forwarder(self, call: Callable) -> None:
        """Attribute warnings to application forwarding code.

        A forwarding constructor or assignment override is the point where a library can start using the new name.
        """
        with pytest.warns(FutureWarning, match="data") as seen:
            item = call()
        assert len(seen) == 1
        assert (seen[0].filename, seen[0].lineno) == (legacy.__file__, item.caller)

    def test_budget(self) -> None:
        """Share budgets across receivers and isolate each operation.

        One library creates both parent and child instances. Reading the alias cannot suppress a write or deletion.
        """
        log: list[str] = []
        packet = legacy.fresh_packet(stream=log.append)
        child = type("Child", (packet,), {})
        item = packet(data=1)
        other = child(data=2)
        assert len(log) == 1
        assert (item.data, other.data) == (1, 2)
        assert len(log) == 2
        item.data = other.data = 3
        assert len(log) == 3
        assert item.body == 3
        assert child(body=9).payload == 9
        assert len(log) == 5
        del other.data
        del item.data
        assert len(log) == 6

    def test_template(self) -> None:
        """Render the documented placeholder set.

        A logging sink distinguishes a constructor argument migration from a property migration using the same template.
        """
        log: list[str] = []
        template = "%(source_name)s|%(source_path)s|%(target_name)s|%(target_path)s|%(argument_map)s|"
        packet = legacy.fresh_packet(stream=log.append, message_template=template + "%(deprecated_in)s|%(remove_in)s")
        assert packet(data=1).data == 1
        path = f"{packet.__module__}.{packet.__qualname__}"
        assert log == [
            f"Message|{path}|payload||`data` -> `payload`|0.17|0.19",
            f"data|{path}.data|payload|Message.payload||0.17|0.19",
        ]

    def test_delivery_retry(self) -> None:
        """Release a warning reservation when delivery fails.

        A caller first promotes warnings to errors. A later successful call must still receive its one notice.
        """
        packet = legacy.fresh_packet()
        with warnings.catch_warnings():
            warnings.simplefilter("error", FutureWarning)
            with pytest.raises(FutureWarning, match="payload"):
                packet(data=1)
        with pytest.warns(FutureWarning, match="payload") as seen:
            assert packet(data=2).payload == packet(data=2).payload == 2
        assert len(seen) == 1

    def test_strict_scope(self) -> None:
        """Refuse deprecated operations before mutation regardless of the budget.

        Tests can turn a silent migration into an error temporarily without changing global policy.
        """
        packet = legacy.fresh_packet(stream=None, num_warns=0)
        item = packet(1)
        with as_exceptions():
            with pytest.raises(DeprecatedError, match="data"):
                packet(data=2)
            with pytest.raises(DeprecatedError, match="payload"):
                item.data = 2
        assert item.data == 1

    @pytest.mark.subprocess
    def test_environment(self) -> None:
        """Read fatal policy at import time.

        A fresh application sets the environment variable before importing the library.
        """
        result = subprocess.run(
            [sys.executable, "-c", "from tests.collections.api_deprecated.fields import Record; Record(data=1)"],
            env={**os.environ, "DEPRECATE_AS_EXCEPTIONS": "1"},
            capture_output=True,
            timeout=30,
        )
        assert result.returncode != 0
        assert b"DeprecatedError:" in result.stderr
        assert b"payload" in result.stderr

    def test_concurrent_first_call(self) -> None:
        """Publish one initializer and reserve one warning.

        Eight workers start using a newly declared message class together before any caller has initialized it.
        """
        log: list[str] = []
        packet = legacy.fresh_packet(stream=log.append)
        original = vars(packet)["__init__"]
        barrier = Barrier(8)

        def _construct(value: int) -> tuple[int, Callable]:
            """Observe the initializer visible to each worker."""
            barrier.wait(timeout=30)
            return packet(data=value).payload, vars(packet)["__init__"]

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_construct, range(8)))
        wrapper = vars(packet)["__init__"]
        assert results == [(value, wrapper) for value in range(8)]
        assert wrapper.__wrapped__ is original
        assert len(log) == 1


def _renamed(cls: type, **kwargs: int) -> Any:  # noqa: ANN401
    """Verify that construction translates one keyword and emits one warning."""
    with pytest.warns(FutureWarning, match="width") as seen:
        obj: Any = cls(width=17, **kwargs)
    assert len(seen) == 1
    assert obj.columns == 17
    assert type(obj) is cls
    return obj


class TestConstructorIdentity:
    """Preserve the class, its defaults and its reported signature."""

    def test_plain_class(self) -> None:
        """Keep references and signature stable through the first allocation.

        A caller may cache the class before decoration and inspect it before or after creating a grid.
        """
        assert grids.RenamedGrid is layouts.Grid
        assert inspect.signature(layouts.Grid) == grids.grid_signature
        assert _renamed(layouts.Grid).spacing == 1
        assert inspect.signature(layouts.Grid) == grids.grid_signature

    @_REQUIRES_SLOTS
    @pytest.mark.parametrize("index", [pytest.param(0, id="base"), pytest.param(1, id="child")])
    def test_slotted_alias(self, index: int) -> None:
        """Redirect mutations without creating separate storage.

        A slotted grid has no instance dictionary for a legacy alias to use, even on the extended grid.
        """
        grid = grids.grid_hierarchy(slots=True)[index]
        item = grid(columns=3)
        assert not hasattr(item, "__dict__")
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always")
            item.width = 5
            assert item.width == item.columns == 5
            del item.width
        assert [notice.category for notice in seen] == [FutureWarning] * 3
        assert all("width" in str(notice.message) for notice in seen)
        assert not hasattr(item, "columns")

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param({}, id="mutable"),
            pytest.param({"frozen": True}, id="frozen"),
            pytest.param({"slots": True}, marks=_REQUIRES_SLOTS, id="slots"),
            pytest.param({"slots": True, "frozen": True}, marks=_REQUIRES_SLOTS, id="frozen-slots"),
        ],
    )
    @pytest.mark.parametrize("index", [pytest.param(0, id="base"), pytest.param(1, id="child")])
    def test_generated_initializer(self, options: dict[str, bool], index: int) -> None:
        """Expose the actual generated signature before and after first use.

        A form builder inspects the class before constructing a grid and expects default dimensions to survive.
        """
        cls = grids.grid_hierarchy(**options)[index]
        initializer = inspect.signature(getattr(cls, "__init__"))
        expected = initializer.replace(parameters=list(initializer.parameters.values())[1:])
        assert inspect.signature(cls) == expected
        obj = _renamed(cls)
        assert inspect.signature(cls) == expected
        assert obj == cls(columns=17)

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param({}, id="dict"),
            pytest.param({"slots": True}, marks=_REQUIRES_SLOTS, id="slots"),
        ],
    )
    def test_frozen_alias(self, options: dict[str, bool]) -> None:
        """Redirect reads without allowing writes or deletion on frozen grids.

        A consumer still reading the old field must respect the same immutability as users of the new spelling.
        """
        base, _ = grids.grid_hierarchy(frozen=True, **options)
        obj = base(columns=2)
        with pytest.warns(FutureWarning, match="width") as seen:
            assert obj.width == 2
        assert len(seen) == 1
        with pytest.raises(dataclasses.FrozenInstanceError):
            obj.width = 3
        with pytest.raises(dataclasses.FrozenInstanceError):
            del obj.width
        assert obj.columns == 2


class TestInheritedInitializers:
    """Apply renames at the initializer that actually consumes each keyword."""

    def test_explicit_parent_call(self) -> None:
        """Prepare a generated parent initializer before it is called explicitly.

        A widget inspects raw options and calls its panel initializer without anyone having constructed a panel.
        """
        widget = _renamed(grids.Widget)
        assert widget.raw == {"width": 17}
        assert widget.rows == 6

    @pytest.mark.parametrize(
        "warm",
        [
            pytest.param(False, id="child-first"),
            pytest.param(True, id="parent-first"),
        ],
    )
    def test_inherited_from_left(self, warm: bool) -> None:
        """Combine both bases' schedules only on their common subclass.

        An inherited initializer can already have served direct users when the first child is constructed.
        """
        left, child = grids.inherited_grid(warm=warm)
        with pytest.warns(FutureWarning) as seen:
            obj = child(width=17, height=3)
        assert (obj.columns, obj.rows) == (17, 3)
        assert len(seen) == 2
        with pytest.raises(TypeError, match="height"):
            left(columns=1, height=3)

    def test_generated_from_two_bases(self) -> None:
        """Translate two inherited names and retain their distinct schedules.

        Clients supplying dimensions from different base classes need separate removal notices.
        """
        cls: type = grids.Rectangle
        with pytest.warns(FutureWarning) as seen:
            assert cls(width=17, height=3) == cls(columns=17, rows=3)
        assert len(seen) == 2
        assert any("width" in str(w.message) and "2.0" in str(w.message) for w in seen)
        assert any("height" in str(w.message) and "3.0" in str(w.message) for w in seen)

    def test_unrelated_mixin(self) -> None:
        """Keep the original initializer on a shared mixin.

        An unrelated consumer of the mixin must still reject the old keyword.
        """
        _renamed(grids.SharedInit)
        assert layouts.ColumnMixin.__init__ is grids.original_mixin_init
        other: type = layouts.OtherGrid
        with pytest.raises(TypeError, match="width"):
            other(width=1)
        assert other(columns=3).columns == 3

    def test_keyword_only_destination(self) -> None:
        """Translate an explicit keyword while preserving arbitrary options.

        A grid accepts extension options alongside its required column count.
        """
        assert _renamed(grids.Flexible, spacing=4).extra == {"spacing": 4}

    @pytest.mark.parametrize(
        ("cls", "args", "kwargs", "expected"),
        [
            pytest.param(grids.CatchAll, (), {"width": 1}, {"width": 1}, id="catch-all"),
            pytest.param(grids.BothNames, (), {"width": 1, "columns": 2}, (1, 2), id="both-names"),
            pytest.param(grids.OldName, (), {"width": 1}, 1, id="old-name"),
            pytest.param(grids.Positional, (2,), {"width": 1}, {"width": 1}, id="positional-only"),
        ],
    )
    def test_ineligible(self, cls: type, args: tuple[int, ...], kwargs: dict[str, int], expected: object) -> None:
        """Leave subclass-specific keywords alone.

        A subclass can reuse the old spelling or collect arbitrary options without opting into a rename.
        """
        with assert_no_warnings():
            assert cls(*args, **kwargs).received == expected

    def test_neither_spelling(self) -> None:
        """Report the original unexpected keyword.

        A subclass with an unrelated constructor should diagnose what the caller supplied.
        """
        cls: type = grids.OtherName
        with assert_no_warnings(), pytest.raises(TypeError, match="width"):
            cls(width=1)


class TestAllocation:
    """Preserve custom allocators and Python's argument binding."""

    @pytest.mark.parametrize(
        ("name", "keyword"),
        [
            pytest.param("First", "width", id="earlier-mixin"),
            pytest.param("Last", "width", id="later-mixin"),
            pytest.param("Own", "width", id="own"),
            pytest.param("Cooperative", "width", id="cooperative"),
            pytest.param("Explicit", "columns", id="explicit-destination"),
            pytest.param("Chain", "width", id="forward-to-mixin"),
        ],
    )
    def test_custom_allocator_runs_once(self, name: str, keyword: str) -> None:
        """Deliver original options unless the allocator explicitly requires the destination.

        A custom allocator may reserve a resource before the generated initializer sets any fields.
        """
        classes, calls = grids.allocating_grids()
        cls = classes[name]
        _renamed(cls)
        assert calls == [{keyword: 17}]
        assert cls(columns=9).columns == 9
        assert calls == [{keyword: 17}, {"columns": 9}]

    def test_forward_to_object(self) -> None:
        """Consume the renamed input before it reaches the default allocator.

        A cooperative allocator forwards all options even when the next allocator accepts none.
        """
        _renamed(layouts.grid_types(grids.rename_width)["Forward"])

    @pytest.mark.parametrize("name", ["Base", "Child", "Mixed", "Unrelated", "Keyword"])
    @pytest.mark.parametrize(
        ("args", "kwargs"),
        [
            pytest.param((), {}, id="missing"),
            pytest.param((), {"wrong": 1}, id="unknown"),
            pytest.param((1, 2, 3), {}, id="excess-positional"),
            pytest.param((1,), {"columns": 2}, id="duplicate"),
            pytest.param((), {"cls": 1}, id="receiver-name"),
        ],
    )
    def test_native_binding(self, name: str, args: tuple[int, ...], kwargs: dict[str, int]) -> None:
        """Match Python's own error text on calls without a deprecated spelling.

        Callers relying on native constructor errors should see the same diagnostics after a field rename.
        """
        original = layouts.grid_types()[name]
        renamed = layouts.grid_types(grids.rename_width)[name]
        with assert_no_warnings():
            assert original(columns=2).columns == renamed(columns=2).columns == 2
            with pytest.raises(TypeError) as expected:
                original(*args, **kwargs)
            with pytest.raises(TypeError) as actual:
                renamed(*args, **kwargs)
        assert actual.value.args == expected.value.args

    @pytest.mark.parametrize(
        ("name", "args", "kwargs"),
        [
            pytest.param("Unrelated", (), {"width": 1}, id="unrelated-mixin"),
            pytest.param("Forward", (), {"columns": 5}, id="forward-to-object"),
            pytest.param("Restricted", (), {"width": 1}, id="positional-allocator"),
            pytest.param("Empty", (1,), {}, id="implicit-positional"),
            pytest.param("Empty", (), {"columns": 1}, id="implicit-keyword"),
        ],
    )
    def test_native_rejections(self, name: str, args: tuple[int, ...], kwargs: dict[str, int]) -> None:
        """Preserve allocator and unrelated branch errors.

        Classes without an eligible initializer or allocator still reject unsupported input at call time.
        """
        original = layouts.grid_types()[name]
        renamed = layouts.grid_types(grids.rename_width)[name]
        with pytest.raises(TypeError) as expected:
            original(*args, **kwargs)
        with assert_no_warnings(), pytest.raises(TypeError) as actual:
            renamed(*args, **kwargs)
        assert actual.value.args == expected.value.args

    def test_restrictive_signature(self) -> None:
        """Retain a positional-only allocator's signature and valid positional call.

        Tools inspecting a subclass must see its allocator even if the parent accepts keywords.
        """
        original = layouts.grid_types()["Restricted"]
        renamed = layouts.grid_types(grids.rename_width)["Restricted"]
        assert inspect.signature(renamed) == inspect.signature(original)
        assert renamed(3).columns == 3

    def test_implicit_constructor(self) -> None:
        """Construct an annotation-only class without arguments.

        A grid can declare fields populated later by the application.
        """
        cls = layouts.grid_types(grids.rename_width)["Empty"]
        assert type(cls()) is cls
