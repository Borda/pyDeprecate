"""Runtime contract for field aliases on real classes."""

from __future__ import annotations

import copy
import dataclasses
import inspect
import os
import pickle
import subprocess
import sys
import warnings
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import wraps
from threading import Barrier
from typing import Any
from unittest.mock import patch

import pytest
import typing_extensions

from deprecate import DeprecatedError, as_exceptions, assert_no_warnings, deprecated_fields, get_deprecation_config
from tests._helpers import _captured_warnings
from tests.collections.api_current import field_construction as layouts
from tests.collections.api_current import fields as current
from tests.collections.api_deprecated import field_construction as grids
from tests.collections.api_deprecated import fields as legacy

_DEPRS_CASE_RECORD_ARGS: dict[str, Any] = {"deprecated_in": "0.17", "remove_in": "0.19"}
_REQUIRES_SLOTS = pytest.mark.skipif(sys.version_info < (3, 10), reason="Dataclass slots require Python 3.10")
#: Python 3.10 dataclasses replace the subclass restorer, and protocols 0 and 1 never call the hooked allocator.
_COLD_SLOTS = pytest.mark.skipif(sys.version_info < (3, 11), reason="documented limit of Python 3.10")

#: PEP 702 puts its own allocator on a class, so its place next to the field rename matters.
_RETIRED_CLASSES = pytest.mark.parametrize(
    "cls",
    [
        pytest.param(legacy.RetiredChild, id="on-subclass"),
        pytest.param(legacy.RetiredAbove, id="above-rename"),
        pytest.param(legacy.RetiredBelow, id="below-rename"),
    ],
)

_ARGUMENT_NOTICE = (
    "The `Record` uses deprecated arguments: `data` -> `payload`."
    " They were deprecated since v0.17 and will be removed in v0.19."
)
_ATTRIBUTE_NOTICE = "The `data` was deprecated since v0.17 in favor of `Record.payload`. It will be removed in v0.19."


@contextmanager
def _notice(message: str = _ARGUMENT_NOTICE) -> Iterator[None]:
    """Require exactly this rename warning on the line immediately following the context manager."""
    caller = sys._getframe(2)
    location = caller.f_code.co_filename, caller.f_lineno + 1
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        yield
    assert [item.category for item in seen] == [FutureWarning]
    assert (seen[0].filename, seen[0].lineno) == location
    assert str(seen[0].message) == message


def _copy_class(cls: type) -> type:
    """Rebuild a shared fixture class with its own body, so decorating it leaves the original untouched."""
    body = {name: value for name, value in vars(cls).items() if name not in ("__dict__", "__weakref__")}
    return type(cls)(cls.__name__, cls.__bases__, body)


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
        with _notice(_ATTRIBUTE_NOTICE):
            assert item.data == item.payload == 3
        with _notice(_ATTRIBUTE_NOTICE):
            item.data = 5
        assert item.payload == 5
        with _notice(_ATTRIBUTE_NOTICE):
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
        # Python 3.14 caches annotation metadata on the first inspection of a class.
        if sys.version_info >= (3, 14):
            inspect.get_annotations(cls)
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

    @pytest.mark.parametrize(
        "other",
        [
            pytest.param(legacy.Incompatible, id="competing-destinations"),
            pytest.param(legacy.ReversedPacket, id="reciprocal-aliases"),
        ],
    )
    def test_base_conflict(self, other: type) -> None:
        """Detect competing destinations while defining a child.

        An application joins two libraries that disagree about which spellings are canonical.
        """
        with pytest.raises(TypeError, match="data"):
            type("Child", (legacy.Record, other), {})

    def test_plain_base_redeclaration(self) -> None:
        """Reject storage over an alias only after the subclass becomes a dataclass.

        A plain subclass can annotate the alias for type checkers. A generated initializer would instead
        copy the inherited property into the canonical field when no value is supplied.
        """
        assert legacy.AnnotatedRecord(payload=5).payload == 5
        cls: type = legacy.RedeclaredRecord
        with pytest.raises(TypeError, match="data"):
            cls(payload=5)

    @pytest.mark.parametrize("kind", ["static", "class"])
    def test_descriptor_signature(self, kind: str) -> None:
        """Preserve the signature of a descriptor initializer before and after preparation.

        A framework inspects the class before constructing its first object and again after startup.
        """
        cls, _ = current.descriptor_initializer(kind)
        # Before Python 3.11 class inspection drops a second receiver from descriptor initializers.
        before = inspect.signature(getattr(cls, "__init__"))
        deprecated_fields({"data": "payload"}, **_DEPRS_CASE_RECORD_ARGS)(cls)
        assert inspect.signature(cls) == before
        cls(payload=1)
        assert inspect.signature(cls) == before

    @pytest.mark.parametrize("kind", ["static", "class"])
    def test_descriptor_binding(self, kind: str) -> None:
        """Preserve the native receiver for each spelling of a constructor keyword.

        A subclass inherits a prepared initializer. Its class method must receive the subclass, while
        a static initializer only receives the caller's keyword.
        """
        cls, calls = current.descriptor_initializer(kind)
        deprecated_fields({"data": "payload"}, **_DEPRS_CASE_RECORD_ARGS)(cls)
        with assert_no_warnings():
            cls(payload=1)
        child = type("Child", (cls,), {})
        with pytest.warns(FutureWarning, match="payload"):
            child(data=2)
        assert calls == [(cls, 1), (child if kind == "class" else cls, 2)]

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
        renamed: type = deprecated_fields({"data": "payload"}, **_DEPRS_CASE_RECORD_ARGS)(_copy_class(cls))
        assert inspect.signature(renamed) == before
        with pytest.warns(FutureWarning, match="payload"):
            assert renamed(*args, data=2).payload == 2
        assert inspect.signature(renamed) == before

    def test_signature_of_callable_instance(self) -> None:
        """Report the parameters of ``__call__`` for an instance, not those of the constructor.

        A plugin registry inspects each callable step it receives to pass the right arguments. Renaming a constructor
        parameter of a step class must not change what the registry sees on a finished step.
        """

        @deprecated_fields({"data": "payload"}, **_DEPRS_CASE_RECORD_ARGS)
        class Step:
            def __init__(self, payload: int = 0) -> None:
                self.payload = payload

            def __call__(self, first: int, *, last: int = 0) -> int:
                return first + last

        assert list(inspect.signature(Step).parameters) == ["payload"]
        assert list(inspect.signature(Step()).parameters) == ["first", "last"]
        assert not hasattr(Step(), "__signature__")

    def test_empty_mapping_names_only_accepted_options(self) -> None:
        """Explain an empty mapping in terms of what ``deprecated_fields`` accepts.

        A maintainer fills the mapping from a table that turns out empty. The warning must not send them to the options
        of ``deprecated``, which this decorator refuses.
        """

        class Step: ...

        with pytest.warns(UserWarning, match="`@deprecated_fields` on `Step` got an empty mapping") as seen:
            assert deprecated_fields({}, **_DEPRS_CASE_RECORD_ARGS)(Step) is Step
        assert "target" not in str(seen[0].message)
        assert "args_mapping" not in str(seen[0].message)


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
        control = layouts.frozen_grid(**options)(columns=2)
        obj = base(columns=2)
        with pytest.warns(FutureWarning, match="width") as seen:
            assert obj.width == 2
        assert len(seen) == 1
        # Native frozen slots raise TypeError for non-field names on some Python versions.
        with pytest.raises((dataclasses.FrozenInstanceError, TypeError)) as write:
            control.width = 3
        with pytest.raises(type(write.value)):
            obj.width = 3
        with pytest.raises((dataclasses.FrozenInstanceError, TypeError)) as delete:
            del control.width
        with pytest.raises(type(delete.value)):
            del obj.width
        assert obj.columns == 2


def _reject_empty(cls: type) -> type:
    """Add a check behind the initializer the class has or inherits, keeping its metadata."""
    initialize: Callable = getattr(cls, "__init__")

    @wraps(initialize)
    def _checked(self: Any, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        """Refuse a grid without columns."""
        initialize(self, *args, **kwargs)
        if self.columns < 1:
            raise ValueError("columns must be positive")

    setattr(cls, "__init__", _checked)
    return cls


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

    @pytest.mark.parametrize(
        "warm",
        [
            pytest.param(False, id="child-first"),
            pytest.param(True, id="parent-first"),
        ],
    )
    def test_wrapped_parent_initializer(self, warm: bool) -> None:
        """Run the code a subclass adds around the initializer it inherits.

        An application checks its grids in a class decorator that wraps ``cls.__init__`` with ``functools.wraps``. The
        check must reject an empty grid whether or not anyone has constructed the parent before.
        """
        base, _ = grids.grid_hierarchy()
        if warm:
            base(columns=1)
        checked = _reject_empty(type("Checked", (base,), {}))
        with pytest.raises(ValueError, match="columns must be positive"):
            checked(columns=0)
        _renamed(checked)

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

    @pytest.mark.parametrize("keyword", ["width", "columns"])
    def test_neither_spelling(self, keyword: str) -> None:
        """Report the original unexpected keyword.

        A subclass with an unrelated constructor should diagnose what the caller supplied.
        """
        cls: type = grids.OtherName
        with assert_no_warnings(), pytest.raises(TypeError, match=keyword):
            cls(**{keyword: 1})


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

    def test_strict_mode_stops_before_custom_allocator(self) -> None:
        """Refuse an old keyword before a custom allocator reserves anything.

        A test suite turns deprecations into errors. The refused call must not leave a buffer that no object owns.
        """
        classes, calls = grids.allocating_grids()
        with as_exceptions(), pytest.raises(DeprecatedError, match="columns"):
            classes["Own"](width=17)
        assert calls == []

    def test_allocator_returning_other_type_still_warns(self) -> None:
        """Announce the rename when a class hands out an object of another type.

        A class acts as a factory: its allocator returns a plain number, so Python never runs the initializer that
        normally warns. Callers that use the old keyword still need the notice, and strict mode must still refuse it.
        """

        @deprecated_fields({"data": "payload"}, **_DEPRS_CASE_RECORD_ARGS)
        class Record:
            def __new__(cls, payload: int = 0) -> Any:  # noqa: ANN401
                return payload

            def __init__(self, payload: int = 0) -> None: ...

        with as_exceptions(), pytest.raises(DeprecatedError, match="payload"):
            Record(data=1)  # type: ignore[call-arg]
        with _notice():
            assert Record(data=2) == 2  # type: ignore[call-arg]
        with assert_no_warnings():
            assert Record(payload=3) == 3

    @pytest.mark.parametrize(
        "retired",
        [
            pytest.param(False, id="current"),
            pytest.param(True, id="pep702"),
        ],
    )
    def test_allocator_returning_new_subclass(self, retired: bool) -> None:
        """Translate the old keyword for a subclass that a factory class picks for the first time.

        A shape picks its subclass by an option, as ``pathlib.Path`` does by platform. Python then runs the initializer
        of the subclass, which nobody has constructed before. The factory may carry a PEP 702 decorator as well.
        """

        @deprecated_fields({"length": "size"}, **_DEPRS_CASE_RECORD_ARGS)
        @dataclasses.dataclass
        class Shape:
            size: int
            kind: str = "square"

            def __new__(cls, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                return super().__new__(Circle if kwargs.get("kind") == "circle" else cls)

        @dataclasses.dataclass
        class Circle(Shape):
            unit: str = "cm"

        factory: Any = typing_extensions.deprecated("Use `Circle` instead.")(Shape) if retired else Shape
        with _captured_warnings() as seen:
            assert factory(length=2, kind="circle") == Circle(size=2, kind="circle")
        assert [item.category for item in seen] == [DeprecationWarning] * retired + [FutureWarning]

    def test_allocator_of_base_without_the_field_argument(self) -> None:
        """Accept the old keyword on the first call when only the created subclass takes the field.

        A factory base declares and renames the field but leaves its initializer to the subclasses. The first call
        through the base must behave as every later one, whether or not the subclass was constructed before.
        """

        @deprecated_fields({"length": "size"}, **_DEPRS_CASE_RECORD_ARGS)
        class Shape:
            size: int

            def __new__(cls, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                return object.__new__(Circle if cls is Shape else cls)

        @dataclasses.dataclass
        class Circle(Shape):
            size: int = 0

        factory: Any = Shape
        with pytest.warns(FutureWarning, match="length"):
            assert factory(length=2) == Circle(size=2)

    @pytest.mark.parametrize(
        ("args", "kwargs", "renames"),
        [
            pytest.param((3,), {}, [], id="positional"),
            pytest.param((), {"payload": 3}, [], id="current-name"),
            pytest.param((), {"data": 3}, [FutureWarning], id="old-name"),
        ],
    )
    @_RETIRED_CLASSES
    def test_pep702_class(
        self, cls: type, args: tuple[int, ...], kwargs: dict[str, int], renames: list[type[Warning]]
    ) -> None:
        """Construct a class that is retired as a whole next to a renamed field.

        A project retires its own subclass with ``@warnings.deprecated`` while the library behind it renames a field, or
        a library puts both decorators on one class. Every call that worked before the rename must still work.
        """
        with _captured_warnings() as seen:
            assert cls(*args, **kwargs).payload == 3
        assert [item.category for item in seen] == [DeprecationWarning, *renames]

    @pytest.mark.parametrize("copies_metadata", [pytest.param(False, id="plain"), pytest.param(True, id="wraps")])
    def test_subclass_forwarding_current_name(self, copies_metadata: bool) -> None:
        """Keep Python's own error for a subclass whose allocator hands every argument to the default one.

        A user copies the parent's name and docstring onto their allocator with ``functools.wraps``. That must not turn
        a call that fails without the field rename into one that passes.
        """

        @deprecated_fields({"data": "payload"}, **_DEPRS_CASE_RECORD_ARGS)
        @dataclasses.dataclass
        class Parent:
            payload: int = 0

        def forward(cls: type, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            return Parent.__new__(cls, *args, **kwargs)

        allocator = wraps(Parent.__new__)(forward) if copies_metadata else forward
        child = type("Child", (Parent,), {"__new__": allocator})
        with pytest.raises(TypeError, match="object.__new__"):
            child(payload=2)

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


def _load_saved(saved: object, receiver: type, expected_state: object, protocol: int = pickle.DEFAULT_PROTOCOL) -> Any:  # noqa: ANN401
    """Write a real historical pickle, then resolve its class as it would be after the upgrade."""
    assert saved.__reduce_ex__(protocol)[2] == expected_state
    blob = pickle.dumps(saved, protocol=protocol)
    with patch.object(current, type(saved).__name__, new=receiver), as_exceptions(), assert_no_warnings():
        restored = pickle.loads(blob)  # noqa: S301 - generated from the local fixture above
    assert type(restored) is receiver
    return restored


class TestFieldPickle:
    """Restore historical objects without exercising the warning machinery."""

    @pytest.mark.parametrize(
        ("source", "receiver", "state"),
        [
            pytest.param(current.SavedPacket, legacy.Record, {"data": 3}, id="instance-dict"),
            pytest.param(current.SavedPacket, legacy.Calculated, {"data": 3}, id="accepted-getter"),
            pytest.param(current.SavedPacket, legacy.CalculatedChild, {"data": 3}, id="inherited-getter"),
            pytest.param(current.SavedSlot, legacy.WritableSlot, (None, {"data": 3}), id="bypass-setter"),
            pytest.param(current.SavedSlot, legacy.Slotted, (None, {"data": 3}), id="slots-only"),
            pytest.param(current.SavedSlot, legacy.Record, (None, {"data": 3}), id="slot-to-dict"),
            pytest.param(current.SavedPacket, legacy.Slotted, {"data": 3}, id="dict-to-slot"),
            pytest.param(
                current.SavedPacket,
                getattr(legacy, "FrozenPacket", None),
                {"data": 3},
                marks=_REQUIRES_SLOTS,
                id="dict-to-frozen-slots",
            ),
            pytest.param(
                current.SavedSlot,
                getattr(legacy, "FrozenPacket", None),
                (None, {"data": 3}),
                marks=_REQUIRES_SLOTS,
                id="slot-to-frozen-slots",
            ),
        ],
    )
    def test_storage(self, source: type, receiver: type, state: object) -> None:
        """Restore the value into the current storage layout.

        A release may change slots or retain a compatibility property. Saved values must bypass its conversions.
        """
        item = _load_saved(source(3), receiver, state)
        assert item.payload == 3
        assert "data" not in getattr(item, "__dict__", {})

    @_REQUIRES_SLOTS
    @pytest.mark.parametrize(
        ("protocol", "constructed_first"),
        [
            pytest.param(0, False, marks=_COLD_SLOTS, id="cold-protocol-0"),
            pytest.param(1, False, marks=_COLD_SLOTS, id="cold-protocol-1"),
            pytest.param(pickle.DEFAULT_PROTOCOL, False, id="cold-default-protocol"),
            pytest.param(0, True, id="constructed-protocol-0"),
            pytest.param(1, True, id="constructed-protocol-1"),
        ],
    )
    @pytest.mark.parametrize(
        "base",
        [
            pytest.param(legacy.PlainRecord, id="plain"),
            pytest.param(getattr(legacy, "FrozenPacket", None), id="frozen"),
        ],
    )
    def test_frozen_child(self, protocol: int, constructed_first: bool, base: type) -> None:
        """Restore named state into a frozen slotted subclass, before or after its first construction.

        Older pickle protocols allocate through object directly, so the first state restoration may precede
        any preparation of the subclass initializer. Python 3.10 users follow the documented recovery and construct
        one instance before loading such a pickle.
        """
        child = legacy.frozen_child(base)
        if constructed_first:
            child(payload=1, **({"timestamp": 2} if "timestamp" in inspect.signature(child).parameters else {}))
        item = _load_saved(current.SavedPacket(3), child, {"data": 3}, protocol=protocol)
        assert item.payload == 3
        assert type(item).__getattribute__ is object.__getattribute__

    @_REQUIRES_SLOTS
    @pytest.mark.parametrize(
        ("source", "state"),
        [
            pytest.param(getattr(current, "SavedFrozen", None), [3, 7], id="list"),
            pytest.param(getattr(current, "SavedFrozenTuple", None), (3, 7), id="tuple"),
        ],
    )
    def test_positional(self, source: type, state: object) -> None:
        """Retain the generated frozen dataclass restorer.

        A frozen slotted class saves values in declaration order without spelling out their names.
        """
        item = _load_saved(source(3, 7), legacy.FrozenPacket, state)
        assert (item.payload, item.timestamp) == (3, 7)

    @pytest.mark.parametrize(
        ("extra", "expected"),
        [
            pytest.param({"tag": 7}, 3, id="slot-with-metadata"),
            pytest.param({"tag": 7, "payload": 0}, 0, id="canonical-dict-beats-slot"),
        ],
    )
    def test_mixed(self, extra: dict[str, int], expected: int) -> None:
        """Resolve collisions across the two state partitions.

        An undecorated child adds dynamic metadata to its parent's slot and may already store a current value.
        """
        saved = current.SavedMixed(3)
        vars(saved).update(extra)
        item = _load_saved(saved, legacy.MixedStorage, (extra, {"data": 3}))
        assert item.payload == expected
        assert vars(item) == {"tag": 7}

    @pytest.mark.parametrize(
        ("state", "expected"),
        [
            pytest.param({"data": 3, "body": 4}, 4, id="mapping-order"),
            pytest.param({"body": 4, "data": 3}, 4, id="reverse-order"),
            pytest.param({"payload": 0, "body": 4, "data": 3}, 0, id="current-wins"),
        ],
    )
    def test_collisions(self, state: dict[str, int], expected: int) -> None:
        """Use declaration order independently of pickle key order.

        A transitional release saved multiple generations of the same field, including a falsey current value.
        """
        saved = current.SavedPacket(3)
        saved.__dict__ = state
        item = _load_saved(saved, legacy.fresh_packet(), state)
        assert vars(item) == {"payload": expected}

    def test_dictionary_value_beside_slot_of_same_name(self) -> None:
        """Copy a value stored in the instance dictionary under the name of a slot.

        A record keeps a slot for speed, and a cache writes into the instance dictionary under the same name. A copy
        holds both values without the rename, so it must hold both with it.
        """

        class Base:
            __slots__ = ("payload",)

            def __init__(self, payload: int = 0) -> None:
                self.payload = payload

        @deprecated_fields({"data": "payload"}, **_DEPRS_CASE_RECORD_ARGS)
        class Record(Base): ...

        item = Record(1)
        vars(item)["payload"] = 2
        copied = copy.copy(item)
        assert (copied.payload, vars(copied)) == (1, {"payload": 2})

    def test_multiple_bases(self) -> None:
        """Apply every inherited migration to the same object.

        The width and height of a grid now live on two independently decorated axes.
        """
        item = _load_saved(current.SavedGrid(3, 7), grids.Rectangle, {"width": 3, "height": 7})
        assert vars(item) == {"columns": 3, "rows": 7}

    @pytest.mark.parametrize(
        "base", [pytest.param(legacy.Record, id="generated"), pytest.param(legacy.Calculated, id="accepted")]
    )
    @pytest.mark.parametrize(
        "kind",
        [
            pytest.param("constant", id="attribute"),
            pytest.param("property", id="property"),
            pytest.param("same-getter", id="reused-getter"),
        ],
    )
    def test_shadow(self, base: type, kind: str) -> None:
        """Respect a subclass's own use of a retired spelling.

        The child has reclaimed the original name and must retain it in its own dictionary.
        """
        with pytest.warns(UserWarning, match="overrides"):
            child = legacy.override(kind, base=base)
        item = _load_saved(current.SavedPacket(3), child, {"data": 3})
        assert vars(item) == {"data": 3}
        if kind == "constant":
            assert item.data == 3

    @pytest.mark.parametrize(
        "receiver",
        [
            pytest.param(legacy.OwnHook, id="own"),
            pytest.param(legacy.InheritedHook, id="inherited"),
            pytest.param(legacy.EarlierHook, id="earlier-mixin"),
            pytest.param(getattr(legacy, "SlottedHook", None), marks=_REQUIRES_SLOTS, id="slotted-mixin"),
            pytest.param(legacy.LaterHook, id="later-mixin"),
        ],
    )
    def test_application_restorer(self, receiver: type) -> None:
        """Run an existing application hook once with the current keys.

        A library rebuilds a derived value during unpickling, sometimes via an inherited mixin.
        """
        item = _load_saved(current.SavedPacket(3), receiver, {"data": 3})
        assert item.received == {"payload": 3}
        assert item.calls == 1
        assert item.payload == 4

    @pytest.mark.parametrize("kind", ["static", "class"])
    def test_descriptor_hook(self, kind: str) -> None:
        """Preserve the application method's binding convention.

        A class-level consumer needs only the migrated state and cannot take an extra instance argument.
        """
        receiver, inputs = legacy.descriptor_hook(kind)
        _load_saved(current.SavedPacket(3), receiver, {"data": 3})
        assert inputs == [{"payload": 3}]

    @pytest.mark.parametrize(
        ("receiver", "expected", "stored"),
        [
            pytest.param(legacy.CooperativeHook, {"payload": 3}, {"payload": 3}, id="calls-super"),
            pytest.param(legacy.IndependentHook, {"data": 3}, {}, id="independent"),
        ],
    )
    def test_subclass_restorer(self, receiver: type, expected: dict, stored: dict) -> None:
        """Let an independent subclass own its state format.

        Only a child delegating to the parent expects the migrated keys and automatic storage.
        """
        item = _load_saved(current.SavedPacket(3), receiver, {"data": 3})
        assert vars(item) == {"received": expected, **stored}

    @pytest.mark.parametrize(
        ("receiver", "args", "metadata"),
        [
            pytest.param(legacy.Record, (3, 7), {}, id="dict"),
            pytest.param(legacy.Slotted, (3,), {}, id="slots"),
            pytest.param(legacy.MixedStorage, (3,), {"tag": 7}, id="mixed"),
            pytest.param(getattr(legacy, "FrozenPacket", None), (3, 7), {}, marks=_REQUIRES_SLOTS, id="frozen"),
        ],
    )
    @pytest.mark.parametrize("operation", [*range(pickle.HIGHEST_PROTOCOL + 1), "copy", "deepcopy"])
    def test_round_trip(self, receiver: type, args: tuple[int, ...], metadata: dict, operation: int | str) -> None:
        """Keep current objects usable across pickle protocols and copy operations.

        New records go through the same restoration hook when saved by older clients or copied locally.
        """
        item = receiver(*args)
        getattr(item, "__dict__", {}).update(metadata)
        with as_exceptions(), assert_no_warnings():
            restored = _round_trip(item, operation)
        assert type(restored) is receiver
        assert restored is not item
        assert restored == item
        assert metadata.items() <= getattr(restored, "__dict__", {}).items()

    @pytest.mark.filterwarnings("ignore:Use `Record` instead:DeprecationWarning")
    @pytest.mark.parametrize("operation", [*range(pickle.HIGHEST_PROTOCOL + 1), "copy", "deepcopy"])
    @_RETIRED_CLASSES
    def test_round_trip_of_pep702_class(self, cls: type, operation: int | str) -> None:
        """Copy and reload an object of a class that is retired as a whole.

        A cache still holds objects of a class carrying both a PEP 702 decorator and a renamed field. Pickle allocates
        them through the class again, and neither step uses the old field name.
        """
        item = cls(payload=3)
        with as_exceptions(), assert_no_warnings(FutureWarning):
            restored = _round_trip(item, operation)
        assert type(restored) is cls
        assert restored == item


def _round_trip(item: object, operation: int | str) -> object:
    """Rebuild the value with the requested copy method or pickle protocol."""
    if isinstance(operation, int):
        return pickle.loads(pickle.dumps(item, protocol=operation))  # noqa: S301 - generated in this call
    return getattr(copy, operation)(item)
