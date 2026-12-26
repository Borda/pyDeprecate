"""Unit tests for :mod:`deprecate._cli.commands`: the subcommands (all external calls fully mocked)."""

import inspect
import json
import sys
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional
from unittest.mock import MagicMock, patch

import pytest

from deprecate._cli.commands import (
    cmd_all,
    cmd_chains,
    cmd_check,
    cmd_expiry,
    cmd_policy,
    cmd_status,
)
from deprecate._cli.config import _FROM_PYPROJECT, _ConfigFlag
from deprecate._cli.report import _REPORT_SCHEMA, _build_report, _record_run
from deprecate._cli.scan import _ScanError
from deprecate._gaps import _GapKind
from deprecate._types import DeprecationConfig, TargetMode
from deprecate.audit import ChainType, DeprecationWrapperInfo, validate_deprecation_policy
from tests._helpers import _requires_packaging, _write_pkg
from tests.unittests.cli._helpers import (
    _ALL_TABLE,
    _BROKEN_SUBMODULE,
    _EXPIRED_FINDING,
    _POLICY_VIOLATION,
    _REMOVED_IN_TWO,
    _UNSETTLED_PKG,
    _forget_scanned_tmp_packages,  # noqa: F401
    _project,
    _scanned,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_TARGET_CHAIN = DeprecationWrapperInfo(module="mod", function="fn", chain_type=ChainType.TARGET)


_STACKED_CHAIN = DeprecationWrapperInfo(module="mod", function="fn2", chain_type=ChainType.STACKED)


_INVALID_ARGS = DeprecationWrapperInfo(module="mod", function="fn", invalid_args=["bad"])


# Scheduled for removal in 2.0, so overdue from that version on.
_OVERDUE = DeprecationWrapperInfo(
    module="mod", function="fn", deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="2.0")
)


# Forwarding wrapper with no scheduled removal — clean under every default policy rule.
_POLICY_CLEAN = DeprecationWrapperInfo(
    module="mod",
    function="forwarding_fn",
    deprecated_info=DeprecationConfig(deprecated_in="1.0", target=str),
)


class TestCmdCheckScanning:
    """Tests for cmd_check() scanning and path-handling behavior."""

    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_no_issues_package(self, mock_find: MagicMock, tmp_path: Path) -> None:
        """Scanning a package directory with no issues exits 0."""
        pkg_dir = tmp_path / "mypkg"
        pkg_dir.mkdir()
        (pkg_dir / "__init__.py").touch()

        mock_find.return_value = []
        assert cmd_check(path=str(pkg_dir)) == 0
        mock_find.assert_called_once_with(
            "mypkg", recursive=True, include_members=True, exclude=[], include_pep702=False
        )

    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_no_issues_file(self, mock_find: MagicMock) -> None:
        """Scanning an importable module name with no issues exits 0."""
        mock_find.return_value = []
        assert cmd_check(path="some_module") == 0
        mock_find.assert_called_once_with(
            "some_module", recursive=True, include_members=True, exclude=[], include_pep702=False
        )

    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_scan_plain_directory(self, mock_find: MagicMock, tmp_path: Path) -> None:
        """Scanning a plain directory (no __init__.py) scans each .py file."""
        (tmp_path / "module_a.py").touch()
        (tmp_path / "module_b.py").touch()
        # __dunder files should be skipped by the scanner
        (tmp_path / "__helpers__.py").touch()

        mock_find.return_value = []
        assert cmd_check(path=str(tmp_path)) == 0
        assert mock_find.call_count == 2

    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_scan_directory_nested_files_warning(
        self, mock_find: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A warning is printed when nested Python files are found in a plain directory."""
        (tmp_path / "module_a.py").touch()
        subdir = tmp_path / "subpkg"
        subdir.mkdir()
        (subdir / "nested.py").touch()

        mock_find.return_value = []
        assert cmd_check(path=str(tmp_path)) == 0
        captured = capsys.readouterr()
        assert "Skipping nested Python files" in captured.err

    @patch("deprecate._cli.scan.find_deprecation_wrappers", side_effect=Exception("import error"))
    def test_scan_directory_with_scan_error(
        self, mock_find: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A file of a plain directory that fails to scan is reported as a gap, and the run exits 0.

        One script of a ``scripts/`` directory needs a dependency the job did not install. The rest is still audited,
        and the user is told which file was not, so a clean verdict is not read as covering it.

        """
        (tmp_path / "bad_module.py").touch()

        assert cmd_check(path=str(tmp_path)) == 0
        assert "pydeprecate gap: module not audited: bad_module: " in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("info", "kwargs", "report"),
        [
            # An identity mapping (``arg`` -> ``arg``) is worth a warning, never a failure.
            pytest.param(
                DeprecationWrapperInfo(
                    module="test_mod",
                    function="test_func",
                    identity_args_mapping=["arg"],
                    all_identity=True,
                    no_effect=True,
                ),
                {},
                "[WARNING] Found functions with identity argument mappings (arg -> arg):\n\t- test_mod.test_func: arg",
                id="found-warnings-only",
            ),
            # An empty ``args_mapping`` is named as the reason the wrapper has no effect.
            pytest.param(
                DeprecationWrapperInfo(
                    module="test_mod", function="test_func", empty_args_mapping=True, no_effect=True
                ),
                {},
                "\t- test_mod.test_func: Empty mapping",
                id="no-effect-empty-args-mapping",
            ),
            # A wrapper that targets itself is named as a self reference.
            pytest.param(
                DeprecationWrapperInfo(module="test_mod", function="test_func", self_reference=True, no_effect=True),
                {},
                "\t- test_mod.test_func: Self reference",
                id="no-effect-self-reference",
            ),
            pytest.param(
                DeprecationWrapperInfo(module="test_mod", function="test_func"),
                {},
                "All deprecated wrappers look correct!",
                id="all-correct",
            ),
            # ``--exit-zero`` still prints the error it does not fail on.
            pytest.param(
                DeprecationWrapperInfo(module="test_mod", function="test_func", invalid_args=["bad_arg"]),
                {"exit_zero": True},
                "[ERROR] Found functions with invalid argument mappings:\n\t- test_mod.test_func: bad_arg",
                id="exit-zero",
            ),
        ],
    )
    def test_passing_check_reports_what_it_found(
        self, info: DeprecationWrapperInfo, kwargs: dict, report: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A run that exits 0 still says what it found about the wrapper.

        A maintainer reading a green CI log has to see the advisory findings, or they are never fixed; only a clean
        package may be told that all its wrappers look correct.

        """
        with patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[info]):
            assert cmd_check(path="some_module", **kwargs) == 0
        assert report in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("error", "match"),
        [
            pytest.param(Exception("Boom"), "could not import 'some_module': Exception: Boom", id="error-scanning"),
            # A ``ModuleNotFoundError`` for another module: the package exists but failed to import.
            pytest.param(
                ModuleNotFoundError("No module named 'numpy'", name="numpy"), "numpy", id="missing-dependency"
            ),
        ],
    )
    def test_failed_import_is_scan_error(self, error: Exception, match: str) -> None:
        """A package that fails to import raises ``_ScanError``, which ``cli()`` turns into exit 3.

        CI has to tell a package that could not be audited from one that was audited and failed.

        """
        with (
            patch("deprecate._cli.scan.find_deprecation_wrappers", side_effect=error),
            pytest.raises(_ScanError, match=match),
        ):
            cmd_check(path="some_module")

    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_missing_module_exits_two(self, mock_find: MagicMock, capsys: pytest.CaptureFixture[str]) -> None:
        """A module name that cannot be found is a usage error (exit 2), not a crash of the scan.

        The import fails with ``ModuleNotFoundError`` for the named module itself, so the argument has a typo; a
        dependency missing inside an existing package is a failed import instead (exit 3).

        """
        mock_find.side_effect = ModuleNotFoundError("No module named 'some_module'", name="some_module")
        assert cmd_check(path="some_module") == 2
        assert "No such path or importable module: 'some_module'" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("info", "header", "line"),
        [
            pytest.param(
                DeprecationWrapperInfo(
                    module="mod",
                    function="fn",
                    deprecated_info=DeprecationConfig(target=TargetMode.NOTIFY, args_mapping={"old_x": "x"}),
                    misconfigured_target=True,
                ),
                "[ERROR] Found deprecated wrappers with a misconfigured target:",
                "\t- mod.fn: `TargetMode.NOTIFY` with `args_mapping`",
                id="misconfigured-target",
            ),
            pytest.param(
                DeprecationWrapperInfo(module="mod", function="Cls.value", inner_order_property=True),
                "[ERROR] Found inner-order @property @deprecated wrappers (setter/deleter unprotected):",
                "\t- mod.Cls.value: use @deprecated(...) above @property",
                id="inner-order-property",
            ),
        ],
    )
    def test_configuration_error_fails(
        self, info: DeprecationWrapperInfo, header: str, line: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A misconfigured target or an inner-order property is reported in its own section and exits 1.

        Both used to print "All deprecated wrappers look correct!" and exit 0, although the docs promise that the
        gate fails on misconfigured wrappers: a NOTIFY wrapper silently ignores its mapping, and an inner-order
        property leaves its setter and deleter without a warning.

        """
        with _scanned([info]):
            result = cmd_check(path="some_module")
        out = capsys.readouterr().out
        assert result == 1
        assert header in out
        assert line in out
        assert "All deprecated wrappers look correct!" not in out

    def test_file_path_rejected(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """A file path is a usage error: exit 2 with the refusal on stderr, before anything is scanned."""
        fpath = tmp_path / "module.py"
        fpath.touch()
        assert cmd_check(path=str(fpath)) == 2
        assert "File paths are not supported" in capsys.readouterr().err

    def test_absolute_path_package_outside_cwd(self, tmp_path: Path) -> None:
        """``sys.path`` is fully restored after scanning an absolute package path.

        A script or test suite calls ``cmd_check`` on a checkout elsewhere on disk; the scan must not leave that
        checkout importable for whatever runs next in the same process.

        """
        pkg = tmp_path / "isolated_testpkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text('"""Minimal test package with no deprecations."""\n')

        original_path = list(sys.path)
        result = cmd_check(path=str(pkg))

        assert sys.path == original_path
        assert result == 0


# ---------------------------------------------------------------------------
# cmd_check
# ---------------------------------------------------------------------------


class TestCmdExclude:
    """Tests for the ``--exclude`` flag shared by every subcommand and its ``[tool.pydeprecate]`` counterpart."""

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_pyproject_exclude_reaches_scan(
        self, mock_find: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``exclude`` in ``[tool.pydeprecate]`` is forwarded to the scan and announced in the header.

        A project keeps its fixture packages out of every audit by listing them once; each subcommand must apply
        that list without a flag and say so, or a reader cannot tell a clean scan from a skipped one.
        """
        _write_pkg(tmp_path, "mypkg", "")
        (tmp_path / "pyproject.toml").write_text('[tool.pydeprecate]\nexclude = ["mypkg.tests"]\n')
        assert cmd_check(path=str(tmp_path / "mypkg")) == 0
        assert mock_find.call_args.kwargs["exclude"] == ["mypkg.tests"]
        assert "Exclude: mypkg.tests (pyproject.toml)" in capsys.readouterr().out

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_flag_overrides_pyproject_and_splits_commas(self, mock_find: MagicMock, tmp_path: Path) -> None:
        """A typed ``--exclude`` replaces the file's list and a comma-separated value becomes several patterns.

        Fire hands a single string over; splitting on commas lets a shell one-liner name several packages
        without Python list syntax, and the typed value must win over the file like every other setting.
        """
        _write_pkg(tmp_path, "mypkg", "")
        (tmp_path / "pyproject.toml").write_text('[tool.pydeprecate]\nexclude = ["mypkg.tests"]\n')
        assert cmd_check(path=str(tmp_path / "mypkg"), exclude="mypkg.a, *.b") == 0
        assert mock_find.call_args.kwargs["exclude"] == ["mypkg.a", "*.b"]

    @pytest.mark.parametrize(
        ("body", "flag"),
        [
            pytest.param("[tool.pydeprecate]\nexclude = 7\n", _FROM_PYPROJECT, id="file-not-strings"),
            pytest.param("[tool.pydeprecate]\nexclude = [1, 2]\n", _FROM_PYPROJECT, id="file-list-of-ints"),
            pytest.param("", 7, id="flag-not-string"),
        ],
    )
    def test_malformed_exclude_exits_two(
        self, body: str, flag: _ConfigFlag, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An ``exclude`` that is not a string or a list of strings, in the file or as a flag, is a usage error.

        Silently coercing a number would exclude nothing while the author believes a package is skipped; the
        value is rejected before any scan starts and the message names where it came from.
        """
        _write_pkg(tmp_path, "mypkg", "")
        (tmp_path / "pyproject.toml").write_text(body)
        assert cmd_check(path=str(tmp_path / "mypkg"), exclude=flag) == 2
        assert "`exclude`" in capsys.readouterr().err

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_unreadable_pyproject_exits_two_before_scanning(
        self, mock_find: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ``pyproject.toml`` within reach that does not parse is a usage error for every scanning subcommand.

        The file may hold an ``exclude`` list the author relies on; reading it as "no configuration" would scan
        the excluded packages and report their fixtures as findings. The scan never starts, and the message names
        the file so the reader fixes the right thing.
        """
        _write_pkg(tmp_path, "mypkg", "")
        broken = tmp_path / "pyproject.toml"
        broken.write_text("[tool.pydeprecate\nexclude = oops\n")
        assert cmd_check(path=str(tmp_path / "mypkg")) == 2
        assert f"Cannot read {broken}" in capsys.readouterr().err
        mock_find.assert_not_called()

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_unknown_top_level_key_warns(
        self, mock_find: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unrecognised key directly under ``[tool.pydeprecate]`` is reported, not ignored in silence."""
        _write_pkg(tmp_path, "mypkg", "")
        (tmp_path / "pyproject.toml").write_text('[tool.pydeprecate]\nexcludes = ["mypkg.tests"]\n')
        assert cmd_check(path=str(tmp_path / "mypkg")) == 0
        assert "`excludes`" in capsys.readouterr().err
        assert mock_find.call_args.kwargs["exclude"] == []

    @patch("deprecate._cli.commands._status_table", return_value="")
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_all_loads_config_once(
        self, mock_find: MagicMock, mock_status: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``all`` reads ``[tool.pydeprecate]`` once and its advisory policy pass reuses it, so a warning prints once.

        ``all`` hands the loaded configuration to ``policy``; re-reading the file there would repeat every
        unknown-key advisory and make the log look like two separate problems.
        """
        _write_pkg(tmp_path, "mypkg", "")
        (tmp_path / "pyproject.toml").write_text('[tool.pydeprecate]\nexclude = ["mypkg.tests"]\ntypo = 1\n')
        assert cmd_all(path=str(tmp_path / "mypkg")) == 0
        captured = capsys.readouterr()
        assert captured.err.count("`typo`") == 1
        assert "Exclude: mypkg.tests (pyproject.toml)" in captured.out
        assert mock_find.call_args.kwargs["exclude"] == ["mypkg.tests"]


class TestCmdCheck:
    """Tests for cmd_check() subcommand — the refactored core of main()."""

    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_no_recursive_threads_flag(self, mock_find: MagicMock) -> None:
        """``recursive=False`` passes through to find_deprecation_wrappers."""
        mock_find.return_value = []
        assert cmd_check(path="some_module", recursive=False) == 0
        mock_find.assert_called_once_with(
            "some_module", recursive=False, include_members=True, exclude=[], include_pep702=False
        )

    @pytest.mark.parametrize(
        ("wrapper", "expected"),
        [
            pytest.param(_TARGET_CHAIN, 0, id="chain-warning-exits-zero"),
            pytest.param(_INVALID_ARGS, 1, id="invalid-args-exits-one"),
        ],
    )
    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_finding_exit_code(self, mock_find: MagicMock, wrapper: DeprecationWrapperInfo, expected: int) -> None:
        """The kind of finding decides whether the check subcommand fails.

        Chains in check subcommand are warnings and do not cause exit 1; invalid args still cause exit 1.

        """
        mock_find.return_value = [wrapper]
        assert cmd_check(path="some_module") == expected

    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_chain_warning_reported(self, mock_find: MagicMock, capsys: pytest.CaptureFixture[str]) -> None:
        """Chain issues are included in check output."""
        mock_find.return_value = [_TARGET_CHAIN]
        cmd_check(path="some_module")
        out = capsys.readouterr().out
        assert "[WARNING] Found deprecated wrappers forming deprecation chains:\n\t- mod.fn: target" in out


# ---------------------------------------------------------------------------
# cmd_expiry
# ---------------------------------------------------------------------------


class TestCmdExpiry:
    """Tests for cmd_expiry() subcommand: one scan, then the expired-wrapper derivation."""

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            pytest.param({}, 1, id="overdue-wrapper-fails-gate"),
            pytest.param({"exit_zero": True}, 0, id="expired-exit-zero-exits-zero"),
        ],
    )
    def test_overdue_wrapper_decides_exit_code(self, kwargs: dict[str, Any], expected: int) -> None:
        """A wrapper whose ``remove_in`` equals the current version fails the gate, unless ``exit_zero`` is set.

        The release job runs the gate at the version a removal was promised for; a team that only wants the report
        passes ``--exit-zero``.

        """
        with _scanned([_OVERDUE], "2.0"):
            assert cmd_expiry(path="some_module", version="2.0", **kwargs) == expected

    def test_invalid_version_exits_two(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A malformed explicit version is a usage error before the expiry scan starts.

        CI must distinguish an invalid gate configuration from an expired wrapper. The command therefore returns
        exit 2 and explains the rejected ``--version`` without importing or scanning the requested package.
        """
        assert cmd_expiry(path="some_module", version="not-a-version") == 2
        assert "Invalid `--version`" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "kwargs",
        [
            pytest.param({}, id="packaging-missing-exits-zero"),
            pytest.param({"exit_zero": True}, id="packaging-missing-exit-zero-exits-zero"),
        ],
    )
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    @patch(
        "deprecate._cli.commands._expiry_findings",
        side_effect=ImportError("No module named 'packaging'", name="packaging"),
    )
    def test_packaging_missing_is_advisory(
        self, mock_check: MagicMock, mock_scan: MagicMock, kwargs: dict, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A missing ``packaging`` library prints the install hint and exits 0, with or without ``exit_zero``.

        A CI job that installed the base package without the ``audit`` extra cannot compare versions; it is told
        what to add rather than failing on a check it never ran.

        """
        assert cmd_expiry(path="some_module", version="2.0", **kwargs) == 0
        assert "pyDeprecate[audit]" in capsys.readouterr().err

    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_version_passed_through(self, mock_scan: MagicMock, capsys: pytest.CaptureFixture[str]) -> None:
        """An explicit version is the one the scanned wrappers are compared against.

        A release job passes the version it is about to publish, which nothing in the environment reports yet; a
        removal promised for that version must already count as overdue.

        """
        config = DeprecationConfig(deprecated_in="1.0", remove_in="3.0")
        mock_scan.return_value = [DeprecationWrapperInfo(module="mod", function="fn", deprecated_info=config)]
        assert cmd_expiry(path="some_module", version="3.0") == 1
        assert "still exists in version 3.0" in capsys.readouterr().out

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    @patch("deprecate._cli.commands._expiry_findings", return_value=[])
    def test_no_recursive_threads_flag(self, mock_check: MagicMock, mock_scan: MagicMock) -> None:
        """``recursive=False`` passes through to the scan."""
        cmd_expiry(path="some_module", version="1.0", recursive=False)
        mock_scan.assert_called_once_with(
            "some_module", recursive=False, include_members=True, exclude=[], include_pep702=False
        )

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[_OVERDUE])
    def test_plain_directory_scanned(self, mock_scan: MagicMock, tmp_path: Path) -> None:
        """A plain directory without ``__init__.py`` is scanned module by module, as ``check`` and ``all`` do.

        A ``scripts/`` directory holds an overdue wrapper; the gate has to reach it and fail.

        """
        (tmp_path / "module_a.py").touch()
        assert cmd_expiry(path=str(tmp_path), version="2.0") == 1

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    @patch("deprecate._cli.commands._expiry_findings", return_value=[_EXPIRED_FINDING])
    def test_expired_reported_plain(
        self, mock_check: MagicMock, mock_scan: MagicMock, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Expired messages appear in plain-text output with their count.

        The maintainer reads from the CI log which callable to delete; the exit code alone does not say.

        """
        cmd_expiry(path="some_module", version="2.0")
        out = capsys.readouterr().out
        assert f"\t- {_EXPIRED_FINDING.message}" in out
        assert "1 expired wrapper(s) found." in out

    def test_unparsable_remove_in_recorded_as_gap(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A wrapper whose ``remove_in`` is not PEP 440 is recorded as a gap, and the run still exits 0.

        A typo such as ``remove_in="next-release"`` makes the wrapper permanently un-expirable: the audit layer skips it
        with a warning only, and the audited package can silence that warning. The CLI must therefore record the
        skipped deadline itself, so ``--report-json`` shows that this removal date was never checked, without turning
        the advisory gap into a failing exit code.
        """
        typo = DeprecationWrapperInfo(
            module="mod",
            function="typo_fn",
            deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="next-release"),
        )
        with (
            _record_run() as record,
            _scanned([typo], "2.0"),
            pytest.warns(UserWarning, match="unparsable `remove_in`"),
        ):
            result = cmd_expiry(path="some_module", version="2.0")

        (gap,) = record.gaps
        assert result == 0
        assert gap.kind == _GapKind.REMOVE_IN_INVALID
        assert gap.subject == ("mod", "typo_fn")
        assert "typo_fn" in gap.detail
        assert "next-release" in gap.detail
        assert "pydeprecate gap: remove_in not PEP 440: " in capsys.readouterr().err

    def test_unparsable_remove_in_keeps_expired_exit_code(self) -> None:
        """An unparsable ``remove_in`` on one wrapper does not hide a genuinely expired wrapper beside it.

        The gap is advisory and is recorded as the expiry check skips the wrapper, so a package that mixes a mistyped
        deadline with an overdue one still fails the gate for the overdue wrapper, exactly as it did before the gap
        existed.
        """
        typo = DeprecationWrapperInfo(
            module="mod",
            function="typo_fn",
            deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="next-release"),
        )
        overdue = DeprecationWrapperInfo(
            module="mod",
            function="overdue_fn",
            deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="2.0"),
        )
        with _record_run() as record, _scanned([typo, overdue], "2.0"), pytest.warns(UserWarning, match="unparsable"):
            result = cmd_expiry(path="some_module", version="2.0")

        assert result == 1
        assert [gap.kind for gap in record.gaps] == [_GapKind.REMOVE_IN_INVALID]

    def test_valid_remove_in_records_no_gap(self) -> None:
        """Wrappers with a parsable or absent ``remove_in`` leave the gap list empty.

        Most packages schedule every deprecation with a real version, and some wrappers carry no removal date at all
        (a forwarding-only shim); neither is a skipped deadline, so a clean expiry run must not report any gap.
        """
        scheduled = DeprecationWrapperInfo(
            module="mod",
            function="scheduled_fn",
            deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="9.0"),
        )
        unscheduled = DeprecationWrapperInfo(
            module="mod",
            function="unscheduled_fn",
            deprecated_info=DeprecationConfig(deprecated_in="1.0"),
        )
        with _record_run() as record, _scanned([scheduled, unscheduled], "2.0"):
            result = cmd_expiry(path="some_module", version="2.0")

        assert result == 0
        assert record.gaps == []

    def test_unusable_version_reports_no_remove_in_gap(self, capsys: pytest.CaptureFixture[str]) -> None:
        """When the version itself cannot be used, only the version gap is recorded, not one per wrapper.

        A project stamped with a ``2024.06-nightly`` build number carries an auto-detected version that is not PEP
        440. That is a fact about the package, not a flag the user typed, so the whole expiry check is skipped with a
        gap naming the version, and ``--version`` is not blamed. Adding a ``remove_in`` gap for every mistyped wrapper
        on top would report one cause several times.
        """
        typo = DeprecationWrapperInfo(
            module="mod",
            function="typo_fn",
            deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="next-release"),
        )
        with _record_run() as record, _scanned([typo], "2024.06-nightly"):
            result = cmd_expiry(path="some_module")

        assert result == 0
        assert [gap.kind for gap in record.gaps] == [_GapKind.VERSION_INVALID]
        err = capsys.readouterr().err
        assert "2024.06-nightly" in err
        assert "Invalid `--version`" not in err

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    @patch("deprecate._cli.scan._resolve_package_version", return_value=None)
    def test_unresolved_version_prints_one_gap(
        self, mock_detect: MagicMock, mock_scan: MagicMock, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Standalone expiry with no --version and no auto-detectable version reports one gap instead of passing.

        A CI job that cannot resolve the package version (import name unmapped, no metadata, no local pyproject) must
        be told the expiry check did not run, rather than silently reporting a misleading pass, and one cause must
        give one gap line, not two.
        """
        result = cmd_expiry(path="some_module")
        mock_detect.assert_called_once_with("some_module", path="some_module")
        mock_scan.assert_called_once()
        err = capsys.readouterr().err
        assert result == 0
        assert err.count("pydeprecate gap: version not resolved: ") == 1


# ---------------------------------------------------------------------------
# cmd_chains
# ---------------------------------------------------------------------------


class TestCmdChains:
    """Tests for cmd_chains() subcommand."""

    @pytest.mark.parametrize(
        ("wrappers", "kwargs", "expected"),
        [
            pytest.param([], {}, 0, id="no-chains-exits-zero"),
            pytest.param([_TARGET_CHAIN], {}, 1, id="chains-found-exits-one"),
            pytest.param([_TARGET_CHAIN], {"exit_zero": True}, 0, id="chains-exit-zero-exits-zero"),
        ],
    )
    def test_exit_code_follows_chains_and_exit_zero(
        self, wrappers: list[DeprecationWrapperInfo], kwargs: dict[str, Any], expected: int
    ) -> None:
        """Found chains fail the run unless ``exit_zero`` asks otherwise; a package without chains passes.

        Chains found exit 1, because the user explicitly asked for chain detection; ``exit_zero=True`` overrides the
        exit code to 0 even when chains are found.

        """
        with patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=wrappers):
            assert cmd_chains(path="some_module", **kwargs) == expected

    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_no_recursive_threads_flag(self, mock_scan: MagicMock) -> None:
        """``recursive=False`` passes through to find_deprecation_wrappers."""
        mock_scan.return_value = []
        cmd_chains(path="some_module", recursive=False)
        mock_scan.assert_called_once_with(
            "some_module", recursive=False, include_members=True, exclude=[], include_pep702=False
        )

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[_TARGET_CHAIN])
    def test_plain_directory_scanned(self, mock_scan: MagicMock, tmp_path: Path) -> None:
        """A plain directory without ``__init__.py`` is scanned module by module, as ``check`` and ``all`` do.

        A ``scripts/`` directory holds a chained wrapper; the gate has to reach it and fail.

        """
        (tmp_path / "module_a.py").touch()
        assert cmd_chains(path=str(tmp_path)) == 1

    @pytest.mark.parametrize(
        ("wrapper", "line"),
        [
            pytest.param(_TARGET_CHAIN, "\t- mod.fn: target", id="chains-reported-plain"),
            pytest.param(_STACKED_CHAIN, "\t- mod.fn2: stacked", id="stacked-chain-label"),
        ],
    )
    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_finding_named_in_output(
        self, mock_scan: MagicMock, wrapper: DeprecationWrapperInfo, line: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Plain-text output names the wrapper in the chain and the kind of chain.

        The maintainer fixes a target chain and stacked decorators in different ways, so the log has to tell them
        apart and say where each one is.

        """
        mock_scan.return_value = [wrapper]
        cmd_chains(path="some_module")
        assert line in capsys.readouterr().out


# ---------------------------------------------------------------------------
# cmd_all
# ---------------------------------------------------------------------------


class TestCmdAll:
    """Tests for cmd_all() subcommand — sequential three-check composition."""

    @pytest.mark.parametrize(
        ("wrappers", "expired", "kwargs", "expected"),
        [
            pytest.param([], [], {}, 0, id="all-clean-exits-zero"),
            pytest.param([_INVALID_ARGS], [], {}, 1, id="invalid-args-exits-one"),
            pytest.param([_TARGET_CHAIN], [], {}, 1, id="chains-found-exits-one"),
            pytest.param([_INVALID_ARGS], [], {"exit_zero": True}, 0, id="exit-zero-exits-zero"),
            pytest.param([_OVERDUE], [_EXPIRED_FINDING], {}, 1, id="expired-exits-one"),
        ],
    )
    def test_exit_code_follows_findings(
        self,
        wrappers: list[DeprecationWrapperInfo],
        expired: list,
        kwargs: dict[str, Any],
        expected: int,
    ) -> None:
        """The findings of the sub-checks, and ``exit_zero``, decide the exit code of ``all``.

        A maintainer can run the aggregate audit as a release gate or an advisory check. The exit code tells CI
        whether any sub-check failed and whether the caller opted into advisory behavior.

        - No issues in any check: exit 0.
        - Invalid args in the check phase: exit 1.
        - Chains detected from wrappers by the cmd_chains phase: exit 1.
        - Expired wrappers found by the expiry phase: exit 1.
        - ``exit_zero=True`` overrides the invalid-args exit 1 to 0.

        """
        with (
            patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=wrappers),
            patch("deprecate._cli.commands._expiry_findings", return_value=expired),
        ):
            assert cmd_all(path="some_module", version="1.0", **kwargs) == expected

    def test_invalid_version_exits_two(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A malformed explicit version stops the aggregate command before its shared scan.

        ``all`` shares one wrapper scan across its checks, so it must reject an unusable version before touching
        the target. Exit 2 keeps that CLI usage error distinct from the checks' exit-1 findings.
        """
        assert cmd_all(path="some_module", version="not-a-version") == 2
        assert "Invalid `--version`" in capsys.readouterr().err

    @patch("deprecate._cli.scan._resolve_package_version", return_value="2024.06-nightly")
    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_unparsable_auto_detected_version_is_not_a_flag_error(
        self, mock_find: MagicMock, detect: MagicMock, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A malformed *auto-detected* version degrades the checks instead of failing as a usage error.

        A project whose version metadata is not PEP 440 — a nightly stamped ``2024.06-nightly`` — is scanned
        with no ``--version`` at all. ``all`` resolves that version once and hands it to its subcommands, so
        without the provenance travelling with it they each re-validate it as a flag the user never typed:
        the expiry check exits early reporting an invalid ``--version`` and the status table never renders.
        """
        mock_find.return_value = [_POLICY_CLEAN]
        with _record_run() as run:
            result = cmd_all(path="some_module")
        detect.assert_called_once_with("some_module", path="some_module")
        mock_find.assert_called_once()
        captured = capsys.readouterr()
        assert result == 0
        assert "2024.06-nightly" in captured.out
        assert run.table is not None
        assert "forwarding_fn" in run.table
        assert "2024.06-nightly" in run.table
        assert "pydeprecate gap: version not PEP 440:" in captured.err
        assert "version not resolved" not in captured.err
        assert "Invalid `--version`" not in captured.err
        assert "Could not render the deprecation table" not in captured.err
        assert "No deprecation policy violations found." in captured.out

    @patch("deprecate._cli.commands._expiry_findings")
    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_packaging_missing_skips_expiry_continues(
        self, mock_find: MagicMock, mock_expiry: MagicMock, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Missing packaging library skips expiry with warning; other checks still run."""
        mock_find.return_value = [DeprecationWrapperInfo(module="mod", function="fn")]
        mock_expiry.side_effect = ImportError("No module named 'packaging'", name="packaging")
        assert cmd_all(path="some_module", version="2.0") == 0
        captured = capsys.readouterr()
        assert "packaging" in captured.err.lower()

    @patch("deprecate._cli.scan._resolve_package_version", return_value=None)
    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_no_version_skips_expiry(
        self, mock_find: MagicMock, detect: MagicMock, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unresolved package version skips expiry while the remaining checks and table still run.

        An uninstalled project without version metadata must report exactly one unresolved-version gap, while
        preserving the wrapper scan and its advisory status table instead of treating the missing version as invalid.

        """
        mock_find.return_value = [DeprecationWrapperInfo(module="mod", function="fn")]
        result = cmd_all(path="some_module")
        detect.assert_called_once_with("some_module", path="some_module")
        mock_find.assert_called_once()
        assert result == 0
        captured = capsys.readouterr()
        assert captured.err.count("pydeprecate gap: version not resolved:") == 1
        assert "version not PEP 440" not in captured.err
        assert "No Removal Target" in captured.out

    @patch("deprecate._cli.commands._expiry_findings", return_value=[])
    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_no_recursive_threads_flag(self, mock_find: MagicMock, mock_expiry: MagicMock) -> None:
        """``recursive=False`` passes through to find_deprecation_wrappers."""
        mock_find.return_value = []
        cmd_all(path="some_module", version="1.0", recursive=False)
        mock_find.assert_any_call(
            "some_module", recursive=False, include_members=True, exclude=[], include_pep702=False
        )

    @patch("deprecate._cli.commands._expiry_findings", return_value=[])
    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_all_scans_once(self, mock_find: MagicMock, mock_expiry: MagicMock) -> None:
        """cmd_all scans once and hands that one scan to every sub-gate instead of re-importing per gate."""
        mock_find.return_value = []
        cmd_all(path="some_module", version="1.0")
        assert mock_find.call_count == 1

    @patch("deprecate._cli.commands._status_table", return_value="")
    @patch("deprecate._cli.commands._expiry_findings", return_value=[])
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[_POLICY_VIOLATION])
    def test_policy_violations_render_as_advisory(
        self, mock_find: MagicMock, mock_expiry: MagicMock, mock_status: MagicMock, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Inside ``all`` a policy violation prints as a ``[WARNING]`` with a trailer and never changes the exit code.

        The policy defaults encode one project's release convention (a three-minor grace window on a clean release
        boundary); folding them into ``all``'s exit code would break the CI of every repo that upgrades and does not
        share that convention, so the dedicated ``policy`` subcommand is the only gate. The same table used to print as
        a bold-red ``[ERROR]`` and the run exited 0 — a reader saw an error the pipeline ignored and could not tell
        whether the gate was broken or the finding was informational.
        """
        result = cmd_all(path="some_module", version="2.0")
        captured = capsys.readouterr()
        assert result == 0
        assert "[WARNING] Found deprecation policy violations:" in captured.out
        assert "[ERROR] Found deprecation policy violations:" not in captured.out
        assert "(advisory here — run `pydeprecate policy` to gate on it)" in captured.out

    @pytest.mark.parametrize("exit_zero", [False, True])
    @patch("deprecate._cli.commands._status_table", return_value="")
    @patch("deprecate._cli.commands._expiry_findings", return_value=[])
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_malformed_policy_value_exits_two(
        self,
        mock_find: MagicMock,
        mock_expiry: MagicMock,
        mock_status: MagicMock,
        exit_zero: bool,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A malformed rule value in ``[tool.pydeprecate.policy]`` fails ``all`` with exit 2, ``--exit-zero`` or not.

        ``pydeprecate policy`` already exits 2 on ``min-grace = "abc"``; ``all`` discarded that code because
        policy *violations* are advisory there, so the same broken file passed CI under ``all`` while failing the
        dedicated gate. A usage error is not a violation: it stops the run before the chain check and the status
        table, and ``--exit-zero`` — which downgrades findings, not mistakes — leaves it at 2.
        """
        pkg = _write_pkg(tmp_path, "mypkg", "")
        (tmp_path / "pyproject.toml").write_text('[tool.pydeprecate.policy]\nmin-grace = "abc"\n')
        assert cmd_all(path=str(pkg), version="1.0", exit_zero=exit_zero) == 2
        assert "min_grace" in capsys.readouterr().err
        mock_status.assert_not_called()

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_unreadable_pyproject_exits_two_before_scanning(
        self, mock_find: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ``pyproject.toml`` within reach that fails to parse stops ``all`` before its shared scan.

        The file may carry both the ``exclude`` list and the policy table; scanning without either and reporting
        the outcome as clean is the silent loosening the strict reader exists to prevent.
        """
        pkg = _write_pkg(tmp_path, "mypkg", "")
        broken = tmp_path / "pyproject.toml"
        broken.write_text("[tool.pydeprecate\nexclude = oops\n")
        assert cmd_all(path=str(pkg), version="1.0") == 2
        assert f"Cannot read {broken}" in capsys.readouterr().err
        mock_find.assert_not_called()

    @patch("deprecate._cli.commands._status_table", side_effect=RuntimeError("table rendering failed"))
    @patch("deprecate._cli.commands._expiry_findings", return_value=[])
    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_status_exception_does_not_affect_exit_code(
        self,
        mock_find: MagicMock,
        mock_expiry: MagicMock,
        mock_status: MagicMock,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The status table raising inside cmd_all must not change the aggregate exit code.

        The status table is a display artifact appended after the three gates. If ``_render_deprecation_table``
        or any rendering step throws, cmd_all must still report exit 0 (no issues) or exit 1 (issues found)
        based solely on the check, expiry, and chains outcomes — not on the table step crashing.

        Scenario: clean scan (no wrappers, no issues) with a broken status table. The aggregate must be
        exit 0 and the failure message must appear in stderr so the user knows the table failed.

        """
        mock_find.return_value = []
        result = cmd_all(path="some_module", version="1.0")
        assert result == 0
        captured = capsys.readouterr()
        assert "Could not render the deprecation table" in captured.err

    @pytest.mark.parametrize(
        ("wrappers", "expected_code"),
        [
            pytest.param([], 0, id="gates-pass"),
            pytest.param([_INVALID_ARGS], 1, id="gate-fails"),
        ],
    )
    @patch("deprecate._cli.commands._render_deprecation_table", return_value=_ALL_TABLE)
    @patch("deprecate._cli.commands._expiry_findings", return_value=[])
    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_output_writes_table_to_file(
        self,
        mock_find: MagicMock,
        mock_expiry: MagicMock,
        mock_gen: MagicMock,
        wrappers: list[DeprecationWrapperInfo],
        expected_code: int,
        tmp_path: Path,
    ) -> None:
        """``all --output FILE`` saves the table it appends, as ``status --output`` does, whatever the gates found.

        A CI job running ``pydeprecate all --output DEPRECATIONS.md`` wants the table of the very scan it gated on as
        a file to publish. Findings are exactly when the table is wanted: the file is written after the gates ran, and
        the aggregate exit code stays the gates' own.
        """
        mock_find.return_value = wrappers
        out_file = tmp_path / "DEPRECATIONS.md"
        result = cmd_all(path="some_module", version="1.0", output=str(out_file))
        assert result == expected_code
        assert out_file.read_text(encoding="utf-8") == _ALL_TABLE
        mock_gen.assert_called_once()
        assert mock_gen.call_args.args[0] == wrappers

    @pytest.mark.parametrize(
        ("wrappers", "expected_code"),
        [
            pytest.param([], 0, id="gates-pass"),
            pytest.param([_INVALID_ARGS], 1, id="gate-fails"),
        ],
    )
    @patch("deprecate._cli.commands._render_deprecation_table", return_value=_ALL_TABLE)
    @patch("deprecate._cli.commands._expiry_findings", return_value=[])
    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_unwritable_output_keeps_gate_exit_code(
        self,
        mock_find: MagicMock,
        mock_expiry: MagicMock,
        mock_gen: MagicMock,
        wrappers: list[DeprecationWrapperInfo],
        expected_code: int,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An ``--output`` path that cannot be written is reported as a write error and never moves the exit code.

        The path here is an existing directory, which no OS lets a file be written over. The table rendered fine,
        so the message must name the write — not claim the table could not be rendered — and the aggregate code
        stays whatever the gates produced.
        """
        mock_find.return_value = wrappers
        result = cmd_all(path="some_module", version="1.0", output=str(tmp_path))
        err = capsys.readouterr().err
        assert result == expected_code
        assert "Could not write the deprecation table" in err
        assert "Could not render the deprecation table" not in err

    def test_usage_error_writes_no_table_file(self, tmp_path: Path) -> None:
        """A malformed ``--version`` (exit 2) stops ``all`` before any scan, so no table file appears.

        The table is appended after the gates; a run that never reached them has no table to save and must not
        leave an empty or stale file for a CI job to publish.
        """
        out_file = tmp_path / "DEPRECATIONS.md"
        result = cmd_all(path="some_module", version="not-a-version", output=str(out_file))
        assert result == 2
        assert not out_file.exists()

    @patch("deprecate._cli.commands._render_deprecation_table", return_value=_ALL_TABLE)
    @patch("deprecate._cli.commands._expiry_findings", return_value=[])
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_policy_usage_error_writes_no_table_file(
        self, mock_find: MagicMock, mock_expiry: MagicMock, mock_gen: MagicMock, tmp_path: Path
    ) -> None:
        """A malformed policy value in ``pyproject.toml`` (exit 2) stops ``all`` before its table, so no file appears.

        The scan and the first gates have already run when the policy pass rejects ``min-grace = "abc"``; the
        usage error skips the appended table, so the ``--output`` file must not be created either.
        """
        pkg = _write_pkg(tmp_path, "mypkg", "")
        (tmp_path / "pyproject.toml").write_text('[tool.pydeprecate.policy]\nmin-grace = "abc"\n')
        out_file = tmp_path / "DEPRECATIONS.md"
        result = cmd_all(path=str(pkg), version="1.0", output=str(out_file))
        assert result == 2
        assert not out_file.exists()

    @patch("deprecate._cli.commands._render_deprecation_table", return_value=_ALL_TABLE)
    @patch("deprecate._cli.commands._expiry_findings", return_value=[])
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_output_keeps_table_in_the_run_record(
        self, mock_find: MagicMock, mock_expiry: MagicMock, mock_gen: MagicMock, tmp_path: Path
    ) -> None:
        """Saving the ``--output`` file does not hide the table from the ``--report-json`` record of the same run.

        ``all`` reads the table back from the run record to write the file; a run started through ``cli()`` owns
        that record, and ``--report-json`` takes its table from it, so the record must still hold the table.
        """
        out_file = tmp_path / "DEPRECATIONS.md"
        with _record_run() as record:
            cmd_all(path="some_module", version="1.0", output=str(out_file))
        assert record.table == _ALL_TABLE


class TestCmdStatus:
    """Tests for cmd_status() — markdown table rendering."""

    @patch(
        "deprecate._cli.commands._render_deprecation_table",
        return_value="| A | B |\n| :--- | :--- |\n| `fn` | callable |",
    )
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_exits_0_and_prints_table(
        self, mock_find: MagicMock, mock_gen: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """cmd_status exits 0 and prints the generated table to stdout."""
        pkg = tmp_path / "mypkg"
        pkg.mkdir()
        (pkg / "__init__.py").touch()

        result = cmd_status(path=str(pkg))

        assert result == 0
        assert "| A | B |" in capsys.readouterr().out

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_invalid_version_exits_two(self, mock_find: MagicMock, capsys: pytest.CaptureFixture[str]) -> None:
        """A typed ``--version`` that is not PEP 440 exits 2 before scanning, as it does for ``expiry`` and ``all``.

        ``status --version abc`` used to crash on the first comparison with a raw ``ValueError`` (exit 1), so a typo
        read like a failed gate in a subcommand that never gates.

        """
        assert cmd_status(path="some_module", version="abc") == 2
        mock_find.assert_not_called()
        assert "Invalid `--version` 'abc'" in capsys.readouterr().err

    @patch("deprecate._cli.commands._render_deprecation_table", return_value="| A |")
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_invalid_style_exits_two(
        self, mock_find: MagicMock, mock_gen: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unknown ``--style`` is a usage error: exit 2 before anything is scanned or rendered.

        A CI job asking for ``--style matrx`` used to get the compact table and exit 0, so the typo went unnoticed and
        the published artifact had the wrong layout; every other malformed option already exited 2.
        """
        pkg = tmp_path / "mypkg"
        pkg.mkdir()
        (pkg / "__init__.py").touch()

        result = cmd_status(path=str(pkg), style="bogus")

        assert result == 2
        mock_find.assert_not_called()
        mock_gen.assert_not_called()
        assert "Invalid `--style` 'bogus'; expected one of: compact, matrix." in capsys.readouterr().err

    @patch("deprecate._cli.commands._render_deprecation_table", return_value="| Col |\n| :--- |\n| `fn` |")
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_output_writes_to_file(
        self, mock_find: MagicMock, mock_gen: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--output writes the markdown to a file in addition to stdout."""
        pkg = tmp_path / "mypkg"
        pkg.mkdir()
        (pkg / "__init__.py").touch()
        out_file = tmp_path / "DEPRECATIONS.md"

        result = cmd_status(path=str(pkg), output=str(out_file))

        assert result == 0
        assert out_file.exists()
        assert "| Col |" in out_file.read_text()

    @pytest.mark.parametrize("command", [pytest.param(cmd_status, id="status"), pytest.param(cmd_all, id="all")])
    def test_output_escapes_a_lone_surrogate(self, command: Callable[..., int], tmp_path: Path) -> None:
        r"""A field alias UTF-8 cannot encode is written to the table file as ``\udcff``, as on the console.

        A package can take an alias from a file name that is not valid UTF-8. The inventory job must still get its
        table; an encoding error would stop the run and leave an empty file.

        """
        source = _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="2.0"')
        pkg = _pkg_with_files(tmp_path / "gappkg", {"__init__.py": source.replace('"weight"', r'"weight\udcff"')})
        out_file = tmp_path / "DEPRECATIONS.md"
        assert command(path=str(pkg), version="1.5", output=str(out_file)) == 0
        assert r"weight\udcff" in out_file.read_text(encoding="utf-8")


class TestCmdPolicy:
    """Tests for cmd_policy() subcommand."""

    @pytest.mark.parametrize(
        ("wrappers", "kwargs", "expected"),
        [
            # The steady state after adopting the gate has to stay green, or the check gets removed from CI.
            pytest.param([], {}, 0, id="no-violations-exits-zero"),
            # A warning shipped without a replacement named: the PR that introduced it cannot merge.
            pytest.param([_POLICY_VIOLATION], {}, 1, id="violations-exit-one"),
            # Advisory-first adoption: see the backlog before making the gate blocking.
            pytest.param([_POLICY_VIOLATION], {"exit_zero": True}, 0, id="exit-zero-downgrades-violations"),
            # A project with other conventions switches both rules off.
            pytest.param(
                [_POLICY_VIOLATION], {"min_grace": None, "message_required": False}, 0, id="disabled-rules-pass-through"
            ),
        ],
    )
    def test_exit_code_follows_violations(
        self, wrappers: list[DeprecationWrapperInfo], kwargs: dict[str, Any], expected: int
    ) -> None:
        """A rule violation fails the gate unless the run is advisory or the rules are switched off.

        The exit code is what a CI step acts on; a team adopts the gate through ``--exit-zero`` or by disabling a rule
        its conventions do not share.

        """
        with _scanned(wrappers):
            assert cmd_policy(path="some_module", **kwargs) == expected

    def test_invalid_grace_specification_exits_two(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A malformed ``--min-grace`` reports the accepted format and exits 2 without scanning.

        Exit 2 (usage error) separates "you configured the gate wrong" from exit 1 ("your code broke the
        policy") — a typo must never be reported as a clean policy run.
        """
        with _scanned([]):
            assert cmd_policy(path="some_module", min_grace="1 minor") == 2
        assert "min_grace" in capsys.readouterr().err

    def test_invalid_grace_flag_never_suggests_a_table(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A malformed ``--min-grace`` flag lists only the dotted spellings a command line can carry.

        A flag value is a plain string, so ``--min-grace='{"minor": 1}'`` cannot work; an error that recommended that
        table sent the user from one rejected spelling to another.
        """
        with _scanned([]):
            assert cmd_policy(path="some_module", min_grace="1 minor") == 2
        err = capsys.readouterr().err
        assert "`0.0.1` (one patch)." in err
        assert "one-key table" not in err

    @patch("deprecate._cli.commands._policy_findings")
    def test_unrelated_import_error_propagates(self, mock_policy: MagicMock) -> None:
        """An ImportError from the scanned package itself is not swallowed as a missing-``packaging`` case.

        Reporting a broken user import as "install the audit extra" would send the reader to fix the wrong
        thing entirely, so only genuine ``packaging`` failures are converted to the advisory path.
        """
        mock_policy.side_effect = ImportError("No module named 'user_dep'", name="user_dep")
        with pytest.raises(ImportError, match="user_dep"), _scanned([]):
            cmd_policy(path="some_module")

    def test_violations_reported_plain(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Violation messages, including the rule slug, appear in the output.

        The bracketed slug is what a CI log grep filters on; a renderer that dropped it would leave the log
        readable but unfilterable, which is how the old Rich table renderer behaved before its escape was added.
        """
        with _scanned([_POLICY_VIOLATION]):
            cmd_policy(path="some_module")
        captured = capsys.readouterr()
        assert "[ERROR] Found deprecation policy violations:" in captured.out
        assert "[message-required]" in captured.out
        assert "advisory here" not in captured.out

    def test_header_names_built_in_source(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Without flags or a ``pyproject.toml`` the header reports both rules as built-in defaults.

        A reader of a CI log has to know which convention the gate applied and where it came from before deciding
        whether to change the code or the configuration. The values are the ones ``validate_deprecation_policy``
        defaults to, so the same project cannot pass in a test and fail in CI.
        """
        defaults = inspect.signature(validate_deprecation_policy).parameters

        with _scanned([]):
            cmd_policy(path="some_module")

        header = (
            f"Policy: min-grace={defaults['min_grace'].default} (built-in)  "
            f"message-required={defaults['message_required'].default} (built-in)"
        )
        assert header in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("config", "wrappers", "header"),
        [
            # A project versions its policy with the code and runs bare ``pydeprecate policy`` locally and in CI.
            pytest.param(
                "[tool.pydeprecate.policy]\nmessage-required = false\n",
                [_POLICY_VIOLATION],
                "message-required=False (pyproject.toml)",
                id="table-supplies-defaults",
            ),
            # TOML has no null, so ``false`` mirrors the boolean rule and stands for the ``None`` a flag passes.
            pytest.param(
                "[tool.pydeprecate.policy]\nmin-grace = false\n",
                [],
                "min-grace=None (pyproject.toml)",
                id="false-disables-grace-window",
            ),
        ],
    )
    def test_pyproject_table_replaces_built_in_rules(
        self,
        config: str,
        wrappers: list[DeprecationWrapperInfo],
        header: str,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """``[tool.pydeprecate.policy]`` next to the scanned package replaces the built-in defaults.

        The run passes under the file's rules and the header names the file as the source of the value.

        """
        (tmp_path / "pyproject.toml").write_text(config)
        with _scanned(wrappers):
            assert cmd_policy(path=str(tmp_path)) == 0
        assert header in capsys.readouterr().out

    def test_flag_overrides_pyproject(self, tmp_path: Path) -> None:
        """An explicit flag wins over the ``pyproject.toml`` value for the same rule.

        A one-off stricter run (``--message-required=True`` on a project that disabled the rule) must not be
        silently overruled by the file, or the flag would become a no-op nobody can trust.
        """
        (tmp_path / "pyproject.toml").write_text("[tool.pydeprecate.policy]\nmessage-required = false\n")
        with _scanned([_POLICY_VIOLATION]):
            assert cmd_policy(path=str(tmp_path), message_required=True) == 1

    @pytest.mark.parametrize(
        ("config", "fragments"),
        [
            pytest.param(
                '[tool.pydeprecate.policy]\nmin-grace = "1.2"\n',
                ("pyproject.toml",),
                id="malformed-pyproject-value-naming-file",
            ),
            pytest.param(
                '[tool.pydeprecate.policy]\nmessage-required = "no"\n',
                ("message_required",),
                id="non-bool-message-required",
            ),
            pytest.param(
                '[tool.pydeprecate]\npolicy = "strict"\n', ("`policy`", "pyproject.toml"), id="non-table-policy"
            ),
        ],
    )
    def test_invalid_pyproject_setting_exits_two(
        self, config: str, fragments: tuple[str, ...], tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A policy setting in ``pyproject.toml`` that cannot be used exits 2 and says what is wrong.

        A maintainer running the policy check in CI relies on an error to identify a configuration value that
        prevents the audit from running. The exit code distinguishes the usage error from a policy finding.

        - Malformed ``min-grace``: the error names the file it came from. The value did not come from the command line,
          so an error that only quoted the bad delta would send the reader hunting through flags that were never typed.
        - Non-boolean ``message-required``: a usage error, not a truthy toggle. ``message-required = "no"`` would be
          truthy if passed straight through, enabling the rule the author meant to switch off; rejecting it keeps a
          typo from silently inverting the configuration.
        - ``policy`` key that is not a table: the same usage error as a malformed value inside the table.
          ``policy = "strict"`` configures nothing; treating it as advisory ran the built-in rules while a malformed
          ``min-grace`` inside a proper table exited 2, the same class of mistake with two different outcomes. Both now
          stop the run and name the file.

        """
        (tmp_path / "pyproject.toml").write_text(config)
        with _scanned([]):
            assert cmd_policy(path=str(tmp_path)) == 2
        err = capsys.readouterr().err
        assert [fragment for fragment in fragments if fragment not in err] == []

    def test_unreadable_pyproject_exits_two_naming_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ``pyproject.toml`` within reach that fails to parse is a usage error, not a silent reset to defaults.

        A syntax slip in the file used to read as "no ``[tool.pydeprecate]`` here", so the gate ran with the
        built-in rules and passed a wrapper the project's own stricter window would have rejected. Exit 2 with the
        file named keeps a broken configuration from masquerading as a clean policy run.
        """
        broken = tmp_path / "pyproject.toml"
        broken.write_text("[tool.pydeprecate.policy\nmin-grace = oops\n")
        with _scanned([_POLICY_VIOLATION]):
            assert cmd_policy(path=str(tmp_path)) == 2
        assert f"Cannot read {broken}" in capsys.readouterr().err

    def test_unknown_pyproject_key_warns(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """An unrecognised key in the table is reported on stderr instead of being ignored.

        ``min_grace`` (underscore) is the likeliest typo; without the warning it would leave the built-in window in
        force while the author believes they configured a different one.
        """
        (tmp_path / "pyproject.toml").write_text('[tool.pydeprecate.policy]\nmin_grace = "1"\n')
        with _scanned([]):
            assert cmd_policy(path=str(tmp_path)) == 0
        captured = capsys.readouterr()
        assert "`min_grace`" in captured.err
        assert "min-grace=0.3 (built-in)" in captured.out

    def test_bare_module_name_ignores_cwd_pyproject(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A module *name* never triggers the ``pyproject.toml`` walk-up from the current directory.

        Running ``pydeprecate policy somepkg`` from inside an unrelated checkout must not adopt that checkout's
        policy — the same guard version auto-detection applies to a bare name.
        """
        (tmp_path / "pyproject.toml").write_text("[tool.pydeprecate.policy]\nmessage-required = false\n")
        monkeypatch.chdir(tmp_path)
        with _scanned([_POLICY_VIOLATION]):
            assert cmd_policy(path="some_module") == 1
        assert "(built-in)" in capsys.readouterr().out

    @patch("deprecate._cli.config._is_package_available", return_value=False)
    def test_missing_toml_parser_warns(
        self, mock_available: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """With no TOML parser installed, a reachable ``pyproject.toml`` is reported as ignored, not read silently.

        On Python 3.9-3.10 without the ``audit`` extra there is no ``tomllib``; a configured-but-unread policy is
        the silent no-op the advisory exists to expose, and it names the extra that fixes it.
        """
        (tmp_path / "pyproject.toml").write_text("[tool.pydeprecate.policy]\nmessage-required = false\n")
        with _scanned([_POLICY_VIOLATION]):
            assert cmd_policy(path=str(tmp_path)) == 1
        assert "pyDeprecate[audit]" in capsys.readouterr().err


class TestIncludeMembersFlag:
    """Every scanning subcommand forwards ``include_members`` to its one scan."""

    @pytest.mark.parametrize(
        ("command", "kwargs"),
        [
            pytest.param(cmd_check, {}, id="check"),
            pytest.param(cmd_expiry, {"version": "1.0"}, id="expiry"),
            pytest.param(cmd_policy, {}, id="policy"),
            pytest.param(cmd_chains, {}, id="chains"),
            pytest.param(cmd_all, {"version": "1.0"}, id="all"),
            pytest.param(cmd_status, {"version": "1.0"}, id="status"),
        ],
    )
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_opt_out_reaches_scan(self, mock_find: MagicMock, command: Callable[..., int], kwargs: dict) -> None:
        """``include_members=False`` narrows the scan itself, for every subcommand.

        A project whose class members carry deprecations it does not want gated yet (a framework's overridable hooks,
        say) must be able to run any gate on module-level wrappers only, not just render a narrower ``status`` table
        while ``expiry`` and ``all`` still fail on the members.

        """
        command(path="some_module", include_members=False, **kwargs)
        mock_find.assert_called_once_with(
            "some_module", recursive=True, include_members=False, exclude=[], include_pep702=False
        )


class TestIncludePep702Flag:
    """``status`` forwards ``include_pep702`` to its scan; it is off by default."""

    @pytest.mark.parametrize("include_pep702", [False, True])
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_flag_reaches_scan(self, mock_find: MagicMock, include_pep702: bool) -> None:
        """``include_pep702=True`` asks the scan for PEP 702-only symbols; the default leaves them out.

        A team migrating from ``warnings.deprecated`` wants one inventory of everything deprecated, including symbols
        that carry no pyDeprecate schedule yet. ``status`` is the inventory command, so the opt-in must reach the
        scan itself rather than filter rows after it.

        """
        cmd_status(path="some_module", version="1.0", include_pep702=include_pep702)
        mock_find.assert_called_once_with(
            "some_module", recursive=True, include_members=True, exclude=[], include_pep702=include_pep702
        )


_LIST_LITERAL_EXCLUDE = '["pkg.tests", "pkg.legacy"]'


class TestInvalidExcludeExitsTwo:
    """A malformed ``--exclude`` is a usage error (exit 2) for every subcommand, before anything is scanned."""

    @pytest.mark.parametrize(
        "command",
        [
            pytest.param(cmd_check, id="check"),
            pytest.param(cmd_expiry, id="expiry"),
            pytest.param(cmd_policy, id="policy"),
            pytest.param(cmd_chains, id="chains"),
            pytest.param(cmd_all, id="all"),
            pytest.param(cmd_status, id="status"),
        ],
    )
    @patch("deprecate._cli.scan.find_deprecation_wrappers")
    def test_list_literal_exclude_exits_two(
        self, mock_find: MagicMock, command: Callable[..., int], capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A list literal passed as ``--exclude`` is refused with the comma-separated hint and nothing is scanned.

        ``--exclude='[a, b]'`` would become one pattern that matches nothing, leaving the scan silently unexcluded
        while the author believes two packages are skipped; every subcommand must reject it the same way.

        """
        assert command(path="some_module", exclude=_LIST_LITERAL_EXCLUDE) == 2
        assert f"Invalid `--exclude` value `{_LIST_LITERAL_EXCLUDE}`" in capsys.readouterr().err
        mock_find.assert_not_called()

    def test_policy_reads_exclude_from_malformed_pyproject_list(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``policy`` rejects an ``exclude`` in ``[tool.pydeprecate]`` that is not a list of strings with exit 2."""
        (tmp_path / "pyproject.toml").write_text("[tool.pydeprecate]\nexclude = [1, 2]\n")
        pkg = _write_pkg(tmp_path, "mypkg", "")

        assert cmd_policy(path=str(pkg)) == 2
        assert "Invalid `exclude` value" in capsys.readouterr().err


class TestPolicyWithoutPackaging:
    """``policy`` without the optional ``packaging`` library skips the grace rule instead of failing."""

    @pytest.mark.parametrize(
        ("wrapper", "expected", "report"),
        [
            pytest.param(
                _POLICY_CLEAN, 0, "No deprecation policy violations found.", id="packaging-missing-exits-zero"
            ),
            pytest.param(
                _POLICY_VIOLATION, 1, "[message-required]", id="packaging-missing-keeps-message-required-blocking"
            ),
        ],
    )
    def test_message_required_still_runs(
        self,
        wrapper: DeprecationWrapperInfo,
        expected: int,
        report: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A missing optional dependency skips the grace-window rule but not missing migration guidance.

        A base-install CI job lacks ``packaging`` while still using the packaging-free message rule. It is told which
        version rule was skipped and what to install, and still fails when a wrapper names no replacement.

        """
        monkeypatch.setitem(sys.modules, "packaging.version", None)

        with _scanned([wrapper]):
            result = cmd_policy(path="some_module")

        captured = capsys.readouterr()
        assert result == expected
        assert report in captured.out
        assert "`min-grace`" in captured.err
        assert "pyDeprecate[audit]" in captured.err

    def test_grace_only_policy_is_advisory_exit_zero(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """With ``message_required`` off, the only rule left needs ``packaging``: it is skipped, exit 0, gap printed.

        A base-install CI job (no ``pyDeprecate[audit]``) running ``policy --no-message-required`` has nothing it can
        check; it must be told which rule did not run and how to enable it, and must not fail or claim a clean pass.
        ``packaging.version`` is made unimportable, the import the grace-window rule performs.

        """
        wrapper = DeprecationWrapperInfo(
            module="mod",
            function="fn",
            deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="1.1", target=TargetMode.NOTIFY),
        )
        monkeypatch.setitem(sys.modules, "packaging.version", None)

        with _scanned([wrapper]):
            result = cmd_policy(path="some_module", message_required=False)

        captured = capsys.readouterr()
        assert result == 0
        assert "pydeprecate gap: " in captured.err
        assert "`min-grace`" in captured.err
        assert "pyDeprecate[audit]" in captured.err
        assert "No deprecation policy violations found." not in captured.out


# One wrapper that names its replacement, so `message-required` passes it; its versions are filled in per test.
_VERSIONED_WRAPPER_INIT = """\
from deprecate import deprecated


def new_fn(x: int) -> int:
    return x


@deprecated(target=new_fn, {versions})
def old_fn(x: int) -> int:
    pass
"""
#: A renamed dataclass field with the given version keywords; its hooks share one schedule.
_FIELD_RENAME_INIT = """\
from dataclasses import dataclass

from deprecate import deprecated_fields


@deprecated_fields({{"weight": "mass"}}, {versions})
@dataclass
class Parcel:
    mass: float = 0.0
"""
#: Separate field renames with the same invalid version and different hook finding IDs.
_STACKED_FIELD_RENAME_INIT = """\
from dataclasses import dataclass

from deprecate import deprecated_fields


@deprecated_fields({"weight": "mass"}, deprecated_in="first", remove_in="2.0")
@deprecated_fields({"length": "span"}, deprecated_in="first", remove_in="2.0")
@dataclass
class Parcel:
    mass: float = 0.0
    span: float = 0.0
"""
#: The same field rename on a private class, and a public subclass that serves it from another module.
_PRIVATE_FIELD_RENAME = _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="2.0"').replace(
    "class Parcel", "class _Parcel"
)
_PRIVATE_FIELD_SUBCLASS = "from ._base import _Parcel\n\n\nclass Parcel(_Parcel):\n    pass\n"
#: A class whose members the source alone does not settle: a decorator may replace it, or its base is computed.
_FIELD_RENAME_UNKNOWN_DECORATOR = (
    _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="2.0"')
    .replace("@deprecated_fields", "@register\n@deprecated_fields")
    .replace("\n\n\n", "\n\n\ndef register(cls):\n    return cls\n\n\n", 1)
)
_FIELD_RENAME_UNKNOWN_BASE = (
    _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="2.0"')
    .replace("class Parcel:", "class Parcel(Base):")
    .replace("\n\n\n", '\n\nBase = type("Base", (), {})\n\n\n', 1)
)
# Per mistyped version field: the wrapper's version keywords and the gap kind its skip is recorded as.
_MISTYPED_VERSIONS = [
    pytest.param('deprecated_in="1.0", remove_in="next-release"', "remove_in not PEP 440", id="remove_in"),
    pytest.param('deprecated_in="first", remove_in="2.0"', "deprecated_in not PEP 440", id="deprecated_in"),
]


def _pkg_with_versions(tmp_path: Path, versions: str) -> Path:
    """Create ``versionpkg`` holding one forwarding wrapper declared with the keyword arguments *versions*."""
    return _write_pkg(tmp_path, "versionpkg", _VERSIONED_WRAPPER_INIT.format(versions=versions))


@_requires_packaging
class TestPolicyVersionGaps:
    """A version ``min-grace`` cannot parse is a gap of the ``policy`` run, so strict mode fails on it."""

    @pytest.mark.parametrize(
        ("strict", "exit_code"),
        [
            pytest.param(True, 1, id="strict"),
            pytest.param(False, 0, id="lax"),
        ],
    )
    @pytest.mark.parametrize("static", [False, True])
    @pytest.mark.parametrize(("versions", "gap_kind"), _MISTYPED_VERSIONS)
    def test_unparsable_version_is_a_gap(
        self,
        versions: str,
        gap_kind: str,
        static: bool,
        strict: bool,
        exit_code: int,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A mistyped ``deprecated_in`` or ``remove_in`` records one gap; only a strict run fails, on that gap alone.

        The wrapper names its replacement and breaks no rule, but ``min-grace`` cannot measure its grace window: the
        audit layer only warns, and the audited package may silence that warning. ``policy --strict`` must not pass
        this incomplete audit, whether the package is imported or read with ``--static``, and a lax run must report
        the gap without failing.

        """
        pkg = _pkg_with_versions(tmp_path, versions)
        field = gap_kind.split()[0]

        with pytest.warns(UserWarning, match=f"unparsable `{field}`"):
            result = cmd_policy(path=str(pkg), strict=strict, static=static)

        captured = capsys.readouterr()
        assert result == exit_code
        assert captured.err.count(f"pydeprecate gap: {gap_kind}: ") == 1
        assert "so its `min-grace` grace window was not checked." in captured.err
        assert captured.err.count("Strict mode: 1 gap(s) fail this run.") == int(strict)
        assert "No deprecation policy violations found." in captured.out

    @pytest.mark.parametrize("static", [False, True])
    @pytest.mark.parametrize(
        ("versions", "kind"),
        [
            pytest.param('deprecated_in="first", remove_in="2.0"', "deprecated_in not PEP 440", id="invalid"),
            pytest.param('deprecated_in="1.0", remove_in="1!2.0"', "epoch change", id="epoch"),
        ],
    )
    def test_warning_errors_still_record_gaps(
        self, versions: str, kind: str, static: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Strict policy reports skipped checks even when warnings are errors.

        An audited package can configure warning filters; both imported and static scans must complete and record
        the unmeasurable grace window rather than letting that configuration abort the gate.

        """
        pkg = _pkg_with_versions(tmp_path, versions)
        with warnings.catch_warnings(), _record_run() as record:
            warnings.simplefilter("error", UserWarning)
            result = cmd_policy(path=str(pkg), strict=True, static=static)

        assert result == 1
        assert [gap.kind.value for gap in record.gaps] == [kind]
        assert f"pydeprecate gap: {kind}:" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("versions", "min_grace"),
        [
            pytest.param('deprecated_in="1.0"', _FROM_PYPROJECT, id="remove_in-unset"),
            pytest.param('deprecated_in="1.0", remove_in="next-release"', None, id="grace-rule-off"),
        ],
    )
    def test_skipped_version_check_records_no_gap(
        self, versions: str, min_grace: _ConfigFlag, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A strict run passes when no version was skipped: one is deliberately unset, or ``min-grace`` is off.

        A deprecation without a scheduled removal is a valid choice, not a gap; and with the grace-window rule
        switched off no version is parsed at all, so a mistyped one cannot leave anything unchecked.

        """
        pkg = _pkg_with_versions(tmp_path, versions)

        result = cmd_policy(path=str(pkg), strict=True, min_grace=min_grace)

        captured = capsys.readouterr()
        assert result == 0
        assert "pydeprecate gap: " not in captured.err

    @pytest.mark.parametrize(
        ("version", "detail"),
        [
            pytest.param("1.5", "so its removal deadline was not checked.", id="expiry-ran"),
            pytest.param(None, "so its `min-grace` grace window was not checked.", id="expiry-skipped"),
        ],
    )
    def test_all_names_a_mistyped_removal_once(
        self, version: Optional[str], detail: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``all`` records one ``remove_in`` gap per wrapper, from whichever of its checks reached the wrapper first.

        ``all`` runs ``expiry`` and then ``policy`` on one scan, and both skip a mistyped ``remove_in``. When the
        expiry check ran it has already named the wrapper, and a second line would report one cause twice; when it
        could not run (no version resolved) it named nobody, so the policy pass records the gap itself.

        """
        pkg = _pkg_with_versions(tmp_path, 'deprecated_in="1.0", remove_in="next-release"')

        with pytest.warns(UserWarning, match="unparsable `remove_in`"):
            cmd_all(path=str(pkg), version=version)

        err = capsys.readouterr().err
        assert err.count("pydeprecate gap: remove_in not PEP 440: ") == 1
        assert detail in err

    def test_all_names_a_mistyped_deprecation_version(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """``all`` records a mistyped ``deprecated_in`` from its policy pass, the one check that reads that field.

        The expiry check never looks at ``deprecated_in``, so nothing else names the wrapper; without the gap a strict
        ``all`` would pass although the grace window was never measured.

        """
        pkg = _pkg_with_versions(tmp_path, 'deprecated_in="first", remove_in="2.0"')

        with pytest.warns(UserWarning, match="unparsable `deprecated_in`"):
            result = cmd_all(path=str(pkg), version="1.5", strict=True)

        err = capsys.readouterr().err
        assert result == 1
        assert err.count("pydeprecate gap: deprecated_in not PEP 440: ") == 1


# Two wrappers past their removal at version 2.0, defined in the package's `__init__`.
_TWO_EXPIRED_INIT = """\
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


def _pkg_with_two_expired(tmp_path: Path, pyproject: str = "") -> Path:
    """Create ``mypkg`` with two expired wrappers, with an optional ``pyproject.toml`` beside it."""
    pkg = _write_pkg(tmp_path, "mypkg", _TWO_EXPIRED_INIT)
    if pyproject:
        (tmp_path / "pyproject.toml").write_text(pyproject)
    return pkg


def _write_baseline(path: Path, ids: list[str]) -> Path:
    """Write a baseline report at *path* accepting *ids*, in the report layout this pyDeprecate writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    report = {"schema": _REPORT_SCHEMA, "findings": [{"id": item} for item in ids]}
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


#: The ids of both findings of ``_TWO_EXPIRED_INIT`` at version 2.0.
_TWO_EXPIRED_IDS = ["expired:mypkg:old_fn", "expired:mypkg:mid_fn"]


class TestSuppression:
    """``--ignore`` and ``--baseline`` accept known findings: not printed, counted or gated on, but reported."""

    @pytest.mark.parametrize(
        ("extra_source", "entry", "reported", "hidden"),
        [
            # A team accepts one overdue removal while it lands the migration, without excluding the whole module.
            pytest.param("", "expired:mypkg:mid_fn", "mypkg.old_fn", ("mypkg.mid_fn",), id="flag"),
            # An alias added while a rename settles sorts before the wrapper's own name. It used to take over the
            # finding id, so the entry silently stopped matching and an accepted finding failed the gate again.
            pytest.param(
                "\na_mid_alias = mid_fn\n",
                "expired:mypkg:mid_fn",
                "mypkg.old_fn",
                ("mypkg.mid_fn", "mypkg.a_mid_alias"),
                id="entry-survives-unrelated-alias",
            ),
            # ``[m]ypkg`` is a module glob that begins with ``[``; the guard refusing ``["a:b"]`` must accept it.
            pytest.param("", "[m]ypkg:old_fn", "mypkg.mid_fn", ("mypkg.old_fn",), id="character-class-glob"),
        ],
    )
    def test_ignore_entry_suppresses_one_finding(
        self,
        extra_source: str,
        entry: str,
        reported: str,
        hidden: tuple[str, ...],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An ignored expired wrapper leaves the other one failing the gate and is counted as suppressed.

        The package holds two overdue wrappers and the ``ignore`` entry names one of them.

        """
        pkg = _write_pkg(tmp_path, "mypkg", _TWO_EXPIRED_INIT + extra_source)
        result = cmd_expiry(str(pkg), version="2.0", ignore=[entry])
        out = capsys.readouterr().out
        assert result == 1
        assert reported in out
        assert [name for name in hidden if name in out] == []
        assert "1 expired wrapper(s) found." in out
        assert "1 finding(s) suppressed (ignore: 1, baseline: 0)." in out

    @pytest.mark.parametrize(
        "ignore_value",
        [
            pytest.param('["mypkg:*"]', id="list"),
            pytest.param('"mypkg:*"', id="single-string"),
        ],
    )
    def test_all_suppressed_passes(self, ignore_value: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """With every finding accepted the gate passes and says nothing was found, plus the suppressed count.

        Suppressed findings must never fail the run, or the escape hatch would not let the gate go green. A project
        with one accepted pattern may write ``ignore`` as a single string rather than a one-item list.

        """
        pkg = _pkg_with_two_expired(tmp_path, f"[tool.pydeprecate]\nignore = {ignore_value}\n")
        result = cmd_expiry(str(pkg), version="2.0")
        out = capsys.readouterr().out
        assert result == 0
        assert "No expired deprecated wrappers found." in out
        assert "2 finding(s) suppressed (ignore: 2, baseline: 0)." in out

    @pytest.mark.parametrize(
        ("pyproject", "kwargs"),
        [
            pytest.param('[tool.pydeprecate]\nignore = ["mypkg:*"]\n', {"ignore": [""]}, id="ignore"),
            pytest.param('[tool.pydeprecate]\nbaseline = "baseline.json"\n', {"baseline": ""}, id="baseline"),
        ],
    )
    def test_empty_flag_switches_pyproject_setting_off(self, pyproject: str, kwargs: dict, tmp_path: Path) -> None:
        """``--ignore=`` and ``--baseline=`` (empty values) drop the ``pyproject.toml`` setting for one run.

        An audit step that must see every finding, accepted or not, overrides the project's ignore list or baseline
        without editing it; both findings the setting would accept fail the gate again.

        """
        _write_baseline(tmp_path / "baseline.json", _TWO_EXPIRED_IDS)
        pkg = _pkg_with_two_expired(tmp_path, pyproject)
        assert cmd_expiry(str(pkg), version="2.0", **kwargs) == 1

    @pytest.mark.parametrize(
        "baseline_root",
        [
            pytest.param("", id="relative-to-pyproject"),
            pytest.param("{root}/", id="absolute"),
        ],
    )
    def test_pyproject_baseline_is_found(
        self, baseline_root: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ``baseline`` path in ``pyproject.toml`` is found whatever the working directory: relative or absolute.

        CI may run the gate from another directory; a committed baseline given relative to the ``pyproject.toml`` must
        still be found, and so must one a CI job points at by its absolute path.

        """
        _write_baseline(tmp_path / "ci" / "baseline.json", _TWO_EXPIRED_IDS)
        location = baseline_root.format(root=tmp_path.as_posix()) + "ci/baseline.json"
        pkg = _pkg_with_two_expired(tmp_path, f"[tool.pydeprecate]\nbaseline = '{location}'\n")
        result = cmd_expiry(str(pkg), version="2.0")
        assert result == 0
        assert "2 finding(s) suppressed (ignore: 0, baseline: 2)." in capsys.readouterr().out

    def test_report_names_what_suppressed_each_finding(self, tmp_path: Path) -> None:
        """The report tells an ignored finding from a baseline one and counts the entries of each that matched nothing.

        A team accepts one overdue removal by an ignore entry and another through its baseline, and both lists carry an
        entry that no longer names anything. The report must say which mechanism accepted which finding, so a reviewer
        knows where to remove it once fixed, and count the unused entries of each list.

        """
        baseline = _write_baseline(tmp_path / "baseline.json", ["expired:mypkg:old_fn", "expired:mypkg:removed_fn"])
        pkg = _pkg_with_two_expired(tmp_path)
        ignore = ["expired:mypkg:mid_fn", "expired:mypkg:never_fn"]

        with _record_run() as record:
            record.command = "expiry"
            result = cmd_expiry(str(pkg), version="2.0", ignore=ignore, baseline=str(baseline))
        report = _build_report(record, result)

        assert result == 0
        assert {item["subject"]["symbol"]: item["suppressed_by"] for item in report["suppressed"]} == {
            "mid_fn": {"kind": "ignore", "entry": "expired:mypkg:mid_fn"},
            "old_fn": {"kind": "baseline", "entry": "expired:mypkg:old_fn"},
        }
        assert (report["summary"]["ignore_unmatched"], report["summary"]["baseline_unmatched"]) == (1, 1)

    @pytest.mark.parametrize(
        "command",
        [
            pytest.param(cmd_expiry, id="version-unresolved"),
            pytest.param(cmd_check, id="rule-not-evaluated"),
        ],
    )
    def test_baseline_ids_of_an_unchecked_rule_are_not_stale(
        self, command: Callable[..., int], tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Baseline ids of a rule the run did not check are neither counted nor reported as unmatched.

        The same baseline serves every gate. ``check`` never evaluates expiry, and an ``expiry`` run whose package
        version cannot be resolved skips the comparison; in both the ``expired`` ids simply had no chance to match, and
        calling them stale would push the team to regenerate a baseline that drops findings it still accepts.

        """
        baseline = _write_baseline(tmp_path / "baseline.json", ["expired:mypkg:old_fn", "expired:mypkg:removed_fn"])
        pkg = _pkg_with_two_expired(tmp_path)

        with _record_run() as record:
            result = command(str(pkg), baseline=str(baseline))

        assert result == 0
        assert record.baseline_unmatched == 0
        assert "baseline entr" not in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("stale_ids", "count_phrase"),
        [
            pytest.param(["expired:mypkg:removed_fn"], "1 baseline entry matches", id="one"),
            pytest.param(["expired:mypkg:removed_fn", "expired:mypkg:gone_fn"], "2 baseline entries match", id="two"),
        ],
    )
    def test_stale_baseline_entry_is_reported(
        self, stale_ids: list[str], count_phrase: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Baseline ids that match no finding get one stderr advisory, worded for their count, and never fail the run.

        After a wrapper is removed its baseline entry is dead weight. The run cannot tell that apart from an id a
        narrowed scan never reached, so the advisory names both causes and asks for a regeneration from a full-scope
        run, never from the narrowed one that would drop accepted findings. One entry and several read as a sentence.

        """
        baseline = _write_baseline(tmp_path / "baseline.json", [*_TWO_EXPIRED_IDS, *stale_ids])
        pkg = _pkg_with_two_expired(tmp_path)
        result = cmd_expiry(str(pkg), version="2.0", baseline=str(baseline))
        assert result == 0
        assert (
            f"pydeprecate: {count_phrase} no finding of this run (stale, or outside a narrowed scan); regenerate the"
            " baseline from a full-scope run." in capsys.readouterr().err
        )

    @pytest.mark.parametrize(
        ("pyproject", "kwargs", "message"),
        [
            pytest.param(
                '[tool.pydeprecate]\nignore = ["mypkg"]\n',
                {},
                "Invalid ignore entry `mypkg` from `[tool.pydeprecate]` in ",
                id="pyproject-entry-without-symbol",
            ),
            pytest.param(
                "[tool.pydeprecate]\nignore = [1]\n", {}, "Invalid `ignore` value `[1]`", id="pyproject-not-strings"
            ),
            pytest.param(
                "", {"ignore": ["nonsense"]}, "Invalid ignore entry `nonsense` from `--ignore`", id="flag-entry"
            ),
            pytest.param(
                "",
                {"ignore": ['["expired:mypkg:old_fn"]']},
                'Invalid `--ignore` value `["expired:mypkg:old_fn"]`; pass comma-separated entries',
                id="flag-list-literal",
            ),
            pytest.param(
                "",
                {"ignore": ['["expired:mypkg:old_fn", "mypkg:mid_fn"]']},
                'Invalid `--ignore` value `["expired:mypkg:old_fn", "mypkg:mid_fn"]`; pass comma-separated entries',
                id="flag-two-element-list-literal",
            ),
            pytest.param(
                "",
                {"ignore": ["mypkg:old_fn", "('mypkg:mid_fn',)"]},
                "Invalid `--ignore` value `('mypkg:mid_fn',)`; pass comma-separated entries",
                id="flag-tuple-literal-after-valid-entry",
            ),
            pytest.param(
                "[tool.pydeprecate]\nignore = ['[\"mypkg:old_fn\"]']\n",
                {},
                'Invalid `ignore` entry `["mypkg:old_fn"]` from `[tool.pydeprecate]` in ',
                id="pyproject-list-literal-item",
            ),
            pytest.param(
                "[tool.pydeprecate]\nbaseline = 3\n", {}, "Invalid `baseline` value `3`", id="baseline-not-a-path"
            ),
            pytest.param(
                "",
                {"baseline": "missing.json"},
                "Baseline missing.json cannot be read (",
                id="baseline-missing",
            ),
        ],
    )
    def test_malformed_setting_exits_two_before_scanning(
        self,
        pyproject: str,
        kwargs: dict,
        message: str,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A malformed ignore list or baseline is a usage error that stops the run before any import.

        A suppression that silently failed to load would let the gate run with nothing accepted, or worse, with the
        author believing a finding is accepted that is not.

        """
        pkg = _pkg_with_two_expired(tmp_path, pyproject)
        result = cmd_expiry(str(pkg), version="2.0", **kwargs)
        captured = capsys.readouterr()
        assert result == 2
        assert message in captured.err
        assert "Scanning:" not in captured.out


# Per gate subcommand, the keyword arguments that pin its version, so a package of the test leaves exactly one gap.
_GATE_COMMANDS = [
    pytest.param(cmd_check, {}, id="check"),
    pytest.param(cmd_expiry, {"version": "1.0"}, id="expiry"),
    pytest.param(cmd_policy, {}, id="policy"),
    pytest.param(cmd_chains, {}, id="chains"),
    pytest.param(cmd_all, {"version": "1.0"}, id="all"),
]


def _pkg_with_broken_submodule(tmp_path: Path, pyproject: str = "") -> Path:
    """Create ``mypkg`` whose ``broken`` submodule raises on import, with an optional ``pyproject.toml`` beside it."""
    pkg = _write_pkg(tmp_path, "mypkg", "")
    (pkg / "broken.py").write_text(_BROKEN_SUBMODULE)
    if pyproject:
        (tmp_path / "pyproject.toml").write_text(pyproject)
    return pkg


@pytest.mark.filterwarnings("ignore:audit. skipped mypkg.broken:UserWarning")
class TestStrictMode:
    """``--strict`` fails a gate run that recorded any gap; ``pyproject.toml`` can switch it on."""

    @pytest.mark.parametrize(
        ("strict_kwargs", "failures"),
        [
            pytest.param({"strict": True}, 1, id="strict"),
            pytest.param({}, 0, id="not-strict"),
        ],
    )
    @pytest.mark.parametrize(("command", "kwargs"), _GATE_COMMANDS)
    def test_gap_fails_only_strict_run(
        self,
        command: Callable[..., int],
        kwargs: dict,
        strict_kwargs: dict[str, bool],
        failures: int,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A submodule that cannot be imported fails a strict run with exit 1 and one ``Strict mode`` line.

        The CI job's environment lacks a dependency of one submodule, so the scan skipped it and found nothing wrong
        in the rest. The gate must not pass a partial audit in strict mode, also when the subcommand is called
        directly rather than through ``cli()``: the skipped submodule is recorded as a gap of the scan itself. Without
        strict mode the gap is reported and the run passes, so upgrading never turns a green gate red on its own.

        """
        pkg = _pkg_with_broken_submodule(tmp_path)
        result = command(str(pkg), **strict_kwargs, **kwargs)
        err = capsys.readouterr().err
        assert result == failures
        assert "pydeprecate gap: module not audited: mypkg.broken: RuntimeError(" in err
        assert err.count("Strict mode: 1 gap(s) fail this run.") == failures
        assert err.count("Strict mode") == failures

    @pytest.mark.parametrize(
        ("kwargs", "failures"),
        [
            # A project declares its gate once, so the pre-commit hook and the CI step need no ``--strict``.
            pytest.param({}, 1, id="pyproject-switches-strict-on"),
            # An advisory CI step of that project switches it off for one run.
            pytest.param({"strict": False}, 0, id="no-strict-overrides-pyproject"),
        ],
    )
    def test_pyproject_strict_applies_until_overridden(
        self, kwargs: dict, failures: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``strict = true`` in ``[tool.pydeprecate]`` makes a run strict unless ``--no-strict`` is typed."""
        pkg = _pkg_with_broken_submodule(tmp_path, "[tool.pydeprecate]\nstrict = true\n")
        result = cmd_check(str(pkg), **kwargs)
        err = capsys.readouterr().err
        assert result == failures
        assert err.count("Strict mode: 1 gap(s) fail this run.") == failures
        assert err.count("Strict mode") == failures

    def test_clean_strict_run_passes(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """A strict run that recorded no gap passes and prints no ``Strict mode`` line.

        Strict mode adds a failure reason; it never fails a complete audit that found nothing.

        """
        pkg = _write_pkg(tmp_path, "mypkg", "")
        result = cmd_check(str(pkg), strict=True)
        assert result == 0
        assert "Strict mode" not in capsys.readouterr().err

    def test_malformed_pyproject_value_exits_two_before_scanning(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ``strict`` value that is not a boolean is a usage error naming the value and its file; nothing is scanned.

        ``strict = "yes"`` reads as true to a person but configures nothing to a parser that wants a boolean; the run
        must stop before importing the package rather than guess.

        """
        pkg = _pkg_with_broken_submodule(tmp_path, '[tool.pydeprecate]\nstrict = "yes"\n')
        result = cmd_check(str(pkg))
        captured = capsys.readouterr()
        assert result == 2
        assert "Invalid `strict` value `yes` from `[tool.pydeprecate]` in " in captured.err
        assert "Scanning:" not in captured.out

    @pytest.mark.parametrize(
        "pyproject",
        [
            pytest.param("", id="no-pyproject"),
            pytest.param("[tool.pydeprecate]\nstrict = true\n", id="pyproject-also-strict"),
        ],
    )
    def test_typed_strict_with_exit_zero_exits_two(
        self, pyproject: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``--strict`` typed together with ``--exit-zero`` is a usage error naming the flag as the source of strict.

        ``--exit-zero`` passes every run, so with a strict mode the caller asked for on this very command line one of
        the two would silently do nothing; the run refuses to start instead of picking one. A ``strict = true`` that
        the file also holds changes nothing: the typed flag is what the caller meant.

        """
        pkg = _pkg_with_broken_submodule(tmp_path, pyproject)
        result = cmd_check(str(pkg), exit_zero=True, strict=True)
        captured = capsys.readouterr()
        assert result == 2
        assert "Strict mode (from `--strict`) and `--exit-zero` contradict each other" in captured.err
        assert "drop one of them" in captured.err
        assert "Scanning:" not in captured.out

    @pytest.mark.parametrize(("command", "kwargs"), _GATE_COMMANDS)
    def test_exit_zero_overrides_pyproject_strict(
        self, command: Callable[..., int], kwargs: dict, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A typed ``--exit-zero`` switches off a ``strict = true`` that only ``pyproject.toml`` set, with one note.

        A project that declares ``strict = true`` for its local and pre-commit runs also has an advisory CI job whose
        GitHub Action runner appends ``--exit-zero`` and nothing else. That job must report its gaps and pass rather
        than exit 2, and the run says on stderr, once, that the file's strict mode was disabled.

        """
        pkg = _pkg_with_broken_submodule(tmp_path, "[tool.pydeprecate]\nstrict = true\n")
        result = command(str(pkg), exit_zero=True, **kwargs)
        err = capsys.readouterr().err
        assert result == 0
        assert err.count("Strict mode (from `[tool.pydeprecate]` in ") == 1
        assert "is disabled by `--exit-zero` for this run." in err
        assert "pydeprecate gap: module not audited: mypkg.broken" in err
        assert "Strict mode:" not in err

    def test_exit_zero_with_explicit_no_strict_prints_no_note(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``--no-strict --exit-zero`` against a strict file is already unambiguous, so it prints no note.

        The caller switched strict off themselves; saying the file's strict mode was disabled would be noise.

        """
        pkg = _pkg_with_broken_submodule(tmp_path, "[tool.pydeprecate]\nstrict = true\n")
        result = cmd_check(str(pkg), exit_zero=True, strict=False)
        err = capsys.readouterr().err
        assert result == 0
        assert "is disabled by" not in err


# ---------------------------------------------------------------------------
# `all --gate` and the baseline over several paths
# ---------------------------------------------------------------------------


class TestAllGate:
    """``all --gate``: the listed checks gate ``all`` exactly as their own subcommand does."""

    @pytest.mark.parametrize(
        ("gate", "expected", "header", "trailer"),
        [
            pytest.param(_FROM_PYPROJECT, 0, "[WARNING] Found deprecation policy violations:", True, id="advisory"),
            pytest.param(["policy"], 1, "[ERROR] Found deprecation policy violations:", False, id="gated"),
            pytest.param(["check,policy"], 1, "[ERROR] Found deprecation policy violations:", False, id="with-default"),
        ],
    )
    @patch("deprecate._cli.commands._status_table", return_value="")
    @patch("deprecate._cli.commands._expiry_findings", return_value=[])
    def test_policy_gate_turns_violations_into_errors(
        self,
        mock_expiry: MagicMock,
        mock_status: MagicMock,
        gate: object,
        expected: int,
        header: str,
        trailer: bool,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """With ``policy`` gated, ``all`` fails on a policy violation and prints it as an error without the trailer.

        One ``pydeprecate all --gate=policy`` step replaces an ``all`` step plus a ``policy`` step, scanning once; the
        output must then stop calling the violation advisory.

        """
        with _scanned([_POLICY_VIOLATION]), _record_run() as run:
            result = cmd_all(path="some_module", version="1.0", gate=gate)  # type: ignore[arg-type]
        out = capsys.readouterr().out
        assert result == expected
        assert header in out
        assert ("(advisory here" in out) is trailer
        assert ("policy" in run.options["gates"]) is not trailer

    @pytest.mark.parametrize(
        ("gate", "pyproject", "message"),
        [
            pytest.param(["bogus"], "", "Invalid `gate` value `bogus` from `--gate`", id="unknown-flag-value"),
            pytest.param(
                _FROM_PYPROJECT, "[tool.pydeprecate]\ngate = true\n", "Invalid `gate` value `True`", id="type"
            ),
            pytest.param(_FROM_PYPROJECT, '[tool.pydeprecate]\ngate = ["lint"]\n', "`lint`", id="unknown-in-file"),
        ],
    )
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_malformed_gate_exits_two(
        self,
        mock_find: MagicMock,
        gate: object,
        pyproject: str,
        message: str,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An unknown check or a non-list ``gate`` value is a usage error before anything is scanned.

        An unknown name such as ``lint``, or a misspelt ``policy``, would otherwise gate on nothing new while the author
        believes the policy is enforced.

        """
        pkg = _project(tmp_path / "a", "mypkg", pyproject=pyproject)
        result = cmd_all(path=str(pkg), version="1.0", gate=gate)  # type: ignore[arg-type]
        assert result == 2
        assert message in capsys.readouterr().err
        mock_find.assert_not_called()

    def test_one_scan_per_path(self, tmp_path: Path) -> None:
        """``all --gate=policy`` over two packages imports each once and gates on both from those scans.

        The gate replaces a separate ``policy`` run, so the policy check must reuse the scan the other checks used
        instead of importing every package a second time.

        """
        counter_a = tmp_path / "a-count"
        counter_b = tmp_path / "b-count"
        instrument = (
            "from pathlib import Path\n"
            "def __dir__():\n"
            "    with Path(COUNTER).open('a') as stream: stream.write('x')\n"
            "    return list(globals())\n"
        )
        wrapper = _REMOVED_IN_TWO.replace('remove_in="2.0"', 'remove_in="1.0"')
        pkg_a = _project(tmp_path / "a", "pkg_a", body=f"COUNTER = {str(counter_a)!r}\n" + instrument + wrapper)
        pkg_b = _project(tmp_path / "b", "pkg_b", body=f"COUNTER = {str(counter_b)!r}\n" + instrument + wrapper)
        result = cmd_all(path=[str(pkg_a), str(pkg_b)], version="1.0", gate=["policy"])
        assert result == 1
        assert counter_a.read_text() == "x"
        assert counter_b.read_text() == "x"


def _pkg_with_files(pkg: Path, files: dict[str, str]) -> Path:
    """Create the package directory *pkg* holding *files* (file name -> source) and return it."""
    pkg.mkdir(parents=True)
    for name, source in files.items():
        (pkg / name).write_text(source)
    return pkg


@_requires_packaging
class TestStaleBaselineScope:
    """A baseline id reads as stale only for a rule the run evaluated in a module the run audited."""

    @pytest.mark.parametrize(
        ("extra_id", "stale"),
        [
            pytest.param("expired:pkg_a:removed_fn", 1, id="gone-from-audited-module"),
            pytest.param("expired:pkg_a.broken:gone_fn", 0, id="module-failed-to-import"),
            pytest.param("expired:other_pkg:old_fn", 0, id="package-not-scanned"),
        ],
    )
    def test_only_audited_modules_count(
        self, extra_id: str, stale: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An id of a module that failed to import, or of a package the run did not scan, is not stale.

        A monorepo shares one baseline across per-package runs, and a module missing a runtime dependency is not
        audited; telling the user to regenerate would drop accepted ids that the next full run fails on again.

        """
        pkg = _project(tmp_path / "a", "pkg_a", body=_REMOVED_IN_TWO, broken=True)
        baseline = _write_baseline(tmp_path / "baseline.json", ["expired:pkg_a:old_fn", extra_id])
        with _record_run() as run:
            result = cmd_expiry(path=str(pkg), version="3.0", baseline=str(baseline))
        assert result == 0
        assert run.baseline_unmatched == stale
        assert ("no finding of this run" in capsys.readouterr().err) is bool(stale)

    @patch("deprecate.audit._scan._walk_submodules", side_effect=OSError("unreadable package directory"))
    def test_ids_below_a_stopped_walk_are_not_stale(self, mock_walk: MagicMock, tmp_path: Path) -> None:
        """Ids of the submodules a stopped walk left unaudited are not stale, while an id of the package itself is.

        A recursive walk that stops early (an unreadable package directory) records ``pkg_a.*``: the package was
        audited, its submodules were not. An accepted ``pkg_a.sub`` finding had no chance to match and must not be
        called stale, but an id of ``pkg_a`` that matched nothing is still a stale entry worth reporting.

        """
        pkg = _project(tmp_path / "a", "pkg_a", body=_REMOVED_IN_TWO)
        ids = ["expired:pkg_a:old_fn", "expired:pkg_a.sub:gone_fn", "expired:pkg_a:removed_fn"]
        baseline = _write_baseline(tmp_path / "baseline.json", ids)
        with pytest.warns(UserWarning, match="stopped early"), _record_run() as run:
            result = cmd_expiry(path=str(pkg), version="3.0", baseline=str(baseline))
        assert result == 0
        assert [gap.detail.split(":", 1)[0] for gap in run.gaps] == ["pkg_a.*"]
        assert run.baseline_unmatched == 1

    @pytest.mark.filterwarnings("ignore:.*unparsable:UserWarning")
    @pytest.mark.filterwarnings("ignore:.*epoch change:UserWarning")
    @pytest.mark.parametrize(
        ("files", "command", "kwargs", "ids", "stale"),
        [
            pytest.param(
                {"__init__.py": _VERSIONED_WRAPPER_INIT.format(versions='deprecated_in="1.0", remove_in="next"')},
                cmd_expiry,
                {"version": "2.0"},
                ["expired:gappkg:old_fn"],
                0,
                id="remove_in-not-pep440",
            ),
            pytest.param(
                {"__init__.py": _VERSIONED_WRAPPER_INIT.format(versions='deprecated_in="first", remove_in="2.0"')},
                cmd_policy,
                {},
                ["min-grace:gappkg:old_fn", "message-required:gappkg:old_fn"],
                1,
                id="deprecated_in-not-pep440",
            ),
            pytest.param(
                {"__init__.py": _VERSIONED_WRAPPER_INIT.format(versions='deprecated_in="1.0", remove_in="1!2.0"')},
                cmd_policy,
                {},
                ["min-grace:gappkg:old_fn", "message-required:gappkg:old_fn"],
                1,
                id="epoch-change",
            ),
            pytest.param(
                {"__init__.py": _UNSETTLED_PKG},
                cmd_expiry,
                {"version": "3.0", "static": True},
                ["expired:gappkg:formatted_removal", "expired:gappkg:looked_up_target"],
                0,
                id="static-unsettled-setting",
            ),
            pytest.param(
                {"__init__.py": "", "a.py": "from .b import old\n", "b.py": "from .a import old\n"},
                cmd_expiry,
                {"version": "3.0", "static": True},
                ["expired:gappkg.a:old"],
                0,
                id="static-binding-in-an-import-cycle",
            ),
            pytest.param(
                {"__init__.py": _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="next"')},
                cmd_expiry,
                {"version": "2.0"},
                [
                    "expired:gappkg:[weight]Parcel.__init__",
                    "expired:gappkg:[weight]Parcel.__setstate__",
                    "expired:gappkg:Parcel.weight",
                ],
                0,
                id="field-rename-remove_in-not-pep440",
            ),
            pytest.param(
                {"__init__.py": _FIELD_RENAME_INIT.format(versions='deprecated_in="first", remove_in="2.0"')},
                cmd_policy,
                {},
                [
                    "min-grace:gappkg:[weight]Parcel.__init__",
                    "min-grace:gappkg:[weight]Parcel.__setstate__",
                    "min-grace:gappkg:Parcel.weight",
                    "message-required:gappkg:[weight]Parcel.__init__",
                ],
                1,
                id="field-rename-deprecated_in-not-pep440",
            ),
            pytest.param(
                {"__init__.py": _STACKED_FIELD_RENAME_INIT},
                cmd_policy,
                {},
                [
                    "min-grace:gappkg:[weight]Parcel.__init__",
                    "min-grace:gappkg:[weight]Parcel.__setstate__",
                    "min-grace:gappkg:Parcel.weight",
                    "min-grace:gappkg:[length]Parcel.__init__",
                    "min-grace:gappkg:[length]Parcel.__setstate__",
                    "min-grace:gappkg:Parcel.length",
                    "min-grace:gappkg:removed_wrapper",
                ],
                1,
                id="stacked-field-renames-same-invalid-version",
            ),
            pytest.param(
                {"__init__.py": _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="1!2.0"')},
                cmd_policy,
                {},
                [
                    "min-grace:gappkg:[weight]Parcel.__init__",
                    "min-grace:gappkg:[weight]Parcel.__setstate__",
                    "min-grace:gappkg:Parcel.weight",
                ],
                0,
                id="field-rename-epoch-change",
            ),
            pytest.param(
                {"__init__.py": _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in=str(2.0)')},
                cmd_expiry,
                {"version": "3.0", "static": True},
                [
                    "expired:gappkg:[weight]Parcel.__init__",
                    "expired:gappkg:[weight]Parcel.__setstate__",
                    "expired:gappkg:Parcel.weight",
                ],
                0,
                id="field-rename-static-unsettled-setting",
            ),
            pytest.param(
                {"__init__.py": "", "_base.py": _PRIVATE_FIELD_RENAME, "api.py": _PRIVATE_FIELD_SUBCLASS},
                cmd_expiry,
                {"version": "3.0", "static": True},
                [
                    "expired:gappkg.api:[weight]Parcel.__init__",
                    "expired:gappkg.api:[weight]Parcel.__setstate__",
                    "expired:gappkg.api:Parcel.weight",
                    "expired:gappkg.api:Parcel.removed_method",
                    "expired:gappkg.api:[weight]Removed.__init__",
                ],
                2,
                id="field-rename-static-private-base-in-another-module",
            ),
            pytest.param(
                {
                    "__init__.py": "",
                    "_base.py": _PRIVATE_FIELD_RENAME.replace('"mass"}', 'str("mass")}'),
                    "api.py": _PRIVATE_FIELD_SUBCLASS,
                },
                cmd_expiry,
                {"version": "3.0", "static": True},
                [
                    "expired:gappkg.api:[weight]Parcel.__init__",
                    "expired:gappkg.api:[weight]Parcel.__setstate__",
                    "expired:gappkg.api:Parcel.weight",
                    "expired:gappkg.api:Parcel.removed_method",
                    "expired:gappkg.api:[weight]Removed.__init__",
                ],
                2,
                id="field-rename-static-unreadable-private-base-in-another-module",
            ),
            pytest.param(
                {
                    "__init__.py": "",
                    "api.py": _PRIVATE_FIELD_RENAME
                    + "\ntry:\n    Parcel = _Parcel\nexcept RuntimeError:\n    Parcel = None\n",
                },
                cmd_expiry,
                {"version": "3.0", "static": True},
                [
                    "expired:gappkg.api:[weight]Parcel.__init__",
                    "expired:gappkg.api:[weight]Parcel.__setstate__",
                    "expired:gappkg.api:Parcel.weight",
                    "expired:gappkg.api:Parcel.removed_method",
                    "expired:gappkg:[weight]Parcel.__init__",
                ],
                2,
                id="field-rename-static-published-in-a-block",
            ),
            pytest.param(
                {"__init__.py": _FIELD_RENAME_UNKNOWN_DECORATOR},
                cmd_expiry,
                {"version": "3.0", "static": True},
                [
                    "expired:gappkg:[weight]Parcel.__init__",
                    "expired:gappkg:[weight]Parcel.__setstate__",
                    "expired:gappkg:Parcel.weight",
                    "expired:gappkg:Parcel.removed_method",
                ],
                1,
                id="field-rename-static-unknown-class-decorator",
            ),
            pytest.param(
                {"__init__.py": _FIELD_RENAME_UNKNOWN_BASE},
                cmd_expiry,
                {"version": "3.0", "static": True},
                [
                    "expired:gappkg:[weight]Parcel.__init__",
                    "expired:gappkg:[weight]Parcel.__setstate__",
                    "expired:gappkg:Parcel.weight",
                    "expired:gappkg:Parcel.removed_method",
                ],
                1,
                id="field-rename-static-unread-base",
            ),
        ],
    )
    def test_ids_of_a_wrapper_a_gap_skipped_are_not_stale(
        self,
        files: dict[str, str],
        command: Callable[..., int],
        kwargs: dict,
        ids: list[str],
        stale: int,
        tmp_path: Path,
    ) -> None:
        """An id of a rule a gap skipped for its wrapper is not stale, while an id of a rule that ran on it still is.

        A wrapper whose ``remove_in`` or ``deprecated_in`` is not PEP 440, whose grace window spans an epoch change, or
        whose setting or binding ``--static`` cannot read from the source is left out of the rule that needs it; the
        run names it in a gap. Its accepted finding had no chance to match, so telling the team to regenerate the
        baseline would drop an id the next run fails on again. ``message-required`` still runs on a wrapper whose
        version is mistyped, so its unmatched id stays stale. A field rename adds the old field names to the ids of its
        hooks, and the gap must name the hooks the same way. A static gap for a whole class covers its hooks and the
        renamed fields, also when a public name in another module or in a block serves the private class, while an
        ordinary member of it still counts as stale.

        """
        pkg = _pkg_with_files(tmp_path / "gappkg", files)
        baseline = _write_baseline(tmp_path / "baseline.json", ids)
        with _record_run() as run:
            result = command(path=str(pkg), baseline=str(baseline), **kwargs)
        assert result == 0
        assert run.baseline_unmatched == stale

    @pytest.mark.parametrize(
        ("source", "command", "accepted", "stale"),
        [
            pytest.param(
                _STACKED_FIELD_RENAME_INIT,
                cmd_policy,
                "min-grace:gappkg:[weight]Parcel.__init__",
                "min-grace:gappkg:removed_wrapper",
                id="skipped-field-hook",
            ),
            pytest.param(
                _REMOVED_IN_TWO + '\n__version__ = "2024.06-nightly"\n',
                cmd_all,
                "expired:gappkg:old_fn",
                "invalid-args:gappkg:removed_wrapper",
                id="skipped-expiry-check",
            ),
        ],
    )
    def test_regeneration_advice_preserves_skipped_acceptances(
        self,
        source: str,
        command: Callable[..., int],
        accepted: str,
        stale: str,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A real stale entry must not prompt replacing a baseline that still holds unchecked acceptances.

        Invalid schedules can skip individual field hooks. Unparsable package metadata can skip an entire check.
        A report produced by the same gapped scan cannot carry the unchecked IDs forward.
        """
        pkg = _pkg_with_files(tmp_path / "gappkg", {"__init__.py": source})
        baseline = _write_baseline(tmp_path / "baseline.json", [accepted, stale])
        with _record_run() as run:
            result = command(path=str(pkg), baseline=str(baseline))
        assert result == 0
        assert run.baseline_unmatched == 1
        assert "resolve the gaps affecting accepted baseline entries before regenerating" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "mapping",
        [
            pytest.param('{"weight": str("mass")}', id="computed-destination"),
            pytest.param('dict(weight="mass")', id="computed-mapping"),
        ],
    )
    def test_class_level_static_gap_keeps_only_its_hook_ids(self, mapping: str, tmp_path: Path) -> None:
        """An unreadable field mapping skips hook identities for its class without masking other stale IDs.

        A package computes the destination for a field rename. The static scan cannot read it, but a separate
        constructor and an ordinary method of the same class must still count as audited for stale baseline entries.
        """
        source = _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="2.0"')
        source = source.replace('{"weight": "mass"}', mapping)
        source += "\nLegacyParcel = Parcel\n\nclass Child(Parcel):\n    pass\n"
        pkg = _pkg_with_files(tmp_path / "gappkg", {"__init__.py": source})
        baseline = _write_baseline(
            tmp_path / "baseline.json",
            [
                "expired:gappkg:[weight]Parcel.__init__",
                "expired:gappkg:[weight]Parcel.__setstate__",
                "expired:gappkg:Parcel.weight",
                "expired:gappkg:Parcel.__init__",
                "expired:gappkg:Parcel.old_method",
                "expired:gappkg:[weight]Other.__init__",
                "expired:gappkg:[weight]LegacyParcel.__init__",
                "expired:gappkg:[weight]Child.__init__",
            ],
        )
        with _record_run() as run:
            result = cmd_expiry(path=str(pkg), version="3.0", static=True, baseline=str(baseline))
        assert result == 0
        assert any(gap.subject == ("gappkg", "Parcel") for gap in run.gaps)
        assert run.baseline_unmatched == 5

    def test_all_records_one_gap_per_stacked_hook(self, tmp_path: Path) -> None:
        """A combined audit records each stacked hook once even when both schedule checks skip it.

        Distinct field layers share the constructor and pickle hook. Both checks see the same invalid removal
        deadline and need to agree on which gap was already recorded without suppressing the other layer's gap.
        """
        source = _STACKED_FIELD_RENAME_INIT.replace(
            'deprecated_in="first", remove_in="2.0"', 'deprecated_in="1.0", remove_in="next"'
        )
        pkg = _pkg_with_files(tmp_path / "gappkg", {"__init__.py": source})
        with _record_run() as run:
            result = cmd_all(path=str(pkg), version="3.0")
        assert result == 0
        hooks = [
            gap.subject[1]
            for gap in run.gaps
            if gap.kind is _GapKind.REMOVE_IN_INVALID and gap.subject is not None and gap.subject[1].startswith("[")
        ]
        assert sorted(hooks) == [
            "[length]Parcel.__init__",
            "[length]Parcel.__setstate__",
            "[weight]Parcel.__init__",
            "[weight]Parcel.__setstate__",
        ]

    @pytest.mark.parametrize(
        ("static", "remove_in"),
        [
            pytest.param(False, '"next"', id="import-invalid-removal"),
            pytest.param(True, "str(2.0)", id="static-unresolved-removal"),
        ],
    )
    def test_expiry_keeps_overdue_sibling_with_surrogate_alias(
        self, static: bool, remove_in: str, tmp_path: Path
    ) -> None:
        """A skipped field alias with a lone surrogate leaves unrelated expiry findings intact.

        A package using an escaped alias has a field removal deadline the audit cannot check. A separate function
        is already overdue, so the audit must still report it and return a failing exit code.

        """
        field_rename = _FIELD_RENAME_INIT.format(versions=f'deprecated_in="1.0", remove_in={remove_in}')
        pkg = _pkg_with_files(
            tmp_path / "gappkg", {"__init__.py": field_rename.replace('"weight"', r'"weight\udcff"') + _REMOVED_IN_TWO}
        )
        with _record_run() as run:
            result = cmd_expiry(path=str(pkg), version="3.0", static=static)
        assert result == 1
        assert [finding.id for finding in run.findings] == ["expired:gappkg:old_fn"]
        assert ("gappkg", "[weight%ED%B3%BF]Parcel.__init__") in {gap.subject for gap in run.gaps}

    def test_skipped_check_of_one_path_keeps_its_ids(self, tmp_path: Path) -> None:
        """Ids of a path whose expiry check was skipped stay expected-free, although another path ran the check.

        ``pkg_a`` has no resolvable version, so its expiry check is skipped; ``pkg_b`` at 3.0 runs it. The shared
        baseline's ``pkg_a`` id must not be counted as stale through ``pkg_b``'s copy of the same baseline.

        """
        pkg_a = _project(tmp_path / "a", "pkg_a", body=_REMOVED_IN_TWO)
        pkg_b = _project(tmp_path / "b", "pkg_b", pyproject='[project]\nversion = "3.0"\n', body=_REMOVED_IN_TWO)
        baseline = _write_baseline(tmp_path / "baseline.json", ["expired:pkg_a:old_fn", "expired:pkg_b:old_fn"])
        with _record_run() as run:
            result = cmd_expiry(path=[str(pkg_a), str(pkg_b)], baseline=str(baseline))
        assert result == 0
        assert run.baseline_unmatched == 0
