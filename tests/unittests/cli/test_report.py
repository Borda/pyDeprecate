"""Unit tests for :mod:`deprecate._cli.report`: the plain-text finding sections and the ``--report-json`` file."""

import dataclasses
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional, Union
from unittest.mock import MagicMock, patch

import jsonschema
import pytest

from deprecate._cli import cli
from deprecate._cli.commands import cmd_all, cmd_chains, cmd_check, cmd_expiry, cmd_policy
from deprecate._cli.findings import _Level
from deprecate._cli.report import (
    _Gap,
    _print_found_gaps,
    _record_run,
    _report_finding,
    _Reporter,
    _RunRecord,
    _ScanRecord,
    _write_report,
)
from deprecate._gaps import (
    _INNER_DEPRECATION,
    _NAMESPACE_CHILD,
    _NAMESPACE_LIMIT,
    _STACKED_RENAME,
    _FoundGap,
    _GapKind,
)
from deprecate._types import DeprecationConfig, TargetMode
from deprecate.audit import ChainType, DeprecationWrapperInfo
from deprecate.audit._findings import _Check, _Finding, _make_finding, _Rule, _wrapper_findings
from tests._helpers import _requires_packaging, _write_pkg
from tests.unittests.cli._helpers import _EXPIRED_FINDING, _scanned

_REPORT_SCHEMA_FILE = Path(__file__).resolve().parents[3] / "docs/schemas/report-1.schema.json"

# ---------------------------------------------------------------------------
# Gaps, findings sections and the report file
# ---------------------------------------------------------------------------


def _findings_of(wrappers: list[DeprecationWrapperInfo]) -> list[_Finding]:
    """Derive the configuration findings of *wrappers*, as ``check`` does before printing them."""
    return [finding for info in wrappers for finding in _wrapper_findings(info)]


@pytest.mark.parametrize(
    ("reason", "remedy"),
    [
        pytest.param(_INNER_DEPRECATION, "inner decorator's removal deadline", id="inner-deprecation"),
        pytest.param(_NAMESPACE_CHILD, "each directory that holds modules", id="namespace-child"),
        pytest.param(
            _STACKED_RENAME,
            "declare both in one `deprecated_class` when the replacement has every redirect target,"
            " otherwise check the original class separately",
            id="stacked-rename",
        ),
        pytest.param("ImportError('yaml')", "runtime dependencies", id="failed-import"),
        pytest.param(_NAMESPACE_LIMIT, "scan smaller directories separately", id="namespace-limit"),
        pytest.param(
            repr(ImportError(f"loader: {_NAMESPACE_LIMIT}")), "runtime dependencies", id="limit-text-in-import-error"
        ),
    ],
)
def test_gap_hint_names_the_remedy_for_its_reason(reason: str, remedy: str) -> None:
    """Tell the reader how to close a gap instead of always suggesting to install dependencies.

    Several causes share the ``module not audited`` kind. Installing packages fixes only a failed import, so a gap
    about the structure of the scanned code must name the change that settles it.
    """
    assert remedy in _Gap(_GapKind.MODULE_NOT_AUDITED, f"pkg.Catalog: {reason}").hint


def test_found_gaps_preserve_order_and_scan_context(capsys: pytest.CaptureFixture[str]) -> None:
    """The CLI sink prints gaps in order and records their subjects, rules and modules at the active path.

    A static read returns a wrapper-specific omission, a missing module and a line it could not follow. A CLI run over
    several paths must attach each to the path being scanned when it consumes them, with the metadata intact.
    """
    gaps = [
        _FoundGap(_GapKind.STATIC_UNRESOLVED, "pkg.old: unresolved", ("pkg", "old"), frozenset({"expired"})),
        _FoundGap(_GapKind.MODULE_NOT_AUDITED, "pkg.compiled: no Python source to read"),
        _FoundGap(_GapKind.STATIC_UNRESOLVED, "pkg/api.py:3: unrecognized use of `deprecated`", module="pkg.api"),
    ]
    with _record_run() as record:
        record.current_path = "src/pkg"
        _print_found_gaps(iter(gaps))
        record.current_path = "src/other"
    assert record.gaps == [
        _Gap(_GapKind.STATIC_UNRESOLVED, "pkg.old: unresolved", "src/pkg", ("pkg", "old"), frozenset({"expired"})),
        _Gap(_GapKind.MODULE_NOT_AUDITED, "pkg.compiled: no Python source to read", "src/pkg"),
        _Gap(
            _GapKind.STATIC_UNRESOLVED,
            "pkg/api.py:3: unrecognized use of `deprecated`",
            "src/pkg",
            module="pkg.api",
        ),
    ]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "pydeprecate gap: not statically resolvable: pkg.old: unresolved\n"
        "pydeprecate gap: module not audited: pkg.compiled: no Python source to read\n"
        "pydeprecate gap: not statically resolvable: pkg/api.py:3: unrecognized use of `deprecated`\n"
    )


class TestReportIssues:
    """Tests for ``_Reporter.issues``: whether it reports anything, and how each finding is printed."""

    def test_partial_identity_with_self_reference(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Partial identity mappings are not reported as all-identity.

        A wrapper maps ``a`` to itself but also renames ``b`` to ``c``, and it is flagged as a self-reference with no
        effect.  Only one of its two mapping entries is an identity, so the CLI report must print the "Self
        reference" finding and return that issues were found, but must not print the "All identity mappings"
        wording, which describes a mapping made only of identity entries.

        """
        results = [
            DeprecationWrapperInfo(
                module="mod",
                function="fn",
                deprecated_info=DeprecationConfig(args_mapping={"a": "a", "b": "c"}),
                identity_args_mapping=["a"],
                self_reference=True,
                no_effect=True,
            )
        ]
        assert _Reporter.issues(_findings_of(results)) is True
        captured = capsys.readouterr()
        assert "Self reference" in captured.out
        assert "All identity mappings" not in captured.out

    def test_square_brackets_in_detail_are_literal(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A detail such as an argument named ``[x]`` reaches the output unchanged.

        Output is plain text with no markup layer, so nothing in a module, function or argument name can be swallowed
        as styling.

        """
        results = [DeprecationWrapperInfo(module="mod", function="fn", invalid_args=["[x]"])]
        assert _Reporter.issues(_findings_of(results)) is True
        out = capsys.readouterr().out
        assert "[ERROR] Found functions with invalid argument mappings:" in out
        assert "\t- mod.fn: [x]" in out


class TestReportSchema:
    """Validate schema 1 reports from both legacy and current producers."""

    @pytest.mark.parametrize(
        ("command", "outer_removal", "rule", "deprecated_in", "remove_in"),
        [
            pytest.param("expiry", "4", "expired", None, "2", marks=_requires_packaging, id="inner-numeric-start"),
            pytest.param("chains", 4, "chain", "1", None, id="outer-numeric-deadline"),
        ],
    )
    def test_non_string_versions_become_null(
        self,
        tmp_path: Path,
        command: str,
        outer_removal: Union[str, int],
        rule: str,
        deprecated_in: Optional[str],
        remove_in: Optional[str],
    ) -> None:
        """Keep findings and valid version strings when a stacked decorator has a numeric version.

        A CI reader checks the expired inner rename and the outer chain against the same schema. An unquoted
        start or removal version must not invalidate the report or hide the other version on that layer.
        """
        # Only the inner schedule has reached its removal deadline.
        source = f"""\
from deprecate import TargetMode, deprecated

__version__ = "2"

@deprecated(TargetMode.ARGS_REMAP, args_mapping={{"middle": "new"}}, deprecated_in="1", remove_in={outer_removal!r})
@deprecated(TargetMode.ARGS_REMAP, args_mapping={{"old": "middle"}}, deprecated_in=3, remove_in="2")
def rename(old: int = 0, middle: int = 0, new: int = 0) -> int:
    return new
"""
        pkg = _write_pkg(root=tmp_path, name="stacked_versions", init_body=source)
        report_file = tmp_path / "report.json"
        args = ["pydeprecate", command, str(pkg), f"--report-json={report_file}"]
        try:
            with patch("sys.argv", args), pytest.raises(SystemExit) as exited:
                cli()
        finally:
            # Each case imports a fresh package under the same name.
            sys.modules.pop(pkg.name, None)
        assert exited.value.code == 1
        report = json.loads(report_file.read_text(encoding="utf-8"))
        schema = json.loads(_REPORT_SCHEMA_FILE.read_text(encoding="utf-8"))
        jsonschema.validate(instance=report, schema=schema)
        (finding,) = report["findings"]
        assert finding["id"] == f"{rule}:stacked_versions:rename"
        assert finding["deprecated_in"] == deprecated_in
        assert finding["remove_in"] == remove_in

    def test_version_with_class_hook_becomes_null_without_running_it(self) -> None:
        """Write the report although a version object of the audited package refuses ``__class__`` lookups.

        A package builds its versions from an ``int`` subclass whose ``__class__`` hook raises. The report checks the
        version's real type, so the hook never runs and the version is written as ``null``.
        """

        class _Version(int):
            @property  # type: ignore[misc]
            def __class__(self) -> type:  # type: ignore[override]
                raise RuntimeError("version class hook ran")

        versions: dict[str, Any] = {"deprecated_in": _Version(1), "remove_in": _Version(2)}
        finding = dataclasses.replace(_EXPIRED_FINDING, **versions)
        record = _report_finding(finding, level=_Level.ERROR, path=None, root=Path.cwd())

        assert (record["deprecated_in"], record["remove_in"]) == (None, None)

    def test_legacy_report_is_accepted(self) -> None:
        """A 0.15 report omits fields added later without changing its schema version.

        Consumers validating older audit results must still accept their original three-field layout and gap records.

        """
        schema = json.loads(_REPORT_SCHEMA_FILE.read_text(encoding="utf-8"))
        report = {
            "schema": 1,
            "table": None,
            "gaps": [{"kind": "packaging missing", "detail": "missing", "hint": "install"}],
        }
        jsonschema.validate(report, schema)

    @pytest.mark.parametrize(
        "added",
        [
            pytest.param({"gaps": [{"kind": "x", "detail": "x", "hint": "x", "path": 7}]}, id="invalid-gap-path"),
            pytest.param({"mode": "unknown"}, id="invalid-mode"),
            pytest.param({"exit_code": 2}, id="invalid-exit-code"),
        ],
    )
    def test_present_new_fields_are_validated(self, added: dict[str, object]) -> None:
        """Optional additions remain constrained when a producer includes them.

        A malformed later field must not become valid merely because legacy reports may omit it, and that includes the
        path of a gap record.

        """
        schema = json.loads(_REPORT_SCHEMA_FILE.read_text(encoding="utf-8"))
        report = {"schema": 1, "table": None, "gaps": [], **added}
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(report, schema)


class TestWriteReport:
    """Tests for the ``--report-json`` file written by ``_write_report``."""

    @pytest.mark.parametrize("kind", [pytest.param(kind, id=kind.name) for kind in _GapKind])
    def test_every_gap_kind_is_written_with_a_hint(self, tmp_path: Path, kind: _GapKind) -> None:
        """Each kind of gap is written to the report with its value, its detail and a non-empty hint.

        A CI action quotes the report's hint next to every gap it annotates. A gap kind added to the CLI without a
        hint would either crash the run after the gate finished or leave an annotation with no advice, so every kind
        the CLI can record must come out of the file with usable text.
        """
        report_file = tmp_path / "report.json"
        _write_report(str(report_file), _RunRecord(gaps=[_Gap(kind, "some detail")], table="| a |"))
        gaps = json.loads(report_file.read_text(encoding="utf-8"))["gaps"]
        assert [(gap["kind"], gap["detail"]) for gap in gaps] == [(kind.value, "some detail")]
        assert gaps[0]["hint"].strip()

    @patch("deprecate._cli.report._render_deprecation_table", side_effect=RuntimeError("boom"))
    def test_table_that_cannot_be_rendered_is_left_out(
        self, mock_render: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A table that fails to render is reported on stderr and left out, while the gaps are still written.

        A gate subcommand recorded its scan but not a table, so the report renders one at the end. A scanned package
        whose rendering raises must neither fail the run nor cost the report its gaps.
        """
        report_file = tmp_path / "report.json"
        record = _RunRecord(
            gaps=[_Gap(_GapKind.PACKAGING_MISSING, "no packaging")],
            scan=_ScanRecord(path="some_module", wrappers=[], version="1.0"),
        )
        _write_report(str(report_file), record)
        report = json.loads(report_file.read_text(encoding="utf-8"))
        assert report["table"] is None
        assert [gap["kind"] for gap in report["gaps"]] == [_GapKind.PACKAGING_MISSING.value]
        assert "Could not render the deprecation table for the JSON report: boom" in capsys.readouterr().err

    @patch("deprecate._cli.report._render_deprecation_table", side_effect=[RuntimeError("boom"), "| B |"])
    def test_unrendered_table_of_one_path_keeps_its_heading(
        self, mock_render: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Over several paths, a table that fails to render leaves a note under its heading; the other keeps its own.

        A ``check`` run over two packages builds the report table from both scans. When the first package's table
        raises, the second must not be written bare as if it were the only package: a job summary built from the
        report would show an unlabelled table and hide that one package is missing.
        """
        report_file = tmp_path / "report.json"
        record = _RunRecord(scans=[_ScanRecord("pkg_a", [], "1.0"), _ScanRecord("pkg_b", [], "1.0")])
        _write_report(str(report_file), record)
        report = json.loads(report_file.read_text(encoding="utf-8"))
        assert report["table"] == (
            "### pkg_a\n\n_The deprecation table could not be rendered: boom_\n\n### pkg_b\n\n| B |"
        )
        assert "Could not render the deprecation table for the JSON report: boom" in capsys.readouterr().err


def _record_of(command: str, *findings: _Finding) -> _RunRecord:
    """Build the run record of *command* holding *findings*, each from the scan path ``pkg``."""
    return _RunRecord(command=command, findings=list(findings), finding_paths=["pkg"] * len(findings))


def _located(function: str, source_file: str, rule: _Rule, check: _Check) -> _Finding:
    """Build a finding of *rule* for a wrapper named *function* defined at line 7 of *source_file*."""
    info = DeprecationWrapperInfo(module="pkg", function=function, source_file=source_file, source_line=7)
    return _make_finding(info, rule, check, f"{function} message")


class TestReportFindings:
    """The ``findings`` array of the report: levels per subcommand, order, de-duplication and locations."""

    def test_sorted_by_level_then_id(self, tmp_path: Path) -> None:
        """Errors come before warnings, and findings of one level are ordered by id.

        A consumer that diffs two reports, or shows the first few findings, needs the same order for the same run.

        """
        source = str(tmp_path / "pkg.py")
        record = _record_of(
            "check",
            _located("b_fn", source, _Rule.NO_EFFECT, _Check.CHECK),
            _located("z_fn", source, _Rule.INVALID_ARGS, _Check.CHECK),
            _located("a_fn", source, _Rule.INVALID_ARGS, _Check.CHECK),
        )
        report_file = tmp_path / "report.json"
        _write_report(str(report_file), record, 1)
        findings = json.loads(report_file.read_text(encoding="utf-8"))["findings"]
        assert [(finding["level"], finding["id"]) for finding in findings] == [
            ("error", "invalid-args:pkg:a_fn"),
            ("error", "invalid-args:pkg:z_fn"),
            ("warning", "no-effect:pkg:b_fn"),
        ]

    def test_chain_seen_twice_by_all_is_one_error(self, tmp_path: Path) -> None:
        """``all`` derives a chain in its ``check`` pass and its ``chains`` pass; the report holds it once, as an error.

        Two records for one problem would double every count a dashboard shows and make ids non-unique.

        """
        source = str(tmp_path / "pkg.py")
        chain = _located("old_fn", source, _Rule.CHAIN, _Check.CHAINS)
        report_file = tmp_path / "report.json"
        _write_report(str(report_file), _record_of("all", chain, chain), 1)
        findings = json.loads(report_file.read_text(encoding="utf-8"))["findings"]
        assert [(finding["id"], finding["level"]) for finding in findings] == [("chain:pkg:old_fn", "error")]

    def test_location_relative_under_working_directory(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A wrapper under the working directory is located by a POSIX path relative to it; others stay absolute.

        Code scanning and annotations resolve paths from the repository root, which is where CI runs the CLI.

        """
        inside = tmp_path / "src" / "pkg.py"
        outside = tmp_path.parent / "elsewhere.py"
        monkeypatch.chdir(tmp_path)
        record = _record_of(
            "check",
            _located("a_fn", str(inside), _Rule.INVALID_ARGS, _Check.CHECK),
            _located("b_fn", str(outside), _Rule.INVALID_ARGS, _Check.CHECK),
        )
        report_file = tmp_path / "report.json"
        _write_report(str(report_file), record, 1)
        findings = json.loads(report_file.read_text(encoding="utf-8"))["findings"]
        assert [finding["location"] for finding in findings] == [
            {"file": "src/pkg.py", "line": 7},
            {"file": outside.as_posix(), "line": 7},
        ]

    def test_finding_not_evaluated_by_the_subcommand_is_left_out(self, tmp_path: Path) -> None:
        """A finding the subcommand does not evaluate never reaches the report.

        ``status`` gates on nothing, so even a recorded finding has no level there and would misrepresent the run.

        """
        source = str(tmp_path / "pkg.py")
        record = _record_of("status", _located("a_fn", source, _Rule.EXPIRED, _Check.EXPIRY))
        report_file = tmp_path / "report.json"
        _write_report(str(report_file), record, 0)
        assert json.loads(report_file.read_text(encoding="utf-8"))["findings"] == []


# One wrapper list with two rows in each of the seven configuration sections of the console report.
_EVERY_SECTION = [
    DeprecationWrapperInfo(module="pkg.a", function="bad_one", invalid_args=["x", "y"]),
    DeprecationWrapperInfo(module="pkg.a", function="bad_two", invalid_args=["z"]),
    DeprecationWrapperInfo(
        module="pkg.b",
        function="notify_map",
        misconfigured_target=True,
        deprecated_info=DeprecationConfig(target=TargetMode.NOTIFY, args_mapping={"a": "b"}),
    ),
    DeprecationWrapperInfo(
        module="pkg.b",
        function="remap_empty",
        misconfigured_target=True,
        deprecated_info=DeprecationConfig(target=TargetMode.ARGS_REMAP),
    ),
    DeprecationWrapperInfo(module="pkg.c", function="Cls.prop", inner_order_property=True),
    DeprecationWrapperInfo(module="pkg.c", function="Cls.other", inner_order_property=True),
    DeprecationWrapperInfo(module="pkg.d", function="same", identity_args_mapping=["a"]),
    DeprecationWrapperInfo(module="pkg.d", function="same2", identity_args_mapping=["b", "c"]),
    DeprecationWrapperInfo(
        module="pkg.e", function="noop", no_effect=True, empty_args_mapping=True, self_reference=True
    ),
    DeprecationWrapperInfo(module="pkg.e", function="noop2", no_effect=True, all_identity=True),
    DeprecationWrapperInfo(module="pkg.f", function="chain_t", chain_type=ChainType.TARGET),
    DeprecationWrapperInfo(module="pkg.f", function="chain_s", chain_type=ChainType.STACKED),
    DeprecationWrapperInfo(module="pkg.g", function="Pos", args_mapping_positional_only=["p"]),
    DeprecationWrapperInfo(module="pkg.g", function="Pos2", args_mapping_positional_only=["q", "r"]),
]
# Two wrappers past their removal at version 2.0.
_TWO_EXPIRED = [
    DeprecationWrapperInfo(
        module="pkg", function="gone", deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="1.5")
    ),
    DeprecationWrapperInfo(
        module="pkg", function="gone2", deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="1.8")
    ),
]
# Two warn-only wrappers that name no replacement, tripping ``message-required``.
_TWO_SILENT = [
    DeprecationWrapperInfo(
        module="pkg", function="quiet", deprecated_info=DeprecationConfig(deprecated_in="1.0", target=TargetMode.NOTIFY)
    ),
    DeprecationWrapperInfo(
        module="pkg",
        function="quiet2",
        deprecated_info=DeprecationConfig(deprecated_in="1.0", target=TargetMode.NOTIFY),
    ),
]
_GOLDEN_CHECK = (
    "\n"
    "[ERROR] Found functions with invalid argument mappings:\n"
    "\t- pkg.a.bad_one: x, y\n"
    "\t- pkg.a.bad_two: z\n"
    "\n"
    "[ERROR] Found deprecated wrappers with a misconfigured target:\n"
    "\t- pkg.b.notify_map: `TargetMode.NOTIFY` with `args_mapping`\n"
    "\t- pkg.b.remap_empty: `TargetMode.ARGS_REMAP` with an empty `args_mapping`\n"
    "\n"
    "[ERROR] Found inner-order @property @deprecated wrappers (setter/deleter unprotected):\n"
    "\t- pkg.c.Cls.prop: use @deprecated(...) above @property\n"
    "\t- pkg.c.Cls.other: use @deprecated(...) above @property\n"
    "\n"
    "[WARNING] Found functions with identity argument mappings (arg -> arg):\n"
    "\t- pkg.d.same: a\n"
    "\t- pkg.d.same2: b, c\n"
    "\n"
    "[WARNING] Found deprecated wrappers with NO EFFECT (zero impact):\n"
    "\t- pkg.e.noop: Empty mapping, Self reference\n"
    "\t- pkg.e.noop2: All identity mappings\n"
    "\n"
    "[WARNING] Found deprecated wrappers forming deprecation chains:\n"
    "\t- pkg.f.chain_t: target\n"
    "\t- pkg.f.chain_s: stacked\n"
    "\n"
    "[WARNING] Found args_mapping entries targeting POSITIONAL_ONLY constructor parameters"
    " (proxy falls back to setattr for these entries):\n"
    "\t- pkg.g.Pos: p\n"
    "\t- pkg.g.Pos2: q, r\n"
    "\n"
    "Issues were found in deprecated wrappers.\n"
)
_GOLDEN_CHAINS = (
    "\n"
    "[ERROR] Found deprecated wrappers forming deprecation chains:\n"
    "\t- pkg.f.chain_t: target\n"
    "\t- pkg.f.chain_s: stacked\n"
    "\n"
    "2 deprecation chain(s) found.\n"
)
_GOLDEN_EXPIRY = (
    "\n"
    "[ERROR] Found expired deprecated wrappers:\n"
    "\t- Callable `pkg.gone` was scheduled for removal in version 1.5 but still exists in version"
    " 2.0. Please delete this deprecated code.\n"
    "\t- Callable `pkg.gone2` was scheduled for removal in version 1.8 but still exists in version"
    " 2.0. Please delete this deprecated code.\n"
    "\n"
    "2 expired wrapper(s) found.\n"
)
_GOLDEN_POLICY = (
    "Policy: min-grace=None (flag)  message-required=True (built-in)\n"
    "\n"
    "[ERROR] Found deprecation policy violations:\n"
    "\t- [message-required] Callable `pkg.quiet` warns without naming a replacement; configure a"
    " `target`, an `args_mapping`/`attrs_mapping`, or a custom `message_template` so callers learn"
    " what to migrate to.\n"
    "\t- [message-required] Callable `pkg.quiet2` warns without naming a replacement; configure a"
    " `target`, an `args_mapping`/`attrs_mapping`, or a custom `message_template` so callers learn"
    " what to migrate to.\n"
    "\n"
    "2 policy violation(s) found.\n"
)
# ``all`` prints every check in turn; the policy section is advisory there, with a trailer pointing at ``policy``.
_GOLDEN_POLICY_ADVISORY = (
    "\n"
    "All deprecated wrappers look correct!\n"
    "No expired deprecated wrappers found.\n"
    "Policy: min-grace=0.3 (built-in)  message-required=True (built-in)\n"
    "\n"
    "[WARNING] Found deprecation policy violations:\n"
    "\t- [message-required] Callable `pkg.quiet` warns without naming a replacement; configure a"
    " `target`, an `args_mapping`/`attrs_mapping`, or a custom `message_template` so callers learn"
    " what to migrate to.\n"
    "\t- [message-required] Callable `pkg.quiet2` warns without naming a replacement; configure a"
    " `target`, an `args_mapping`/`attrs_mapping`, or a custom `message_template` so callers learn"
    " what to migrate to.\n"
    "\n"
    "2 policy violation(s) found.\n"
    "(advisory here — run `pydeprecate policy` to gate on it)\n"
    "No deprecation chains found.\n"
)


def _render_check() -> int:
    """Run ``check`` on a scan of :data:`_EVERY_SECTION` and return its exit code."""
    with _scanned(_EVERY_SECTION):
        return cmd_check(path="some_module")


def _render_chains() -> int:
    """Run ``chains`` on a scan of :data:`_EVERY_SECTION` and return its exit code."""
    with _scanned(_EVERY_SECTION):
        return cmd_chains(path="some_module")


def _render_expiry() -> int:
    """Run ``expiry`` on a scan of :data:`_TWO_EXPIRED` at version 2.0 and return its exit code."""
    with _scanned(_TWO_EXPIRED, "2.0"):
        return cmd_expiry(path="some_module", version="2.0")


def _render_policy() -> int:
    """Run ``policy`` with only ``message-required`` on a scan of :data:`_TWO_SILENT` and return its exit code."""
    with _scanned(_TWO_SILENT):
        return cmd_policy(path="some_module", min_grace=None)


def _render_policy_advisory() -> int:
    """Run ``all`` on a scan of :data:`_TWO_SILENT` at version 2.0, its table left out, and return its exit code."""
    with _scanned(_TWO_SILENT, "2.0"), patch("deprecate._cli.commands._status_table", return_value=""):
        return cmd_all(path="some_module", version="2.0")


class TestConsoleGolden:
    """The full console text of each check section, pinned byte for byte: order, headers, rows and count lines."""

    @pytest.mark.parametrize(
        ("render", "exit_code", "expected"),
        [
            pytest.param(_render_check, 1, _GOLDEN_CHECK, id="check"),
            pytest.param(_render_chains, 1, _GOLDEN_CHAINS, id="chains"),
            pytest.param(_render_expiry, 1, _GOLDEN_EXPIRY, id="expiry"),
            pytest.param(_render_policy, 1, _GOLDEN_POLICY, id="policy"),
            pytest.param(_render_policy_advisory, 0, _GOLDEN_POLICY_ADVISORY, id="policy-advisory"),
        ],
    )
    def test_stdout_is_unchanged(
        self, render: Callable[[], int], exit_code: int, expected: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Every section prints exactly the pinned text, so a refactor of the rendering cannot drift silently.

        CI logs and scripts read these sections; their order, headers and row format are a user-visible contract that
        the existing tests only checked by substring.

        """
        assert render() == exit_code
        assert capsys.readouterr().out == expected
