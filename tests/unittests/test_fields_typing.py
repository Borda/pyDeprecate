"""Pin the public types of field renames with mypy, without constructing instances at runtime."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dataclasses import dataclass

    from typing_extensions import assert_type

    from deprecate import deprecated, deprecated_fields

    _rename = deprecated_fields({"width": "columns"}, deprecated_in="1.0", remove_in="2.0")

    @_rename
    @dataclass
    class Grid:
        """Expose only the current field to static callers."""

        columns: int

    class Subgrid(Grid):
        """Inherit the real constructor."""

    grid = Grid(columns=4)
    assert_type(grid, Grid)
    assert_type(grid.columns, int)
    assert_type(Subgrid(columns=2), Subgrid)

    # Runtime aliases must stay out of the generated signature and declared attributes.
    Grid(width=4)  # type: ignore[call-arg]
    _ = grid.width  # type: ignore[attr-defined]

    @dataclass
    class WithProperty:
        """Keep a typed read-only alias for callers still using the old name."""

        columns: int

        @deprecated(deprecated_in="1.0", remove_in="2.0")  # type: ignore[prop-decorator]
        @property
        def width(self) -> int:
            """Read the current column count."""
            return self.columns

    # The functional form also checks the decorator's return type directly.
    Renamed = _rename(WithProperty)
    assert_type(Renamed, type[WithProperty])
    assert_type(Renamed(columns=4).width, int)
