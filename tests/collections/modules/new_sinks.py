"""Replacement module for the ``old_sinks`` shims (redirect target with an explicit ``__all__``).

``__all__`` lists one private helper, ``_format_row``, so the shims can show that a private name listed in
``__all__`` is forwarded and warns, while the unlisted ``_escape_cell`` and the public but unlisted
``UNLISTED_LIMIT`` stay outside the shim's derived ``__all__``.
"""

from types import ModuleType

__all__ = ["BASE_HEADER", "CSVSink", "_format_row"]

BASE_HEADER = ["x_min", "y_min", "x_max", "y_max"]

UNLISTED_LIMIT = 1000


class CSVSink:
    """Write detection rows to a CSV file."""

    def __init__(self, file_name: str = "out.csv") -> None:
        """Remember the target file name."""
        self.file_name = file_name


def _format_row(values: list[float]) -> str:
    """Join one row of values into a CSV line."""
    return ",".join(str(value) for value in values)


def _escape_cell(text: str) -> str:
    """Quote a cell that holds a comma."""
    return f'"{text}"' if "," in text else text


class LazyExports:
    """Expose an export list and its values through a module-level lookup hook."""

    def __init__(self, **values: object) -> None:
        """Store the values and retain every lookup for timing assertions."""
        self.values = values
        self.lookups: list[str] = []

    def __call__(self, name: str) -> object:
        """Return the export names or one of the exported values."""
        self.lookups.append(name)
        if name == "__all__":
            return list(self.values)
        try:
            return self.values[name]
        except KeyError:
            raise AttributeError(name) from None


class IndexedExports:
    """Supply a native star-import sequence without inheriting the sequence ABC."""

    __iter__ = None

    def __init__(self, names: list[str]) -> None:
        """Keep the supplied export names."""
        self.names = names

    def __getitem__(self, index: int) -> str:
        """Return an export by index, raising IndexError at the end."""
        return self.names[index]


class LocalExportList:
    """Provide an export list that reads a private binding on the same module."""

    def __init__(self, module: ModuleType) -> None:
        """Retain the module whose private list supplies its exports."""
        self.module = module

    def __call__(self, name: str) -> object:
        """Return the module's private export list on an export lookup."""
        if name != "__all__":
            raise AttributeError(name)
        return getattr(self.module, "_export_names")


class OpaqueExportMeta(type):
    """Prevent normal attribute lookup of an exported class's origin."""

    def __getattribute__(cls, name: str) -> object:
        """Reject name probes that can invoke a metaclass during export discovery."""
        if name in {"__module__", "__dict__"}:
            raise RuntimeError(f"refused origin probe: {name}")
        return super().__getattribute__(name)
