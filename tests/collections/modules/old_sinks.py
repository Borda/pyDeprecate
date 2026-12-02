"""Deprecated redirect shim built with a star import (typed redirect recipe fixture).

The star import copies the names in ``new_sinks.__all__`` into this module, so type checkers see real types and
the old names are the same objects as the new ones. The shim defines no ``__all__`` of its own: ``deprecated_module``
derives it from the target, so ``from old_sinks import *`` exports exactly the target's names.
"""

from deprecate import deprecated_module
from tests.collections.modules import new_sinks
from tests.collections.modules.new_sinks import *  # noqa: F403

deprecated_module(__name__, target=new_sinks, deprecated_in="1.0", remove_in="2.0")
