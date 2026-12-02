"""Replacement module for the ``old_sinks`` shims (redirect target with an explicit ``__all__``).

``__all__`` lists one private helper, ``_format_row``, so the shims can show that a private name listed in
``__all__`` is forwarded and warns, while the unlisted ``_escape_cell`` and the public but unlisted
``UNLISTED_LIMIT`` stay outside the shim's derived ``__all__``.
"""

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
