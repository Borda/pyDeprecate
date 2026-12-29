"""The whole audit in one call: :func:`~deprecate.audit.audit_deprecations` and the evaluation it shares with the CLI.

A check that cannot run on a wrapper, or at all, leaves a gap instead of raising: no version to compare against, no
``packaging`` library, a version string that is not PEP 440. :func:`_evaluate_expiry` and :func:`_evaluate_policy` turn
each such failure into a gap exactly once, for the Python API and for every ``pydeprecate`` subcommand; a
:class:`_GapLog` says where the gaps go.

Copyright (C) 2020-2026 Jiri Borovec <6035284+Borda@users.noreply.github.com>

"""

import importlib
import sys
from collections.abc import Collection, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from types import ModuleType
from typing import Any, Callable, Optional, Protocol, Union

from deprecate._gaps import _FoundGap, _GapKind
from deprecate.audit._findings import Finding, FindingRule, _id_symbol, _wrapper_findings
from deprecate.audit._lifecycle import _check_current_version, _expiry_findings, _parse_version
from deprecate.audit._policy import (
    _DEFAULT_MIN_GRACE,
    _build_policy_spec,
    _MinGraceArg,
    _OnUnparsableVersion,
    _policy_findings,
    _PolicySpec,
)
from deprecate.audit._scan import _collect_skipped_modules, _reject_function_target, find_deprecation_wrappers
from deprecate.audit._static import StaticScanResult
from deprecate.audit._version import _resolve_package_version
from deprecate.audit._wrappers import DeprecationWrapperInfo, _format_subject

_INSTALL_PACKAGING = "Install it with: `pip install 'pyDeprecate[audit]'`"
#: Gap kind of each wrapper version field that a check skips when it is not PEP 440.
_INVALID_VERSION_GAPS: dict[str, _GapKind] = {
    "deprecated_in": _GapKind.DEPRECATED_IN_INVALID,
    "remove_in": _GapKind.REMOVE_IN_INVALID,
}


@dataclass(frozen=True)
class _GapLog:
    """Where an evaluation reports what it left unchecked, and how the gap text names the caller's own options.

    Attributes:
        report: Receives each gap in the order the checks meet it.
        recorded: Returns the gaps reported so far on the same scan, so a second check adds no gap for the same reason.
        version_option: What the caller passes to set the version, such as ``--version``.
        expiry_name: What does not run without ``packaging``, as the subject of a sentence.

    """

    report: Callable[[_FoundGap], None]
    recorded: Callable[[], Iterable[_FoundGap]]
    version_option: str
    expiry_name: str


class _PolicyFindings(Protocol):
    """How a ``policy`` run evaluates scanned wrappers: :func:`_policy_findings`, or the per-rule static variant."""

    def __call__(
        self,
        wrappers: list[DeprecationWrapperInfo],
        spec: _PolicySpec,
        /,
        *,
        on_unparsable: Optional[_OnUnparsableVersion] = None,
    ) -> list[Finding]:
        """Return the policy findings of *wrappers*, handing each version the grace rule skipped to *on_unparsable*."""


def _invalid_version_subject(info: DeprecationWrapperInfo, field_name: str) -> str:
    """Name the wrapper and its version *field_name* that is not PEP 440: the opening of every such gap's detail."""
    value = getattr(info.deprecated_info, field_name)
    return f"{_format_subject(info)} has `{field_name}` `{value}`, which is not a valid PEP 440 version string,"


def _wrapper_gap(kind: _GapKind, info: DeprecationWrapperInfo, detail: str) -> _FoundGap:
    """Return a gap that left one wrapper unchecked, naming it as its finding ids do."""
    return _FoundGap(kind, detail, subject=(info.module, _id_symbol(info.function, info._field_aliases)))


def _report_remove_in(log: _GapLog, info: DeprecationWrapperInfo) -> None:
    """Report a wrapper whose ``remove_in`` is not PEP 440 as a gap: its removal deadline was never checked."""
    detail = f"{_invalid_version_subject(info, 'remove_in')} so its removal deadline was not checked."
    log.report(_wrapper_gap(_GapKind.REMOVE_IN_INVALID, info, detail))


def _report_grace_skip(log: _GapLog, info: DeprecationWrapperInfo, field_name: str) -> None:
    """Report an invalid version or forward epoch change that left the grace window unchecked.

    ``all`` runs the expiry check first on the same scan, and it already names a wrapper whose ``remove_in`` it skipped;
    the policy pass then adds no second gap for it. When the expiry check did not run (no usable version), it named no
    wrapper, so the policy pass reports the gap itself.

    """
    unchecked = f"its `{FindingRule.MIN_GRACE.value}` grace window was not checked."
    if field_name == "epoch":
        config = info.deprecated_info
        detail = f"{_format_subject(info)} spans `{config.deprecated_in}` to `{config.remove_in}`; {unchecked}"
        log.report(_wrapper_gap(_GapKind.EPOCH_CHANGE, info, detail))
        return
    opening = _invalid_version_subject(info, field_name)
    gap = _wrapper_gap(_INVALID_VERSION_GAPS[field_name], info, f"{opening} so {unchecked}")
    # the alias-qualified subject keeps two field-rename layers apart that share one hook and one bad version
    named = ((known.kind, known.subject) for known in log.recorded() if known.detail.startswith(opening))
    if (gap.kind, gap.subject) not in named:
        log.report(gap)


def _evaluate_expiry(
    wrappers: list[DeprecationWrapperInfo],
    version: Optional[str],
    log: _GapLog,
) -> Optional[list[Finding]]:
    """Derive the ``expired`` findings of already-scanned wrappers, reporting every way this can fail as a gap.

    A version the caller typed is validated up front, so only an auto-detected one is unusable here. Neither a version
    that cannot be resolved nor one that cannot be parsed is a mistake the caller can be blamed for, so the check is
    skipped with a gap instead of failing the run.

    A wrapper whose own ``remove_in`` is not PEP 440 is skipped by the check, which only warns about it. It is also a
    :attr:`_GapKind.REMOVE_IN_INVALID` gap, since the audited package can silence the warning; the findings are
    unchanged.

    Args:
        wrappers: Pre-scanned wrapper list to compare against *version*.
        version: Resolved package version, or None when it could not be resolved at all.
        log: Where the gaps go.

    Returns:
        One ``expired`` finding per overdue wrapper (may be empty), or None when the check could not run (the reason is
        already reported).

    """
    if version is None:
        detail = f"Cannot check expiry: version not resolved. Pass {log.version_option} explicitly."
        log.report(_FoundGap(_GapKind.VERSION_UNRESOLVED, detail))
        return None
    try:
        # Only parsing errors describe a missing dependency or an unusable current version.
        parsed_version = _parse_version(version)
    except ImportError:
        detail = f"{log.expiry_name} requires the 'packaging' library.\n{_INSTALL_PACKAGING}"
        log.report(_FoundGap(_GapKind.PACKAGING_MISSING, detail))
    except ValueError:
        # Only an auto-detected version reaches here. A package whose own metadata version is not PEP 440 is not a usage
        # error, so the check degrades to a skip rather than aborting the run with an unhandled parse failure.
        detail = (
            f"Cannot check expiry: the auto-detected version `{version}` is not a valid PEP 440 version "
            f"string. Pass `{log.version_option}` explicitly for a definitive check."
        )
        log.report(_FoundGap(_GapKind.VERSION_INVALID, detail))
    else:
        # the findings at the parsed version; a wrapper with an unreadable `remove_in` goes to the log as a gap
        return _expiry_findings(
            wrappers, version, on_unparsable=partial(_report_remove_in, log), parsed_version=parsed_version
        )
    return None


def _is_missing_packaging_import_error(error: ImportError) -> bool:
    """Return True when an ImportError was caused by a missing packaging dependency.

    Args:
        error: The ImportError raised while trying to inspect expiry information.

    Returns:
        True if the error indicates that the ``packaging`` library is unavailable.

    Examples:
        >>> _is_missing_packaging_import_error(ModuleNotFoundError("No module named 'packaging'", name="packaging"))
        True
        >>> _is_missing_packaging_import_error(ImportError("cannot import name 'x'", name="other"))
        False

    """
    for exc in (error, getattr(error, "__cause__", None)):
        if exc is None:
            continue
        name = getattr(exc, "name", None)
        # the failed import is `packaging` itself or one of its submodules
        if isinstance(name, str) and (name == "packaging" or name.startswith("packaging.")):
            return True
    return "No module named 'packaging'" in str(error)


def _evaluate_policy(
    wrappers: list[DeprecationWrapperInfo], spec: _PolicySpec, log: _GapLog, *, derive: _PolicyFindings
) -> Optional[list[Finding]]:
    """Derive the policy violations of already-scanned wrappers, reporting what the grace-window rule skipped as gaps.

    Without ``packaging`` the version-dependent rule (``min-grace``) is skipped. ``message_required`` needs no version
    parsing, so when it is enabled it is re-run standalone and its violations still count.

    Args:
        wrappers: Pre-scanned wrapper list to check.
        spec: The resolved policy rules.
        log: Where the gaps go.
        derive: How the rules evaluate the wrappers, :func:`_policy_findings` or its ``--static`` variant.

    Returns:
        One finding per broken rule and wrapper (may be empty), or None when no rule could run (the reason is already
        reported).

    """
    try:
        return derive(wrappers, spec, on_unparsable=partial(_report_grace_skip, log))
    except ImportError as exc:
        if not _is_missing_packaging_import_error(exc):
            raise
    detail = (
        f"The `packaging` library is required for the `{FindingRule.MIN_GRACE.value}` policy rule; skipping it.\n"
        f"{_INSTALL_PACKAGING}"
    )
    log.report(_FoundGap(_GapKind.PACKAGING_MISSING, detail))
    return derive(wrappers, spec.without_grace()) if spec.message_required else None


@dataclass(frozen=True)
class AuditResult:
    """What one :func:`~deprecate.audit.audit_deprecations` call found, and what it could not check.

    An empty ``findings`` alone does not mean a clean package: check ``gaps`` as well. The library builds this record,
    so its constructor is no stable API; its attribute names are.

    Attributes:
        findings: One :class:`~deprecate.audit.Finding` per rule and wrapper, sorted by ``id``.
        gaps: One ``"<kind>: <detail>"`` string per part of the audit that did not run, as in
            :class:`~deprecate.audit.StaticScanResult`. New kinds may be added, and the detail may be reworded.
        version: The version the ``expired`` rule compared against, ``None`` when that rule did not run.

    """

    findings: tuple[Finding, ...]
    gaps: tuple[str, ...]
    version: Optional[str] = None


def _detect_version(module: Union[Any, str]) -> Optional[str]:  # noqa: ANN401
    """Return the version of the package that provides *module*, or ``None`` when no source yields one."""
    # the path the caller passed, never the imported object, which may carry another package's ``__name__``
    name = module if isinstance(module, str) else getattr(module, "__name__", None)
    return _resolve_package_version(name) if name else None


def audit_deprecations(
    module: Union[Any, str],  # noqa: ANN401
    current_version: Optional[str] = None,
    recursive: bool = True,
    include_members: bool = True,
    *,
    rules: Optional[Collection[FindingRule]] = None,
    min_grace: _MinGraceArg = _DEFAULT_MIN_GRACE,
    exclude: Optional[Sequence[str]] = None,
) -> AuditResult:
    """Evaluate every audit rule on a module or package in one scan, as ``pydeprecate all`` does.

    Unlike the ``validate_*`` functions, which return message strings, this returns typed findings whose ``id`` you can
    accept one by one, and it *reports* what it could not check. :func:`~deprecate.audit.validate_deprecation_expiry`
    raises ``ImportError`` when no version is found or ``packaging`` is missing; here one missing input must not hide
    the other findings, so it becomes an entry of ``gaps`` and every other rule still runs.

    Args:
        module: Imported module object or dotted module path to import and scan.
        current_version: Version the removal deadlines are compared against. ``None`` detects it from the metadata of
            the distribution named like *module*, else from its top-level package, as ``pydeprecate all`` does.
        recursive: If True (default), also scan submodules.
        include_members: If True (default), also scan deprecated class members.
        rules: The rules to evaluate, ``None`` for all of them. Without ``FindingRule.EXPIRED`` no version is looked up.
        min_grace: Grace window of the ``min-grace`` rule, as in
            :func:`~deprecate.audit.validate_deprecation_policy`; ``None`` switches the rule off.
        exclude: Glob patterns over full dotted module names to leave out of the scan, as in
            :func:`~deprecate.audit.find_deprecation_wrappers`.

    Returns:
        The findings, the gaps and the version the deadlines were compared against.

    Raises:
        ValueError: If ``min_grace`` is not a valid window, or ``rules`` is empty, names an unknown rule, or holds
            only the ``min-grace`` rule that ``min_grace`` switches off. An empty selection would evaluate nothing
            and look clean. Also if ``current_version`` is not a valid PEP 440 version and ``packaging`` is installed;
            without ``packaging`` the version is not judged, and the rules that need it leave gaps.
        TypeError: If ``module`` is neither a module nor a dotted module path. A
            :class:`~deprecate.audit.StaticScanResult` carries no configuration checks.
        Exception: Any error the import of ``module`` itself raises. A submodule that fails to import is a gap, next to
            the ``UserWarning`` of the scan; where warnings are errors, that warning is raised instead.

    Examples:
        >>> result = audit_deprecations("tests.collections.policy", rules=[FindingRule.MIN_GRACE])
        >>> accepted = {"min-grace:tests.collections.policy:no_grace_window"}
        >>> [finding.symbol for finding in result.findings if finding.id not in accepted]
        ['removed_at_patch', 'short_minor_runway']
        >>> result.gaps
        ()

    !!! note
        - A finding has no severity. ``pydeprecate all`` counts ``invalid-args``, ``misconfigured-target``,
          ``inner-order-property``, ``chain`` and ``expired`` as errors and the other five rules as warnings.
        - Settings come only from the arguments: no ``pyproject.toml``, ignore list or baseline is read.

    """
    if isinstance(module, StaticScanResult):
        raise TypeError(
            "`audit_deprecations` cannot judge a `StaticScanResult`: its rows carry no configuration checks. Pass it to"
            " `validate_deprecation_expiry` or `validate_deprecation_policy` instead."
        )
    _reject_function_target(module)
    if not issubclass(type(module), (ModuleType, str)):
        raise TypeError(f"The audit expects a module or its dotted path, got {type(module).__name__}.")

    selected = frozenset(FindingRule if rules is None else map(FindingRule, rules))
    spec = _build_policy_spec(min_grace, FindingRule.MESSAGE_REQUIRED in selected)
    if not spec.checks_grace:
        selected -= {FindingRule.MIN_GRACE}
    if not selected:
        raise ValueError("`rules` selects no rule, so nothing would be audited; pass `None` to evaluate all of them.")
    if FindingRule.MIN_GRACE not in selected:
        spec = spec.without_grace()
    if current_version is not None:
        # without `packaging` the version cannot be judged; the expiry check reports that as a gap
        with suppress(ImportError):
            _check_current_version(current_version)

    version = None
    if FindingRule.EXPIRED in selected:
        # Snapshot the detected version before recursive or explicit child imports can update it.
        if current_version is None and isinstance(module, str) and module not in sys.modules:
            # Preserve the root's import error, which version detection treats as an unavailable version.
            importlib.import_module(module.partition(".")[0] or module)
        version = current_version if current_version is not None else _detect_version(module)

    with _collect_skipped_modules() as skipped:
        # every wrapper of the one scan that all rules share
        wrappers = find_deprecation_wrappers(
            module, recursive=recursive, include_members=include_members, exclude=exclude
        )
    gaps = [_FoundGap(_GapKind.MODULE_NOT_AUDITED, f"{name}: {reason}") for name, reason in skipped.items()]
    log = _GapLog(gaps.append, lambda: gaps, version_option="current_version", expiry_name="The 'expired' rule")
    found = [finding for info in wrappers for finding in _wrapper_findings(info)]
    if FindingRule.EXPIRED in selected:
        expired = _evaluate_expiry(wrappers, version, log)
        # the result names a version only when the deadlines were compared against it
        version = None if expired is None else version
        found += expired or []
    found += _evaluate_policy(wrappers, spec, log, derive=_policy_findings) or []
    # one record per id, the first one, as in the report: a wrapper can be listed more than once
    by_id = {finding.id: finding for finding in reversed(found) if finding.rule in selected}
    # findings sorted by id, and each gap as one line of text
    return AuditResult(
        findings=tuple(by_id[finding_id] for finding_id in sorted(by_id)),
        gaps=tuple(f"{gap.kind.value}: {gap.detail}".replace("\n", " ") for gap in gaps),
        version=version,
    )
