"""Deprecated redirect shim that also keeps names of its own (typed redirect recipe fixture).

Besides the star import of ``new_sinks``, the old module still defines ``legacy_writer`` and ``DEFAULT_DELIMITER``,
which have no replacement. Its derived ``__all__`` must keep exporting them next to the target's names, while
leaving out tooling imports: ``annotations`` from ``__future__``, ``TYPE_CHECKING`` from ``typing``,
``deprecated_module`` and the imported ``new_sinks`` module.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from deprecate import deprecated_module
from tests.collections.modules import new_sinks
from tests.collections.modules.new_sinks import *  # noqa: F403

if TYPE_CHECKING:
    from collections.abc import Iterable

DEFAULT_DELIMITER = ";"


def legacy_writer(rows: Iterable[list[float]]) -> list[str]:
    """Format rows with the legacy delimiter; no replacement exists in ``new_sinks``."""
    return [DEFAULT_DELIMITER.join(str(value) for value in row) for row in rows]


deprecated_module(__name__, target=new_sinks, deprecated_in="1.0", remove_in="2.0")
