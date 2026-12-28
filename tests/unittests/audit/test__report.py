"""Unit tests for private helpers in :mod:`deprecate.audit._report`."""

import functools
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import tests.collections.misconfigured as clean_module
from deprecate._types import DeprecationConfig
from deprecate.audit import DeprecationStatus, DeprecationWrapperInfo, TableStyle, generate_deprecation_table
from deprecate.audit._lifecycle import _expiry_findings
from deprecate.audit._report import _format_report_target, _render_deprecation_table
from deprecate.proxy import deprecated_class
from tests._helpers import _PACKAGING_AVAILABLE, _requires_packaging
from tests.collections.api_current.core import (
    CallableAdder,
    NewCls,
    NonStringNameCallable,
    callable_adder_target,
    nested_partial_target,
    new_scale,
    partial_new_cls_target,
    partial_target,
)
from tests.unittests.static._helpers import _PKG
from tests.unittests.static._helpers import probe_package as probe_package

# Optional dependency: ``packaging`` ships with the ``[audit]`` extra. Guard the import at module level so
# collection never fails; the tests that use ``Version`` are gated by ``@_requires_packaging``.
if _PACKAGING_AVAILABLE:
    from packaging.version import Version


class TestFormatReportProxyTarget:
    """_format_report_target reads a chained-proxy target statically, never via dynamic ``getattr``."""

    def test_chained_proxy_target_formatted_statically(self) -> None:
        """A target that is itself a deprecated_class proxy is formatted by its declared name, silently.

        When a deprecated alias forwards to *another* deprecated alias (the chain
        ``validate_deprecation_chains`` exists to flag), rendering its report row must show the immediate
        target's real declared name — not a fabricated path spliced from the proxy class's ``__module__``
        and the innermost target's ``__qualname__`` — and must not burn the chained proxy's warn budget
        from inside the audit tooling.
        """
        final_cls = type("FinalApi", (), {})
        mid: Any = deprecated_class(target=final_cls, deprecated_in="1.0", remove_in="2.0")(type("MidApi", (), {}))
        old = deprecated_class(target=mid, deprecated_in="1.0", remove_in="2.0")(type("OldApi", (), {}))
        target = object.__getattribute__(old, "__deprecation_config__").target

        with warnings.catch_warnings():
            warnings.simplefilter("error")  # any warning emitted during formatting fails the test
            formatted = _format_report_target(target)

        mid_cfg = object.__getattribute__(mid, "_DeprecatedProxy__config")
        assert formatted == "MidApi"
        assert mid_cfg.state.warned_calls == 0

    def test_legacy_proxy_target_formatted_through_public_fallback(self) -> None:
        """Format a proxy target that carries only the pre-v0.13 metadata attribute.

        Mixed-version reports can contain a chained proxy created by an older pyDeprecate installation. Rendering
        must preserve its declared alias name without directly reading the absent new attribute or consuming a warning.
        """
        target = clean_module.make_legacy_metadata_proxy()

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            formatted = _format_report_target(target)

        proxy_config = object.__getattribute__(target, "_DeprecatedProxy__config")
        assert formatted == "LegacyClass"
        assert proxy_config.state.warned_calls == 0


class TestFormatReportCallableTarget:
    """_format_report_target names a callable target by a stable dotted path, as the runtime warning does."""

    @pytest.mark.parametrize(
        ("target", "expected"),
        [
            pytest.param(new_scale, "tests.collections.api_current.core.new_scale", id="function"),
            pytest.param(NewCls, "tests.collections.api_current.core.NewCls", id="class"),
            pytest.param(
                NewCls.__init__, "tests.collections.api_current.core.NewCls.__init__", id="method-keeps-class"
            ),
            pytest.param(partial_target, "tests.collections.api_current.core.new_scale", id="partial"),
            pytest.param(nested_partial_target, "tests.collections.api_current.core.new_scale", id="nested-partial"),
            pytest.param(partial_new_cls_target, "tests.collections.api_current.core.NewCls", id="partial-of-class"),
            pytest.param(
                functools.partial(CallableAdder.__call__),
                "tests.collections.api_current.core.CallableAdder.__call__",
                id="partial-of-method-keeps-class",
            ),
            pytest.param(
                callable_adder_target, "tests.collections.api_current.core.CallableAdder", id="callable-instance"
            ),
            pytest.param(
                NonStringNameCallable(),
                "tests.collections.api_current.core.NonStringNameCallable",
                id="non-string-name",
            ),
        ],
    )
    def test_target_named_without_memory_address(self, target: Callable[..., Any], expected: str) -> None:
        """A partial or callable-instance target reports the same name on every run, never an address-bearing repr.

        The warning at call time names a ``functools.partial`` replacement by the callable it wraps and a callable
        instance by its type. The audit table and ``--report-json`` row for the same target must agree: a repr such
        as ``functools.functools.partial(<function new at 0x...>)`` differs on every run and cannot be diffed or
        matched against the warning. A method keeps its class in the name, since ``__qualname__`` stays the preferred
        source whenever the callable has one.
        """
        assert _format_report_target(target) == expected


class TestFormatReportDataTarget:
    """_format_report_target names a plain data replacement by its type, never by its contents."""

    def test_data_target_named_by_type(self) -> None:
        """A replacement settings object renders as its type name, on one line, with no values.

        ``deprecated_instance(OLD, target=NEW)`` stores the replacement object itself. Rendering its ``str()`` would
        split a Markdown table row on a newline or a ``|`` and copy configuration values (paths, tokens) into CI
        logs and PR comments.
        """
        assert _format_report_target({"token": "line1\nline2 | cell"}) == "dict"


def _matrix_row(function: str, deprecated_in: str, remove_in: str) -> DeprecationWrapperInfo:
    """Build a scanned-wrapper row carrying only the two versions a matrix table reads."""
    return DeprecationWrapperInfo(
        module="pkg",
        function=function,
        deprecated_info=DeprecationConfig(deprecated_in=deprecated_in, remove_in=remove_in),
    )


#: Three spellings of one release in ``deprecated_in``, all removed in the same later release.
_MATRIX_ROWS_ONE_RELEASE = [
    _matrix_row("plain", "1.0", "2.0"),
    _matrix_row("prefixed", "v1.0", "2.0"),
    _matrix_row("padded", "1.0.0", "2.0"),
]


def _matrix_header(rows: list[DeprecationWrapperInfo]) -> list[str]:
    """Render *rows* as a matrix table and return the version column headers of its header row."""
    table = _render_deprecation_table(rows, None, None, TableStyle.MATRIX)
    return [cell.strip() for cell in table.splitlines()[0].strip("|").split("|")][3:]


def _matrix_cells(rows: list[DeprecationWrapperInfo]) -> list[list[str]]:
    """Render *rows* as a matrix table and return, per body row, the marker cells under the version columns."""
    table = _render_deprecation_table(rows, None, None, TableStyle.MATRIX)
    body = [line for line in table.splitlines() if line.startswith("| `pkg.")]
    return [[cell.strip() for cell in line.strip("|").split("|")][3:] for line in body]


class TestMatrixVersionColumns:
    """Matrix-style tables give one column per release, however each wrapper spells its version."""

    @_requires_packaging
    def test_equal_releases_share_one_column(self) -> None:
        """``1.0``, ``v1.0`` and ``1.0.0`` are one release and get one column, headed by the shortest spelling.

        A package whose wrappers were written over several years spells the same release differently; keying the
        columns on the raw strings gave two identical ``v1.0`` headers and a separate ``v1.0.0`` column, so the
        table claimed three releases and split the ``D`` markers of one release across them.
        """
        assert _matrix_header(_MATRIX_ROWS_ONE_RELEASE) == ["v1.0", "v2.0"]

    @_requires_packaging
    def test_merged_column_marks_every_spelling(self) -> None:
        """Each wrapper's ``D`` marker lands in the shared column of its release.

        Merging the headers must keep every row's markers in the merged column, or a row spelled ``1.0.0`` would show
        no deprecation version at all.
        """
        table = _render_deprecation_table(_MATRIX_ROWS_ONE_RELEASE, None, None, TableStyle.MATRIX)
        rows = [line for line in table.splitlines() if line.startswith("| `pkg.")]
        assert [row.rstrip("|").split("|")[-2:] for row in rows] == [[" D ", " R "]] * 3

    @patch("deprecate.audit._report._safe_parse_version", lambda version: None)
    def test_without_packaging_only_prefix_spellings_merge(self) -> None:
        """Without ``packaging`` the columns merge only spellings that differ by the ``v`` prefix.

        Release equality such as ``1.0`` == ``1.0.0`` needs PEP 440 parsing; when ``packaging`` is missing the table
        still renders, the ``v``-prefixed spelling shares the column its header already showed, and ``1.0.0`` keeps a
        column of its own; each row must carry its ``D`` marker under the column of its own spelling.
        """
        assert _matrix_header(_MATRIX_ROWS_ONE_RELEASE) == ["v1.0", "v1.0.0", "v2.0"]
        assert _matrix_cells(_MATRIX_ROWS_ONE_RELEASE) == [
            ["", "D", "R"],  # padded: ``1.0.0`` keeps a column of its own
            ["D", "", "R"],  # plain: ``1.0`` is the spelling that heads the shared column
            ["D", "", "R"],  # prefixed: ``v1.0`` joins the ``1.0`` column
        ]


class TestSymbolCell:
    """The first cell of a row names the wrapper without breaking the table."""

    @pytest.mark.parametrize("style", list(TableStyle))
    @pytest.mark.parametrize(
        ("alias", "shown"),
        [
            pytest.param("size|unit", "size&#124;unit", id="bar"),
            pytest.param("size\nunit", r"size\nunit", id="line-feed"),
            pytest.param("size\r\nunit", r"size\r\nunit", id="carriage-return"),
        ],
    )
    def test_field_name_stays_in_its_cell(self, alias: str, shown: str, style: TableStyle) -> None:
        """An old field name taken from the header of a data file keeps the row on one line with its own columns.

        A loader maps headers such as ``size|unit`` to dataclass fields with ``deprecated_fields``. The bar opened an
        extra column and a line break ended the row, so the published table was unreadable from that row on.

        """
        table = _render_deprecation_table([_matrix_row(f"Parcel.{alias}", "1.0", "2.0")], None, None, style)
        header, _, row = table.split("\n")
        cell = f"<code>pkg.Parcel.{shown}</code>" if "|" in alias else f"`pkg.Parcel.{shown}`"
        assert f"| {cell} |" in row
        assert row.replace(r"\|", "").count("|") == header.count("|")


class _LazyVersion:
    """Version of a build tool that knows its type, or how to compare, only once the build is configured."""

    @property  # type: ignore[misc]
    def __class__(self) -> type:
        raise RuntimeError("build is not configured")

    def __eq__(self, other: object) -> bool:
        raise RuntimeError("build is not configured")

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return "LazyVersion()"


#: Versions declared as a number, a boolean, an empty container or a foreign object: none is a string, and the falsy
#: ones once read as "no target".
_NON_STRING_VERSIONS = [
    pytest.param(3, id="int"),
    pytest.param(0, id="zero"),
    pytest.param(False, id="false"),
    pytest.param([], id="empty-list"),
    pytest.param({}, id="empty-dict"),
    pytest.param(_LazyVersion(), id="failing-class-lookup"),
]


class TestNonStringVersions:
    """A ``remove_in`` that is not a string is shown as written and flagged invalid, never as a missing target."""

    @_requires_packaging
    @pytest.mark.parametrize("remove_in", _NON_STRING_VERSIONS)
    def test_compact_row_flags_invalid_target(self, remove_in: Any) -> None:  # noqa: ANN401
        """The compact table shows the value without a ``v`` prefix and the invalid-target status.

        A wrapper declared with ``remove_in=3`` stopped ``pydeprecate status`` with an internal ``TypeError`` and left
        the JSON report without a table, while ``remove_in=0`` or ``False`` passed as "No Removal Target", hiding a
        removal date the author did set.

        """
        row = _matrix_row("old", "1.0", remove_in)
        table = _render_deprecation_table([row], "2.0", Version("2.0"), TableStyle.COMPACT)
        assert table.splitlines()[-1].endswith(f"| {remove_in!r} | {DeprecationStatus.INVALID_REMOVAL_TARGET.value} |")

    @_requires_packaging
    @pytest.mark.parametrize("remove_in", _NON_STRING_VERSIONS)
    def test_matrix_gives_value_its_own_column(self, remove_in: Any) -> None:  # noqa: ANN401
        """The matrix table renders, with the value heading a column of its own that holds the ``R`` marker.

        Sorting the spellings of a column measured each one with ``len``, which an ``int`` does not have, so the
        matrix table crashed the same way, and a falsy value got no column at all.

        """
        rows = [_matrix_row("old", "1.0", remove_in)]
        assert _matrix_header(rows) == ["v1.0", repr(remove_in)]
        assert _matrix_cells(rows) == [["D", "R"]]

    @_requires_packaging
    def test_matrix_keeps_equal_values_of_other_types_apart(self) -> None:
        """``0`` and ``False`` head two columns, and each wrapper's ``R`` marker sits under its own value.

        Python treats ``0`` and ``False`` as one dictionary key, so a package declaring both put the two removal values
        in one column under whichever heading came first, and the table misreported one wrapper's removal value.

        """
        # the values a decorator accepts at runtime although its annotation asks for a string
        false_removal: Any = False
        zero_removal: Any = 0
        rows = [_matrix_row("bool_removal", "1.0", false_removal), _matrix_row("zero_removal", "1.0", zero_removal)]
        assert _matrix_header(rows) == ["v1.0", "0", "False"]
        assert _matrix_cells(rows) == [["D", "", "R"], ["D", "R", ""]]


@_requires_packaging
def test_expired_inner_layer_is_shown_past_removal() -> None:
    """Show a stacked wrapper as overdue when the expiry gate fails on its older layer.

    A library plans a second deprecation for release 3.0 on a function that release 1.5 should have removed. The gate
    fails on it in release 2.0, so the table of the same run must not list it as a deprecation that has yet to start.
    """
    row = DeprecationWrapperInfo(
        module="pkg",
        function="old",
        deprecated_info=DeprecationConfig(deprecated_in="3.0", remove_in="4.0"),
        _inner_schedules=(DeprecationConfig(deprecated_in="1.0", remove_in="1.5"),),
    )
    table = _render_deprecation_table([row], "2.0", Version("2.0"), TableStyle.COMPACT)
    assert table.splitlines()[-1].endswith(f"| v3.0 | v4.0 | {DeprecationStatus.PAST_REMOVAL_DATE.value} |")
    assert _expiry_findings([row], "2.0")


def test_function_is_refused_without_importing_namesake(probe_package: Callable[..., Path]) -> None:
    """Refuse a function before looking up the version of a package that shares its name.

    A maintainer passes a deprecated function instead of its module. A script of the same name lies next to it and
    exits on import, so the lookup must not run it: the caller needs the error that names the mistake.
    """
    probe_package({"__init__.py": "raise SystemExit(7)\n"})

    def old() -> None: ...

    old.__name__ = _PKG
    with pytest.raises(TypeError, match=f"got the function `{_PKG}`"):
        generate_deprecation_table(old)


def test_format_proxy_target_does_not_evaluate_skip() -> None:
    """Report a conditional proxy without consulting application state.

    A report may name a proxy whose condition is only valid in the running application; formatting needs its
    metadata, not a live decision.
    """
    calls: list[bool] = []

    def _skip() -> bool:
        """Record an unwanted live decision."""
        calls.append(True)
        return True

    target = deprecated_class(skip_if=_skip, deprecated_in="1.0", remove_in="2.0")(NewCls)
    calls.clear()

    assert _format_report_target(target) == "NewCls"
    assert calls == []
