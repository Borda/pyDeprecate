"""Grid constructors for comparing Python's native argument binding with field renames."""

from dataclasses import dataclass
from typing import Callable, Optional


def frozen_grid(**options: bool) -> type:
    """Provide an undecorated control with the same frozen storage layout."""

    @dataclass(frozen=True, **options)
    class Grid:
        """Store only the current column count."""

        columns: int

    return Grid


class Grid:
    """Keep the cell spacing optional and keyword-only."""

    def __init__(self, columns: int, *, spacing: int = 1) -> None:
        """Store the grid dimensions."""
        self.columns = columns
        self.spacing = spacing


class ColumnMixin:
    """Supply a keyword-only initializer shared by independent branches."""

    def __init__(self, *, columns: int) -> None:
        """Record the column count."""
        self.columns = columns


class OtherGrid(ColumnMixin):
    """Use the mixin outside the renamed hierarchy."""


def grid_types(decorate: Optional[Callable[[type], type]] = None) -> dict[str, type]:
    """Create matching hierarchies with identical qualified names for native error comparisons.

    Args:
        decorate: Optional in-place change applied before defining subclasses.

    Returns:
        Fresh constructors indexed by class name.
    """

    @dataclass
    class Base:
        """Use a generated initializer."""

        columns: int

    class Empty:
        """Declare a field without taking constructor arguments."""

        columns: int

    if decorate is not None:
        decorate(Base)
        decorate(Empty)

    class Allocator:
        """Share allocation between related and unrelated classes."""

        def __new__(cls, *args: int, **kwargs: int) -> "Allocator":
            """Leave argument checking to the initializer."""
            return super().__new__(cls)

    @dataclass
    class Child(Base):
        """Extend the generated signature."""

        rows: int = 2

    class Mixed(Allocator, Child):
        """Place an allocator before the generated initializer."""

    @dataclass
    class Unrelated(Allocator):
        """Share only the allocator with the renamed hierarchy."""

        columns: int

    class Keyword(Base):
        """Require the column count by name."""

        def __init__(self, *, columns: int) -> None:
            """Record the column count."""
            self.columns = columns

    class Forward(Base):
        """Pass all keywords on to the next allocator."""

        def __new__(cls, **kwargs: int) -> "Forward":
            """Expose native errors from forwarding keywords to object."""
            return super().__new__(cls, **kwargs)  # type: ignore[call-arg]

    class Restricted(Base):
        """Restrict the allocator to positional arguments."""

        def __new__(cls, count: int, /) -> "Restricted":
            """Leave the positional count for the initializer."""
            return super().__new__(cls)

    return {cls.__name__: cls for cls in (Base, Child, Mixed, Unrelated, Keyword, Forward, Restricted, Empty)}
