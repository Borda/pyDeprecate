"""Audit tools for deprecation lifecycle management.

This module provides several complementary utilities for verifying the health of deprecated callables across a
codebase, from pytest or a CI script. Discovery supports imported packages and import-free source scans.

**Whole audit in one call** (:func:`~deprecate.audit.audit_deprecations`, since v0.17):
    Evaluate every rule below on one scan, as ``pydeprecate all`` does. The returned
    :class:`~deprecate.audit.AuditResult` holds one :class:`~deprecate.audit.Finding` per
    :class:`~deprecate.audit.FindingRule` and wrapper, with a stable ``id``, and a gap for every part that did not run.

**Import-free discovery** (:func:`~deprecate.audit.find_deprecation_wrappers_static`):
    Read source without executing the scanned package. The returned :class:`~deprecate.audit.StaticScanResult`
    carries approximate rows, an optional version, and gaps callers must inspect. Expiry, policy, and table APIs
    accept this result without importing the package or scanning again.

**Wrapper configuration** (:func:`~deprecate.audit.validate_deprecation_wrapper`,
:func:`~deprecate.audit.find_deprecation_wrappers`):
    Detect wrappers that have zero impact — invalid ``args_mapping`` keys, identity mappings, empty mappings, or a
    ``target`` pointing back to the same wrapper.

**Mapping compatibility** (:func:`~deprecate.audit.validate_mapping_compatibility`):
    Detect :func:`~deprecate.proxy.deprecated_class` wrappers whose ``args_mapping`` remaps to POSITIONAL_ONLY
    constructor params, silently degrading to ``setattr`` at call time.

**Expiry enforcement** (:func:`~deprecate.audit.validate_deprecation_expiry`):
    Detect wrappers whose ``remove_in`` version has been reached or passed, preventing zombie code from shipping past
    its scheduled removal deadline.

**Policy lint** (:func:`~deprecate.audit.validate_deprecation_policy`):
    Detect wrappers that were *scheduled* irresponsibly rather than merely left too long — a removal deadline
    that leaves callers too short a grace window or lands off a release boundary, or a warning that never names
    a replacement. Each rule reports under its own :class:`~deprecate.audit.PolicyRule` slug and can be disabled
    independently.

**Chain detection** (:func:`~deprecate.audit.validate_deprecation_chains`):
    Detect wrappers whose ``target`` is itself a deprecated callable, forming a chain that users traverse
    unnecessarily. Two chain kinds are reported via :class:`~deprecate.audit.ChainType`: ``TARGET`` (forwarding chain)
    and ``STACKED`` (composed argument or attribute mappings).

**Report generation** (:func:`~deprecate.audit.generate_deprecation_table`):
    Generate a docs-friendly markdown summary from wrapper metadata.

**PEP 702 discovery** (:func:`~deprecate.audit.find_deprecation_wrappers`):
    Pass ``include_pep702=True`` to include symbols deprecated only with ``warnings.deprecated`` or
    ``typing_extensions.deprecated``. These rows keep a shape ``api_type``, carry the decorator's message in
    ``pep702_message`` (``None`` on every pyDeprecate row) and have no version schedule; the default
    scan remains unchanged, and pyDeprecate wrappers with a PEP 702 decorator stacked on top remain regular wrapper
    rows. See the "Static type checkers (PEP 702)" section of the functions guide for the stacking guidance.

The package is split by concern — ``_wrappers`` (single-wrapper inspection), ``_scan`` (discovery and the
chain/mapping filters), ``_findings`` (typed records), ``_lifecycle`` (version arithmetic and expiry), ``_policy``
(governance rules), ``_evaluate`` (all rules on one scan), ``_report`` (markdown output) — and this module re-exports
the public surface, so ``deprecate.audit.<name>`` is the only path to import from.

Results are returned as :class:`~deprecate.audit.DeprecationWrapperInfo` dataclasses, which carry both
identification info and structured validation results for programmatic processing.

!!! note
    :func:`~deprecate.audit.validate_deprecation_expiry` requires the ``packaging`` library for PEP 440 version
    comparison. :func:`~deprecate.audit.validate_deprecation_policy` requires it only for its version-dependent
    ``min_grace`` rule — ``message_required`` runs without it. :func:`~deprecate.audit.audit_deprecations` reports
    the rules it could not run without the library as gaps.
    Install with: ``pip install pyDeprecate[audit]``

Copyright (C) 2020-2026 Jiri Borovec <6035284+Borda@users.noreply.github.com>

"""

from typing import Any, Callable, Union

from deprecate.audit._evaluate import AuditResult, audit_deprecations
from deprecate.audit._findings import Finding, FindingRule
from deprecate.audit._lifecycle import DeprecationStatus, validate_deprecation_expiry
from deprecate.audit._policy import GraceWindow, GraceWindowSpec, PolicyRule, VersionBump, validate_deprecation_policy
from deprecate.audit._report import TableStyle, generate_deprecation_table
from deprecate.audit._scan import find_deprecation_wrappers, validate_deprecation_chains, validate_mapping_compatibility
from deprecate.audit._static import StaticScanResult, find_deprecation_wrappers_static
from deprecate.audit._wrappers import ChainType, DeprecationWrapperInfo, validate_deprecation_wrapper
from deprecate.deprecation import deprecated
from deprecate.proxy import deprecated_class

__all__ = [
    "AuditResult",
    "ChainType",
    "DeprecatedCallableInfo",
    "DeprecationStatus",
    "DeprecationWrapperInfo",
    "Finding",
    "FindingRule",
    "GraceWindow",
    "GraceWindowSpec",
    "PolicyRule",
    "StaticScanResult",
    "TableStyle",
    "VersionBump",
    "audit_deprecations",
    "find_deprecated_callables",
    "find_deprecation_wrappers",
    "find_deprecation_wrappers_static",
    "generate_deprecation_table",
    "validate_deprecated_callable",
    "validate_deprecation_chains",
    "validate_deprecation_expiry",
    "validate_deprecation_policy",
    "validate_deprecation_wrapper",
    "validate_mapping_compatibility",
]

# ---------------------------------------------------------------------------
# Backward-compatibility shims — deprecated since v0.6, removed in v1.0
# ---------------------------------------------------------------------------


@deprecated(target=validate_deprecation_wrapper, deprecated_in="0.6", remove_in="1.0")
def validate_deprecated_callable(func: Callable) -> DeprecationWrapperInfo:
    """Use :func:`~deprecate.audit.validate_deprecation_wrapper` instead."""
    return validate_deprecation_wrapper(func)


@deprecated(target=find_deprecation_wrappers, deprecated_in="0.6", remove_in="1.0")
def find_deprecated_callables(
    module: Union[Any, str],  # noqa: ANN401
    recursive: bool = True,
) -> list[DeprecationWrapperInfo]:
    """Use :func:`~deprecate.audit.find_deprecation_wrappers` instead."""
    return find_deprecation_wrappers(module, recursive)


@deprecated_class(target=DeprecationWrapperInfo, deprecated_in="0.6", remove_in="1.0")
class DeprecatedCallableInfo:
    """Deprecated name for :class:`~deprecate.audit.DeprecationWrapperInfo`, use that instead."""
