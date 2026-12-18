"""Unit tests for :func:`deprecate._cli.cli`: the argparse entry point and its argv dispatch."""

import inspect
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from deprecate._cli import cli
from deprecate._cli.commands import cmd_all, cmd_chains, cmd_check, cmd_expiry, cmd_policy, cmd_status
from deprecate._cli.config import _FROM_PYPROJECT
from tests.unittests.cli._helpers import _EXPIRED_FINDING, _POLICY_VIOLATION
from tests.unittests.static._helpers import probe_package as probe_package


def _called_with(function: Callable[..., int], mock: MagicMock) -> dict[str, object]:
    """Return every argument of the mocked ``cmd_*`` call by name, the omitted ones at their signature default."""
    args, kwargs = mock.call_args
    bound = inspect.signature(function).bind(*args, **kwargs)
    bound.apply_defaults()
    return dict(bound.arguments)


# ---------------------------------------------------------------------------
# cli() entry point and backward compat
# ---------------------------------------------------------------------------


class TestCliEntryPoint:
    """Tests for the cli() entry point."""

    @patch("sys.argv", ["pydeprecate"])
    def test_no_subcommand_shows_help(self) -> None:
        """``cli()`` with no arguments prints help and returns without running a subcommand."""
        cli()  # no SystemExit — the help is printed and the call returns

    @patch("sys.argv", ["pydeprecate", "--help"])
    def test_help_exits_zero(self) -> None:
        """``cli()`` with --help exits 0."""
        with pytest.raises(SystemExit) as exc_info:
            cli()
        assert exc_info.value.code == 0

    @patch("sys.argv", ["pydeprecate", "check", "some_module"])
    @patch("deprecate._cli.commands.cmd_check", autospec=True, return_value=0)
    def test_check_subcommand_dispatches(self, mock_check: MagicMock) -> None:
        """``cli()`` with check subcommand calls cmd_check and exits with the captured return code."""
        with pytest.raises(SystemExit) as exc_info:
            cli()
        mock_check.assert_called_once()
        assert exc_info.value.code == 0

    @patch("sys.argv", ["pydeprecate", "expiry", "some_module", "--version", "2.0"])
    @patch("deprecate._cli.commands.cmd_expiry", autospec=True, return_value=0)
    def test_expiry_subcommand_dispatches(self, mock_expiry: MagicMock) -> None:
        """``cli()`` with expiry subcommand calls cmd_expiry and exits with the captured return code."""
        with pytest.raises(SystemExit) as exc_info:
            cli()
        mock_expiry.assert_called_once()
        assert exc_info.value.code == 0

    @patch("sys.argv", ["pydeprecate", "chains", "some_module"])
    @patch("deprecate._cli.commands.cmd_chains", autospec=True, return_value=0)
    def test_chains_subcommand_dispatches(self, mock_chains: MagicMock) -> None:
        """``cli()`` with chains subcommand calls cmd_chains and exits with the captured return code."""
        with pytest.raises(SystemExit) as exc_info:
            cli()
        mock_chains.assert_called_once()
        assert exc_info.value.code == 0

    @patch("sys.argv", ["pydeprecate", "all", "some_module"])
    @patch("deprecate._cli.commands.cmd_all", autospec=True, return_value=0)
    def test_all_subcommand_dispatches(self, mock_all: MagicMock) -> None:
        """``cli()`` with all subcommand calls cmd_all and exits with the captured return code."""
        with pytest.raises(SystemExit) as exc_info:
            cli()
        mock_all.assert_called_once()
        assert exc_info.value.code == 0

    @pytest.mark.parametrize(
        ("expired", "expected_code"),
        [
            pytest.param([], 0, id="gates-pass"),
            pytest.param([_EXPIRED_FINDING], 1, id="gate-fails"),
        ],
    )
    @patch("deprecate._cli.commands._render_deprecation_table", side_effect=RuntimeError("table rendering failed"))
    @patch("deprecate._cli.commands._expiry_findings")
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_all_report_json_survives_table_render_failure(
        self,
        mock_find: MagicMock,
        mock_expiry: MagicMock,
        mock_gen: MagicMock,
        expired: list[str],
        expected_code: int,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """``all --report-json`` still writes its report, with a null table, when the table cannot be rendered.

        ``all`` hands its scan to every sub-gate, so the report has no scan to rebuild the table from and a failed
        render leaves ``table`` null. The failure is printed once, as for a run without ``--report-json``, and the
        gates' own exit code is untouched; a second render attempt for the report would fail the same way and only
        add another stderr line.
        """
        mock_expiry.return_value = expired
        report = tmp_path / "report.json"
        with (
            patch("sys.argv", ["pydeprecate", "all", "some_module", "--version=1.0", f"--report-json={report}"]),
            pytest.raises(SystemExit) as exc_info,
        ):
            cli()
        err = capsys.readouterr().err
        assert exc_info.value.code == expected_code
        assert json.loads(report.read_text(encoding="utf-8"))["table"] is None
        assert "Could not render the deprecation table: table rendering failed" in err
        assert "for the JSON report" not in err

    @patch("sys.argv", ["pydeprecate", "check", "some_module"])
    @patch("deprecate._cli.commands.cmd_check", autospec=True, return_value=1)
    def test_exit_code_propagated(self, mock_check: MagicMock) -> None:
        """``cli()`` propagates the non-zero exit code from the subcommand."""
        with pytest.raises(SystemExit) as exc_info:
            cli()
        assert exc_info.value.code == 1

    @patch("sys.argv", ["pydeprecate", "check", "some_module", "--bogusflag"])
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_unknown_flag_exits_nonzero(self, mock_find: MagicMock, capsys: pytest.CaptureFixture[str]) -> None:
        """``cli()`` with an unknown flag exits 2 before anything is scanned.

        A CI job invoking ``pydeprecate check pkg --bogusflag`` must fail loudly: a typo'd flag that is silently
        ignored lets the gate pass with exit 0 on unvalidated input.

        """
        with pytest.raises(SystemExit) as exc_info:
            cli()
        assert exc_info.value.code == 2
        mock_find.assert_not_called()
        assert "unrecognized arguments: --bogusflag" in capsys.readouterr().err

    @patch("sys.argv", ["pydeprecate", "expiry", "some_module", "--verison", "2.0"])
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_misspelled_value_flag_exits_nonzero(self, mock_expiry: MagicMock) -> None:
        """``cli()`` with a misspelled ``--verison`` flag exits non-zero instead of dropping the value.

        A user running ``pydeprecate expiry pkg --verison 2.0`` intends to pin the comparison version;
        silently dropping the typo'd flag would check expiry against an auto-detected (wrong) version and
        report a false pass or false fail with no diagnostic.

        """
        with pytest.raises(SystemExit) as exc_info:
            cli()
        assert exc_info.value.code == 2


class TestCliBoolFlags:
    """Tests for boolean flags placed anywhere in the argument list (e.g. by a pre-commit hook's ``args``)."""

    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            pytest.param(["check", "--exit-zero", "some_module"], {"exit_zero": True}, id="dash-before-path"),
            pytest.param(["check", "--exit_zero", "some_module"], {"exit_zero": True}, id="underscore-before-path"),
            pytest.param(["check", "--no-recursive", "some_module"], {"recursive": False}, id="negated-before-path"),
            pytest.param(["check", "--recursive", "some_module"], {"recursive": True}, id="plain-before-path"),
            pytest.param(["check", "--no-exit-zero", "some_module"], {"exit_zero": False}, id="negated-dash"),
            pytest.param(["check", "--exit-zero", "False", "some_module"], {"exit_zero": False}, id="explicit-value"),
            pytest.param(["check", "--exit-zero", "false", "some_module"], {"exit_zero": False}, id="lowercase-false"),
            pytest.param(["check", "--exit-zero", "true", "some_module"], {"exit_zero": True}, id="lowercase-true"),
            pytest.param(["check", "--exit-zero", "0", "some_module"], {"exit_zero": False}, id="zero-value"),
            pytest.param(["check", "--recursive", "1", "some_module"], {"recursive": True}, id="one-value"),
            pytest.param(
                ["check", "--exit-zero=true", "some_module"], {"exit_zero": True}, id="attached-lowercase-true"
            ),
            pytest.param(["check", "--exit-zero=1", "some_module"], {"exit_zero": True}, id="attached-one"),
            pytest.param(["check", "--exit-zero=0", "some_module"], {"exit_zero": False}, id="attached-zero"),
            pytest.param(["check", "--recursive=FALSE", "some_module"], {"recursive": False}, id="attached-uppercase"),
            pytest.param(["check", "some_module", "--exit-zero"], {"exit_zero": True}, id="trailing-flag"),
            pytest.param(["--exit-zero", "some_module"], {"exit_zero": True}, id="implicit-check"),
        ],
    )
    @patch("deprecate._cli.commands.cmd_check", autospec=True, return_value=0)
    def test_flag_before_path_keeps_path(
        self, mock_check: MagicMock, argv: list[str], expected: dict[str, bool]
    ) -> None:
        """A bare boolean flag never consumes the path that follows it.

        A pre-commit hook builds its command as ``entry + args``, so a config such as ``args: [--exit-zero,
        src/mypkg]`` puts the flag before the path. A parser that takes the token after a bare flag as the flag's
        value would bind ``exit_zero='src/mypkg'`` and silently scan the current directory instead (Fire did).

        """
        with patch("sys.argv", ["pydeprecate", *argv]), pytest.raises(SystemExit) as exc_info:
            cli()
        assert exc_info.value.code == 0
        bound = _called_with(cmd_check, mock_check)
        assert bound["path"] == ["some_module"]
        assert {key: bound[key] for key in expected} == expected

    @pytest.mark.parametrize(
        ("literal", "expected"),
        [
            pytest.param("0", False, id="zero"),
            pytest.param("1", True, id="one"),
            pytest.param("false", False, id="lowercase-false"),
            pytest.param("TRUE", True, id="uppercase-true"),
        ],
    )
    @patch("deprecate._cli.commands.cmd_expiry", autospec=True, return_value=0)
    def test_value_token_does_not_leak_into_version(self, mock_expiry: MagicMock, literal: str, expected: bool) -> None:
        """A boolean literal after ``--exit-zero`` is the flag's value, not the ``version`` positional.

        A CI step ``pydeprecate expiry pkg --exit-zero 0`` meant ``exit_zero=False``; when the ``0`` stayed a free
        token it bound to ``version`` instead, which the boolean guard never inspects, so the expiry gate compared
        against version ``0`` and silently passed.

        """
        with (
            patch("sys.argv", ["pydeprecate", "expiry", "some_module", "--exit-zero", literal]),
            pytest.raises(SystemExit) as exc_info,
        ):
            cli()
        assert exc_info.value.code == 0
        bound = _called_with(cmd_expiry, mock_expiry)
        assert (bound["path"], bound["exit_zero"], bound["version"]) == (["some_module"], expected, None)

    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            pytest.param(["--message-required", "some_module"], True, id="bare-before-path"),
            pytest.param(["--no-message-required", "some_module"], False, id="negated-before-path"),
            pytest.param(["--message_required", "false", "some_module"], False, id="explicit-false-before-path"),
            pytest.param(["some_module", "--message-required"], True, id="trailing-flag"),
            pytest.param(["some_module"], _FROM_PYPROJECT, id="omitted-keeps-pyproject-sentinel"),
        ],
    )
    @patch("deprecate._cli.commands.cmd_policy", autospec=True, return_value=0)
    def test_policy_message_required_in_any_order(
        self, mock_policy: MagicMock, argv: list[str], expected: object
    ) -> None:
        """``policy --message-required <path>`` scans ``<path>``; an omitted flag still defers to ``pyproject.toml``.

        ``message_required`` is typed as a config-backed boolean rather than a plain ``bool``, so the normalizer
        used to skip it: Fire bound the path to the flag (``policy --message-required src/pkg`` exited 2) and
        ``--no-message-required`` before the path left both tokens unconsumed. The omitted case must keep the
        sentinel default, otherwise the ``[tool.pydeprecate.policy]`` value could never apply.

        """
        with patch("sys.argv", ["pydeprecate", "policy", *argv]), pytest.raises(SystemExit) as exc_info:
            cli()
        assert exc_info.value.code == 0
        bound = _called_with(cmd_policy, mock_policy)
        assert (bound["path"], bound["message_required"]) == (["some_module"], expected)

    @pytest.mark.parametrize(
        ("subcommand", "command", "argv", "expected"),
        [
            pytest.param("all", cmd_all, ["--exit-zero", "0", "some_module"], {"exit_zero": False}, id="all-zero"),
            pytest.param(
                "all",
                cmd_all,
                ["--no-recursive", "--exit-zero", "some_module"],
                {"recursive": False, "exit_zero": True},
                id="all-two-flags",
            ),
            pytest.param(
                "chains", cmd_chains, ["--no-recursive", "some_module"], {"recursive": False}, id="chains-negated"
            ),
            pytest.param(
                "expiry",
                cmd_expiry,
                ["--recursive", "0", "--exit-zero", "some_module"],
                {"recursive": False, "exit_zero": True},
                id="expiry-two-flags",
            ),
            pytest.param(
                "policy",
                cmd_policy,
                ["--exit-zero", "--no-message-required", "some_module"],
                {"exit_zero": True, "message_required": False},
                id="policy-two-flags",
            ),
        ],
    )
    def test_every_subcommand_binds_flags_before_path(
        self, subcommand: str, command: Callable[..., int], argv: list[str], expected: dict[str, bool]
    ) -> None:
        """Flags placed before the path bind to their own parameters for ``all``, ``chains``, ``expiry``, ``policy``.

        The normalizer derives its flag set from each subcommand's own signature, so a subcommand-specific
        parameter list (``policy``'s ``message_required``, ``expiry``'s ``version`` slot) must not shift the path
        or a value into the wrong parameter.

        """
        with (
            patch("sys.argv", ["pydeprecate", subcommand, *argv]),
            patch(f"deprecate._cli.commands.cmd_{subcommand}", autospec=True, return_value=0) as mock_command,
            pytest.raises(SystemExit) as exc_info,
        ):
            cli()
        assert exc_info.value.code == 0
        bound = _called_with(command, mock_command)
        assert {key: bound[key] for key in ("path", *expected)} == {"path": ["some_module"], **expected}

    @patch("sys.argv", ["pydeprecate", "status", "--no-include-members", "some_module"])
    @patch("deprecate._cli.commands.cmd_status", autospec=True, return_value=0)
    def test_status_include_members_before_path(self, mock_status: MagicMock) -> None:
        """The ``status`` subcommand's ``--no-include-members`` flag is normalized like the shared flags.

        Every ``bool`` parameter of the dispatched subcommand is covered, not a fixed list of flag names, so a
        subcommand-specific switch placed before the path does not swallow it either.

        """
        with pytest.raises(SystemExit):
            cli()
        bound = _called_with(cmd_status, mock_status)
        assert (bound["path"], bound["include_members"]) == (["some_module"], False)

    @pytest.mark.parametrize(
        ("argv", "message"),
        [
            pytest.param(["check", "-r", "some_module"], "unrecognized arguments: -r", id="short-flag"),
            pytest.param(["check", "some_module", "--exit-zero=yes"], "expects True or False", id="non-bool-value"),
        ],
    )
    @patch("deprecate._cli.commands.cmd_check", autospec=True, return_value=0)
    def test_non_bool_value_exits_two(
        self, mock_check: MagicMock, argv: list[str], message: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A non-boolean value for a boolean flag, or an unknown short flag, is a usage error.

        Without this a stray value could make the run pass while scanning something other than what the user named;
        no short flags exist, so ``-r`` is unknown rather than a spelling of ``--recursive``.

        """
        with patch("sys.argv", ["pydeprecate", *argv]), pytest.raises(SystemExit) as exc_info:
            cli()
        assert exc_info.value.code == 2
        mock_check.assert_not_called()
        assert message in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("subcommand", "command"),
        [
            pytest.param("check", cmd_check, id="check"),
            pytest.param("chains", cmd_chains, id="chains"),
        ],
    )
    @pytest.mark.parametrize(
        "flags",
        [
            pytest.param((), id="defaults"),
            pytest.param(("--no-recursive", "--no-exit-zero"), id="explicit-booleans"),
        ],
    )
    def test_second_path_never_binds_to_an_option(
        self, subcommand: str, command: Callable[..., int], flags: tuple[str, ...]
    ) -> None:
        """A second path is a second scan root, never the value of another option.

        Fire used to put ``pkg_b`` into ``exclude`` once the explicit boolean flags were bound, and a later parser
        refused it as an extra argument. Since several paths are scanned in one run, both reach the subcommand as
        paths and ``exclude`` keeps deferring to ``pyproject.toml``.

        """
        with (
            patch("sys.argv", ["pydeprecate", subcommand, *flags, "pkg_a", "pkg_b"]),
            patch(f"deprecate._cli.commands.cmd_{subcommand}", autospec=True, return_value=0) as mock_command,
            pytest.raises(SystemExit) as exc_info,
        ):
            cli()
        bound = _called_with(command, mock_command)
        assert exc_info.value.code == 0
        assert (bound["path"], bound["exclude"]) == (["pkg_a", "pkg_b"], _FROM_PYPROJECT)


class TestAllPolicyAdvisory:
    """``all`` runs its policy pass in advisory mode from the command line."""

    @patch("sys.argv", ["pydeprecate", "all", "some_module", "--version=2.0"])
    @patch("deprecate._cli.commands._status_table", return_value="")
    @patch("deprecate._cli.commands._expiry_findings", return_value=[])
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[_POLICY_VIOLATION])
    def test_all_stays_advisory(
        self, mock_find: MagicMock, mock_expiry: MagicMock, mock_status: MagicMock, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``all pkg`` still runs its policy pass in advisory mode and exits 0 despite a violation.

        The advisory switch is no command-line option, only ``all`` turns it on: the violation prints as a warning
        with the advisory trailer and does not gate the run.

        """
        with pytest.raises(SystemExit) as exc_info:
            cli()
        captured = capsys.readouterr()
        assert exc_info.value.code == 0
        assert "[WARNING] Found deprecation policy violations:" in captured.out
        assert "(advisory here — run `pydeprecate policy` to gate on it)" in captured.out


class TestCliEmptyExceptionMessage:
    """An exception with an empty message must still produce a non-blank stderr exit line."""

    @patch("sys.argv", ["pydeprecate", "check", "."])
    def test_empty_message_exception_exits_with_type_prefix(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A subcommand raising a message-less exception exits 3 and names the exception type, not a blank line.

        ``sys.exit(str(exc))`` on such an exception exited 1 with nothing printed, giving CI no clue what failed and
        no way to tell the crash from a finding; exit 3 and the type prefix give both.
        """

        class _SilentError(Exception):
            pass

        with (
            patch("deprecate._cli.commands.cmd_check", autospec=True, side_effect=_SilentError),
            pytest.raises(SystemExit) as exc_info,
        ):
            cli()
        assert exc_info.value.code == 3
        assert "pydeprecate: internal error: _SilentError: " in capsys.readouterr().err


class TestCliCrashExitCode:
    """A run that crashes exits 3, never 1, so CI can tell a broken audit from findings."""

    @pytest.mark.parametrize(
        "exit_zero",
        [
            pytest.param((), id="gating"),
            pytest.param(("--exit-zero",), id="advisory"),
        ],
    )
    @patch("deprecate._cli.commands.cmd_check", autospec=True)
    def test_internal_error_exits_three(
        self, mock_check: MagicMock, tmp_path: Path, exit_zero: tuple[str, ...], capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An exception escaping a subcommand exits 3 with the type, message and where to report it; no report file.

        Exit 1 used to mean both "findings" and "the scan crashed", so an advisory step could not tell them apart, and
        ``--exit-zero`` never masks a crash. A report from a crashed run would publish stale results, so none exists.

        """
        mock_check.side_effect = RuntimeError("x")
        report = tmp_path / "report.json"
        with (
            patch("sys.argv", ["pydeprecate", "check", "some_module", *exit_zero, f"--report-json={report}"]),
            pytest.raises(SystemExit) as exc_info,
        ):
            cli()
        err = capsys.readouterr().err
        assert exc_info.value.code == 3
        assert "pydeprecate: internal error: RuntimeError: x" in err
        assert "please report this at https://github.com/Borda/pyDeprecate/issues" in err
        assert not report.exists()

    @patch("sys.argv", ["pydeprecate", "check", "some_module"])
    @patch("deprecate._cli.scan.find_deprecation_wrappers", side_effect=ImportError("broken dependency"))
    def test_package_import_failure_is_a_scan_error(
        self, mock_find: MagicMock, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A scanned package that fails to import exits 3 as a scan error, not as an internal error.

        Nothing was audited, which is no finding (exit 1) and no bug of the CLI either, so the message points at the
        package rather than asking for a bug report.

        """
        with pytest.raises(SystemExit) as exc_info:
            cli()
        err = capsys.readouterr().err
        assert exc_info.value.code == 3
        assert "pydeprecate: scan error: could not import 'some_module': ImportError: broken dependency" in err
        assert "please report" not in err


def _nested_run_then_fail(report: Path, seen: dict[str, Any]) -> Callable[..., int]:
    """Build a stand-in ``cmd_check``: the first call runs ``cli()`` again (an audited package that re-enters the CLI).

    The nested run's exit code and whether it already wrote the report are stored in *seen*; the outer call then
    returns 0 so the outer run is the one entitled to write the report.

    """
    calls: list[int] = []

    def command(**kwargs: object) -> int:
        """Re-enter ``cli()`` once, record what the nested run left behind, then finish."""
        calls.append(1)
        if len(calls) == 1:
            with pytest.raises(SystemExit) as nested:
                cli()
            seen["nested_code"] = nested.value.code
            seen["report_after_nested"] = report.exists()
            return 0
        return 1

    return command


class TestCliReportJson:
    """``--report-json`` writes the run's record only for exit 0 or 1 of the outermost run; never changes the code."""

    @pytest.mark.skipif(getattr(os, "geteuid", lambda: -1)() == 0, reason="root can list protected directories")
    @pytest.mark.parametrize(
        "initializer",
        [
            pytest.param("", id="absolute-path"),
            pytest.param("__path__ = [__name__]", id="relative-path"),
        ],
    )
    @patch.dict("sys.path_importer_cache")
    def test_strict_fails_for_unlistable_child_package(
        self,
        probe_package: Callable[..., Path],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        initializer: str,
    ) -> None:
        """Fail strict mode when a regular child package cannot be listed.

        A deployment allows searching a directory by name but denies listing its contents. Python can still
        find the initializer, so a clean audit would hide the fact that the package was never inspected.
        """
        monkeypatch.chdir(tmp_path)
        package = probe_package({"__init__.py": initializer, "plugins/__init__.py": "", "plugins/api.py": ""})
        child = package / "plugins"
        report = tmp_path / "report.json"
        argv = ["pydeprecate", "check", package.name, "--strict", f"--report-json={report}"]
        mode = child.stat().st_mode
        try:
            child.chmod(0o111)
        except OSError:
            pytest.skip("the platform does not allow changing directory permissions")
        try:
            if os.access(child, os.R_OK) or not os.access(child, os.X_OK):
                pytest.skip("the platform does not enforce search-only directory permissions")
            (child / "__init__.py").stat()
            with patch("sys.argv", argv), pytest.raises(SystemExit) as exc_info:
                cli()
        finally:
            child.chmod(mode)

        assert exc_info.value.code == 1
        assert f"pydeprecate gap: module not audited: {package.name}.plugins:" in capsys.readouterr().err
        (gap,) = json.loads(report.read_text(encoding="utf-8"))["gaps"]
        assert "package directory cannot be listed" in gap["detail"]
        assert "permissions" in gap["hint"]

    def test_usage_error_writes_no_report(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """A command line rejected by the parser exits 2 and leaves no report file behind.

        Nothing was scanned, so a report would describe a run that never happened; the typo in the option name is
        reported on stderr instead.

        """
        report = tmp_path / "report.json"
        with (
            patch("sys.argv", ["pydeprecate", "check", "some_module", "--bogus", f"--report-json={report}"]),
            pytest.raises(SystemExit) as exc_info,
        ):
            cli()
        assert exc_info.value.code == 2
        assert "unrecognized arguments: --bogus" in capsys.readouterr().err
        assert not report.exists()

    @patch("deprecate._cli.commands.cmd_check", autospec=True, return_value=1)
    def test_unwritable_report_keeps_gate_exit_code(
        self, mock_check: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A report path that cannot be created prints an advisory and the run still exits with the gate's code.

        The report is a CI artifact; a missing artifact directory (here a parent that is a regular file) must not turn
        a passing audit into a failing one, nor hide a failing one.

        """
        blocker = tmp_path / "blocker"
        blocker.write_text("not a directory")
        report = blocker / "report.json"
        with (
            patch("sys.argv", ["pydeprecate", "check", "some_module", f"--report-json={report}"]),
            pytest.raises(SystemExit) as exc_info,
        ):
            cli()
        assert exc_info.value.code == 1
        assert f"Could not write the JSON report {report}" in capsys.readouterr().err

    def test_nested_run_leaves_the_report_to_the_outermost_run(self, tmp_path: Path) -> None:
        """A package whose import re-enters the CLI cannot write the report in the outer scan's place.

        The nested run inherits the outer ``sys.argv``, so it sees the same ``--report-json``; only the outermost run
        may write it, or the nested run's record would pass for the outer scan's.

        """
        report = tmp_path / "report.json"
        seen: dict[str, Any] = {}
        with (
            patch("sys.argv", ["pydeprecate", "check", "some_module", f"--report-json={report}"]),
            patch("deprecate._cli.commands.cmd_check", autospec=True, side_effect=_nested_run_then_fail(report, seen)),
            pytest.raises(SystemExit) as exc_info,
        ):
            cli()
        assert exc_info.value.code == 0
        assert seen == {"nested_code": 1, "report_after_nested": False}
        assert report.is_file()
