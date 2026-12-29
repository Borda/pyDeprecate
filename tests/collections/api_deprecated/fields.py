"""Field migrations with independent warning budgets and subclass policies."""

import sys
import typing as t
from dataclasses import dataclass, field
from typing import Any
from typing import ClassVar as SharedValue

import typing_extensions

from deprecate import TargetMode, deprecated, deprecated_fields
from tests.collections.api_current.fields import Packet, Restorer, SavedPacket

if t.TYPE_CHECKING:
    from tests.collections.api_current.field_construction import Grid

_DEPRS_CASE_RECORD_ARGS: dict[str, Any] = {"deprecated_in": "0.17", "remove_in": "0.19"}
_rename = deprecated_fields({"data": "payload"}, num_warns=-1, **_DEPRS_CASE_RECORD_ARGS)


@_rename
@dataclass
class Record(Packet):
    """Keep a single alias with unlimited diagnostics."""


@typing_extensions.deprecated("Use `Record` instead.")
class RetiredChild(Record):
    """Retire a subclass whose parent renamed a field."""


@typing_extensions.deprecated("Use `Record` instead.")
@_rename
@dataclass
class RetiredAbove(Packet):
    """Retire a class above its field rename."""


@_rename
@typing_extensions.deprecated("Use `Record` instead.")
@dataclass
class RetiredBelow(Packet):
    """Retire a class below its field rename."""


@_rename
@dataclass
class Derived:
    """Expose computed storage outside the constructor."""

    payload: int = field(default=3, init=False)


@_rename
@dataclass
class Manual:
    """Keep the stored value separate from a same-named input to a custom initializer."""

    payload: int = field(init=False)

    def __init__(self, payload: int = 0, **options: int) -> None:
        """Collect arbitrary options without remapping a non-init field."""
        self.payload = payload
        self.options = options


@deprecated_fields({"data": "timestamp"}, **_DEPRS_CASE_RECORD_ARGS)
@dataclass
class Incompatible(Packet):
    """Use a different destination for the same legacy name."""


@deprecated_fields({"payload": "data"}, **_DEPRS_CASE_RECORD_ARGS)
@dataclass
class ReversedPacket(SavedPacket):
    """Migrate in the opposite direction to Record."""


@_rename
class PlainRecord:
    """Keep the original constructor on a plain base."""

    def __init__(self, payload: int) -> None:
        """Store the current spelling."""
        self.payload = payload


class AnnotatedRecord(PlainRecord):
    """Document the inherited property without creating storage."""

    data: int


@dataclass
class RedeclaredRecord(PlainRecord):
    """Attempt to create storage over an inherited alias."""

    payload: int
    data: int


class ForwardOptions:
    """Forward keyword arguments down the allocator chain."""

    def __new__(cls, **kwargs: int) -> "ForwardOptions":
        """Allow the final allocator to reject excess keywords."""
        return super().__new__(cls, **kwargs)  # type: ignore[call-arg]


class Mixed(Record, ForwardOptions, Derived):
    """Keep the cooperative allocator between two decorated parents."""


@deprecated_fields({"time": "timestamp"}, deprecated_in="0.16", remove_in="0.20", num_warns=-1)
@_rename
@dataclass
class Stacked(Packet):
    """Rename two independent fields at different times."""


@_rename
@dataclass
class Calculated(Packet):
    """Keep a read-only accessor with a custom migration message."""

    @deprecated(target=TargetMode.NOTIFY, message_template="custom read", **_DEPRS_CASE_RECORD_ARGS)  # type: ignore[prop-decorator]
    @property
    def data(self) -> int:
        """Compute the old representation."""
        return self.payload + 1


class CalculatedChild(Calculated):
    """Inherit the compatibility getter unchanged."""


@_rename
@dataclass
class WritableSlot:
    """Convert legacy writes while keeping the raw payload in a slot."""

    __slots__ = ("payload",)
    payload: int

    @property
    @deprecated(target=TargetMode.NOTIFY, **_DEPRS_CASE_RECORD_ARGS)
    def data(self) -> int:
        """Return the old representation."""
        return self.payload + 1

    @data.setter
    def data(self, value: int) -> None:
        """Convert an explicit write to the stored representation."""
        self.payload = value - 1


@dataclass
class Scheduled(Packet):
    """Declare a property with a different removal date."""

    @deprecated(target=TargetMode.NOTIFY, deprecated_in="0.17", remove_in="0.21")  # type: ignore[prop-decorator]
    @property
    def data(self) -> int:
        """Return the raw value."""
        return self.payload


class Forwarding(Record):
    """Hand the original input to the parent constructor."""

    def __init__(self, **kwargs: int) -> None:
        """Remember the forwarding line."""
        self.caller = sys._getframe().f_lineno + 1
        super().__init__(**kwargs)


class Assigning(Record):
    """Delegate all assignments to the regular descriptor machinery."""

    def __setattr__(self, name: str, value: object) -> None:
        """Record where assignment reaches the descriptor."""
        object.__setattr__(self, "caller", sys._getframe().f_lineno + 1)
        super().__setattr__(name, value)


def assign() -> Assigning:
    """Use a retired spelling through an assignment override."""
    item = Assigning(1)
    item.data = 2
    return item


def fresh_packet(**options: Any) -> type:  # noqa: ANN401
    """Give each test an unused pair of aliases on a fresh class."""

    @deprecated_fields({"data": "payload", "body": "payload"}, **_DEPRS_CASE_RECORD_ARGS, **options)
    @dataclass
    class Message(Packet):
        """Accept both historical names for a payload."""

    return Message


def override(kind: str, base: type = Record) -> type:
    """Define a subclass whose legacy name has an independent meaning."""
    if kind == "alias":

        class Aliased(Record):
            """Use a postponed type with an imported alias."""

            data: "SharedValue[int]" = 6

        return Aliased
    if kind == "qualified":

        class Qualified(Record):
            """Combine a forward reference with a class-level override."""

            data: "t.ClassVar[int]" = 6
            if sys.version_info >= (3, 14):
                sibling: Grid

        return Qualified
    if kind == "classvar":

        class Constant(Record):
            """Keep the original name as a class constant."""

            data: SharedValue[int] = 6

        return Constant

    if kind == "same-getter":
        # A new descriptor can retain the original getter and its deprecation metadata.
        return type("Child", (base,), {"data": property(vars(base)["data"].fget)})
    value = property(lambda self: self.payload + 1) if kind == "property" else 6
    return type("Child", (base,), {"data": value})


def redeclare(kind: str) -> type:
    """Attempt to create storage with the name reserved by the base."""

    class Child(Record):
        """Introduce an old field before a dataclass decorator could run."""

        data: int
        if kind == "default":
            data = 3
        elif kind == "field":
            data = field(default=3)

    return Child


@_rename
@dataclass
class Slotted:
    """Keep the renamed value in a slot on all supported interpreters."""

    __slots__ = ("payload",)
    payload: int


class MixedStorage(Slotted):
    """Keep dynamic metadata alongside a slot inherited from the parent."""


if sys.version_info >= (3, 10):

    @_rename
    @dataclass(frozen=True, slots=True)
    class FrozenPacket:
        """Retain the dataclass positional pickle format."""

        payload: int
        timestamp: int

    def frozen_child(base: type) -> type:
        """Build a subclass whose allocator has never run."""

        @dataclass(frozen=True, slots=True)
        class FrozenChild(base):
            """Generate a new positional restorer after the parent hook runs."""

            payload: int

        return FrozenChild


@_rename
class OwnHook(Packet):
    """Define the state hook directly on the renamed class."""

    __setstate__ = Restorer.__setstate__


@_rename
class InheritedHook(Restorer, Packet):
    """Inherit an application hook before decoration."""


class EarlierHook(Restorer, Record):
    """Inherit the state hook ahead of the renamed base."""


if sys.version_info >= (3, 10):

    @dataclass(slots=True)
    class SlottedHook(Restorer, Record):
        """Copy the inherited state hook when dataclasses replaces the preliminary type."""


def descriptor_hook(kind: str) -> tuple[type, list[dict[str, int]]]:
    """Capture state on a class whose hook needs no instance."""
    inputs: list[dict[str, int]] = []

    class Message(Packet):
        """Hand restoration to an external consumer."""

        @classmethod
        def __setstate__(cls, state: dict[str, int]) -> None:
            """Record the state for a class-level consumer."""
            inputs.append(state)

    if kind == "static":
        setattr(Message, "__setstate__", staticmethod(inputs.append))
    return _rename(Message), inputs


class LaterHook(Record, Restorer):
    """Inherit the state hook after the renamed base."""


class CooperativeHook(Record):
    """Inspect a snapshot before handing storage to the parent."""

    def __setstate__(self, state: dict[str, int]) -> None:
        """Delegate application state to normal restoration."""
        self.received = state.copy()
        super().__setstate__(state)  # type: ignore[misc]


class IndependentHook(Record):
    """Own the whole state format without delegating to the parent."""

    def __setstate__(self, state: dict[str, int]) -> None:
        """Interpret the historical format directly."""
        self.received = state.copy()
