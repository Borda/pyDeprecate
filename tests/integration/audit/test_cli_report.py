"""Integration tests for the files a CLI run writes: ``--report-json``, ``--report-sarif`` and ``--baseline``."""

import json
from pathlib import Path

import jsonschema
import pytest

from tests._helpers import _requires_packaging
from tests.integration.audit._helpers import (
    _MYPKG_INIT,
    _MYPKG_INIT_INVALID,
    _MYPKG_INIT_MULTI_DIGIT_MINOR,
    _REPORT_SCHEMA_FILE,
    _cli_env,
    _make_pkg,
    _run_cli,
)

# Package with two wrappers past their removal at 2.0, both defined in its `__init__`.
_MYPKG_INIT_TWO_EXPIRED = """\
from deprecate import deprecated


def new_fn(x: int) -> int:
    return x


@deprecated(target=new_fn, deprecated_in="1.0", remove_in="1.5")
def old_fn(x: int) -> int:
    pass


@deprecated(target=new_fn, deprecated_in="1.0", remove_in="1.8")
def mid_fn(x: int) -> int:
    pass
"""


@pytest.mark.subprocess
@_requires_packaging
class TestCliReportFindings:
    """Per-finding records and the gate outcome the ``--report-json`` file gained in 0.16, and its shipped schema."""

    @pytest.mark.parametrize(
        ("static_flags", "alias_source"),
        [
            pytest.param((), r'"weight\udcff"', id="surrogate-import"),
            pytest.param(("--static",), r'"weight\udcff"', id="surrogate-static"),
            pytest.param((), 'LegacyName("weight")', id="string-subclass-import"),
        ],
    )
    def test_expiry_report_keeps_overdue_sibling(
        self, static_flags: tuple[str, ...], alias_source: str, tmp_path: Path
    ) -> None:
        """A field alias must not drop an unrelated expiry failure or its requested JSON report.

        A package can grant an alias read from the filesystem or use a string subtype with a custom encoder. A CI
        worker redirecting its console through a legacy encoding must still receive the expired wrapper and the gap.
        """
        field = f"""\
from dataclasses import dataclass
from deprecate import deprecated_fields

class LegacyName(str):
    def encode(self, encoding="utf-8", errors="strict"):
        raise ValueError("use the application encoder")

@deprecated_fields({{{alias_source}: "mass"}}, deprecated_in="1.0", remove_in="next")
@dataclass
class Parcel:
    mass: float = 0.0
"""
        pkg = _make_pkg(tmp_path, content=field + _MYPKG_INIT_TWO_EXPIRED)
        report = tmp_path / "report.json"
        result = _run_cli(
            "expiry",
            str(pkg),
            "--version=3.0",
            f"--report-json={report}",
            *static_flags,
            env=_cli_env(PYTHONIOENCODING="ascii"),
            cwd=tmp_path,
        )
        assert result.returncode == 1, result.stderr
        data = json.loads(report.read_text(encoding="utf-8"))
        assert {finding["id"] for finding in data["findings"]} == {"expired:mypkg:mid_fn", "expired:mypkg:old_fn"}
        assert any("Parcel.__init__" in gap["detail"] for gap in data["gaps"])
        # the report keeps the alias itself, not a replacement character or its escaped spelling
        assert any("Parcel.weight\udcff" in gap["detail"] for gap in data["gaps"]) is ("udcff" in alias_source)
        assert "version not PEP 440" not in result.stderr

    def test_expired_findings_are_recorded_with_stable_ids(self, tmp_path: Path) -> None:
        """Each expired wrapper is one finding whose id, message and location match what the console printed.

        A CI tool turns the report into annotations and a baseline. It needs one record per finding with an id that
        survives message rewording, the exact console text, and the file and line of the wrapper.

        """
        pkg = _make_pkg(tmp_path, content=_MYPKG_INIT_TWO_EXPIRED)
        report = tmp_path / "report.json"
        result = _run_cli("expiry", str(pkg), "--version=2.0", f"--report-json={report}", cwd=tmp_path)
        data = json.loads(report.read_text(encoding="utf-8"))
        findings = data["findings"]
        assert result.returncode == 1, result.stderr
        assert [finding["id"] for finding in findings] == ["expired:mypkg:mid_fn", "expired:mypkg:old_fn"]
        assert all(f"\t- {finding['message']}" in result.stdout for finding in findings)
        assert {finding["location"]["file"] for finding in findings} == {"mypkg/__init__.py"}
        assert {finding["level"] for finding in findings} == {"error"}
        assert data["gate"] == {"failed": True, "reasons": ["findings"]}
        assert data["exit_code"] == 1
        assert data["summary"]["errors"] == 2

    @pytest.mark.parametrize(
        ("subcommand", "args", "exit_code"),
        [
            pytest.param("check", (), 0, id="check"),
            pytest.param("expiry", ("--version=2.0",), 1, id="expiry"),
            pytest.param("policy", (), 0, id="policy"),
            pytest.param("chains", (), 0, id="chains"),
            pytest.param("all", ("--version=2.0",), 1, id="all"),
            pytest.param("status", ("--version=2.0",), 0, id="status"),
        ],
    )
    def test_report_validates_against_shipped_schema(
        self, tmp_path: Path, subcommand: str, args: tuple[str, ...], exit_code: int
    ) -> None:
        """Every subcommand writes a report the shipped JSON Schema accepts, naming the command, path and version.

        Consumers validate the file against ``docs/schemas/report-1.schema.json`` before trusting it; a writer that
        drifted from the documented layout would be rejected by every such consumer.

        """
        pkg = _make_pkg(tmp_path, content=_MYPKG_INIT_TWO_EXPIRED)
        report = tmp_path / "report.json"
        result = _run_cli(subcommand, str(pkg), *args, f"--report-json={report}", cwd=tmp_path)
        data = json.loads(report.read_text(encoding="utf-8"))
        jsonschema.validate(data, json.loads(_REPORT_SCHEMA_FILE.read_text(encoding="utf-8")))
        assert result.returncode == exit_code, result.stderr
        assert (data["command"], data["paths"], data["exit_code"]) == (subcommand, [str(pkg)], exit_code)
        assert data["versions"][0]["package"] == "mypkg"

    def test_baseline_round_trip(self, tmp_path: Path) -> None:
        """A report taken as baseline passes the next run, and a newly expired wrapper still fails it.

        A team adopts the gate on a codebase with a backlog: run 1 records it, run 2 passes against that baseline and
        lists the accepted findings as suppressed, run 3 fails only on the wrapper added since.

        """
        pkg = _make_pkg(tmp_path, content=_MYPKG_INIT_TWO_EXPIRED)
        baseline = tmp_path / "baseline.json"
        report = tmp_path / "report.json"
        first = _run_cli("expiry", str(pkg), "--version=2.0", f"--report-json={baseline}", cwd=tmp_path)
        second = _run_cli(
            "expiry", str(pkg), "--version=2.0", f"--baseline={baseline}", f"--report-json={report}", cwd=tmp_path
        )
        accepted = json.loads(report.read_text(encoding="utf-8"))
        (pkg / "__init__.py").write_text(
            _MYPKG_INIT_TWO_EXPIRED
            + '\n\n@deprecated(target=new_fn, deprecated_in="1.0", remove_in="1.9")\ndef new_old_fn(x: int) -> int:\n'
            "    pass\n"
        )
        third = _run_cli("expiry", str(pkg), "--version=2.0", f"--baseline={baseline}", cwd=tmp_path)
        assert (first.returncode, second.returncode, third.returncode) == (1, 0, 1)
        assert [item["suppressed_by"]["kind"] for item in accepted["suppressed"]] == ["baseline", "baseline"]
        assert accepted["summary"]["suppressed"] == 2
        assert "mypkg.new_old_fn" in third.stdout
        assert "mypkg.old_fn" not in third.stdout

    def test_ignored_finding_is_not_carried_into_baseline(self, tmp_path: Path) -> None:
        """A report taken as baseline keeps no finding an ignore entry suppressed in the run that wrote it.

        A team ignores one overdue wrapper for a sprint and records the rest as its baseline. Once the ignore entry is
        deleted, the wrapper must fail the gate again instead of staying accepted forever through the baseline.

        """
        pkg = _make_pkg(tmp_path, content=_MYPKG_INIT_TWO_EXPIRED)
        baseline = tmp_path / "baseline.json"
        _run_cli(
            "expiry",
            str(pkg),
            "--version=2.0",
            "--ignore=expired:mypkg:old_fn",
            f"--report-json={baseline}",
            cwd=tmp_path,
        )
        result = _run_cli("expiry", str(pkg), "--version=2.0", f"--baseline={baseline}", cwd=tmp_path)
        assert result.returncode == 1, result.stderr
        assert "mypkg.old_fn" in result.stdout
        assert "mypkg.mid_fn" not in result.stdout

    def test_report_sarif_lists_active_findings(self, tmp_path: Path) -> None:
        """``--report-sarif`` writes one SARIF result per active finding, located relative to the working directory.

        CI uploads the file to code scanning, which needs a ``%SRCROOT%``-relative location to show each alert.

        """
        pkg = _make_pkg(tmp_path, content=_MYPKG_INIT_TWO_EXPIRED)
        sarif = tmp_path / "out.sarif"
        result = _run_cli("expiry", str(pkg), "--version=2.0", f"--report-sarif={sarif}", cwd=tmp_path)
        run = json.loads(sarif.read_text(encoding="utf-8"))["runs"][0]
        assert result.returncode == 1, result.stderr
        assert [res["partialFingerprints"]["pydeprecateFindingId/v1"] for res in run["results"]] == [
            "expired:mypkg:mid_fn",
            "expired:mypkg:old_fn",
        ]
        assert {res["locations"][0]["physicalLocation"]["artifactLocation"]["uri"] for res in run["results"]} == {
            "mypkg/__init__.py"
        }

    @pytest.mark.parametrize(
        ("content", "args", "exit_code"),
        [
            pytest.param(_MYPKG_INIT, ("status",), 2, id="status-has-no-sarif"),
            pytest.param(_MYPKG_INIT, ("expiry", "--verison=2.0"), 2, id="usage-error"),
            pytest.param("raise RuntimeError('broken on import')\n", ("check",), 3, id="crash"),
        ],
    )
    def test_report_sarif_not_written_without_audit(
        self, tmp_path: Path, content: str, args: tuple[str, ...], exit_code: int
    ) -> None:
        """A usage error or a failed import writes no SARIF file, and ``status`` refuses the option as unknown.

        Code scanning must never receive a file from a run that audited nothing: an empty SARIF upload would close
        every open alert as if fixed.

        """
        pkg = _make_pkg(tmp_path, content=content)
        sarif = tmp_path / "out.sarif"
        result = _run_cli(args[0], str(pkg), *args[1:], f"--report-sarif={sarif}", cwd=tmp_path)
        assert result.returncode == exit_code, result.stdout + result.stderr
        assert not sarif.exists()

    def test_unwritable_report_sarif_keeps_exit_code(self, tmp_path: Path) -> None:
        """A SARIF path that cannot be written prints an advisory and keeps the gate's own exit code.

        The SARIF file is a by-product for code scanning; its failure must not turn a passing gate red.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli("check", str(pkg), f"--report-sarif={tmp_path}", cwd=tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Could not write the SARIF report" in result.stderr

    def test_report_sarif_of_two_paths_names_each_path(self, tmp_path: Path) -> None:
        """``expiry pkg_a pkg_b`` lists both paths in ``run.properties.paths`` and gives the result its own path.

        A monorepo uploads one SARIF file for every package it audits; each alert must say which package it came from.

        """
        pkg_a = _make_pkg(tmp_path, name="pkg_a")
        pkg_b = _make_pkg(tmp_path, name="pkg_b", content=_MYPKG_INIT_MULTI_DIGIT_MINOR)
        sarif = tmp_path / "out.sarif"
        result = _run_cli("expiry", str(pkg_a), str(pkg_b), "--version=2.0", f"--report-sarif={sarif}", cwd=tmp_path)
        run = json.loads(sarif.read_text(encoding="utf-8"))["runs"][0]
        assert result.returncode == 1, result.stdout + result.stderr
        assert run["properties"]["paths"] == [str(pkg_a), str(pkg_b)]
        assert [(res["ruleId"], res["properties"]["path"]) for res in run["results"]] == [("expired", str(pkg_b))]

    def test_strict_gap_is_the_gate_reason(self, tmp_path: Path) -> None:
        """A strict run that fails only on a gap records ``gaps`` as the reason, and the gap carries its path.

        CI tooling tells a failing audit from an incomplete one by ``gate.reasons``, without a separate exit code.

        """
        pkg = _make_pkg(tmp_path)
        (pkg / "broken.py").write_text("raise RuntimeError('boom')\n")
        report = tmp_path / "report.json"
        result = _run_cli("check", str(pkg), "--strict", f"--report-json={report}", cwd=tmp_path)
        data = json.loads(report.read_text(encoding="utf-8"))
        assert result.returncode == 1, result.stderr
        assert data["gate"] == {"failed": True, "reasons": ["gaps"]}
        assert data["options"]["strict"] is True
        assert [gap["path"] for gap in data["gaps"]] == [str(pkg)]


@pytest.mark.subprocess
class TestCliReportJson:
    """``--report-json PATH`` writes one machine-readable record of the run: the status table and every gap."""

    def test_report_does_not_reimport_an_earlier_unversioned_package(self, tmp_path: Path) -> None:
        """Rendering a report uses the completed scans without importing their packages again.

        A package parsing its own arguments imports during its scan, when CLI arguments are hidden. A later scan
        releases that package from the module cache; report generation must not import it with CLI arguments visible.
        """
        first_root = tmp_path / "first"
        second_root = tmp_path / "second"
        first_root.mkdir()
        second_root.mkdir()
        first = _make_pkg(
            first_root, name="report_first", content="import argparse\nargparse.ArgumentParser().parse_args()\n"
        )
        second = _make_pkg(second_root, name="report_second", content="")
        report = tmp_path / "report.json"
        result = _run_cli("check", str(first), str(second), f"--report-json={report}", cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert json.loads(report.read_text(encoding="utf-8"))["paths"] == [str(first), str(second)]

    def test_static_baseline_counts_only_rules_that_ran(self, tmp_path: Path) -> None:
        """An unresolved removal version must not hide a stale guidance-rule baseline entry.

        Static policy can evaluate migration guidance even when a computed removal version prevents its grace check.
        The baseline entry for the evaluated guidance rule is stale; the grace entry remains unevaluated.
        """
        pkg = _make_pkg(
            tmp_path,
            name="static_baseline",
            content=(
                "from deprecate import deprecated\nMAJOR = 2\ndef new(): pass\n"
                '@deprecated(target=new, deprecated_in="1.0", remove_in=f"{MAJOR}.0")\ndef old(): pass\n'
            ),
        )
        baseline = tmp_path / "baseline.json"
        baseline.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "findings": [
                        {"id": "message-required:static_baseline:old"},
                        {"id": "min-grace:static_baseline:old"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        report = tmp_path / "report.json"
        result = _run_cli(
            "policy", str(pkg), "--static", f"--baseline={baseline}", f"--report-json={report}", cwd=tmp_path
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(report.read_text(encoding="utf-8"))["summary"]["baseline_unmatched"] == 1

    @pytest.mark.parametrize(
        ("subcommand", "args", "exit_code"),
        [
            pytest.param("check", (), 0, id="check"),
            pytest.param("expiry", ("--version=1.0",), 0, id="expiry"),
            pytest.param("policy", (), 0, id="policy"),
            pytest.param("chains", (), 0, id="chains"),
            pytest.param("all", ("--version=1.0",), 0, id="all"),
            pytest.param("status", ("--version=1.0",), 0, id="status"),
        ],
    )
    def test_every_subcommand_writes_table_of_its_own_scan(
        self, tmp_path: Path, subcommand: str, args: tuple[str, ...], exit_code: int
    ) -> None:
        """Each subcommand writes a report whose table lists the wrapper its own scan found.

        A CI wrapper publishing a job summary after a single gate used to re-scan with ``status`` and guess the gate's
        scope from its argv. The report must come from the very scan that gated, so every subcommand carries it.

        """
        pkg = _make_pkg(tmp_path)
        report = tmp_path / "report.json"
        result = _run_cli(subcommand, str(pkg), *args, f"--report-json={report}", cwd=tmp_path)
        data = json.loads(report.read_text(encoding="utf-8"))
        assert result.returncode == exit_code, result.stderr
        assert data["schema"] == 1
        assert "old_fn" in data["table"]

    def test_failing_gate_still_writes_report(self, tmp_path: Path) -> None:
        """A gate that finds a hard error (exit 1) still writes its report, with the table of the failing scan.

        Findings are exactly when a job summary matters most; a report written only on success would hide the table
        of the failing run.

        """
        pkg = _make_pkg(tmp_path, content=_MYPKG_INIT_INVALID)
        report = tmp_path / "report.json"
        result = _run_cli("check", str(pkg), "--report-json", str(report), cwd=tmp_path)
        assert result.returncode == 1
        assert "old_fn" in json.loads(report.read_text(encoding="utf-8"))["table"]

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            # A version that is not PEP 440 stops the run before scanning; any report would describe nothing.
            pytest.param(
                ("expiry", "--version=not-a-version"), "Invalid `--version` 'not-a-version'", id="bad_version"
            ),
            # The two flags cancel each other out, so the run refuses to start rather than pick one silently.
            pytest.param(("check", "--strict", "--exit-zero"), "contradict each other", id="strict_with_exit_zero"),
            # A Fire-era list literal reaches argparse as one string holding commas; split on them it would read as two
            # malformed entries and let the author believe the findings are accepted.
            pytest.param(
                ("check", '--ignore=["expired:mypkg:old_fn", "mypkg:mid_fn"]'),
                'Invalid `--ignore` value `["expired:mypkg:old_fn", "mypkg:mid_fn"]`; pass comma-separated entries',
                id="ignore_list_literal",
            ),
        ],
    )
    def test_usage_error_writes_no_report(self, tmp_path: Path, args: tuple[str, ...], message: str) -> None:
        """A usage error (exit 2) scans nothing and writes no report, so a consumer never publishes an unrun scan.

        Each case is a command line a CI author can write by mistake.

        """
        pkg = _make_pkg(tmp_path)
        report = tmp_path / "report.json"
        result = _run_cli(args[0], str(pkg), *args[1:], f"--report-json={report}", cwd=tmp_path)
        assert result.returncode == 2, result.stdout + result.stderr
        assert message in result.stderr
        assert "Scanning:" not in result.stdout
        assert not report.exists()

    def test_records_gaps_with_kind_and_hint(self, tmp_path: Path) -> None:
        """A plain directory with nested files records a ``nested files not audited`` gap with a hint.

        The human stderr line stays as before; the report adds the same gap as data, so CI tooling no longer has to
        match stderr text to learn that part of the project was never audited.

        """
        plain = tmp_path / "plain"
        (plain / "sub").mkdir(parents=True)
        (plain / "mod.py").write_text("x = 1\n")
        (plain / "sub" / "nested.py").write_text("y = 2\n")
        report = tmp_path / "report.json"
        result = _run_cli("check", str(plain), f"--report-json={report}", cwd=tmp_path)
        gaps = json.loads(report.read_text(encoding="utf-8"))["gaps"]
        assert [gap["kind"] for gap in gaps] == ["nested files not audited"]
        assert gaps[0]["hint"]
        assert "pydeprecate gap: nested files not audited: " in result.stderr

    def test_records_unparsable_remove_in_gap(self, tmp_path: Path) -> None:
        """A wrapper whose ``remove_in`` is not PEP 440 is recorded as a ``remove_in not PEP 440`` gap, exit 0.

        The audit layer skips such a wrapper with a warning only, and a package can silence that warning (here
        ``PYTHONWARNINGS=ignore`` stands in for its own filters). The gap must still reach stderr and the report, so
        CI tooling can tell that one removal deadline was never checked.

        """
        content = _MYPKG_INIT.replace('remove_in="9.0"', 'remove_in="next-release"')
        pkg = _make_pkg(tmp_path, content=content)
        report = tmp_path / "report.json"
        result = _run_cli(
            "expiry",
            str(pkg),
            "--version=1.0",
            f"--report-json={report}",
            env=_cli_env(PYTHONWARNINGS="ignore"),
            cwd=tmp_path,
        )
        gaps = json.loads(report.read_text(encoding="utf-8"))["gaps"]
        assert result.returncode == 0
        assert [gap["kind"] for gap in gaps] == ["remove_in not PEP 440"]
        assert "old_fn" in gaps[0]["detail"]
        assert gaps[0]["hint"]
        assert "pydeprecate gap: remove_in not PEP 440: " in result.stderr

    def test_records_skipped_submodule_gap(self, tmp_path: Path) -> None:
        """A submodule that fails to import is recorded as a ``module not audited`` gap naming the module.

        The scan records each skipped submodule as a gap right after it, so the report, written once the subcommand
        returns, holds the most common gap of all.

        """
        pkg = _make_pkg(tmp_path)
        (pkg / "broken.py").write_text("raise RuntimeError('boom')\n")
        report = tmp_path / "report.json"
        result = _run_cli("check", str(pkg), f"--report-json={report}", cwd=tmp_path)
        gaps = json.loads(report.read_text(encoding="utf-8"))["gaps"]
        assert result.returncode == 0, result.stdout + result.stderr
        assert [gap["kind"] for gap in gaps] == ["module not audited"]
        assert gaps[0]["detail"].startswith("mypkg.broken: ")

    def test_strict_gap_fails_the_run_and_its_report(self, tmp_path: Path) -> None:
        """With ``--strict`` a skipped submodule exits 1, and the report is written with that gap.

        A CI gate pinned to ``--strict`` runs in an environment missing one submodule's dependency. The process must
        fail, say why on stderr, and still leave the report behind (exit 1 writes it), so the job can show the gap.

        """
        pkg = _make_pkg(tmp_path)
        (pkg / "broken.py").write_text("raise RuntimeError('boom')\n")
        report = tmp_path / "report.json"
        result = _run_cli("check", str(pkg), "--strict", f"--report-json={report}", cwd=tmp_path)
        gaps = json.loads(report.read_text(encoding="utf-8"))["gaps"]
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Strict mode: 1 gap(s) fail this run." in result.stderr
        assert [gap["kind"] for gap in gaps] == ["module not audited"]

    def test_exit_zero_overrides_strict_from_pyproject(self, tmp_path: Path) -> None:
        """``--exit-zero`` against ``strict = true`` in ``pyproject.toml`` passes and records the run as not strict.

        The GitHub Action runner appends ``--exit-zero`` to an advisory step and nothing else, in a project whose
        ``pyproject.toml`` already declares ``strict = true`` for its local gate. The step must exit 0, say once that
        the file's strict mode was disabled, still print the gap, and write a report whose ``options`` show what ran.

        """
        pkg = _make_pkg(tmp_path)
        (pkg / "broken.py").write_text("raise RuntimeError('boom')\n")
        (tmp_path / "pyproject.toml").write_text("[tool.pydeprecate]\nstrict = true\n")
        report = tmp_path / "report.json"
        result = _run_cli("check", str(pkg), "--exit-zero", f"--report-json={report}", cwd=tmp_path)
        options = json.loads(report.read_text(encoding="utf-8"))["options"]
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stderr.count("is disabled by `--exit-zero` for this run.") == 1
        assert "pydeprecate gap: module not audited: mypkg.broken" in result.stderr
        assert (options["strict"], options["exit_zero"]) == (False, True)

    def test_clean_scan_records_no_gap(self, tmp_path: Path) -> None:
        """A fully audited package records an empty gap list, so consumers can tell "no gaps" from "unknown".

        A maintainer scans a package whose every module imports cleanly and publishes the report as a job summary.
        The ``gaps`` key must be present and empty rather than absent, otherwise the summary cannot distinguish a
        complete audit from a report format that never recorded gaps at all.

        """
        pkg = _make_pkg(tmp_path)
        report = tmp_path / "report.json"
        _run_cli("status", str(pkg), "--version=1.0", f"--report-json={report}", cwd=tmp_path)
        assert json.loads(report.read_text(encoding="utf-8"))["gaps"] == []

    def test_unwritable_report_keeps_exit_code(self, tmp_path: Path) -> None:
        """A report path that cannot be written prints an advisory and keeps the gate's own exit code.

        The report is a by-product for CI tooling; letting its failure turn a passing gate red (as ``status --output``
        does for a report the user asked to see) would make the gate result depend on the summary.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli("check", str(pkg), f"--report-json={tmp_path}", cwd=tmp_path)
        assert result.returncode == 0
        assert "Could not write the JSON report" in result.stderr

    @pytest.mark.parametrize(
        "following",
        [
            pytest.param((), id="nothing-follows"),
            pytest.param(("--exit-zero",), id="flag-follows"),
            pytest.param(("--",), id="separator-follows"),
        ],
    )
    def test_missing_value_exits_two(self, tmp_path: Path, following: tuple[str, ...]) -> None:
        """A ``--report-json`` without a path is a usage error, not a silently skipped report.

        The path is missing when the option ends the command line, and also when the next argument is another option
        or the ``--`` separator: taking it as the path would swallow ``--exit-zero`` (turning an advisory run into a
        failing gate) and write the report to a file named like a flag.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli("check", str(pkg), "--report-json", *following, cwd=tmp_path)
        assert result.returncode == 2
        assert "argument --report-json: expected one argument" in result.stderr

    def test_dash_leading_path_needs_equals_form(self, tmp_path: Path) -> None:
        """``--report-json=-name`` still names a report file that starts with a dash.

        A bare ``--report-json`` never takes a dash-leading next argument as its value, so a path like ``-report.json``
        is written with ``=``; the report lands in that file under the working directory.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli("check", str(pkg), "--report-json=-report.json", cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "old_fn" in json.loads((tmp_path / "-report.json").read_text(encoding="utf-8"))["table"]

    def test_nested_run_writes_no_report(self, tmp_path: Path) -> None:
        """A CLI run started from inside the audited package's import never scans or writes the outer run's report.

        The package's ``__init__`` calls the CLI entry point. A report from that nested run would pass for the outer
        scan's, so the nested run must not see the outer arguments (it gets none and only prints help) and only the
        outermost run may write the report — the one of its own scan, after the import returned.

        """
        pkg = tmp_path / "reentrantpkg"
        pkg.mkdir()
        marker = tmp_path / "import-started.marker"
        (pkg / "__init__.py").write_text(
            f"from pathlib import Path\nfrom deprecate._cli import cli\nPath({str(marker)!r}).write_text('x')\ncli()\n"
        )
        report = tmp_path / "report.json"
        result = _run_cli("check", str(pkg), f"--report-json={report}", cwd=tmp_path)
        assert marker.exists(), "the package import never reached the nested cli() call"
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.count("Scanning:") == 1
        assert json.loads(report.read_text(encoding="utf-8"))["gaps"] == []
