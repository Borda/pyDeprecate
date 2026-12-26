"""Tests for the strict callable-only alias ``deprecated_callable``.

``deprecated_callable`` is the strict sibling of ``deprecated``: on any callable source it behaves
identically (same forwarding, warning, and ``__deprecation_config__`` metadata), but applying it to a class
is a decoration-time ``TypeError`` rather than a silent delegation to ``deprecated_class``. These
tests pin both halves of that contract — behavioural parity with ``deprecated`` on callables, and the
loud rejection of class sources.
"""

import re
from typing import Callable, cast

import pytest

from deprecate._types import _DeprecatedCallable
from tests.collections.api_current.core import double_value
from tests.collections.api_deprecated.regressions import (
    HolderWithDeprecatedCallableMethod,
    deprecated_callable_double,
    deprecated_double_twin,
    make_deprecated_callable_on_class,
)


class TestCallableParity:
    """``deprecated_callable`` matches ``deprecated`` for callable sources."""

    @pytest.mark.parametrize(
        ("func", "value", "expected"),
        [
            pytest.param(deprecated_callable_double, 5, 10, id="function"),
            pytest.param(HolderWithDeprecatedCallableMethod.old_double, 6, 12, id="classmethod"),
        ],
    )
    def test_forwards_to_target(self, func: Callable[[int], int], value: int, expected: int) -> None:
        """A callable wrapped with the strict alias forwards to its target and warns.

        A team renames ``double_value`` and wraps the old name with ``@deprecated_callable`` instead of
        ``@deprecated`` to be explicit that only a callable is ever allowed here; calling the old name
        must still return the replacement's result and surface the deprecation.

        A deprecated classmethod takes the descriptor path through the recursive ``packing`` handler; the alias adds
        one wrapper frame, which must not break forwarding for that trickier callable kind.
        """
        with pytest.warns(FutureWarning):
            result = func(value)
        assert result == expected

    def test_metadata_matches_deprecated_twin(self) -> None:
        """The alias records the same forwarding config as an identically-configured ``deprecated`` twin.

        Audit tooling discovers wrappers through ``__deprecation_config__``; the strict alias must populate
        that contract exactly as ``deprecated`` does so a migration to the alias is invisible to the audit
        pipeline. Only the source ``name`` legitimately differs between the two wrapper functions.
        """
        alias_cfg = cast(_DeprecatedCallable, deprecated_callable_double).__deprecation_config__
        twin_cfg = cast(_DeprecatedCallable, deprecated_double_twin).__deprecation_config__
        assert alias_cfg.target is double_value
        assert twin_cfg.target is double_value
        assert alias_cfg.deprecated_in == twin_cfg.deprecated_in
        assert alias_cfg.remove_in == twin_cfg.remove_in


class TestClassSourceRejected:
    """``deprecated_callable`` refuses class sources at decoration time."""

    def test_error_message_guides_fix(self) -> None:
        """Decorating a class raises a ``TypeError`` that names the class and the two alternatives.

        The strict form exists to make ``@deprecated`` on a class impossible at a call site that must only ever wrap
        callables; a maintainer who reaches for it on a class is corrected at import, not warned-and-delegated. The
        message says which definition to change and names both ``deprecated_class`` and the auto-dispatching
        ``deprecated``, so the fix is obvious without opening docs.
        """
        expected = (
            "`@deprecated_callable` cannot decorate class `RejectedClass` — it is the strict"
            " callable-only form. Use `@deprecated_class(...)` to deprecate a class, or `@deprecated`"
            " for automatic class/callable dispatch."
        )
        with pytest.raises(TypeError, match=re.escape(expected)):
            make_deprecated_callable_on_class()
