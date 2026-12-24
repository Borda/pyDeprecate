"""Pin the public types of field renames with mypy, without constructing instances at runtime."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from dataclasses import dataclass
    from types import MappingProxyType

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

    # Only these functional-form checks see the return type: mypy discards what a class decorator returns.
    Renamed = _rename(WithProperty)
    assert_type(Renamed, type[WithProperty])
    assert_type(Renamed(columns=4).width, int)

    # Pin the parameters: any read-only mapping, defaults for every keyword, and the widest accepted values.
    deprecated_fields(MappingProxyType({"width": "columns"}))
    deprecated_fields({}, deprecated_in="1.0", remove_in="2.0", num_warns=-1, stream=None, message_template=None)
    deprecated_fields({}, stream=print, message_template="%(source_name)s")

    # Each ignore turns unused, and fails the run, when its parameter is widened or becomes positional.
    deprecated_fields(["width"])  # type: ignore[arg-type]
    deprecated_fields({"width": 1})  # type: ignore[dict-item]
    deprecated_fields({}, deprecated_in=1)  # type: ignore[arg-type]
    deprecated_fields({}, remove_in=2)  # type: ignore[arg-type]
    deprecated_fields({}, num_warns="1")  # type: ignore[arg-type]
    deprecated_fields({}, stream=1)  # type: ignore[arg-type]
    deprecated_fields({}, message_template=1)  # type: ignore[arg-type]

    def _accept_positional(decorate: Callable[[dict[str, str], str], object]) -> None:
        """Take a callable whose second argument is positional."""

    _accept_positional(deprecated_fields)  # type: ignore[arg-type]
