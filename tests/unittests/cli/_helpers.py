"""Shared wrapper fixtures and expected messages for the :mod:`deprecate._cli` unit tests."""

from contextlib import AbstractContextManager
from typing import Optional
from unittest.mock import MagicMock, patch

from deprecate._cli.report import _ScanRecord
from deprecate._static.checks import _resolved
from deprecate._types import DeprecationConfig, TargetMode
from deprecate.audit import DeprecationWrapperInfo
from deprecate.audit._findings import _Check, _make_finding, _Rule
from deprecate.audit._lifecycle import _expiry_findings

# Warn-only wrapper with no replacement named — trips the ``message-required`` policy rule.
_POLICY_VIOLATION = DeprecationWrapperInfo(
    module="mod",
    function="warn_only_fn",
    deprecated_info=DeprecationConfig(deprecated_in="1.0", target=TargetMode.NOTIFY),
)


_EXPIRED_MSG = (
    "Callable `fn` was scheduled for removal in version 1.0"
    " but still exists in version 2.0. Please delete this deprecated code."
)
# The ``expired`` finding the expiry check derives, carrying :data:`_EXPIRED_MSG`.
_EXPIRED_FINDING = _make_finding(DeprecationWrapperInfo(function="fn"), _Rule.EXPIRED, _Check.EXPIRY, _EXPIRED_MSG)


def _expiry_ids(wrappers: list[DeprecationWrapperInfo]) -> list[str]:
    """Return the ids of the ``expired`` findings the wrappers whose removal version resolved produce at ``99.0``."""
    return [f.id for f in _expiry_findings(_resolved(wrappers, ("remove_in",)), "99.0")]


def _scanned(
    wrappers: list[DeprecationWrapperInfo], version: Optional[str] = None
) -> AbstractContextManager[MagicMock]:
    """Make the subcommands' scan prologue return *wrappers*, scanned at *version*, without importing anything."""
    return patch(
        "deprecate._cli.commands._scan_for_command", return_value=_ScanRecord("some_module", wrappers, version)
    )
