"""Markdown report generation: :func:`~deprecate.audit.generate_deprecation_table`.

Copyright (C) 2020-2026 Jiri Borovec <6035284+Borda@users.noreply.github.com>

"""

import enum
import inspect
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import TYPE_CHECKING, Any, Optional, Union

if TYPE_CHECKING:
    from packaging.version import Version

from deprecate._types import TargetMode, get_deprecation_config
from deprecate.audit._lifecycle import (
    _format_version,
    _get_deprecation_status,
    _get_package_version,
    _is_unset_version,
    _parse_version,
    _safe_parse_version,
    _version_text,
)
from deprecate.audit._scan import _reject_function_target, find_deprecation_wrappers
from deprecate.audit._static import StaticScanResult, _static_result_rows
from deprecate.audit._wrappers import DeprecationWrapperInfo, _ApiType, _format_report_symbol
from deprecate.messaging import _callable_display_name
from deprecate.proxy import _DeprecatedProxy
from deprecate.utils import _partial_chain


class TableStyle(str, enum.Enum):
    """Markdown table layout produced by :func:`~deprecate.audit.generate_deprecation_table`."""

    COMPACT = "compact"
    MATRIX = "matrix"


def _resolve_table_version(
    module: Union[Any, str],  # noqa: ANN401
    *,
    current_version: Optional[str],
    version_explicit: bool = True,
) -> tuple[Optional[str], Optional["Version"]]:
    """Resolve the current package version for a report: its string and, when ``packaging`` can read it, parsed form.

    An unparsable version is fatal only when the caller typed it: *version_explicit* ``False`` marks a
    *current_version* the caller auto-detected on this function's behalf, which degrades to an unparsed
    version string exactly like the auto-detection performed here does.

    """
    module_name = module if isinstance(module, str) else getattr(module, "__name__", None)
    resolved_version = current_version

    if resolved_version is None and module_name:
        with suppress(ImportError):
            resolved_version = _get_package_version(module_name.split(".")[0])

    if resolved_version is None:
        return None, None

    try:
        return resolved_version, _parse_version(resolved_version)
    except ImportError:
        return resolved_version, None
    except ValueError as err:
        if current_version is not None and version_explicit:
            raise ValueError(f"Invalid current_version '{current_version}': {err}") from err
        return resolved_version, None


def _format_report_target(target: Any) -> str:  # noqa: ANN401
    """Name a replacement target for the ``New API`` column of a report row: ``—`` when it has none.

    Examples:
        >>> _format_report_target(None)
        '—'
        >>> _format_report_target(TargetMode.ARGS_REMAP)
        'args_remap'
        >>> _format_report_target(len)
        'builtins.len'
        >>> _format_report_target(3.5)
        'float'

    """
    if target is None or target is TargetMode.NOTIFY:
        return "—"
    if issubclass(type(target), _DeprecatedProxy):
        # Read proxy metadata before type checks can consult its dynamic __class__.
        config = get_deprecation_config(target)
        return config.name if config is not None else type(target).__name__
    if isinstance(target, TargetMode):
        return target.value
    if inspect.ismodule(target):
        return getattr(target, "__name__", str(target))
    if callable(target):
        return _format_callable_target(target)
    # A plain data replacement (``deprecated_instance(target=...)``): its type, never its contents, which may span
    # lines, contain ``|`` and carry configuration values.
    return type(target).__name__


def _format_callable_target(target: Callable[..., Any]) -> str:
    """Name a callable replacement target by its dotted path, never by a memory-address ``repr``.

    A ``functools.partial`` is named by the callable it wraps, so ``partial(pkg.new, b=7)`` reports ``pkg.new`` like the
    runtime warning does. ``__qualname__`` is preferred so a method keeps its class (``pkg.Cls.meth``); an object with
    no string ``__qualname__``/``__name__`` of its own, such as a callable instance, is named the way the runtime
    warning names it (:func:`~deprecate.messaging._callable_display_name`).

    Examples:
        >>> from functools import partial
        >>> _format_callable_target(len), _format_callable_target(partial(len))
        ('builtins.len', 'builtins.len')

    """
    chain = _partial_chain(target)
    base = chain[-1].func if chain else target
    name = getattr(base, "__qualname__", None)
    if not isinstance(name, str):
        name = getattr(base, "__name__", None)
    if not isinstance(name, str):
        return _callable_display_name(base)[1]
    module = getattr(base, "__module__", None)
    return f"{module}.{name}" if isinstance(module, str) and module else name


def _format_report_api_type(info: DeprecationWrapperInfo) -> str:
    """Return the ``api_type`` label of a report row, deriving it for a wrapper recorded without one.

    A wrapper whose ``api_type`` is empty is labelled ``args`` when it carries an ``args_mapping`` and ``callable``
    otherwise, which is how rows were labelled before ``api_type`` was recorded.

    """
    if info.api_type:
        return info.api_type
    return (_ApiType.ARGS if info.deprecated_info.args_mapping else _ApiType.CALLABLE).value


def _report_row_sort_key(info: DeprecationWrapperInfo) -> tuple[str, str, str, bool, str]:
    """Sort report rows by module and symbol family, keeping args-variants adjacent."""
    function = info.function or ""
    top_level = function.split(".", maxsplit=1)[0] if function else ""
    api_type = _format_report_api_type(info)
    return (info.module or "", top_level, function, api_type.endswith(" args"), api_type)


#: Hashable identity of a declared version: the string itself, or the type name and ``repr`` of any other value.
_VersionKey = Union[str, tuple[str, str]]


def _version_key(raw: object) -> _VersionKey:
    """Return a hashable key that tells a declared version apart from every other declared value.

    Examples:
        >>> _version_key("1.0"), _version_key(0), _version_key(False), _version_key([])
        ('1.0', ('int', '0'), ('bool', 'False'), ('list', '[]'))

    """
    # ``0 == False`` would merge two values, and a list cannot be hashed, so values that are not strings are keyed by
    # their type and text
    text = _version_text(raw)
    return text if text is not None else (type(raw).__qualname__, repr(raw))


def _matrix_columns(wrappers: Sequence[DeprecationWrapperInfo]) -> tuple[list[str], dict[_VersionKey, int]]:
    """Return the matrix version headers and the column of every declared version, one column per release.

    Spellings of one release (``1.0``, ``v1.0``, ``1.0.0``) share a column: versions are keyed by their parsed
    ``Version``, or by their ``v``-prefixed text when they do not parse (or ``packaging`` is missing, in which case only
    spellings that differ by the ``v`` prefix merge). A value that is not a string gets a column of its own, headed as
    written. Parsed releases come first in release order, then the rest by text. A merged column is headed by its
    shortest spelling, so the header does not depend on row order. Columns are indexed by :func:`_version_key`.

    """
    # many wrappers share the same few releases: parse each distinct declared value once, not once per occurrence
    raws = {
        _version_key(raw): raw
        for info in wrappers
        for raw in (info.deprecated_info.deprecated_in, info.deprecated_info.remove_in)
        if not _is_unset_version(raw)
    }
    spellings: dict[Union[Version, str], set[_VersionKey]] = {}
    for key, raw in raws.items():
        parsed = _safe_parse_version(raw)
        spellings.setdefault(parsed if parsed is not None else _format_version(raw), set()).add(key)
    # the first item tells parsed releases from unparsed text, so a Version is never compared with a str
    columns = sorted(spellings, key=lambda column: (isinstance(column, str), column))
    # each column is headed by its shortest spelling, measured as text since a value may not be a string
    headers = [
        _format_version(raws[min(spellings[column], key=lambda key: (len(str(raws[key])), str(raws[key])))])
        for column in columns
    ]
    col_idx = {key: idx for idx, column in enumerate(columns) for key in spellings[column]}
    return headers, col_idx


def _format_symbol_cell(info: DeprecationWrapperInfo) -> str:
    r"""Name the wrapper in a table cell, with any character that would end the cell or its row escaped.

    An old field name given to ``@deprecated_fields`` may be any string, such as the ``size|unit`` header of a data
    file.

    Examples:
        >>> print(_format_symbol_cell(DeprecationWrapperInfo(module="pkg", function="Parcel.size|unit")))
        <code>pkg.Parcel.size&#124;unit</code>

    """
    symbol = _format_report_symbol(info).translate({ord("\n"): r"\n", ord("\r"): r"\r"})
    # Python-Markdown preserves a backslash inside backticks. Encode punctuation outside Markdown code spans.
    if "|" in symbol:
        escaped = "".join(c if c.isalnum() or c in " ." else f"&#{ord(c)};" for c in symbol)
        return f"<code>{escaped}</code>"
    return f"`{symbol}`"


def _format_matrix_row(info: DeprecationWrapperInfo, col_idx: dict[_VersionKey, int], n_versions: int) -> str:
    """Format one matrix-style table row for a deprecated wrapper."""
    markers: list[str] = [" "] * n_versions
    dep_in = _version_key(info.deprecated_info.deprecated_in)
    rem_in = _version_key(info.deprecated_info.remove_in)
    if dep_in in col_idx:
        markers[col_idx[dep_in]] = "D"
    if rem_in in col_idx:
        i = col_idx[rem_in]
        markers[i] = "R" if markers[i] == " " else "D/R"
    cells = (
        _format_symbol_cell(info),
        _format_report_api_type(info),
        f"`{_format_report_target(info.deprecated_info.target)}`",
        *markers,
    )
    return "| " + " | ".join(cells) + " |"


def generate_deprecation_table(
    module: Union[Any, str, StaticScanResult],  # noqa: ANN401
    current_version: Optional[str] = None,
    recursive: bool = True,
    style: Union[TableStyle, str] = TableStyle.COMPACT,
    include_members: bool = True,
    *,
    exclude: Optional[Sequence[str]] = None,
) -> str:
    """Generate a markdown table summarizing deprecated wrappers.

    The table is derived from ``__deprecation_config__`` metadata and includes both
    top-level wrappers and deprecated class members (methods/constructors).

    Args:
        module: Imported module/package object or string module path to scan.
            Also accepts a :class:`~deprecate.audit.StaticScanResult` without imports or another scan. Its source rows
            are rendered as-is with stand-in target names; inspect ``gaps`` for
            unresolved settings and incomplete coverage.
        current_version: Optional current package version for lifecycle status
            evaluation in compact style. If ``None``, the version is auto-detected
            like ``validate_deprecation_expiry`` does; status falls back to
            ``"⚪ Status Unknown"`` when it stays unresolved or ``packaging`` is not
            installed.
            For a static result, defaults to its ``version`` without any further lookup.
        recursive: If True (default), include submodules in the scan.
        style: Table format — ``"compact"`` or ``"matrix"``.
            - ``"compact"``: ``Original API | API Type | New API | Deprecated | Remove | Current Status``
            - ``"matrix"``: ``Original API | API Type | New API | <all versions...>``, with markers
              ``D`` (deprecated) and ``R`` (remove) in version columns; ``D/R`` marks a release that is both
              deprecated and removed. There is one column per release: spellings such as ``1.0``, ``v1.0`` and
              ``1.0.0`` merge into one column when ``packaging`` is installed, and without it only the ``v``
              prefix is ignored.
        include_members: If True (default), include deprecated class members (methods, constructors).
        exclude: Glob patterns over full dotted module names to leave out of the scan, as in
            :func:`~deprecate.audit.find_deprecation_wrappers` (e.g. ``["my_package.tests"]``); ``None`` excludes
            nothing.

    Returns:
        Markdown string containing a formatted table. When a version is
        resolvable (either from current_version or auto-detected), the
        first line is an HTML comment <!-- Current version: X.Y -->
        followed by the header row and alignment row. When no version can be
        resolved, the first line is the header row directly.

    Raises:
        ValueError: If ``style`` is not ``"compact"`` or ``"matrix"``, or if
            ``current_version`` is supplied explicitly but is not a valid PEP 440
            version string and ``packaging`` is installed. Also raised for a static result with ``recursive=False``
            or ``include_members=False`` because its scan options are already fixed.
        TypeError: If *module* is a function or method.

    Example:
        >>> from tests.collections.api_deprecated import core as pkg
        >>> report = generate_deprecation_table(pkg, recursive=False)
        >>> report.splitlines()[0]
        '| Original API | API Type | New API | Deprecated | Remove | Current Status |'

    """
    try:
        style = TableStyle(style)
    except ValueError as err:
        raise ValueError(
            f"Invalid style {style!r}. Expected one of: {', '.join(s.value for s in TableStyle)}."
        ) from err

    if isinstance(module, StaticScanResult):
        wrappers = _static_result_rows(module, recursive=recursive, include_members=include_members, exclude=exclude)
        resolved_version, parsed_version = _resolve_table_version(
            module,
            current_version=current_version if current_version is not None else module.version,
            version_explicit=current_version is not None,
        )
    else:
        # before the version lookup, which imports a package by name and could pick a namesake of the function
        _reject_function_target(module)
        resolved_version, parsed_version = _resolve_table_version(module, current_version=current_version)
        wrappers = find_deprecation_wrappers(
            module, recursive=recursive, include_members=include_members, exclude=exclude
        )
    return _render_deprecation_table(wrappers, resolved_version, parsed_version, style)


def _render_deprecation_table(
    wrappers: Sequence[DeprecationWrapperInfo],
    resolved_version: Optional[str],
    parsed_version: Optional["Version"],
    style: TableStyle,
) -> str:
    """Render the markdown deprecation table of already-scanned wrappers.

    The rendering half of :func:`generate_deprecation_table`, which the CLI calls on the wrappers of its own scan
    with a version it resolved through :func:`_resolve_table_version`.

    Args:
        wrappers: Scanned wrappers, in any order; rows are sorted by module and symbol family.
        resolved_version: Version string named in the leading ``<!-- Current version: X -->`` comment, or ``None``
            to leave the comment out.
        parsed_version: *resolved_version* parsed, for the compact style's status column; ``None`` when it is
            unresolved, unparsable or ``packaging`` is missing.
        style: Table layout.

    Returns:
        The markdown table, as documented on :func:`generate_deprecation_table`.

    """
    wrappers = sorted(wrappers, key=_report_row_sort_key)

    if style == TableStyle.COMPACT:
        rows = [
            "| Original API | API Type | New API | Deprecated | Remove | Current Status |",
            "| :--- | :--- | :--- | :---: | :---: | :--- |",
        ]

        for info in wrappers:
            rows.append(
                "| "
                f"{_format_symbol_cell(info)} | "
                f"{_format_report_api_type(info)} | "
                f"`{_format_report_target(info.deprecated_info.target)}` | "
                f"{_format_version(info.deprecated_info.deprecated_in)} | "
                f"{_format_version(info.deprecated_info.remove_in)} | "
                f"{_get_deprecation_status(info, parsed_version).value} |"
            )
    else:
        version_headers, col_idx = _matrix_columns(wrappers)
        n_versions = len(version_headers)
        header_row = "| " + " | ".join(("Original API", "API Type", "New API", *version_headers)) + " |"
        divider_row = "| " + " | ".join((":---", ":---", ":---") + (":---:",) * n_versions) + " |"
        rows = [header_row, divider_row]

        for info in wrappers:
            rows.append(_format_matrix_row(info, col_idx, n_versions))

    if resolved_version is not None:
        rows.insert(0, f"<!-- Current version: {resolved_version} -->")

    return "\n".join(rows)
