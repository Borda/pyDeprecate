"""Current field layouts used to check rename declarations."""

import inspect
import sys
from dataclasses import dataclass
from typing import ClassVar


@dataclass
class Occupied:
    """Keep the original storage alongside the new field."""

    payload: int
    data: int


@dataclass
class Constant:
    """Reserve a class attribute for unrelated data."""

    payload: int
    data: ClassVar[int] = 9


@dataclass
class Computed:
    """Expose a non-deprecated computed attribute."""

    payload: int

    @property
    def data(self) -> int:
        """Return the raw value."""
        return self.payload


class Unchanged:
    """Keep the original parameter and instance storage."""

    def __init__(self, data: int) -> None:
        """Store the input without renaming it."""
        self.data = data


class Positional:
    """Accept payload by position only."""

    def __init__(self, payload: int, /) -> None:
        """Store the positional value."""
        self.payload = payload


@dataclass
class Packet:
    """Store a payload and a timestamp."""

    payload: int
    timestamp: int = 0


def initialize_variadic(*args: "Variadic", payload: int) -> None:
    """Store the explicit keyword on the receiver in the positional tuple."""
    args[0].payload = payload


class Variadic:
    """Include the receiver in the positional tuple."""

    payload: int

    __init__ = initialize_variadic


def descriptor_initializer(kind: str) -> tuple[type, list[tuple[type, int]]]:
    """Record the receiver and value selected by a descriptor-based initializer."""
    calls: list[tuple[type, int]] = []

    class Message:
        """Publish an initializer that requires no instance argument."""

        payload: int

    def initialize_class(cls: type, *, payload: int) -> None:
        calls.append((cls, payload))

    def initialize_static(*, payload: int) -> None:
        calls.append((Message, payload))

    if kind == "static":
        setattr(Message, "__init__", staticmethod(initialize_static))
    else:
        setattr(Message, "__init__", classmethod(initialize_class))
    return Message, calls


class RoutingMeta(type):
    """Consume an option outside the instance constructor."""

    def __call__(cls, *args: int, debug: bool = False, **kwargs: int) -> object:
        """Forward constructor arguments only."""
        return super().__call__(*args, **kwargs)


class Routed(Packet, metaclass=RoutingMeta):
    """Expose the metaclass call signature."""


class Custom(Packet):
    """Publish an explicit signature for introspection."""

    __signature__ = inspect.Signature()


class Allocator:
    """Supply the constructor signature ahead of an inherited initializer."""

    def __new__(cls, **kwargs: int) -> "Allocator":
        """Allocate without consuming any options."""
        return super().__new__(cls)


class Mixed(Allocator, Packet):
    """Take an allocator and an initializer from different parents."""


@dataclass
class SavedPacket:
    """Write the original spelling into an instance dictionary."""

    data: int


@dataclass
class SavedSlot:
    """Keep the original payload in a slot even on Python 3.9."""

    __slots__ = ("data",)
    data: int


class SavedMixed(SavedSlot):
    """Allow metadata in a dictionary alongside the slotted payload."""


if sys.version_info >= (3, 10):

    @dataclass(frozen=True, slots=True)
    class SavedFrozen:
        """Store both values by position."""

        data: int
        timestamp: int

    class SavedFrozenTuple(SavedFrozen):
        """Store the same positional values in an immutable sequence."""

        def __getstate__(self) -> tuple[int, int]:
            """Keep the original field order."""
            return self.data, self.timestamp


@dataclass
class SavedGrid:
    """Write dimensions before either axis was renamed."""

    width: int
    height: int


class Restorer:
    """Record each input before rebuilding application state."""

    def __setstate__(self, state: dict[str, int]) -> None:
        """Record a snapshot so later edits cannot disguise an unmigrated input."""
        self.calls = getattr(self, "calls", 0) + 1
        self.received = state.copy()
        self.payload = state["payload"] + 1
