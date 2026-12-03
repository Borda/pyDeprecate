"""Deprecated redirect shim whose star import runs only under type checking (typed redirect recipe fixture).

At runtime the module holds no copied names: every name reaches the caller through ``target`` forwarding, so a value
the target rebinds after import is still seen through the shim. ``deprecated_module`` derives ``__all__`` from the
target, so ``from old_sinks_lazy import *`` still binds the target's names at runtime.
"""

from typing import TYPE_CHECKING

from deprecate import deprecated_module
from tests.collections.modules import new_sinks

if TYPE_CHECKING:
    from tests.collections.modules.new_sinks import *  # noqa: F403

deprecated_module(__name__, target=new_sinks, deprecated_in="1.0", remove_in="2.0")
