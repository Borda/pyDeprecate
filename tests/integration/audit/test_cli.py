"""Integration tests for the CLI — real subprocess invocations only.

Command lines, subcommand outcomes and argument parsing. ``test_cli_report.py`` covers the report files and
``test_cli_scan.py`` covers what a path, several paths or ``--static`` scan.
"""

import json
import os
from pathlib import Path

import pytest

from deprecate.audit import find_deprecation_wrappers_static, validate_deprecation_policy
from tests._helpers import _requires_packaging
from tests.integration.audit._helpers import (
    _MYPKG_INIT,
    _MYPKG_INIT_AGGRESSIVE,
    _MYPKG_INIT_INVALID,
    _MYPKG_INIT_MULTI_DIGIT_MINOR,
    _cli_env,
    _make_pkg,
    _run_cli,
)

# Package with a notify-only wrapper that also declares an args_mapping, which that mode ignores (misconfigured).
_MYPKG_INIT_NOTIFY_MAPPING = """\
from deprecate import TargetMode, deprecated


@deprecated(target=TargetMode.NOTIFY, deprecated_in="1.0", remove_in="9.0", args_mapping={"old": "x"})
def old_fn(x: int = 0) -> int:
    return x
"""


@pytest.mark.subprocess
class TestCliInvocation:
    """Tests for real CLI invocations via subprocess."""

    def test_no_args_shows_help(self) -> None:
        """CLI with no arguments prints the top-level help and exits 0.

        A first-time user types ``pydeprecate`` alone to learn what it does; that must not read as a failure.

        """
        result = _run_cli()
        assert result.returncode == 0
        assert "check" in (result.stdout + result.stderr).lower()

    @pytest.mark.parametrize("subcommand", ["check", "expiry", "policy", "chains", "all", "status"])
    def test_nonexistent_module(self, subcommand: str) -> None:
        """A name that is neither an existing path nor an importable module exits 2 on every subcommand.

        A typo in the argument is a usage error, which a CI script can tell from findings (1) and from a package that
        exists but fails to import (3).

        """
        result = _run_cli(subcommand, "nonexistent_module_xyz")
        assert result.returncode == 2, result.stdout + result.stderr
        assert "No such path or importable module: 'nonexistent_module_xyz'" in result.stderr

    def test_package_failing_to_import_exits_three(self, tmp_path: Path) -> None:
        """A package whose ``__init__`` raises exits 3 with a scan error and writes no report.

        Nothing could be audited, so the run is neither clean nor a finding; a report would publish a table of a scan
        that never happened.

        """
        pkg = _make_pkg(tmp_path, name="brokenpkg", content="raise RuntimeError('broken on import')\n")
        report = tmp_path / "report.json"
        result = _run_cli("check", str(pkg), "--exit-zero", f"--report-json={report}", cwd=tmp_path)
        assert result.returncode == 3, result.stdout + result.stderr
        assert "pydeprecate: scan error: could not import" in result.stderr
        assert "RuntimeError: broken on import" in result.stderr
        assert not report.exists()

    @pytest.mark.parametrize("subcommand", ["check", "expiry", "status", "all"])
    def test_package_exiting_on_import_exits_three(self, tmp_path: Path, subcommand: str) -> None:
        """A package whose module-level code calls ``sys.exit(0)`` exits 3 on every subcommand and writes no report.

        ``expiry``, ``status`` and ``all`` import the package once more to auto-detect its version; that import let the
        package's own exit code through, so ``sys.exit(0)`` passed the gate silently with nothing audited.

        """
        pkg = _make_pkg(tmp_path, name="exitpkg", content="import sys\nsys.exit(0)\n")
        report = tmp_path / "report.json"
        result = _run_cli(subcommand, str(pkg), f"--report-json={report}", cwd=tmp_path)
        assert result.returncode == 3, result.stdout + result.stderr
        assert "pydeprecate: scan error: importing" in result.stderr
        assert "ran module-level code that exited (0)" in result.stderr
        assert not report.exists()

    def test_member_exiting_while_read_names_the_member_read(self, tmp_path: Path) -> None:
        """A class member whose ``__getattr__`` calls ``sys.exit()`` stops the scan with a message about reading it.

        A lazy client object that exits when an attribute it cannot load is asked for imports fine, so the run blamed
        the package's module-level code for an exit that the scan's own read of the member caused.

        """
        content = (
            "class _LazyClient:\n"
            "    def __getattr__(self, name):\n"
            "        raise SystemExit('lazy loader gave up')\n\n\n"
            "class Basket:\n"
            "    client = _LazyClient()\n"
        )
        pkg = _make_pkg(tmp_path, name="lazypkg", content=content)
        result = _run_cli("check", str(pkg), cwd=tmp_path)
        assert result.returncode == 3, result.stdout + result.stderr
        assert "pydeprecate: scan error: scanning" in result.stderr
        assert "reading a member raised SystemExit('lazy loader gave up')" in result.stderr
        assert "module-level code" not in result.stderr

    def test_submodule_exiting_on_import_is_a_gap(self, tmp_path: Path) -> None:
        """A submodule that calls ``sys.exit()`` on import is a ``module not audited`` gap, not a failed run.

        An unguarded ``__main__.py`` (``sys.exit(main())``) is a common layout; the run exited 3 naming the root
        package, which the user could neither mask nor tell which module to ``--exclude``.

        """
        pkg = _make_pkg(tmp_path)
        (pkg / "__main__.py").write_text("import sys\nsys.exit(4)\n", encoding="utf-8")
        result = _run_cli("check", str(pkg), cwd=tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "pydeprecate gap: module not audited: mypkg.__main__" in result.stderr

    @pytest.mark.parametrize("path", ["./typo_dir", "../typo_dir", ".typo"])
    def test_relative_typo_exits_two(self, tmp_path: Path, path: str) -> None:
        """A relative spelling that names no existing path is a usage error, never a scan error.

        ``./typo_dir`` was handed to the importer, which failed with a ``TypeError`` about relative imports and exited
        3, as if an existing package had failed to import.

        """
        result = _run_cli("check", path, cwd=tmp_path)
        assert result.returncode == 2, result.stdout + result.stderr
        assert f"No such path or importable module: {path!r}" in result.stderr

    def test_exclude_list_literal_exits_two(self, tmp_path: Path) -> None:
        """A list literal in ``--exclude`` is refused instead of becoming one pattern that matches nothing.

        Fire parsed ``--exclude='["pkg.tests"]'`` into a list; as a plain string it excluded nothing, so the package
        meant to be left out was imported and audited without a word.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli("check", str(pkg), '--exclude=["mypkg.tests"]', cwd=tmp_path)
        assert result.returncode == 2, result.stdout + result.stderr
        assert "Invalid `--exclude` value" in result.stderr

    def test_exclude_character_class_glob_is_a_pattern(self, tmp_path: Path) -> None:
        """An ``--exclude`` glob that starts with a character class excludes its modules instead of exiting 2.

        ``fnmatch`` reads ``[m]ypkg.broken`` as a pattern matching ``mypkg.broken``; the list-literal guard treated
        every value starting with ``[`` as a list and refused it, so a valid glob could not be passed on the command
        line. The submodule holds an invalid wrapper, so it is absent from the scan only when the pattern applies.

        """
        pkg = _make_pkg(tmp_path)
        (pkg / "broken.py").write_text(_MYPKG_INIT_INVALID)
        result = _run_cli("check", str(pkg), "--exclude=[m]ypkg.broken", cwd=tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Exclude: [m]ypkg.broken (flag)" in result.stdout

    def test_all_rejects_malformed_policy_before_importing(self, tmp_path: Path) -> None:
        """``all`` reports a malformed ``[tool.pydeprecate.policy]`` value as exit 2 before importing the package.

        The rule values were resolved only in the policy pass after the scan, so the package's module-level code ran and
        the check and expiry results printed before the run exited 2.

        """
        pkg = _make_pkg(tmp_path, content='print("MODULE CODE RAN")\n' + _MYPKG_INIT)
        (tmp_path / "pyproject.toml").write_text(
            '[tool.pydeprecate.policy]\nmessage-required = "maybe"\n', encoding="utf-8"
        )
        result = _run_cli("all", str(pkg), "--version=1.0", cwd=tmp_path)
        assert result.returncode == 2, result.stdout + result.stderr
        assert "Invalid `message_required` value" in result.stderr
        assert "MODULE CODE RAN" not in result.stdout

    @pytest.mark.parametrize(
        ("subcommand", "extra"),
        [
            pytest.param("check", (), id="check"),
            pytest.param("all", ("--version=1.0",), id="all"),
        ],
    )
    def test_misconfigured_wrapper_fails_the_gate(
        self, tmp_path: Path, subcommand: str, extra: tuple[str, ...]
    ) -> None:
        """A NOTIFY wrapper with an ``args_mapping`` fails ``check`` and ``all`` with a misconfigured-target section.

        The notify-only mode ignores the mapping, so callers of the old argument name are never migrated; the gate
        reported "All deprecated wrappers look correct!" and exited 0.

        """
        pkg = _make_pkg(tmp_path, content=_MYPKG_INIT_NOTIFY_MAPPING)
        result = _run_cli(subcommand, str(pkg), *extra, cwd=tmp_path)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "[ERROR] Found deprecated wrappers with a misconfigured target:" in result.stdout
        assert "old_fn: `TargetMode.NOTIFY` with `args_mapping`" in result.stdout


@pytest.mark.subprocess
class TestCliSubcommands:
    """Integration tests for the CLI subcommands via subprocess."""

    @pytest.mark.parametrize(
        ("subcommand", "extra", "expected_output"),
        [
            pytest.param("check", (), "Scanning:", id="check"),
            pytest.param("chains", (), "No deprecation chains", id="chains"),
            pytest.param("policy", (), "No deprecation policy violations", id="policy", marks=_requires_packaging),
            pytest.param("expiry", ("--version", "1.0"), "No expired", id="expiry", marks=_requires_packaging),
            pytest.param(
                "all",
                ("--version", "1.0"),
                "All deprecated wrappers look correct!",
                id="all",
                marks=_requires_packaging,
            ),
            pytest.param("status", ("--version", "1.0"), "Original API", id="status", marks=_requires_packaging),
        ],
    )
    def test_clean_package_exits_zero(
        self, tmp_path: Path, subcommand: str, extra: tuple[str, ...], expected_output: str
    ) -> None:
        """``pydeprecate <subcommand> <path>`` exits 0 and says so for a package with nothing to report.

        The fixture package deprecates in `1.0` with a forwarding target and schedules removal at the `9.0`
        major — the disciplined shape the default rules are written to wave through without any flags. ``check``
        reports what it scanned, ``chains`` finds no chain and ``policy`` finds no violation. At version `1.0`
        ``expiry`` finds nothing overdue, ``all`` passes every check and ``status`` prints its table.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli(subcommand, str(pkg), *extra, cwd=tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert expected_output in result.stdout

    @_requires_packaging
    def test_expiry_subcommand_expired(self, tmp_path: Path) -> None:
        """``expiry <path> --version 9.0`` exits 1 and counts the wrapper that is past its ``remove_in``.

        A release pipeline runs the gate with the version about to ship; a wrapper scheduled for removal in that
        version must fail the step.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli("expiry", str(pkg), "--version", "9.0", cwd=tmp_path)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "1 expired wrapper(s) found." in result.stdout

    @_requires_packaging
    @pytest.mark.parametrize("subcommand", ["expiry", "all", "status"])
    def test_dotted_distribution_version(self, tmp_path: Path, subcommand: str) -> None:
        """Use a dotted component's distribution version instead of its top-level package's release.

        Independently released namespace components can share an import prefix while publishing different
        distribution versions. A component at 3.0 must report its wrapper due at 2.0 as expired even when the
        top-level distribution is only at 1.0; both the gate and its recorded status table must use 3.0.
        """
        pkg = _make_pkg(tmp_path, name="versioned_namespace", content="")
        (pkg / "component.py").write_text(_MYPKG_INIT.replace('remove_in="9.0"', 'remove_in="2.0"'), encoding="utf-8")
        for name, version, source in [
            ("versioned_namespace", "1.0", "versioned_namespace/__init__.py"),
            ("versioned_namespace_component", "3.0", "versioned_namespace/component.py"),
        ]:
            info = tmp_path / f"{name}-{version}.dist-info"
            info.mkdir()
            (info / "METADATA").write_text(
                f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8"
            )
            (info / "top_level.txt").write_text("versioned_namespace\n", encoding="utf-8")
            (info / "RECORD").write_text(f"{source},,\n", encoding="utf-8")
        report = tmp_path / "report.json"
        result = _run_cli(subcommand, "versioned_namespace.component", f"--report-json={report}", cwd=tmp_path)

        assert result.returncode == (0 if subcommand == "status" else 1), result.stdout + result.stderr
        assert "Version: 3.0 (auto-detected)" in result.stdout
        data = json.loads(report.read_text(encoding="utf-8"))
        assert data["gaps"] == []
        assert "Current version: 3.0" in data["table"]
        assert "Past Removal Date" in data["table"]

    @_requires_packaging
    @pytest.mark.parametrize("subcommand", ["expiry", "all"])
    @pytest.mark.parametrize("implicit_path", [False, True])
    @pytest.mark.parametrize("dynamic_version", [False, True])
    def test_expiry_gates_fall_back_to_package_version(
        self, tmp_path: Path, subcommand: str, implicit_path: bool, dynamic_version: bool
    ) -> None:
        """Both expiry gates enforce removal deadlines using an uninstalled package's ``__version__``.

        A local checkout may have no project metadata, or a dynamic distribution name that differs from its
        import name. An explicit package path from another directory and a hook invocation without a path must
        both detect an overdue wrapper, and the JSON report must agree with the gate rather than record an
        unresolved version. ``all`` is the Action's default subcommand and the ``pydeprecate-all`` hook runs in an
        isolated environment where the scanned package is not installed, so it must resolve the version exactly
        like standalone ``expiry`` — otherwise it reports a gap and exits 0 on code that ``expiry`` fails.
        """
        pkg = _make_pkg(tmp_path, content='__version__ = "2.0"\n' + _MYPKG_INIT_AGGRESSIVE)
        if dynamic_version:
            (tmp_path / "pyproject.toml").write_text(
                '[project]\nname = "uninstalled-cli-fixture-dist"\ndynamic = ["version"]\n', encoding="utf-8"
            )
        report = tmp_path / "report.json"
        args = () if implicit_path else (str(pkg),)
        result = _run_cli(
            subcommand, *args, f"--report-json={report}", cwd=tmp_path if implicit_path else tmp_path.parent
        )

        assert result.returncode == 1, result.stdout + result.stderr
        assert "Version: 2.0 (auto-detected)" in result.stdout
        assert "1 expired wrapper(s) found." in result.stdout
        assert "version not resolved" not in result.stderr
        data = json.loads(report.read_text(encoding="utf-8"))
        assert data["gaps"] == []
        assert "Current version: 2.0" in data["table"]
        assert "Past Removal Date" in data["table"]

    @_requires_packaging
    def test_status_header_reports_package_version(self, tmp_path: Path) -> None:
        """``status`` names the same ``__version__``-derived version in its header that its table compares against.

        An uninstalled checkout with only ``__version__`` is rendered by ``status`` with the overdue wrapper marked
        past its removal date, so the header must show the version that verdict was made against instead of leaving
        it out as if the version were unknown.
        """
        pkg = _make_pkg(tmp_path, content='__version__ = "2.0"\n' + _MYPKG_INIT_AGGRESSIVE)
        result = _run_cli("status", str(pkg), env=_cli_env(COLUMNS="200"), cwd=tmp_path.parent)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "Version: 2.0 (auto-detected)" in result.stdout
        assert "Past Removal Date" in result.stdout

    @pytest.mark.parametrize(
        "version_line",
        [
            pytest.param("", id="no-version-attr"),
            pytest.param("__version__ = (1, 2)\n", id="non-string-version-attr"),
        ],
    )
    def test_expiry_unresolved_package_version_remains_advisory(self, tmp_path: Path, version_line: str) -> None:
        """Standalone expiry reports one advisory gap when no version source yields a version string.

        An uninstalled checkout without metadata cannot supply a removal comparison when it has no ``__version__``,
        or only a non-string one such as a tuple. Keeping that case advisory (instead of crashing on the tuple) must
        not hide the fallback when a package does publish a version string.
        """
        pkg = _make_pkg(tmp_path, content=version_line + _MYPKG_INIT_AGGRESSIVE)
        report = tmp_path / "report.json"
        result = _run_cli("expiry", str(pkg), f"--report-json={report}", cwd=tmp_path)

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stderr.count("pydeprecate gap: version not resolved: ") == 1
        data = json.loads(report.read_text(encoding="utf-8"))
        assert [gap["kind"] for gap in data["gaps"]] == ["version not resolved"]

    @_requires_packaging
    @pytest.mark.parametrize("subcommand", ["expiry", "all"])
    @pytest.mark.parametrize(
        "version_args",
        [
            pytest.param(("--version", "0.10"), id="flag"),
            pytest.param(("--version=0.10",), id="attached"),
            pytest.param(("0.10",), id="positional"),
        ],
    )
    def test_expiry_gates_keep_multi_digit_minor_version(
        self, tmp_path: Path, subcommand: str, version_args: tuple[str, ...]
    ) -> None:
        """``--version 0.10`` gates against release 0.10, never against 0.1.

        The Fire-based CLI coerced an unquoted ``0.10`` to the float ``0.1``. A wrapper with ``remove_in="0.2"`` is
        overdue at 0.10 but not at 0.1, so a coerced version silently passed the gate and CI went green on code that
        should have been deleted. Option values now stay strings in every spelling users and the Action ``args``
        input type, so the wrapper must be reported as expired and the version printed unchanged.
        """
        pkg = _make_pkg(tmp_path, content=_MYPKG_INIT_MULTI_DIGIT_MINOR)
        result = _run_cli(subcommand, str(pkg), *version_args, cwd=tmp_path)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Version: 0.10 (user-provided)" in result.stdout, result.stdout + result.stderr
        assert "1 expired wrapper(s) found." in result.stdout, result.stdout + result.stderr

    @_requires_packaging
    def test_expiry_broken_user_import_propagates(self, tmp_path: Path) -> None:
        """'pydeprecate expiry <path> --version 9.0' exits 3 when the scanned package has a broken import.

        When ``validate_deprecation_expiry`` imports the user's module and the module raises an ImportError
        (e.g. ``from _nonexistent_module_xyz_ import something``), the CLI must not silently swallow that
        error and exit 0 with a misleading "Could not determine version" message.  The real broken-import
        error must reach the user so they can fix their package, not get confused about version detection.

        """
        broken_pkg = tmp_path / "broken_pkg"
        broken_pkg.mkdir()
        (broken_pkg / "__init__.py").write_text("from _nonexistent_module_xyz_ import something\n")
        result = _run_cli("expiry", str(broken_pkg), "--version", "9.0", cwd=tmp_path)
        assert result.returncode == 3, result.stdout + result.stderr
        combined = result.stdout + result.stderr
        assert "_nonexistent_module_xyz_" in combined
        assert "Could not determine the current package version" not in combined

    @pytest.mark.parametrize(
        "subcommand",
        [
            pytest.param("all", id="all_plain_directory_exits_0"),
            pytest.param("status", id="status_plain_directory_exits_0"),
        ],
    )
    def test_plain_directory_exits_0(self, tmp_path: Path, subcommand: str) -> None:
        """'pydeprecate all|status <plaindir>' exits 0 on a plain dir without __init__.py.

        For ``all``: cmd_check already scans plain directories; cmd_all appends a status table afterwards.
        Resolving the module name for that advisory table must not turn a clean run into exit 1 on a directory that
        has no importable package — the table is a display artifact, not a pass/fail gate.

        For ``status``: status generation is never a pass/fail gate.
        """
        plain = tmp_path / "plain"
        plain.mkdir()
        (plain / "mod.py").write_text("x = 1\n")
        result = _run_cli(subcommand, str(plain), cwd=tmp_path)
        assert result.returncode == 0

    def test_check_plain_directory_warns_nested_files_on_stderr(self, tmp_path: Path) -> None:
        """'pydeprecate check <plaindir>' warns on stderr when the directory contains nested .py files.

        Plain directories are scanned one level deep only. When nested ``.py`` files are present in
        sub-directories they are silently skipped, but users must be informed via stderr so they know
        to switch to an importable package layout if they want full recursive coverage.

        """
        plain = tmp_path / "plain"
        plain.mkdir()
        (plain / "mod.py").write_text("x = 1\n")
        sub = plain / "sub"
        sub.mkdir()
        (sub / "nested.py").write_text("y = 2\n")
        result = _run_cli("check", str(plain), cwd=tmp_path)
        assert result.returncode == 0
        assert "Skipping nested Python files" in result.stderr

    def test_help_lists_subcommands(self) -> None:
        """'pydeprecate --help' output includes the six subcommand names."""
        result = _run_cli("--help")
        assert result.returncode == 0
        combined = result.stdout + result.stderr
        for name in ("check", "expiry", "policy", "chains", "all", "status"):
            assert name in combined, f"subcommand '{name}' missing from --help output"

    @_requires_packaging
    @pytest.mark.parametrize(
        "flags",
        [
            pytest.param((), id="reports_violation"),
            pytest.param(("--min-grace=0.2",), id="float-minor-delta"),
            pytest.param(("--min-grace=1.0",), id="float-major-delta"),
        ],
    )
    def test_policy_subcommand_reports_violation(self, tmp_path: Path, flags: tuple[str, ...]) -> None:
        """``policy <path>`` exits 1 and names the broken rule for an aggressive removal schedule.

        The package deprecates and removes inside the same `1.x` line, which is the schedule a reviewer is
        meant to catch before release: callers get no version they can upgrade through. An unquoted numeric
        ``--min-grace`` such as ``0.2`` or ``1.0`` spells a delta and must still enforce the window, neither
        rejected as malformed (exit 2) nor silently skipped (exit 0).

        """
        pkg = _make_pkg(tmp_path, name="aggressivepkg", content=_MYPKG_INIT_AGGRESSIVE)
        result = _run_cli("policy", str(pkg), *flags, cwd=tmp_path)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "[min-grace]" in result.stdout

    @_requires_packaging
    def test_policy_subcommand_rule_can_be_disabled(self, tmp_path: Path) -> None:
        """'--min-grace=None' drops the grace-window rule so a same-line removal passes the gate.

        A project that ships removals inside a release line still wants the remaining rules; without a working
        opt-out flag the whole subcommand would be unusable for it.
        """
        pkg = _make_pkg(tmp_path, name="aggressivepkg2", content=_MYPKG_INIT_AGGRESSIVE)
        result = _run_cli("policy", str(pkg), "--min-grace=None", cwd=tmp_path)
        assert result.returncode == 0

    @_requires_packaging
    @pytest.mark.parametrize(
        ("table", "flags", "exit_code", "header"),
        [
            # A repository declares its policy once, so CI and every developer run it without repeating flags.
            pytest.param("false", (), 0, "min-grace=None (pyproject.toml)", id="reads_pyproject_table"),
            # The project disabled the window; a maintainer re-enables it for one run and must not lose to the file.
            pytest.param("false", ("--min-grace=0.1",), 1, "min-grace=0.1 (flag)", id="flag_overrides_pyproject"),
            # The inline table names the unit outright and arrives from the TOML parser as a dict.
            pytest.param("{ major = 1 }", (), 1, "min-grace={'major': 1} (pyproject.toml)", id="table_form_min_grace"),
        ],
    )
    def test_policy_pyproject_min_grace(
        self, tmp_path: Path, table: str, flags: tuple[str, ...], exit_code: int, header: str
    ) -> None:
        """``policy`` applies ``[tool.pydeprecate.policy] min-grace``, and a typed flag beats the file.

        The aggressive package fails the built-in window, so the exit code shows which setting ran and the header
        names the source it came from.

        """
        pkg = _make_pkg(tmp_path, name="aggressivepkg4", content=_MYPKG_INIT_AGGRESSIVE)
        (tmp_path / "pyproject.toml").write_text(f"[tool.pydeprecate.policy]\nmin-grace = {table}\n")
        result = _run_cli("policy", str(pkg), *flags, cwd=tmp_path)
        assert result.returncode == exit_code, result
        assert header in result.stdout
        assert ("[min-grace]" in result.stdout) is (exit_code == 1)

    @pytest.mark.parametrize(
        ("config", "flags", "expected"),
        [
            # A usage error sourced from the file must point at the file, not at a flag the reader never typed.
            pytest.param(
                '[tool.pydeprecate.policy]\nmin-grace = "bogus"\n',
                (),
                ("pyproject.toml",),
                id="malformed_pyproject_value",
            ),
            # ``1`` is one *what*? The gate refuses to guess and names the spelling the author should write.
            pytest.param("", ("--min-grace=1",), ("expected `1.0`",), id="bare_major"),
            # A typo gets the accepted spellings, not a scan failure, a stack trace or a silently ignored flag.
            pytest.param("", ("--min-grace=bogus",), ("min_grace", "0.0.1"), id="invalid_min_grace"),
        ],
    )
    def test_policy_malformed_min_grace_exits_two(
        self, tmp_path: Path, config: str, flags: tuple[str, ...], expected: tuple[str, ...]
    ) -> None:
        """A malformed ``min-grace``, typed or declared in ``pyproject.toml``, exits 2 before any scan.

        The message has to tell the user where the bad value came from or what to write instead.

        """
        pkg = _make_pkg(tmp_path)
        (tmp_path / "pyproject.toml").write_text(config)
        result = _run_cli("policy", str(pkg), *flags, cwd=tmp_path)
        assert result.returncode == 2, result
        assert all(text in result.stderr for text in expected), result.stderr
        assert "Scanning:" not in result.stdout

    @pytest.mark.parametrize(
        ("flags", "exit_code", "header"),
        [
            pytest.param((), 0, "Exclude: mypkg.tests (pyproject.toml)", id="from_pyproject_skips_package"),
            # A typed pattern that matches nothing replaces the file's list and brings the subtree back.
            pytest.param(
                ("--exclude=mypkg.nothing",), 1, "Exclude: mypkg.nothing (flag)", id="flag_overrides_pyproject"
            ),
        ],
    )
    def test_exclude_source(self, tmp_path: Path, flags: tuple[str, ...], exit_code: int, header: str) -> None:
        """``check`` leaves out the ``exclude`` list of ``pyproject.toml``, and a typed ``--exclude`` replaces it.

        The fixture package carries an invalid mapping inside ``mypkg.tests``; with that subtree excluded the scan
        finds nothing and exits 0, and the header shows where the exclusion came from.

        """
        pkg = _make_pkg(tmp_path, content="")
        (pkg / "tests").mkdir()
        (pkg / "tests" / "__init__.py").write_text(_MYPKG_INIT_INVALID)
        (tmp_path / "pyproject.toml").write_text('[tool.pydeprecate]\nexclude = ["mypkg.tests"]\n')
        result = _run_cli("check", str(pkg), *flags, cwd=tmp_path)
        assert result.returncode == exit_code, result
        assert header in result.stdout
        assert ("No deprecated callables found" in result.stdout) is (exit_code == 0)

    def test_all_subcommand_reads_pyproject_table(self, tmp_path: Path) -> None:
        """'pydeprecate all <path>' runs its advisory policy pass with the ``pyproject.toml`` settings.

        ``all`` never fails on policy, but its printed advisory must reflect the project's declared rules,
        otherwise the summary a developer reads locally disagrees with the dedicated ``policy`` gate in CI.
        """
        pkg = _make_pkg(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[tool.pydeprecate.policy]\nmessage-required = false\n")
        result = _run_cli("all", str(pkg), cwd=tmp_path)
        assert result.returncode == 0, result
        assert "message-required=False (pyproject.toml)" in result.stdout

    @_requires_packaging
    @pytest.mark.parametrize(
        ("table", "echo", "exit_code"),
        [
            pytest.param("{ function = false }", "{'function': False}", 0, id="function-window-off"),
            pytest.param('{ function = "0.1" }', "{'function': '0.1'}", 0, id="function-window-applies"),
            pytest.param('{ module = "0.1" }', "{'module': '0.1'}", 1, id="other-kind-leaves-functions-on-default"),
        ],
    )
    @pytest.mark.parametrize("scan_flags", [(), ("--static",)], ids=["import", "static"])
    def test_policy_pyproject_kind_table(
        self, tmp_path: Path, table: str, echo: str, exit_code: int, scan_flags: tuple[str, ...]
    ) -> None:
        """``min-grace`` in ``pyproject.toml`` can set a window per kind, and both scan modes honour it.

        A project removes functions on a quick cadence but guards its modules. The package's function is removed one
        minor release after its deprecation, short of the built-in three. Switching the *function* window off, or
        setting it to one minor, lets it pass; setting only the *module* window to one minor leaves the function on the
        default, so it still fails and a window applied to every kind would be caught. The import scan and the
        ``--static`` source scan must reach the same verdict, and the header must echo the table the project declared.
        """
        content = _MYPKG_INIT_AGGRESSIVE.replace('remove_in="1.0"', 'remove_in="1.1"')
        pkg = _make_pkg(tmp_path, name="aggressivepkgkind", content=content)
        (tmp_path / "pyproject.toml").write_text(f"[tool.pydeprecate.policy]\nmin-grace = {table}\n")
        result = _run_cli("policy", str(pkg), *scan_flags, cwd=tmp_path)
        assert result.returncode == exit_code, result
        assert f"min-grace={echo} (pyproject.toml)" in result.stdout

    @_requires_packaging
    @pytest.mark.parametrize(
        ("declaration", "min_grace", "expected_exit", "expected_text"),
        [
            pytest.param(
                "def first_version(): return '1.0'\n"
                "@deprecated(target=TargetMode.NOTIFY, deprecated_in=first_version(), remove_in='2.0')\n"
                "def old(): pass\n",
                "{ function = false }",
                0,
                "No deprecation policy violations found",
                id="disabled-function-with-dynamic-version",
            ),
            pytest.param(
                "class Current: pass\nAlias = Current\n"
                "Old = deprecated(target=TargetMode.NOTIFY, deprecated_in='1.0', remove_in='1.1')(Alias)\n",
                '{ function = false, class = "1.0" }',
                1,
                "[min-grace]",
                id="aliased-class",
            ),
            pytest.param(
                "def source(): pass\n"
                "source = deprecated(target=TargetMode.NOTIFY, deprecated_in='1.0', remove_in='1.1')(source)\n",
                '{ function = "1.0", class = false }',
                1,
                "[min-grace]",
                id="in-place-function-wrapper",
            ),
            pytest.param(
                "class Current: pass\n"
                "class Holder:\n"
                "    Old = deprecated(target=TargetMode.NOTIFY, deprecated_in='1.0', remove_in='1.1')(Current)\n"
                "    def Current(self): pass\n",
                '{ function = false, class = "1.0" }',
                1,
                "[min-grace]",
                id="class-binding-before-local-shadow",
            ),
            pytest.param(
                "class Holder:\n    old = deprecated_instance({}, deprecated_in='1.0', remove_in='1.1')\n",
                '{ function = "1.0", instance = false }',
                0,
                "No deprecation policy violations found",
                id="class-held-instance",
            ),
            pytest.param(
                "class Holder:\n    old = deprecated_instance({}, deprecated_in='1.0', remove_in='1.1')\n",
                '{ function = false, instance = "1.0" }',
                1,
                "[min-grace]",
                id="class-held-instance-enforced",
            ),
        ],
    )
    @pytest.mark.parametrize(
        "scan_flags",
        [
            pytest.param((), id="import"),
            pytest.param(("--static",), id="static"),
        ],
    )
    def test_policy_strict_uses_wrapped_api_kind(
        self,
        tmp_path: Path,
        declaration: str,
        min_grace: str,
        expected_exit: int,
        expected_text: str,
        scan_flags: tuple[str, ...],
    ) -> None:
        """Use the kind of each deprecated API in strict policy runs.

        A project exempts fast-moving APIs but keeps longer windows for stable APIs. Computed versions on an exempt
        function must not create a gap, and aliases and class attributes must not change the applicable policy.
        """
        source = "from deprecate import TargetMode, deprecated, deprecated_instance\n" + declaration
        pkg = _make_pkg(tmp_path, content=source)
        (tmp_path / "pyproject.toml").write_text(
            f"[tool.pydeprecate.policy]\nmin-grace = {min_grace}\nmessage-required = false\n"
        )

        result = _run_cli("policy", str(pkg), "--strict", *scan_flags, cwd=tmp_path)

        assert result.returncode == expected_exit, result
        assert expected_text in result.stdout, result
        assert "pydeprecate gap:" not in result.stderr, result

    @_requires_packaging
    @pytest.mark.parametrize(
        ("declaration", "alternative"),
        [
            pytest.param(
                "def make_api(): return lambda: None\n"
                "Old = deprecated(target=TargetMode.NOTIFY, deprecated_in='1.0', remove_in='1.1')(make_api())\n",
                "function",
                id="computed-deprecation-source",
            ),
            pytest.param(
                "from builtins import type as make_class\n"
                "Old = deprecated_instance(make_class('New', (), {}), deprecated_in='1.0', remove_in='1.1')\n",
                "instance",
                id="computed-proxy-object",
            ),
            pytest.param(
                "class Current: pass\n"
                "def proxy_args(): return (Current,)\n"
                "Old = deprecated_instance(*proxy_args(), deprecated_in='1.0', remove_in='1.1')\n",
                "instance",
                id="unsettled-proxy-arguments",
            ),
            pytest.param(
                "def make_class(func): return type('Made', (), {})\n"
                "@make_class\n"
                "def source(): pass\n"
                "source = deprecated(target=TargetMode.NOTIFY, deprecated_in='1.0', remove_in='1.1')(source)\n",
                "function",
                id="in-place-decorated-source",
            ),
            pytest.param(
                "import sys\n"
                "if sys.platform:\n"
                "    def source(): pass\n"
                "source = deprecated(target=TargetMode.NOTIFY, deprecated_in='1.0', remove_in='1.1')(source)\n",
                "function",
                id="in-place-conditional-source",
            ),
        ],
    )
    def test_policy_static_strict_reports_unsettled_kind_only_if_it_matters(
        self, tmp_path: Path, declaration: str, alternative: str
    ) -> None:
        """Report a policy gap for an unresolved kind only when policy depends on it.

        An import-free audit cannot determine whether a factory call returns a class or a function. Different
        windows require a gap. A shared window can still judge the literal versions.
        """
        pkg = _make_pkg(
            tmp_path,
            content="from deprecate import TargetMode, deprecated, deprecated_instance\n" + declaration,
        )
        config = tmp_path / "pyproject.toml"
        config.write_text(
            f'[tool.pydeprecate.policy]\nmin-grace = {{ {alternative} = false, class = "1.0" }}\n'
            "message-required = false\n"
        )

        result = _run_cli("policy", str(pkg), "--strict", "--static", cwd=tmp_path)

        assert result.returncode == 1, result
        assert "wrapper kind" in result.stderr, result
        assert "[min-grace]" not in result.stdout, result
        scan = find_deprecation_wrappers_static(pkg)
        with pytest.warns(UserWarning, match="Wrapper kind is not statically resolvable"):
            assert (
                validate_deprecation_policy(scan, min_grace={alternative: None, "class": "1.0"}, message_required=False)
                == []
            )

        config.write_text(
            f'[tool.pydeprecate.policy]\nmin-grace = {{ {alternative} = "1.0", class = "1.0" }}\n'
            "message-required = false\n"
        )
        result = _run_cli("policy", str(pkg), "--strict", "--static", cwd=tmp_path)
        assert result.returncode == 1, result
        assert "[min-grace]" in result.stdout, result
        assert "wrapper kind" not in result.stderr, result

    @_requires_packaging
    def test_policy_static_skips_unsettled_kind_without_removal(self, tmp_path: Path) -> None:
        """Skip the grace check when an API has no retirement date.

        A notice-only deprecation can wrap a class or function. Even under a per-kind policy, there is no grace
        window to verify until the project schedules a removal.
        """
        pkg = _make_pkg(
            tmp_path,
            content=(
                "from deprecate import TargetMode, deprecated\n"
                "def make_api(): return lambda: None\n"
                "Old = deprecated(target=TargetMode.NOTIFY, deprecated_in='1.0')(make_api())\n"
            ),
        )
        (tmp_path / "pyproject.toml").write_text(
            '[tool.pydeprecate.policy]\nmin-grace = { function = false, class = "1.0" }\nmessage-required = false\n'
        )

        report = tmp_path / "report.json"

        result = _run_cli("policy", str(pkg), "--strict", "--static", f"--report-json={report}", cwd=tmp_path)

        assert result.returncode == 0, result
        assert "pydeprecate gap:" not in result.stderr, result
        # an empty scan passes both checks above, so the wrapper itself has to be in the report
        assert "`mypkg.Old`" in json.loads(report.read_text(encoding="utf-8"))["table"]

    def test_subcommand_help(self) -> None:
        """``expiry --help`` exits 0 and shows the expiry-specific ``--version`` option.

        A user looks up how to pin the comparison version before wiring the gate into a release pipeline.

        """
        result = _run_cli("expiry", "--help")
        assert result.returncode == 0
        assert "--version" in result.stdout

    def test_legacy_negation_spelling_is_accepted_but_unlisted(self, tmp_path: Path) -> None:
        """The older ``--norecursive`` spelling still negates the flag, while ``--help`` lists only ``--no-recursive``.

        Command lines written for 0.14 and earlier use the ``--no<flag>`` form; they must keep working after the
        documented spelling became ``--no-<flag>``, without the help showing two names for one switch.

        """
        pkg = _make_pkg(tmp_path)
        (pkg / "sub.py").write_text(_MYPKG_INIT_INVALID)
        scan = _run_cli("check", "--norecursive", str(pkg), cwd=tmp_path)
        help_text = _run_cli("check", "--help").stdout
        assert scan.returncode == 0, scan.stdout + scan.stderr
        assert "--no-recursive" in help_text
        assert "--norecursive" not in help_text

    @pytest.mark.parametrize(
        "flag",
        [
            pytest.param("--exit-zero", id="check_exit_zero_dash_form"),
            pytest.param("--exit_zero", id="check_exit_zero_underscore_form"),
        ],
    )
    def test_check_exit_zero_forces_success(self, tmp_path: Path, flag: str) -> None:
        """'--exit-zero' forces exit 0 even when invalid args are found.

        The dash form is the documented spelling; '--exit_zero' (underscore), which command lines written for the
        earlier parser use, is accepted as an alias for it. The finding is still printed.
        """
        pkg = _make_pkg(tmp_path, name="badpkg", content=_MYPKG_INIT_INVALID)
        result = _run_cli("check", str(pkg), flag, env=_cli_env(COLUMNS="500"), cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "nonexistent" in result.stdout


@pytest.mark.subprocess
class TestCliPreCommitArgs:
    """Tests for argument orders a pre-commit hook produces (``entry`` + ``args``, no filenames)."""

    def test_exit_zero_before_path_scans_path(self, tmp_path: Path) -> None:
        """``check --exit-zero <pkg>`` scans ``<pkg>`` and reports its findings without failing.

        A ``pydeprecate-check`` hook config ``args: [--exit-zero, src/mypkg]`` puts the flag first. The run must
        scan the named package — the header names it and the invalid mapping is reported — instead of binding the
        path to ``--exit-zero`` and scanning the current directory with exit 0.

        """
        pkg = _make_pkg(tmp_path, content=_MYPKG_INIT_INVALID)
        result = _run_cli("check", "--exit-zero", str(pkg), env=_cli_env(COLUMNS="500"), cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert f"Scanning: {pkg}" in result.stdout
        assert "nonexistent" in result.stdout

    @pytest.mark.parametrize(
        ("flags", "exit_code", "submodule_reported"),
        [
            pytest.param(("--no-recursive",), 0, False, id="norecursive-skips-submodule"),
            pytest.param((), 1, True, id="default-scans-submodule"),
        ],
    )
    def test_norecursive_before_path_scans_path(
        self, tmp_path: Path, flags: tuple[str, ...], exit_code: int, submodule_reported: bool
    ) -> None:
        """``check --no-recursive <pkg>`` scans ``<pkg>`` top-level only instead of exiting 2.

        A bare negated flag takes no value, so the path after it must stay a path and the order of flags and path
        does not matter. The package root is valid while its submodule
        holds an invalid wrapper, so the flag is observable: the submodule finding is absent under
        ``--no-recursive`` and present (exit 1) on the default recursive scan.

        """
        pkg = _make_pkg(tmp_path)
        (pkg / "sub.py").write_text(_MYPKG_INIT_INVALID)
        result = _run_cli("check", *flags, str(pkg), env=_cli_env(COLUMNS="500"), cwd=tmp_path)
        assert result.returncode == exit_code, result.stderr
        assert f"Scanning: {pkg}" in result.stdout
        assert ("nonexistent" in result.stdout) is submodule_reported

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            pytest.param(("-r", "{b}"), "unrecognized arguments: -r", id="short-flag-swallows-path"),
            pytest.param(("{a}", "--exit-zero=yes"), "--exit-zero: expects True or False", id="non-bool-value"),
        ],
    )
    def test_non_bool_value_exits_two(self, tmp_path: Path, args: tuple[str, ...], message: str) -> None:
        """A short flag or a non-boolean flag value exits 2 without scanning anything.

        Short ``-r <path>``, which the earlier parser accepted, and ``--exit-zero=yes`` must fail before any scan
        output, so a hook never reports a pass or findings for a run it should have rejected. Only
        ``true``/``false``/``1``/``0`` are boolean spellings; anything else would bind a truthy string and pass.

        """
        pkg_a = _make_pkg(tmp_path, name="pkg_a")
        pkg_b = _make_pkg(tmp_path, name="pkg_b", content=_MYPKG_INIT_INVALID)
        argv = [arg.format(a=pkg_a, b=pkg_b) for arg in args]
        result = _run_cli("check", *argv, env=_cli_env(COLUMNS="500"), cwd=tmp_path)
        assert result.returncode == 2, result.stderr
        assert message in result.stderr
        assert "Scanning:" not in result.stdout

    @pytest.mark.parametrize("subcommand", ["check", "chains"])
    def test_explicit_flags_do_not_hide_second_path(self, tmp_path: Path, subcommand: str) -> None:
        """Two package paths after explicit boolean options are both scanned, and the second one's error fails the run.

        A hook listing two packages must not lose the second one to an option slot after the boolean flags; since
        several paths are accepted, both are audited.

        """
        pkg_a = _make_pkg(tmp_path, name="pkg_a")
        pkg_b = _make_pkg(tmp_path, name="pkg_b", content=_MYPKG_INIT_INVALID)
        result = _run_cli(subcommand, "--no-recursive", "--no-exit-zero", str(pkg_a), str(pkg_b), cwd=tmp_path)
        assert result.returncode == (1 if subcommand == "check" else 0), result
        assert result.stdout.count("Scanning:") == 2
        assert ("nonexistent" in result.stdout) is (subcommand == "check")

    @pytest.mark.parametrize("option", ["--no-wrappers", "--no_wrappers", "-no-wrappers"])
    def test_negated_private_option_does_not_skip_scan(self, tmp_path: Path, option: str) -> None:
        """Private wrapper injection cannot be selected through negated option spellings.

        An invalid package normally fails its audit. A negated private option used to inject False as the
        prescanned wrapper list and turn that same audit into an empty successful scan.

        """
        pkg = _make_pkg(tmp_path, content=_MYPKG_INIT_INVALID)
        control = _run_cli("check", str(pkg), cwd=tmp_path)
        assert control.returncode == 1, control
        assert "nonexistent" in control.stdout
        result = _run_cli("check", str(pkg), option, cwd=tmp_path)
        assert result.returncode == 2, result
        assert "Scanning:" not in result.stdout


#: Every subcommand with the exit code it gives `_MYPKG_INIT` (one wrapper, ``remove_in="9.0"``) at version ``9.0``.
_PARITY_SUBCOMMANDS = [
    pytest.param("check", (), 0, id="check"),
    pytest.param("expiry", ("--version=9.0",), 1, id="expiry"),
    pytest.param("policy", (), 0, id="policy"),
    pytest.param("chains", (), 0, id="chains"),
    pytest.param("all", ("--version=9.0",), 1, id="all"),
    pytest.param("status", ("--version=9.0",), 0, id="status"),
]


@pytest.mark.subprocess
class TestCliParserParity:
    """Golden command lines every subcommand keeps across a change of the argument parser."""

    @pytest.mark.parametrize(("subcommand", "extra", "exit_code"), _PARITY_SUBCOMMANDS)
    @pytest.mark.parametrize(
        "layout",
        [
            pytest.param(("--no-recursive", "{pkg}"), id="flag-before-path"),
            pytest.param(("{pkg}", "--no-recursive"), id="flag-after-path"),
            pytest.param(("--norecursive", "{pkg}"), id="legacy-negation"),
            pytest.param(("--recursive=false", "{pkg}"), id="attached-literal"),
            pytest.param(("--recursive", "0", "{pkg}"), id="separate-literal"),
        ],
    )
    def test_flag_position_keeps_path_and_exit_code(
        self, tmp_path: Path, subcommand: str, extra: tuple[str, ...], exit_code: int, layout: tuple[str, ...]
    ) -> None:
        """A boolean flag before or after the path, in any accepted spelling, scans that path with the usual outcome.

        Pre-commit hooks build ``entry + args`` and so put flags before the path, while users type them after it. Both
        orders and every boolean spelling (``--no-recursive``, the older ``--norecursive``, an attached or a
        separate ``true``/``false``/``1``/``0`` literal) must scan the named package and give the subcommand's normal
        exit code, never scan the current directory or swallow the path as the flag's value.

        """
        pkg = _make_pkg(tmp_path)
        argv = [arg.format(pkg=pkg) for arg in layout]
        result = _run_cli(subcommand, *argv, *extra, env=_cli_env(COLUMNS="1000"), cwd=tmp_path)
        assert result.returncode == exit_code, result.stdout + result.stderr
        assert f"Scanning: {pkg}" in result.stdout

    @_requires_packaging
    @pytest.mark.parametrize(
        ("subcommand", "exit_code"),
        [
            pytest.param("expiry", 1, id="expiry"),
            pytest.param("all", 1, id="all"),
            pytest.param("status", 0, id="status"),
        ],
    )
    def test_flag_between_positionals_keeps_version(self, tmp_path: Path, subcommand: str, exit_code: int) -> None:
        """``<sub> <pkg> --no-recursive 9.0`` binds the second positional to the version, the flag in between.

        Python 3.9's argparse loses a positional that follows an optional between two optional positionals unless the
        arguments are parsed intermixed; the version must still be the user-provided ``9.0`` on every interpreter.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli(subcommand, str(pkg), "--no-recursive", "9.0", env=_cli_env(COLUMNS="1000"), cwd=tmp_path)
        assert result.returncode == exit_code, result.stdout + result.stderr
        assert "Version: 9.0 (user-provided)" in result.stdout

    @pytest.mark.parametrize(("subcommand", "extra", "exit_code"), _PARITY_SUBCOMMANDS)
    @pytest.mark.parametrize("option", ["--bogus-flag", "--exit-zeros"])
    def test_unknown_option_exits_two(
        self, tmp_path: Path, subcommand: str, extra: tuple[str, ...], exit_code: int, option: str
    ) -> None:
        """An unknown option exits 2 on every subcommand without scanning anything.

        A typo must fail the CI step rather than run the gate with the option silently dropped.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli(subcommand, str(pkg), *extra, option, env=_cli_env(COLUMNS="1000"), cwd=tmp_path)
        assert result.returncode == 2, result.stdout + result.stderr
        assert f"unrecognized arguments: {option}" in result.stderr
        assert "Scanning:" not in result.stdout

    @pytest.mark.parametrize(("subcommand", "extra", "exit_code"), _PARITY_SUBCOMMANDS)
    def test_underscore_spelling_matches_dashes(
        self, tmp_path: Path, subcommand: str, extra: tuple[str, ...], exit_code: int
    ) -> None:
        """Option names spelled with underscores (``--include_members``) act like the dashed spelling.

        Fire accepted both spellings for every option, so CI configs written either way have to keep working.

        """
        pkg = _make_pkg(tmp_path)
        report = tmp_path / "report.json"
        result = _run_cli(
            subcommand, str(pkg), *extra, "--include_members=true", f"--report_json={report}", cwd=tmp_path
        )
        assert result.returncode == exit_code, result.stdout + result.stderr
        assert "old_fn" in json.loads(report.read_text(encoding="utf-8"))["table"]


@pytest.mark.subprocess
class TestCliArgumentValidation:
    """Unknown or misspelled flags and version auto-detection must fail safe, never silently mislead."""

    def test_expiry_misspelled_version_flag_exits_nonzero(self, tmp_path: Path) -> None:
        """'pydeprecate expiry <path> --verison 9.0' (typo) exits non-zero instead of dropping the value.

        A user pinning the comparison version with a typo'd flag must get a hard error; silently dropping
        the flag would run the expiry gate against an auto-detected (wrong) version — false pass or false
        fail with zero diagnostics.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli("expiry", str(pkg), "--verison", "9.0", cwd=tmp_path)
        assert result.returncode == 2
        assert "unrecognized arguments: --verison" in result.stderr

    def test_expiry_module_name_ignores_unrelated_cwd_pyproject(self, tmp_path: Path) -> None:
        """'pydeprecate expiry <module_name>' run from an unrelated project must not steal its version.

        Scanning an importable module *name* (not a filesystem path) from a directory that happens to
        contain another project's ``pyproject.toml`` must not auto-detect that project's version — doing
        so compares deprecation deadlines against a foreign version and flips the CI gate arbitrarily.

        """
        proj = tmp_path / "proj"
        proj.mkdir()
        _make_pkg(proj)
        decoy = tmp_path / "otherproj"
        decoy.mkdir()
        (decoy / "pyproject.toml").write_text('[project]\nname = "fakeproj"\nversion = "9.9.9"\n')
        env = _cli_env()
        env["PYTHONPATH"] = f"{proj}{os.pathsep}{env['PYTHONPATH']}"
        result = _run_cli("expiry", "mypkg", env=env, cwd=decoy)
        assert "9.9.9" not in result.stdout + result.stderr
        assert result.returncode == 0


@pytest.mark.subprocess
class TestCliBoolLiteralValues:
    """Boolean flags take ``True``/``False``/``1``/``0`` in any case, as a separate token or after ``=``."""

    @pytest.mark.parametrize(
        ("literal", "returncode"),
        [
            pytest.param("0", 1, id="zero-gates"),
            pytest.param("false", 1, id="lowercase-false-gates"),
            pytest.param("False", 1, id="capitalised-false-gates"),
            pytest.param("1", 0, id="one-passes"),
            pytest.param("true", 0, id="lowercase-true-passes"),
        ],
    )
    def test_expiry_exit_zero_literal_is_the_flag_value(self, tmp_path: Path, literal: str, returncode: int) -> None:
        """``expiry <pkg> --version 9.0 --exit-zero <literal>`` applies the literal to ``--exit-zero``.

        The package holds one wrapper due for removal in ``9.0``. A literal such as ``0`` used to stay a free token
        that bound to ``version``, so the expiry check compared against version ``0`` and exited 0 although the
        wrapper was expired and ``--exit-zero 0`` asked for the gating exit code.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli("expiry", str(pkg), "--version", "9.0", "--exit-zero", literal, cwd=tmp_path)
        assert result.returncode == returncode, result.stderr
        assert "1 expired wrapper(s) found." in result.stdout


@pytest.mark.subprocess
class TestCliPolicyMessageRequiredFlag:
    """``policy --message-required`` binds like the other boolean flags, wherever it sits beside the path."""

    @pytest.mark.parametrize(
        ("flag", "header"),
        [
            pytest.param("--message-required", "message-required=True (flag)", id="bare"),
            pytest.param("--no-message-required", "message-required=False (flag)", id="negated"),
        ],
    )
    def test_flag_before_path_scans_path(self, tmp_path: Path, flag: str, header: str) -> None:
        """``policy <flag> <pkg>`` scans ``<pkg>`` and reports the flag as the rule's source.

        Before the flag was normalized, ``policy --message-required src/pkg`` bound the path to the flag and exited
        2 with ``Invalid message_required value``, while ``policy src/pkg --message-required`` worked.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli("policy", flag, str(pkg), env=_cli_env(COLUMNS="500"), cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert f"Scanning: {pkg}" in result.stdout
        assert header in result.stdout

    def test_omitted_flag_keeps_pyproject_value(self, tmp_path: Path) -> None:
        """A flag placed before the path leaves an omitted ``--message-required`` to ``[tool.pydeprecate.policy]``.

        Normalizing boolean flags must not turn the omitted ``message_required`` into a typed value, or the project's
        declared policy would silently stop applying whenever another boolean flag is on the command line.

        """
        pkg = _make_pkg(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[tool.pydeprecate.policy]\nmessage-required = false\n")
        result = _run_cli("policy", "--exit-zero", str(pkg), cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "message-required=False (pyproject.toml)" in result.stdout


@pytest.mark.subprocess
class TestCliAttachedBoolLiterals:
    """``--flag=value`` accepts the same boolean spellings as ``--flag value`` instead of exiting 2."""

    @pytest.mark.parametrize(
        ("spelling", "returncode"),
        [
            pytest.param("--exit-zero=true", 0, id="lowercase-true"),
            pytest.param("--exit-zero=1", 0, id="one"),
            pytest.param("--exit-zero=0", 1, id="zero"),
            pytest.param("--exit-zero=false", 1, id="lowercase-false"),
        ],
    )
    def test_attached_literal_sets_exit_zero(self, tmp_path: Path, spelling: str, returncode: int) -> None:
        """``check <pkg> --exit-zero=<literal>`` honours the literal on a package with an invalid mapping.

        Before the CLI validated boolean flags, ``--exit-zero=true``, ``=1`` and ``=0`` bound a truthy or falsy value
        and worked; the first guard version exited 2 for them. A CI config written for the old behaviour keeps
        working only if the lowercase and numeric spellings still reach the flag as booleans.

        """
        pkg = _make_pkg(tmp_path, content=_MYPKG_INIT_INVALID)
        result = _run_cli("check", str(pkg), spelling, cwd=tmp_path)
        assert result.returncode == returncode, result.stderr
