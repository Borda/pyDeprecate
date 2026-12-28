"""Version arithmetic and the expiry gate: PEP 440 parsing, package-version lookup, deprecation status.

Everything here compares a wrapper's ``deprecated_in``/``remove_in`` against a version: the parsing helpers shared
by the policy lint and the report, :class:`DeprecationStatus`, and
:func:`~deprecate.audit.validate_deprecation_expiry`.

Copyright (C) 2020-2026 Jiri Borovec <6035284+Borda@users.noreply.github.com>

"""

import enum
import importlib
import re
import warnings
from collections.abc import Callable, Sequence
from functools import partial
from typing import TYPE_CHECKING, Any, Optional, Union, cast

if TYPE_CHECKING:
    from packaging.version import Version

from deprecate._frames import _caller_stacklevel
from deprecate._types import DeprecationConfig
from deprecate.audit._findings import _Check, _Finding, _make_finding, _Rule
from deprecate.audit._scan import _reject_function_target, find_deprecation_wrappers
from deprecate.audit._static import StaticScanResult, _static_result_rows
from deprecate.audit._version import _resolve_package_version
from deprecate.audit._wrappers import DeprecationWrapperInfo, _schedule_layers


class DeprecationStatus(str, enum.Enum):
    """Lifecycle status labels used in the deprecation report's *Current Status* column.

    Each member's value is the full display string (emoji + text) rendered in the table.
    Using a ``str`` enum means members compare equal to their string values and can be
    returned wherever a plain string is expected.

    Members are *declared* from least to most urgent for readability, but this enum is **not orderable by
    urgency**: because each value starts with an emoji, the inherited ``str`` ordering operators (``<``, ``>``)
    compare Unicode codepoints of those emoji, not deprecation urgency. Do not rely on ``status_a > status_b``
    to mean "more urgent" — compare members explicitly (``status is DeprecationStatus.PAST_REMOVAL_DATE``).
    The ordering operators are overridden to raise ``TypeError`` so accidental comparisons fail loudly.

    Examples:
        >>> DeprecationStatus.ACTIVE_WARNING.value
        '📢 Deprecation Active'
        >>> DeprecationStatus.PAST_REMOVAL_DATE is DeprecationStatus.PAST_REMOVAL_DATE
        True

    """

    SCHEDULED_DEPRECATION = "🕒 Scheduled Deprecation"  # current < deprecated_in
    NO_REMOVAL_TARGET = "ℹ️ No Removal Target"  # remove_in not set
    STATUS_UNKNOWN = "⚪ Status Unknown"  # current_version unavailable
    INVALID_REMOVAL_TARGET = "⚪ Invalid Removal Target"  # remove_in unparsable
    ACTIVE_WARNING = "📢 Deprecation Active"  # current < remove_in (different base)
    REMOVAL_IMMINENT = "⏰ Removal Imminent"  # pre-release dev/a/b of remove_in base
    REMOVE_BEFORE_RELEASE = "🔔 Remove Before Release"  # RC of the remove_in base release
    PAST_REMOVAL_DATE = "💥 Past Removal Date"  # current >= remove_in

    def __lt__(self, other: object) -> bool:
        """Raise TypeError — urgency ordering is not meaningful for emoji-valued status labels."""
        raise TypeError("'<' not supported between instances of 'DeprecationStatus' — compare by identity")

    def __le__(self, other: object) -> bool:
        """Raise TypeError — urgency ordering is not meaningful for emoji-valued status labels."""
        raise TypeError("'<=' not supported between instances of 'DeprecationStatus' — compare by identity")

    def __gt__(self, other: object) -> bool:
        """Raise TypeError — urgency ordering is not meaningful for emoji-valued status labels."""
        raise TypeError("'>' not supported between instances of 'DeprecationStatus' — compare by identity")

    def __ge__(self, other: object) -> bool:
        """Raise TypeError — urgency ordering is not meaningful for emoji-valued status labels."""
        raise TypeError("'>=' not supported between instances of 'DeprecationStatus' — compare by identity")


def _normalize_version_string(version: str) -> str:
    """Normalize non-standard version strings before PEP 440 parsing.

    Newer ``packaging`` (>=22) is strict PEP 440 and rejects real-world strings that omit trailing digits
    on pre/post/dev release labels (e.g. ``"1.8.0.dev"``, ``"1.8.0dev"``, ``"1.8.0.post"``). This helper
    performs the minimum normalization needed to make such strings parseable, then defers everything else
    (label aliasing like ``alpha`` -> ``a``, case folding, separator handling) to ``packaging.Version``.

    The transformation is conservative:

    1. Strip a single leading ``v`` or ``V`` prefix (left-anchored, so only one leading ``v`` is removed).
    2. Append ``0`` to bare pre/post/dev labels that lack a trailing digit. Labels recognized:
       ``dev``, ``rc``, ``a``, ``b``, ``c``, ``alpha``, ``beta``, ``preview``, ``post``.

    The label normalization runs only over the *public* part of the version — any PEP 440 local segment
    (everything after ``+``) is split off first and re-attached verbatim, so a legitimate local like
    ``1.2.3+cuda`` is never mangled into ``1.2.3+cuda0`` by the trailing-``a`` label rule.

    No other transformations are applied — case, separators, and label aliases pass through unchanged
    so ``packaging.Version`` can apply its own canonicalization.

    Args:
        version: Raw version string, possibly missing trailing digits on labels.

    Returns:
        Normalized version string ready to be passed to ``packaging.version.Version``.

    Examples:
        >>> _normalize_version_string("1.8.0.dev")
        '1.8.0.dev0'
        >>> _normalize_version_string("1.8.0dev")
        '1.8.0dev0'
        >>> _normalize_version_string("1.8.0.post")
        '1.8.0.post0'
        >>> _normalize_version_string("v1.2.3")
        '1.2.3'
        >>> _normalize_version_string("1.8.0.RC1")
        '1.8.0.RC1'
        >>> _normalize_version_string("1.2.3")
        '1.2.3'
        >>> _normalize_version_string("1.2.3+cuda")
        '1.2.3+cuda'
        >>> _normalize_version_string("v1.8.0.dev+local.a")
        '1.8.0.dev0+local.a'

    """
    # Split off any PEP 440 local segment (after ``+``) so the label regex never touches it; labels like
    # ``post``/``dev`` never appear in a local segment, and running the rule over it mangles legit locals.
    public, plus, local = version.partition("+")
    # Strip a single left-anchored leading ``v``/``V`` (``lstrip("vV")`` would strip *all* leading v's).
    normalized = re.sub(r"^[vV]", "", public)
    # Append ``0`` to bare pre/post/dev labels with no trailing digit. The ordering of the alternatives
    # matters: longer labels (``alpha``, ``beta``, ``preview``) must come before their single-letter
    # forms (``a``, ``b``) so the regex prefers the longer match.
    # Use a negative lookahead for ``[0-9]`` to detect "no trailing digit"; ``(?=$|[^A-Za-z0-9])``
    # ensures the label is a whole token (e.g. ``dev`` but not ``develop``).
    pattern = re.compile(
        r"(?P<sep>\.?)(?P<label>alpha|beta|preview|post|dev|rc|a|b|c)(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    normalized = pattern.sub(lambda m: f"{m.group('sep')}{m.group('label')}0", normalized)
    return f"{normalized}{plus}{local}"


def _parse_version(version_string: str) -> "Version":
    """Parse a version string using the packaging library (PEP 440 compliant).

    This function requires the 'packaging' library, which is available as an optional dependency via the 'audit'
    extra: ``pip install pyDeprecate[audit]``

    The packaging library provides robust PEP 440 version parsing and comparison, supporting pre-releases
    (alpha/beta/rc), stable releases, post-releases, and development releases with proper ordering.

    Inputs are first passed through :func:`_normalize_version_string`, which appends ``0`` to bare
    pre/post/dev labels (e.g. ``"1.8.0.dev"`` becomes ``"1.8.0.dev0"``) so non-canonical-but-common
    strings parse successfully under strict ``packaging`` (>=22).

    Args:
        version_string: Version string (e.g., "1.2.3", "2.0", "1.5.0a1", "1.5.0rc1", "1.5.0.post1").

    Returns:
        packaging.version.Version object that supports comparison operations.

    Raises:
        ImportError: If the packaging library is not installed.
        ValueError: If the version is not a string, or is not valid per PEP 440
            (wraps ``packaging.version.InvalidVersion`` with additional context).

    Example:
        >>> import importlib; importlib.import_module("packaging")  # doctest: +ELLIPSIS
        <module 'packaging' ...>
        >>> v1 = _parse_version("1.2.3")
        >>> v2 = _parse_version("2.0")
        >>> v1 < v2
        True
        >>> _parse_version("1.5.0a1") < _parse_version("1.5.0")
        True
        >>> _parse_version("1.8.0.dev") < _parse_version("1.8.0")
        True
        >>> _parse_version("1.8.0.post") > _parse_version("1.8.0")
        True

    !!! note
        Install the audit extra to use version comparison features:
        ``pip install pyDeprecate[audit]``

    """
    try:
        from packaging.version import InvalidVersion, Version
    except ImportError as err:
        raise ImportError(
            "Version comparison requires the 'packaging' library. Install with: pip install pyDeprecate[audit]"
        ) from err

    # A decorator stores any value it is given, so a number can arrive here from the scanned package.
    if _version_text(version_string) is None:
        raise ValueError(f"Failed to parse version {version_string!r}. Expected a string in PEP 440 format.")
    try:
        return Version(_normalize_version_string(version_string))
    except InvalidVersion as err:
        raise ValueError(
            f"Failed to parse version '{version_string}'. Expected PEP 440 format (e.g., '1.2.3', '2.0', '1.5.0a1')."
        ) from err


def _check_current_version(current_version: str) -> None:
    """Raise a ``ValueError`` that names *current_version* when it is not PEP 440, before anything is scanned.

    Raises:
        ImportError: If the ``packaging`` library is not installed.
        ValueError: If *current_version* is not a valid PEP 440 version.

    """
    try:
        _parse_version(current_version)
    except ValueError as err:
        raise ValueError(f"Invalid current_version '{current_version}': {err}") from err


def _get_package_version(package_name: str) -> str:
    """Auto-detect the version of a package for the audit API, raising when it cannot be determined.

    Delegates to the resolver the CLI uses (:func:`deprecate.audit._version._resolve_package_version`): installed
    metadata under the import name, then under the distribution that provides it, then the package's string
    ``__version__``. No ``pyproject.toml`` is consulted, as the API receives a module name, never a path.

    Args:
        package_name: Name of the package to get the version for (e.g., "numpy", "mypackage").

    Returns:
        The version string of the package.

    Raises:
        ImportError: If no source yields a version string.

    """
    version = _resolve_package_version(package_name)
    if version is not None:
        return version
    raise ImportError(
        f"Could not determine version for package '{package_name}'. "
        f"Ensure the package is installed and has version metadata."
    )


def _check_expiry_for_callables(results: list[DeprecationWrapperInfo], current_version: str) -> list[str]:
    """Apply expiry comparison to pre-scanned wrapper results.

    Shared implementation used by :func:`validate_deprecation_expiry`; the messages are those of
    :func:`_expiry_findings`, which the CLI gates on.

    Args:
        results: Pre-scanned wrapper info list.
        current_version: Current package version string for comparison (PEP 440).

    Returns:
        List of expiry error messages for callables that have passed their removal deadline.

    Raises:
        ImportError: If the ``packaging`` library is not installed.

    """
    return [finding.message for finding in _expiry_findings(results, current_version)]


def _warn_version_skip(message: str, callback: Optional[Callable[[], None]]) -> None:
    """Record a skipped version check before warning, swallowing only its own warning when recorded.

    A warning promoted to an error is suppressed only when a callback recorded the gap. Failures from a custom
    warning hook propagate, while the gap remains recorded.

    Examples:
        >>> import warnings
        >>> skipped = []
        >>> with warnings.catch_warnings():
        ...     warnings.simplefilter("error", UserWarning)
        ...     _warn_version_skip("invalid version", partial(skipped.append, "gap"))
        >>> skipped
        ['gap']

    """
    if callback is not None:
        callback()
    warning = UserWarning(message)
    try:
        warnings.warn(warning, stacklevel=_caller_stacklevel())
    except UserWarning as ex:
        # Suppress only this warning under an error filter, never a custom warning hook's own failure.
        if callback is None or ex is not warning:
            raise


def _expiry_findings(
    results: list[DeprecationWrapperInfo],
    current_version: str,
    *,
    on_unparsable: Optional[Callable[[DeprecationWrapperInfo], None]] = None,
    parsed_version: Optional["Version"] = None,
) -> list[_Finding]:
    """Return one ``expired`` finding per wrapper whose ``remove_in`` is at or before *current_version*.

    Check every schedule from outermost to innermost and report only the first expired layer. Each layer with
    an unparsable ``remove_in`` is skipped with a warning, even after an earlier layer has expired.

    Args:
        results: Pre-scanned wrapper info list.
        current_version: Current package version string for comparison (PEP 440).
        on_unparsable: Called with each layer skipped for an unparsable ``remove_in``, before its warning, so a
            caller can record the skip on a channel the audited package cannot silence (the CLI records a gap). For an
            inner layer it receives the wrapper with that layer's versions.
        parsed_version: Version already parsed by the caller when parse failures are handled separately.

    Raises:
        ImportError: If the ``packaging`` library is not installed.
        ValueError: If *current_version* is not a valid PEP 440 version.

    """
    current_ver = _parse_version(current_version) if parsed_version is None else parsed_version
    expired: list[_Finding] = []
    for info in results:
        # Later layers can still expose gaps in strict mode after the first finding.
        reported = False
        for layer, subject in _schedule_layers(info):
            finding = _layer_expiry(layer, subject, current_ver, current_version, on_unparsable)
            if finding is not None and not reported:
                expired.append(finding)
                reported = True
    return expired


def _layer_expiry(
    layer: DeprecationWrapperInfo,
    subject: str,
    current_ver: "Version",
    current_version: str,
    on_unparsable: Optional[Callable[[DeprecationWrapperInfo], None]],
) -> Optional[_Finding]:
    """Return the ``expired`` finding of one schedule *layer* named *subject*, or ``None`` when it is not due."""
    remove_in = layer.deprecated_info.remove_in
    # only None and an empty string mean "no deadline"; a falsy number is a mistake to report
    if _is_unset_version(remove_in):
        return None
    try:
        remove_ver = _parse_version(remove_in)
    except ValueError:
        # An unparsable ``remove_in`` (e.g. a typo) would make the wrapper permanently un-expirable and the
        # batch gate would never flag it. Warn per skip so the misconfiguration is visible rather than silent,
        # while the batch scan keeps going for the rest.
        message = (
            f"{subject} has an unparsable `remove_in` version `{remove_in}`; "
            "its expiry cannot be checked until the version string is fixed."
        )
        callback = partial(on_unparsable, layer) if on_unparsable is not None else None
        _warn_version_skip(message, callback)
        return None
    if current_ver < remove_ver:
        return None
    message = (
        f"{subject} was scheduled for removal in version {remove_in}"
        f" but still exists in version {current_version}. Please delete this deprecated code."
    )
    return _make_finding(layer, _Rule.EXPIRED, _Check.EXPIRY, message)


def validate_deprecation_expiry(
    module: Union[Any, str, StaticScanResult],  # noqa: ANN401
    current_version: Optional[str] = None,
    recursive: bool = True,
    include_members: bool = True,
    *,
    exclude: Optional[Sequence[str]] = None,
) -> list[str]:
    """Check all deprecated callables in a module/package for expired removal deadlines.

    This enforcement tool scans an entire module or package for deprecated functions and checks if any have passed
    their scheduled removal version. It's designed for CI/CD pipelines to automatically detect and report zombie code
    across a codebase.

    For module inputs, the function uses :func:`~deprecate.audit.find_deprecation_wrappers` to discover deprecated
    wrappers; a static result supplies its already-scanned rows. Wrappers that have reached or passed their removal
    deadline are collected and reported.

    Args:
        module: A Python module or package to scan. Can be:
            - Imported module object (e.g., ``import my_package; validate_deprecation_expiry(my_package, "2.0")``)
            - String module path (e.g., ``validate_deprecation_expiry("my_package.submodule", "2.0")``)
            - :class:`~deprecate.audit.StaticScanResult`, checked without imports or another scan; only rows with
              resolved expiry settings are checked. Inspect its ``gaps`` for incomplete coverage.
        current_version: The current version of your package to compare against removal deadlines (e.g., ``"2.0.0"``).
            If None, auto-detects the version of the top-level package of the module path (e.g. ``"mypackage"``
            for ``"mypackage.submodule"``) the way the CLI does: installed metadata under the import name, then
            under the distribution that ships it, then the package's string ``__version__``.
            For a static result, uses its ``version`` instead, raising ``ImportError`` if it is unavailable.
        recursive: If True (default), recursively scan submodules. If False, only scan the top-level module.
        include_members: If True (default), also scan deprecated class members (methods, constructors,
            classmethods, staticmethods, properties) — matching the discovery default of
            :func:`~deprecate.audit.find_deprecation_wrappers`, so the enforcement gate sees everything
            discovery and reporting see.
        exclude: Glob patterns over full dotted module names to leave out of the scan, as in
            :func:`~deprecate.audit.find_deprecation_wrappers` (e.g. ``["my_package.tests"]``); ``None`` excludes
            nothing.

    Returns:
        List of error messages for callables that have expired (past their removal deadline).
        Empty list if all deprecated callables are still within their deprecation period.

    Raises:
        ImportError: If ``packaging`` is not installed, or if ``current_version`` is ``None`` and no version can be
            resolved for the package. A string module path that cannot be imported raises ``ModuleNotFoundError``
            (an ``ImportError`` subclass).
        ValueError: If ``current_version`` is not a valid PEP 440 version, if ``module`` is an empty string, or if
            ``current_version`` is ``None`` and ``module`` is an object without a ``__name__``. Also raised for a
            static result with ``recursive=False`` or ``include_members=False``: scan options are already fixed.
        Exception: Any other error raised by the import-time code of a string module path (for example a
            ``RuntimeError``) propagates unchanged, with or without ``current_version``. With ``current_version=None``
            the import runs before the version lookup, so this error is reported instead of a missing version.

    Example:
        >>> # Check a specific module with version before any deadlines
        >>> from deprecate import validate_deprecation_expiry
        >>> expired = validate_deprecation_expiry("tests.collections.api_deprecated.core", "0.1", recursive=False)
        >>> len(expired)
        0

        >>> # Check with version past some removal deadlines
        >>> expired = validate_deprecation_expiry("tests.collections.api_deprecated.core", "0.5", recursive=False)
        >>> print(len(expired))  # Some functions and class members have remove_in <= "0.5"
        31

    !!! note
        - Skips callables without a ``remove_in`` field (warnings only, no removal deadline)
        - Skips callables that cannot be imported or accessed
        - Emits a ``UserWarning`` (rather than silently skipping) for callables with an unparsable ``remove_in``
        - Uses semantic versioning comparison (e.g., "1.2.3" vs "2.0.0")
        - Intended for automated checks in CI/CD pipelines
        - Can be integrated into test suites or pre-commit hooks

    """
    _reject_function_target(module)
    static_rows = None
    if isinstance(module, StaticScanResult):
        # Import the reader's resolution rules only for static results, preserving ordinary audit import cost.
        from deprecate._static.checks import _resolved
        from deprecate._static.consts import _EXPIRY_KEYWORDS

        static_rows = _resolved(
            _static_result_rows(module, recursive=recursive, include_members=include_members, exclude=exclude),
            _EXPIRY_KEYWORDS,
        )
        if current_version is None:
            current_version = module.version
        if current_version is None:
            raise ImportError(
                "Could not determine version for the static scan. Please provide current_version explicitly."
            )
    elif current_version is None:
        # The package name comes from the path the caller passed, never from the imported object, which may replace
        # itself in ``sys.modules`` or carry another package's ``__name__``.
        module_name = module if isinstance(module, str) else getattr(module, "__name__", None)
        # Import a module path before looking up its version: the version resolver swallows import failures, so a
        # package whose own import fails would be reported as having no version instead of with its real error.
        if isinstance(module, str):
            module = importlib.import_module(module)
        # Only a non-``str`` module object lacking a usable ``__name__`` gets here: an empty path string already
        # raised ``ValueError: Empty module name`` from the import above.
        if not module_name:
            raise ValueError(
                "Cannot auto-detect version: module object has no __name__ attribute. "
                "Please provide current_version explicitly."
            )
        # Extract package name (first component of module path)
        package_name = module_name.split(".")[0]
        current_version = _get_package_version(package_name)

    # Validate current_version upfront for fail-fast feedback before the module scan.
    _check_current_version(current_version)
    return _check_expiry_for_callables(
        static_rows
        if static_rows is not None
        else find_deprecation_wrappers(module, recursive=recursive, include_members=include_members, exclude=exclude),
        current_version,
    )


def _version_text(version: object) -> Optional[str]:
    """Return a declared version that is a string, or ``None`` for any other value.

    A decorator stores whatever it is given. The actual type is checked, because ``isinstance`` also reads the
    ``__class__`` of the value, which a foreign version object may compute and fail on.

    Examples:
        >>> _version_text("1.0"), _version_text(3), _version_text(None)
        ('1.0', None, None)

    """
    return cast(str, version) if issubclass(type(version), str) else None


def _is_unset_version(version: object) -> bool:
    """Return whether a declared version is absent: ``None`` or an empty string, never a falsy value such as ``0``.

    Examples:
        >>> _is_unset_version(None), _is_unset_version(""), _is_unset_version(0), _is_unset_version("1.0")
        (True, True, False, False)

    """
    return version is None or _version_text(version) == ""


def _safe_parse_version(version: object) -> Optional["Version"]:
    """Best-effort version parser for report status evaluation: ``None`` for an empty, unparsable or non-string value.

    Examples:
        >>> _safe_parse_version("") is None
        True
        >>> _safe_parse_version("not a version") is None
        True
        >>> _safe_parse_version(3) is None
        True

    """
    text = _version_text(version)
    if not text:
        return None
    try:
        return _parse_version(text)
    except (ImportError, ValueError):
        return None


def _format_version(version: object, *, missing: str = "—") -> str:
    """Format version values with a stable ``v`` prefix for report output.

    A value that is not a string is shown as written, without the prefix, since it names no release.

    Examples:
        >>> _format_version("1.2.0"), _format_version("v1.2.0")
        ('v1.2.0', 'v1.2.0')
        >>> _format_version(None), _format_version("", missing="n/a")
        ('—', 'n/a')
        >>> _format_version(3), _format_version(False)
        ('3', 'False')

    """
    if _is_unset_version(version):
        return missing
    text = _version_text(version)
    if text is None:
        return repr(version)
    # Strip a single left-anchored leading ``v``/``V`` (``lstrip`` would remove *all* leading v's).
    return f"v{re.sub(r'^[vV]', '', text)}"


def _get_deprecation_status(info: DeprecationWrapperInfo, current_version: Optional["Version"]) -> DeprecationStatus:
    """Classify one deprecated symbol into a report lifecycle status: the most urgent one of its stacked schedules.

    The expiry gate judges every layer too, so a symbol it reports as expired is never shown as merely scheduled.

    Examples:
        >>> info = DeprecationWrapperInfo(
        ...     module="pkg",
        ...     function="old",
        ...     deprecated_info=DeprecationConfig(deprecated_in="3.0", remove_in="4.0"),
        ...     _inner_schedules=(DeprecationConfig(deprecated_in="1.0", remove_in="1.5"),),
        ... )
        >>> _get_deprecation_status(info, _parse_version("2.0")).name
        'PAST_REMOVAL_DATE'

    """
    statuses = {_schedule_status(layer.deprecated_info, current_version) for layer, _ in _schedule_layers(info)}
    # members are declared from the least to the most urgent
    return next(status for status in reversed(DeprecationStatus) if status in statuses)


def _schedule_status(schedule: DeprecationConfig, current_version: Optional["Version"]) -> DeprecationStatus:
    """Classify one schedule, apart from any other layer stacked on the same symbol."""
    if current_version is None:
        return (
            DeprecationStatus.NO_REMOVAL_TARGET
            if _is_unset_version(schedule.remove_in)
            else DeprecationStatus.STATUS_UNKNOWN
        )

    deprecated_in = _safe_parse_version(schedule.deprecated_in)
    if deprecated_in is not None and current_version < deprecated_in:
        return DeprecationStatus.SCHEDULED_DEPRECATION

    remove_in = schedule.remove_in
    if _is_unset_version(remove_in):
        return DeprecationStatus.NO_REMOVAL_TARGET

    remove_version = _safe_parse_version(remove_in)
    if remove_version is None:
        return DeprecationStatus.INVALID_REMOVAL_TARGET
    return _removal_status(current_version, remove_version)


def _removal_status(current_version: "Version", remove_version: "Version") -> DeprecationStatus:
    """Classify a release against a parsed removal version: past it, about to reach it, or still before it."""
    if current_version >= remove_version:
        return DeprecationStatus.PAST_REMOVAL_DATE
    # Pre-release of the same base release as remove_in gets an elevated status:
    # dev/alpha/beta → REMOVAL_IMMINENT; rc → REMOVE_BEFORE_RELEASE.
    # base_version strips pre/post/dev/local markers and always re-parses, so "1.8" == "1.8.0" compare equal.
    version_type = type(current_version)
    same_base = version_type(current_version.base_version) == version_type(remove_version.base_version)
    # a final release, or a pre-release of some other release line, is still in its ordinary warning period
    if not (current_version.is_prerelease and same_base):
        return DeprecationStatus.ACTIVE_WARNING
    if current_version.pre is not None and current_version.pre[0] == "rc":
        return DeprecationStatus.REMOVE_BEFORE_RELEASE
    return DeprecationStatus.REMOVAL_IMMINENT
