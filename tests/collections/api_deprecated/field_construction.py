"""Grid hierarchies with renamed fields and application-defined constructors."""

import inspect
from dataclasses import dataclass
from typing import cast

from deprecate._fields import deprecated_fields
from tests.collections.api_current.field_construction import ColumnMixin, Grid

rename_width = deprecated_fields({"width": "columns"}, deprecated_in="1.1", remove_in="2.0", num_warns=-1)
rename_height = deprecated_fields({"height": "rows"}, deprecated_in="1.2", remove_in="3.0", num_warns=-1)

grid_signature = inspect.signature(Grid)
RenamedGrid = rename_width(Grid)
original_mixin_init = ColumnMixin.__init__


@rename_width
@dataclass
class Horizontal:
    """Keep clients passing the old width keyword working."""

    columns: int


@rename_height
@dataclass
class Vertical:
    """Retire the height keyword on a different schedule."""

    rows: int


@dataclass
class Rectangle(Horizontal, Vertical):
    """Generate an initializer from two independent bases."""


class SharedInit(ColumnMixin, Horizontal):
    """Use a mixin's initializer in a renamed branch."""


@dataclass
class Panel(Horizontal):
    """Extend the constructor before a client has constructed the parent."""

    rows: int = 6


class Widget(Panel):
    """Inspect raw keywords before calling a generated parent initializer."""

    def __init__(self, **kwargs: int) -> None:
        """Record the original input and then initialize the panel."""
        self.raw = kwargs.copy()
        Panel.__init__(self, **kwargs)


class Flexible(Horizontal):
    """Accept an explicit destination alongside arbitrary options."""

    def __init__(self, *, columns: int, **kwargs: int) -> None:
        """Keep unrecognized options separate."""
        self.columns = columns
        self.extra = kwargs


class CatchAll(Horizontal):
    """Accept extension options without naming a destination."""

    def __init__(self, **kwargs: int) -> None:
        """Keep all options."""
        self.received = kwargs


class BothNames(Horizontal):
    """Give the old and new names independent meanings."""

    def __init__(self, width: int, columns: int = 0) -> None:
        """Retain both dimensions."""
        self.received = (width, columns)


class OldName(Horizontal):
    """Keep the original keyword."""

    def __init__(self, width: int) -> None:
        """Retain the original value."""
        self.received = width


class OtherName(Horizontal):
    """Accept neither spelling."""

    def __init__(self, spacing: int) -> None:
        """Require spacing alone."""
        self.received = spacing


class Positional(Horizontal):
    """Use positional columns and arbitrary options."""

    def __init__(self, columns: int, /, **kwargs: int) -> None:
        """Keep all keyword options."""
        self.received = kwargs


def grid_hierarchy(**options: bool) -> tuple[type, type]:
    """Build fresh generated initializers for each layout.

    Args:
        options: Dataclass options shared by the parent and child.

    Returns:
        Parent and extended grid classes.
    """

    @rename_width
    @dataclass(**options)
    class Base:
        """Declare the renamed dimension."""

        columns: int

    @dataclass(**options)
    class Child(Base):
        """Add a dimension with a default."""

        rows: int = 4

    return Base, Child


def inherited_grid(*, warm: bool) -> tuple[type, type]:
    """Create fresh bases so a caller can choose which constructor runs first.

    Args:
        warm: Initialize the left base before the child.

    Returns:
        The left parent and the child inheriting its initializer.
    """

    @rename_width
    class Left:
        """Accept both dimensions and rename only width."""

        def __init__(self, columns: int, rows: int) -> None:
            """Record both dimensions."""
            self.columns, self.rows = columns, rows

    class Child(Left, Vertical):
        """Inherit an initializer that also accepts the other base's dimension."""

    if warm:
        Left(columns=1, rows=2)
    return Left, Child


def allocating_grids() -> tuple[dict[str, type], list[dict[str, int]]]:
    """Record each allocator call independently of the initializer.

    Returns:
        Constructors indexed by class name and their shared call log.
    """
    calls: list[dict[str, int]] = []

    class Mixin:
        """Provide an allocator on either side of the decorated base."""

        def __new__(cls, **kwargs: int) -> "Mixin":
            """Record keywords consumed by the mixin."""
            calls.append(kwargs)
            return super().__new__(cls)

    @dataclass
    class First(Mixin, Horizontal):
        """Allocate before reaching the renamed base."""

    @dataclass
    class Last(Horizontal, Mixin):
        """Allocate after reaching the renamed base."""

    @dataclass
    class Own(Horizontal):
        """Bypass all parent allocators."""

        def __new__(cls, **kwargs: int) -> "Own":
            """Record the input before allocating directly."""
            calls.append(kwargs)
            return object.__new__(cls)

    @dataclass
    class Cooperative(Horizontal):
        """Delegate without forwarding arguments."""

        def __new__(cls, **kwargs: int) -> "Cooperative":
            """Consume options before delegating."""
            calls.append(kwargs)
            return super().__new__(cls)

    @dataclass
    class Explicit(Horizontal):
        """Require the canonical argument before initialization."""

        def __new__(cls, columns: int) -> "Explicit":
            """Record the translated keyword."""
            calls.append({"columns": columns})
            return super().__new__(cls)

    @dataclass
    class Chain(Horizontal, Mixin):
        """Forward keywords through the decorated base to a later mixin."""

        def __new__(cls, **kwargs: int) -> "Chain":
            """Leave argument handling to the mixin."""
            return cast("Chain", super().__new__(cls, **kwargs))

    return {cls.__name__: cls for cls in (First, Last, Own, Cooperative, Explicit, Chain)}, calls
