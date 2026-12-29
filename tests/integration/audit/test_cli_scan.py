"""Integration tests for what a CLI run scans: paths, class members, PEP 702, ``--static`` and several packages."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from deprecate.audit import DeprecationWrapperInfo, find_deprecation_wrappers_static
from tests._helpers import _PACKAGING_AVAILABLE, _requires_packaging
from tests.integration.audit._helpers import (
    _MYPKG_INIT,
    _MYPKG_INIT_AGGRESSIVE,
    _MYPKG_INIT_INVALID,
    _MYPKG_INIT_MULTI_DIGIT_MINOR,
    _REPORT_SCHEMA_FILE,
    _SRC_DIR,
    _cli_env,
    _make_pkg,
    _run_cli,
)


def _table_row(info: DeprecationWrapperInfo) -> tuple[str, str, str]:
    """Return the ``(symbol, deprecated in, remove in)`` cells the report table shows for a scanned wrapper."""
    deprecated_in = info.deprecated_info.deprecated_in
    remove_in = info.deprecated_info.remove_in
    return (
        f"{info.module}.{info.function}",
        f"v{deprecated_in}" if deprecated_in else "—",
        f"v{remove_in}" if remove_in else "—",
    )


def _finding_row(finding: dict[str, Any]) -> tuple[Any, ...]:
    """Return the ``(module, symbol, deprecated in, remove in, file, line)`` of a report finding."""
    location = finding["location"]
    return (
        finding["subject"]["module"],
        finding["subject"]["symbol"],
        finding["deprecated_in"],
        finding["remove_in"],
        (Path(_SRC_DIR).parent / location["file"]).resolve() if location else None,
        location["line"] if location else None,
    )


def _wrapper_row(info: DeprecationWrapperInfo) -> tuple[Any, ...]:
    """Return the ``(module, symbol, deprecated in, remove in, file, line)`` of a scanned wrapper."""
    return (
        info.module,
        info.function,
        info.deprecated_info.deprecated_in,
        info.deprecated_info.remove_in,
        Path(info.source_file).resolve() if info.source_file else None,
        info.source_line,
    )


# Inert project-root file: it sits beside the packages but must never be imported by a package-root scan.
_SETUP_PY_INERT = "# placeholder for a project-root setup script\n"


def _make_flat_root(tmp_path: Path, *package_names: str) -> Path:
    """Create a project root holding the named invalid-wrapper packages beside an inert ``setup.py``.

    A package named ``tests`` is created empty, the way a flat-layout project keeps its test suite importable.
    """
    for name in package_names:
        _make_pkg(tmp_path, name=name, content="" if name == "tests" else _MYPKG_INIT_INVALID)
    (tmp_path / "setup.py").write_text(_SETUP_PY_INERT)
    return tmp_path


@pytest.mark.subprocess
class TestCliPackageRootScan:
    """A no-path scan from a project root resolves one package, and never silently audits nothing."""

    @pytest.mark.parametrize("subcommand", ["check", "expiry", "policy", "chains", "status", "all"])
    def test_multi_package_root_fails_loudly(self, tmp_path: Path, subcommand: str) -> None:
        """``pydeprecate <subcommand>`` at a root with two packages exits 2 (usage error) and names both.

        The shipped pre-commit hook runs ``pydeprecate check`` with no path. At a flat-layout root holding ``mypkg/``
        and ``tests/`` the scan used to fall back to the top-level ``*.py`` files, import only ``setup.py`` and
        report "No deprecated callables found." with exit 0 — a green hook that audited nothing. The argument is
        ambiguous, not a finding, so every subcommand refuses it the same way, as a usage error with a plain message
        rather than an uncaught ``ValueError``, and before it prints a scan header.

        """
        root = _make_flat_root(tmp_path, "mypkg", "tests")
        result = _run_cli(subcommand, cwd=root)
        assert result.returncode == 2, result.stdout + result.stderr
        assert "contains multiple packages (mypkg, tests)" in result.stderr
        assert "ValueError" not in result.stderr
        assert "Scanning:" not in result.stdout

    def test_single_package_root_still_reports(self, tmp_path: Path) -> None:
        """``pydeprecate check`` at a root with exactly one package scans it and reports its findings.

        The no-path default has to keep resolving the lone package of a flat-layout project root, or a hook
        configured with no ``args`` could not audit anything.

        """
        root = _make_flat_root(tmp_path, "mypkg")
        result = _run_cli("check", env=_cli_env(COLUMNS="500"), cwd=root)
        assert result.returncode == 1, result.stderr
        assert "nonexistent" in result.stdout

    def test_plain_directory_without_packages_exits_zero(self, tmp_path: Path) -> None:
        """``pydeprecate check`` in a directory with no package keeps scanning its top-level modules.

        Only two or more packages are ambiguous. A scripts directory with no ``__init__.py`` has nothing to choose
        between, so the top-level-module fallback still applies and a clean directory exits 0. The script holds a sound
        wrapper, so the output shows that the module was read rather than skipped.

        """
        (tmp_path / "plain_script.py").write_text(_PLAIN_MODULE_SRC)
        result = _run_cli("check", cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "All deprecated wrappers look correct!" in result.stdout


# Top-level module of a plain directory (no ``__init__.py``): one wrapper overdue at 3.0, clean for check/policy.
_PLAIN_MODULE_SRC = """\
from deprecate import deprecated


def new_fn(x: int) -> int:
    return x


@deprecated(target=new_fn, deprecated_in="1.0", remove_in="2.0", args_mapping={"old": "x"})
def old_fn(old: int) -> int:
    pass
"""

# Module-level code that reports which command-line arguments an imported module can see.
_ARGV_PROBE_SRC = 'import sys\n\nprint("ARGV:", sys.argv[1:], file=sys.stderr)\n'

# Package whose only deprecations are class members: a stacked-remap chain overdue at 3.0, and a warn-only method
# with a one-minor grace window (a policy violation). Every gate fails on them unless members are left out.
_MEMBERS_ONLY_SRC = '''\
from deprecate import TargetMode, deprecated


class Legacy:
    """Holds the package's only deprecations."""

    @deprecated(target=TargetMode.ARGS_REMAP, deprecated_in="1.0", remove_in="2.0", args_mapping={"c1": "nc2"})
    @deprecated(target=TargetMode.ARGS_REMAP, deprecated_in="1.0", remove_in="2.0", args_mapping={"nc1": "nc2"})
    def scale(self, base: int, c1: int = 0, nc1: int = 0, nc2: int = 2) -> int:
        return base

    @deprecated(target=None, deprecated_in="1.0", remove_in="1.1")
    def old_reset(self) -> None:
        """Warn-only member."""
'''

# (subcommand, extra args, exit code with members scanned) for the member-only package above.
_MEMBER_GATES = [
    pytest.param("check", (), 0, id="check"),
    pytest.param("expiry", ("--version", "3.0"), 1, id="expiry"),
    pytest.param("policy", (), 1, id="policy"),
    pytest.param("chains", (), 1, id="chains"),
    pytest.param("all", ("--version", "3.0"), 1, id="all"),
    pytest.param("status", ("--version", "3.0"), 0, id="status"),
]


def _check_plain_module(
    tmp_path: Path, module_name: str, *args: str
) -> tuple[Path, subprocess.CompletedProcess[str], dict[str, Any]]:
    """Run ``check`` on a plain directory holding one script; return the script path, the run and its report."""
    plain = tmp_path / "scripts"
    plain.mkdir()
    source = plain / f"{module_name}.py"
    source.write_text(_PLAIN_MODULE_SRC, encoding="utf-8")
    report = tmp_path / "report.json"
    result = _run_cli("check", str(plain), *args, f"--report-json={report}", env=_cli_env(COLUMNS="1000"), cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    return source, result, json.loads(report.read_text(encoding="utf-8"))


@pytest.mark.subprocess
class TestCliScanTarget:
    """Every subcommand turns the same path into the same scan."""

    @_requires_packaging
    @pytest.mark.parametrize(
        ("subcommand", "extra", "returncode", "expected"),
        [
            pytest.param("check", (), 0, "All deprecated wrappers look correct!", id="check"),
            pytest.param("expiry", ("--version", "3.0"), 1, "1 expired wrapper(s) found.", id="expiry"),
            pytest.param("policy", (), 0, "No deprecation policy violations found.", id="policy"),
            pytest.param("chains", (), 0, "No deprecation chains found.", id="chains"),
            pytest.param("all", ("--version", "3.0"), 1, "1 expired wrapper(s) found.", id="all"),
            pytest.param("status", ("--version", "3.0"), 0, "Past Removal Date", id="status"),
        ],
    )
    def test_plain_directory_scanned_by_every_subcommand(
        self, tmp_path: Path, subcommand: str, extra: tuple[str, ...], returncode: int, expected: str
    ) -> None:
        """A plain directory of top-level modules is scanned the same way by every subcommand.

        A scripts directory without ``__init__.py`` used to pass ``check`` and render in ``status`` while standalone
        ``expiry`` and ``chains`` refused it with an uncaught ``ValueError`` — yet ``all`` ran both of those checks on
        the very same directory. Each gate must reach the module's wrapper and report its own verdict on it.

        """
        plain = tmp_path / "scripts"
        plain.mkdir()
        (plain / "legacy_mod.py").write_text(_PLAIN_MODULE_SRC)
        result = _run_cli(subcommand, str(plain), *extra, env=_cli_env(COLUMNS="200"), cwd=tmp_path)
        assert result.returncode == returncode, result.stdout + result.stderr
        assert expected in result.stdout
        assert "ValueError" not in result.stderr

    @pytest.mark.parametrize("subcommand", ["check", "expiry", "policy", "chains", "status", "all"])
    def test_file_path_exits_two(self, tmp_path: Path, subcommand: str) -> None:
        """A single ``.py`` file is refused by every subcommand as a usage error before any scan starts.

        Wrappers are resolved through importable modules, never single files; a hook or CI step that passes one is
        misconfigured, so it must get a plain message and exit 2 — not an uncaught ``ValueError`` at exit 1 that
        reads like a failed audit.

        """
        module = tmp_path / "legacy_mod.py"
        module.write_text(_PLAIN_MODULE_SRC)
        result = _run_cli(subcommand, str(module), cwd=tmp_path)
        assert result.returncode == 2, result.stdout + result.stderr
        assert "File paths are not supported" in result.stderr
        assert "ValueError" not in result.stderr
        assert "Scanning:" not in result.stdout

    @pytest.mark.parametrize("layout", ["package", "plain-directory"])
    def test_scanned_module_never_sees_cli_arguments(self, tmp_path: Path, layout: str) -> None:
        """Module-level code of the scanned package sees no pydeprecate arguments, whatever the path layout.

        A module that parses ``sys.argv`` at import time (a script entry point, an ``absl`` flag module) must behave
        the same during a scan of a package directory as during a scan of a plain directory; leaking ``--exit-zero``
        and the scan path into it changes its import-time side effects depending only on how the path was given.

        """
        if layout == "package":
            target = _make_pkg(tmp_path, name="argvpkg", content=_ARGV_PROBE_SRC)
        else:
            target = tmp_path / "argvdir"
            target.mkdir()
            (target / "argv_mod.py").write_text(_ARGV_PROBE_SRC)
        result = _run_cli("check", str(target), "--exit-zero", cwd=tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ARGV: []" in result.stderr

    @pytest.mark.parametrize("subcommand", ["expiry", "status", "all"])
    @pytest.mark.parametrize("dynamic_version", [False, True])
    def test_version_import_hides_arguments(self, tmp_path: Path, subcommand: str, dynamic_version: bool) -> None:
        """Version detection imports parser-sensitive packages with the same empty argv as scanning.

        An uninstalled checkout may parse command-line flags while publishing its version. Both dynamic project
        metadata and the fallback version import must allow the expiry gate and report to audit its wrappers.

        """
        content = (
            "import argparse\nimport sys\n"
            'print("ARGV:", sys.argv[1:], file=sys.stderr)\n'
            "argparse.ArgumentParser().parse_args()\n"
            '__version__ = "3.0"\n' + _PLAIN_MODULE_SRC
        )
        pkg = _make_pkg(tmp_path, name="argvpkg", content=content)
        if dynamic_version:
            (tmp_path / "pyproject.toml").write_text(
                '[project]\nname = "argvpkg"\ndynamic = ["version"]\n', encoding="utf-8"
            )
        report = tmp_path / "report.json"
        result = _run_cli(subcommand, str(pkg), f"--report-json={report}", cwd=tmp_path)
        assert result.returncode == (0 if subcommand == "status" else 1), result.stdout + result.stderr
        assert result.stderr.count("ARGV: []") == 1
        assert "unrecognized arguments" not in result.stderr
        assert "Version: 3.0 (auto-detected)" in result.stdout
        data = json.loads(report.read_text(encoding="utf-8"))
        assert data["gaps"] == []
        assert "Current version: 3.0" in data["table"]
        assert "old_fn" in data["table"]

    @pytest.mark.parametrize("module_name", ["json", "os", "sys", "unique_scan_fixture"])
    def test_excluded_plain_module_reports_no_gap(self, tmp_path: Path, module_name: str) -> None:
        """An excluded script is neither audited nor reported as shadowed.

        A scripts directory can contain json.py or os.py that the project deliberately leaves out of the audit.
        Excluding it must silence the other-copy notice as well as its wrappers, whether or not the name clashes.

        """
        _, result, data = _check_plain_module(tmp_path, module_name, f"--exclude={module_name}")
        assert data["gaps"] == []
        assert "old_fn" not in data["table"]
        assert "other copy audited" not in result.stderr

    def test_unimported_plain_module_is_audited(self, tmp_path: Path) -> None:
        """A script whose name nothing else has imported is audited from its own file.

        Most scripts have unique names, so the scan must list their wrappers and stay quiet about other copies.

        """
        _, result, data = _check_plain_module(tmp_path, "unique_scan_fixture")
        assert data["gaps"] == []
        assert "old_fn" in data["table"]
        assert "other copy audited" not in result.stderr

    @pytest.mark.parametrize("module_name", ["json", "os", "sys"])
    def test_plain_module_import_origin_is_reported(self, tmp_path: Path, module_name: str) -> None:
        """Plain-directory scans disclose names already imported from another file.

        A scripts directory can contain json.py or os.py with deprecations, while the CLI has already imported
        the standard-library names. The report must disclose that those local wrappers were not audited.

        """
        source, result, data = _check_plain_module(tmp_path, module_name)
        module = sys.modules[module_name]
        imported = getattr(module, "__file__", None)
        if imported:
            loaded_from = str(Path(imported).resolve())
        else:
            assert module.__spec__ is not None
            assert module.__spec__.origin is not None
            loaded_from = module.__spec__.origin
        detail = (
            f"`{module_name}` was imported from {loaded_from}, not from {source.resolve()}; the scan audited that copy."
        )
        assert f"pydeprecate gap: other copy audited: {detail}" in result.stderr
        assert [gap["kind"] for gap in data["gaps"]] == ["other copy audited"]
        assert data["gaps"][0]["detail"] == detail
        assert "old_fn" not in data["table"]

    def test_header_names_imported_location(self, tmp_path: Path) -> None:
        """The scan header names the file the scanned package was actually imported from.

        A CI log must show which copy of a package was audited, so a run that picked up an installed copy instead
        of the checkout on disk can be told apart from a clean run of the checkout.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli("check", str(pkg), env=_cli_env(COLUMNS="1000"), cwd=tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"Imported from: {(pkg / '__init__.py').resolve()}" in result.stdout

    def test_second_copy_of_loaded_package_reports_gap(self, tmp_path: Path) -> None:
        """A checkout of a package the CLI process already imported is reported as a gap naming both locations.

        The CLI itself imports ``deprecate``; scanning another checkout of it (a fork, an older release tree) audits
        the copy already in ``sys.modules`` and reports its wrappers as the checkout's. That copy is often the same
        code — CI installs a wheel built from the checkout, then scans ``src/`` — so the run continues, but the log
        and the report must say which copy was actually audited.

        """
        checkout = tmp_path / "other-checkout" / "deprecate"
        checkout.mkdir(parents=True)
        (checkout / "__init__.py").write_text(_MYPKG_INIT)
        report = tmp_path / "report.json"
        result = _run_cli("check", str(checkout), f"--report-json={report}", env=_cli_env(COLUMNS="1000"), cwd=tmp_path)
        loaded_from = Path(_SRC_DIR, "deprecate").resolve()
        assert f"Imported from: {loaded_from / '__init__.py'}" in result.stdout, result.stdout + result.stderr
        assert (
            f"pydeprecate gap: other copy audited: `deprecate` was imported from {loaded_from}, not from"
            f" {checkout.resolve()}; the scan audited that copy." in result.stderr
        )
        gaps = json.loads(report.read_text(encoding="utf-8"))["gaps"]
        assert [gap["kind"] for gap in gaps] == ["other copy audited"]


@pytest.mark.subprocess
@_requires_packaging
class TestCliIncludeMembers:
    """Every scanning subcommand takes ``--no-include-members`` and scans class members by default."""

    @pytest.mark.parametrize(("subcommand", "extra", "returncode"), _MEMBER_GATES)
    def test_members_scanned_by_default(
        self, tmp_path: Path, subcommand: str, extra: tuple[str, ...], returncode: int
    ) -> None:
        """Each subcommand reaches deprecations defined on a class without any flag.

        A package that deprecates only methods (a common shape for an SDK client class) must be gated like one with
        module-level wrappers: the members are reported and every failing gate exits 1.

        """
        pkg = _make_pkg(tmp_path, name="memberpkg", content=_MEMBERS_ONLY_SRC)
        result = _run_cli(subcommand, str(pkg), *extra, env=_cli_env(COLUMNS="1000"), cwd=tmp_path)
        assert result.returncode == returncode, result.stdout + result.stderr
        assert "Legacy." in result.stdout

    @pytest.mark.parametrize(("subcommand", "extra", "returncode"), _MEMBER_GATES)
    def test_noinclude_members_leaves_members_out(
        self, tmp_path: Path, subcommand: str, extra: tuple[str, ...], returncode: int
    ) -> None:
        """``--no-include-members`` scopes every subcommand to module-level wrappers.

        The flag used to exist on ``status`` only, so a project could render a module-level table while ``expiry``
        and ``all`` on the same path still failed on member deprecations. With the flag, no gate sees the members:
        nothing is reported and every gate passes.

        """
        pkg = _make_pkg(tmp_path, name="memberpkg", content=_MEMBERS_ONLY_SRC)
        result = _run_cli(
            subcommand, str(pkg), *extra, "--no-include-members", env=_cli_env(COLUMNS="1000"), cwd=tmp_path
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Legacy." not in result.stdout


_PEP702_ONLY_SRC = '''\
from typing_extensions import deprecated as pep702_deprecated


@pep702_deprecated("Use `fresh` instead.")
def unscheduled(x: int) -> int:
    """Deprecated with PEP 702 only, so it carries no pyDeprecate schedule."""
    return x
'''

_PEP702_MIXED_SRC = (
    _PEP702_ONLY_SRC
    + """
from deprecate import deprecated


def fresh(x: int) -> int:
    return x


@deprecated(target=fresh, deprecated_in="1.0", remove_in="2.0")
def scheduled(x: int) -> int:
    return x
"""
)


@pytest.mark.subprocess
class TestCliStatusIncludePep702:
    """``status --include-pep702`` adds symbols deprecated only with PEP 702 to the inventory table."""

    @pytest.mark.parametrize("n_paths", [1, 2], ids=["one-path", "two-paths"])
    @pytest.mark.parametrize(
        ("flags", "listed"),
        [
            pytest.param((), False, id="default"),
            pytest.param(("--include-pep702",), True, id="opt-in"),
        ],
    )
    def test_pep702_only_symbol_listed_on_opt_in(
        self, tmp_path: Path, n_paths: int, flags: tuple[str, ...], listed: bool
    ) -> None:
        """A PEP 702-only function shows up in the status table only when ``--include-pep702`` is passed.

        A team migrating from ``warnings.deprecated`` runs ``status`` to see everything still deprecated. The
        PEP 702-only symbol has no version schedule, so the gates never report it; the inventory table lists it on
        request, next to the scheduled pyDeprecate wrapper. With two paths each package is scanned in its own worker
        process, so the flag must travel with the worker request as well.

        """
        pkgs = [_make_pkg(tmp_path, name=f"pep702pkg{i}", content=_PEP702_MIXED_SRC) for i in range(n_paths)]
        result = _run_cli(
            "status", *map(str, pkgs), "--version", "1.0", *flags, env=_cli_env(COLUMNS="1000"), cwd=tmp_path
        )
        assert result.returncode == 0, result.stdout + result.stderr
        rows = [line.strip("|").split("|") for line in result.stdout.splitlines() if line.startswith("| `")]
        versions = {cells[0].strip(): (cells[3].strip(), cells[4].strip()) for cells in rows}
        assert {k: v for k, v in versions.items() if k.endswith(".scheduled`")} == {
            f"`pep702pkg{i}.scheduled`": ("v1.0", "v2.0") for i in range(n_paths)
        }
        assert {k: v for k, v in versions.items() if k.endswith(".unscheduled`")} == (
            {f"`pep702pkg{i}.unscheduled`": ("—", "—") for i in range(n_paths)} if listed else {}
        )

    def test_matrix_has_no_version_columns_for_pep702_only(self, tmp_path: Path) -> None:
        """A matrix with only unscheduled symbols renders a valid three-column table.

        A project migrating from the standard deprecation decorator may have no release schedule at all. The
        stdout and JSON copies of the matrix need a delimiter for each actual column.
        """
        pkg = _make_pkg(tmp_path, name="pep702pkg", content=_PEP702_ONLY_SRC)
        report = tmp_path / "status.json"
        result = _run_cli(
            "status", str(pkg), "--include-pep702", "--style", "matrix", f"--report-json={report}", cwd=tmp_path
        )
        assert result.returncode == 0, result.stdout + result.stderr
        table_rows = [line for line in result.stdout.splitlines() if line.startswith("|")]
        assert table_rows == [
            "| Original API | API Type | New API |",
            "| :--- | :--- | :--- |",
            "| `pep702pkg.unscheduled` | callable | `—` |",
        ]
        assert json.loads(report.read_text(encoding="utf-8"))["table"].splitlines()[-3:] == table_rows


# A package whose import needs a runtime dependency the audit environment lacks. Its ``__init__`` drops a sentinel
# file before the failing import, so a test can prove that a ``--static`` run never executed it.
_HEAVYPKG_INIT = """\
from pathlib import Path

Path(__file__).with_name("IMPORTED").write_text("executed")
import a_runtime_dependency_that_is_not_installed  # noqa: F401
from deprecate import deprecated


def new_fn(x: int) -> int:
    return x


@deprecated(target=new_fn, deprecated_in="1.0", remove_in="2.0")
def old_fn(x: int) -> int:
    return x


@deprecated(deprecated_in="1.0", remove_in="1.3")
def warn_only(x: int) -> int:
    return x
"""


@pytest.mark.subprocess
class TestCliStatic:
    """``--static`` audits ``expiry`` and ``policy`` from source alone, importing nothing from the scanned package."""

    @pytest.mark.parametrize(
        "module",
        [
            pytest.param("static_forms", id="static-forms"),
            pytest.param("policy", id="policy"),
        ],
    )
    def test_collection_rows_match_api(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str) -> None:
        """Keep every report row and each located expiry finding aligned with the public static scan.

        A team switching between the CLI and Python API must see the same wrappers in the same order, including
        wrappers with unresolved settings. Schema 1 stores all wrappers in its Markdown table; findings carry
        structured subjects and locations only for violations. At version 99.0 every resolved removal is overdue.
        """
        collections = Path(_SRC_DIR).parent / "tests" / "collections"
        monkeypatch.syspath_prepend(str(collections))
        scan = find_deprecation_wrappers_static(module)
        report = tmp_path / "report.json"
        result = _run_cli(
            "expiry",
            module,
            "--static",
            "--version=99.0",
            "--exit-zero",
            f"--report-json={report}",
            cwd=collections,
            env=_cli_env(GITHUB_WORKSPACE=str(Path(_SRC_DIR).parent)),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        data = json.loads(report.read_text(encoding="utf-8"))
        jsonschema.validate(data, json.loads(_REPORT_SCHEMA_FILE.read_text(encoding="utf-8")))
        assert data["mode"] == "static"
        cells = [line.split("|")[1:-1] for line in data["table"].splitlines() if line.startswith("| `")]
        actual_table = [(row[0].strip(" `"), row[3].strip(), row[4].strip()) for row in cells]
        expected_table = [_table_row(info) for info in scan.wrappers]
        assert actual_table == expected_table
        actual_findings = [_finding_row(finding) for finding in data["findings"]]
        expected_findings = [_wrapper_row(info) for info in scan.wrappers if info.deprecated_info.remove_in]
        assert actual_findings == expected_findings

    def test_expiry_static_reads_source_without_importing(self, tmp_path: Path) -> None:
        """``expiry --static`` reports the overdue wrappers of a package whose import would fail.

        A remote pre-commit hook runs in an isolated environment without the project's runtime dependencies, so an
        import-mode scan of such a package exits 3 and audits nothing. Reading the source with ``ast`` still finds
        both wrappers past their ``remove_in`` and gates on them, while the package's module-level code never runs.

        """
        pkg = _make_pkg(tmp_path, name="heavypkg", content=_HEAVYPKG_INIT)
        result = _run_cli("expiry", str(pkg), "--static", "--version", "3.0", cwd=tmp_path)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Mode: static (source read with ast; nothing imported)" in result.stdout
        assert "Callable `heavypkg.old_fn` was scheduled for removal in version 2.0" in result.stdout
        assert "Callable `heavypkg.warn_only` was scheduled for removal in version 1.3" in result.stdout
        assert not (pkg / "IMPORTED").exists()

    def test_policy_static_flags_missing_guidance(self, tmp_path: Path) -> None:
        """``policy --static`` reports the wrapper that names no replacement, from source alone.

        The forwarding wrapper names ``new_fn`` and passes; the warn-only one breaks ``message-required`` exactly as an
        import-mode run would word it, without the package ever being imported.

        """
        pkg = _make_pkg(tmp_path, name="heavypkg", content=_HEAVYPKG_INIT)
        result = _run_cli("policy", str(pkg), "--static", cwd=tmp_path)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "[message-required] Callable `heavypkg.warn_only` warns without naming a replacement" in result.stdout
        assert "heavypkg.old_fn" not in result.stdout
        assert not (pkg / "IMPORTED").exists()

    @pytest.mark.parametrize("subcommand", ["check", "chains", "all", "status"])
    def test_static_on_other_subcommands_exits_two(self, tmp_path: Path, subcommand: str) -> None:
        """``--static`` on a subcommand that needs the imported objects is a usage error, before anything is scanned.

        Only the removal schedule and the replacement a wrapper names can be read from source; configuration checks,
        chains and the status table need the live objects, so the flag is refused rather than silently ignored.

        """
        pkg = _make_pkg(tmp_path, name="heavypkg", content=_HEAVYPKG_INIT)
        result = _run_cli(subcommand, str(pkg), "--static", cwd=tmp_path)
        assert result.returncode == 2, result.stdout + result.stderr
        assert f"are supported by `expiry` and `policy` only, not `{subcommand}`" in result.stderr
        assert not (pkg / "IMPORTED").exists()

    def test_report_records_static_mode_without_importing(self, tmp_path: Path) -> None:
        """``--report-json`` of a static run says so and builds its table from the source read, importing nothing.

        The report table normally auto-detects the version, which can import the package; a static run must keep that
        path closed too, or the hook would fail on the very packages it exists for.

        """
        pkg = _make_pkg(tmp_path, name="heavypkg", content=_HEAVYPKG_INIT)
        report = tmp_path / "report.json"
        result = _run_cli("policy", str(pkg), "--static", f"--report-json={report}", cwd=tmp_path)
        assert result.returncode == 1, result.stdout + result.stderr
        data = json.loads(report.read_text(encoding="utf-8"))
        assert data["mode"] == "static"
        assert "`heavypkg.warn_only`" in data["table"]
        assert not (pkg / "IMPORTED").exists()

    @pytest.mark.parametrize(
        "flags",
        [
            pytest.param((), id="default-is-import"),
            pytest.param(("--no-static",), id="no-static"),
            pytest.param(("--nostatic",), id="nostatic"),
            pytest.param(("--static=false",), id="static-equals-false"),
            pytest.param(("--static", "false"), id="static-then-false"),
        ],
    )
    def test_import_mode_when_static_is_off(self, tmp_path: Path, flags: tuple[str, ...]) -> None:
        """Every way of leaving ``--static`` off audits by import and records ``"mode": "import"`` in the report.

        A pipeline may disable the flag its hook enables for one run, or pass nothing at all; neither may print the
        static banner or label the report as a static read, since the scan then did import the package.

        """
        pkg = _make_pkg(tmp_path)
        report = tmp_path / "report.json"
        result = _run_cli("expiry", str(pkg), "--version", "9.0", *flags, f"--report-json={report}", cwd=tmp_path)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Mode: static" not in result.stdout
        assert json.loads(report.read_text(encoding="utf-8"))["mode"] == "import"

    def test_version_read_from_source(self, tmp_path: Path) -> None:
        """Without ``--version``, a static run reads the package's ``__version__`` from source instead of importing it.

        The package is not installed and its import fails, which leaves its own source as the only version a hook
        environment can find.

        """
        content = _HEAVYPKG_INIT.replace(
            "from pathlib import Path\n", "from pathlib import Path\n\n__version__ = '3.0'\n"
        )
        pkg = _make_pkg(tmp_path, name="heavypkg", content=content)
        result = _run_cli("expiry", str(pkg), "--static", cwd=tmp_path)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Version: 3.0 (auto-detected)" in result.stdout
        assert "2 expired wrapper(s) found." in result.stdout
        assert not (pkg / "IMPORTED").exists()

    def test_dotted_module_name_exits_two(self) -> None:
        """A dotted module name is refused in static mode, since locating it would import its parent packages.

        Passing the package directory instead reads the same files without running any of them.

        """
        result = _run_cli("expiry", "deprecate.audit", "--static")
        assert result.returncode == 2, result.stdout + result.stderr
        assert "would import its parent packages" in result.stderr

    def test_policy_config_applies_without_importing(self, tmp_path: Path) -> None:
        """``[tool.pydeprecate.policy]`` in ``pyproject.toml`` configures a static run, read without the import.

        Switching ``message-required`` off and asking for a full major of grace turns the warn-only wrapper's
        one-minor runway into the only violation.

        """
        pkg = _make_pkg(tmp_path, name="heavypkg", content=_HEAVYPKG_INIT)
        (tmp_path / "pyproject.toml").write_text(
            '[tool.pydeprecate.policy]\nmin-grace = "1.0"\nmessage-required = false\n', encoding="utf-8"
        )
        result = _run_cli("policy", str(pkg), "--static", cwd=tmp_path)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "[min-grace] Callable `heavypkg.warn_only`" in result.stdout
        assert "message-required" not in result.stdout.split("Policy:", 1)[1].split("\n", 1)[1]
        assert not (pkg / "IMPORTED").exists()


@pytest.mark.subprocess
class TestCliMultiPath:
    """Several paths in one run: one exit code, one report listing every path, one table per package."""

    @_requires_packaging
    def test_expired_wrapper_of_second_path_fails_the_run(self, tmp_path: Path) -> None:
        """``all pkg_a pkg_b`` exits 1 when only ``pkg_b`` holds an expired wrapper, and the finding names ``pkg_b``.

        A monorepo audits all its packages in one CI step; the step must fail for the one overdue removal, the report
        must list both scanned paths, and the finding must point at the package it came from.

        """
        pkg_a = _make_pkg(tmp_path, name="pkg_a")
        pkg_b = _make_pkg(tmp_path, name="pkg_b", content=_MYPKG_INIT_MULTI_DIGIT_MINOR)
        report = tmp_path / "report.json"
        result = _run_cli(
            "all",
            str(pkg_a),
            str(pkg_b),
            "--version=2.0",
            f"--report-json={report}",
            env=_cli_env(COLUMNS="500"),
            cwd=tmp_path,
        )
        data = json.loads(report.read_text(encoding="utf-8"))
        assert result.returncode == 1, result.stdout + result.stderr
        assert data["paths"] == [str(pkg_a), str(pkg_b)]
        assert [item["package"] for item in data["versions"]] == ["pkg_a", "pkg_b"]
        assert [(finding["id"], finding["path"]) for finding in data["findings"] if finding["level"] == "error"] == [
            ("expired:pkg_b:old_fn", str(pkg_b))
        ]
        assert data["table"].count("### ") == 2
        assert result.stdout.count("### pkg_") == 2
        assert "applies to every path" in result.stdout
        jsonschema.validate(data, json.loads(_REPORT_SCHEMA_FILE.read_text(encoding="utf-8")))

    @_requires_packaging
    def test_isolated_reports_apply_suppression_to_serializable_findings(self, tmp_path: Path) -> None:
        """Separate scan results retain report tables and globally applied suppression with non-picklable targets.

        Each package uses a lambda replacement, which cannot be pickled. The first finding is ignored while the second
        remains active, so the combined report must keep the right counts, paths and both package tables.

        """
        body = _MYPKG_INIT.replace("target=new_fn", "target=lambda x: x").replace('remove_in="9.0"', 'remove_in="2.0"')
        first = _make_pkg(tmp_path, name="worker_a", content=body)
        second = _make_pkg(tmp_path, name="worker_b", content=body)
        report = tmp_path / "report.json"
        result = _run_cli(
            "expiry",
            str(first),
            str(second),
            "--version=3.0",
            "--ignore=expired:worker_a:old_fn",
            f"--report-json={report}",
            cwd=tmp_path,
        )
        data = json.loads(report.read_text(encoding="utf-8"))
        assert result.returncode == 1, result.stderr
        assert [item["id"] for item in data["findings"]] == ["expired:worker_b:old_fn"]
        assert [item["id"] for item in data["suppressed"]] == ["expired:worker_a:old_fn"]
        assert data["paths"] == [str(first), str(second)]
        assert data["table"].count("### ") == 2
        jsonschema.validate(data, json.loads(_REPORT_SCHEMA_FILE.read_text(encoding="utf-8")))

    def test_isolated_scan_supports_binary_and_file_descriptor_streams(self, tmp_path: Path) -> None:
        """Imported packages may use binary streams and file descriptors in single- and multi-path scans.

        Packages sometimes write subprocess diagnostics using ``sys.stdout.buffer`` or ``os.write`` on a standard
        stream. Both scan modes must complete and preserve the order of each stream's emitted messages.

        """
        body = (
            "import os, sys\n"
            "sys.stdout.buffer.write(b'OUT-BUFFER\\n'); sys.stdout.flush()\n"
            "os.write(sys.stdout.fileno(), b'OUT-FD\\n')\n"
            "sys.stderr.buffer.write(b'ERR-BUFFER\\n'); sys.stderr.flush()\n"
            "os.write(sys.stderr.fileno(), b'ERR-FD\\n')\n"
        )
        first = _make_pkg(tmp_path, name="stream_first", content=body)
        second = _make_pkg(tmp_path, name="stream_second", content="")
        single = _run_cli("check", str(first), cwd=tmp_path)
        multi = _run_cli("check", str(first), str(second), cwd=tmp_path)

        assert single.returncode == 0, single.stderr
        assert multi.returncode == 0, multi.stderr
        assert single.stdout.index("OUT-BUFFER") < single.stdout.index("OUT-FD")
        assert multi.stdout.index("OUT-BUFFER") < multi.stdout.index("OUT-FD")
        assert single.stderr.index("ERR-BUFFER") < single.stderr.index("ERR-FD")
        assert multi.stderr.index("ERR-BUFFER") < multi.stderr.index("ERR-FD")

    def test_isolated_scan_replaces_invalid_diagnostic_bytes(self, tmp_path: Path) -> None:
        """Keep scanning and write the report when imported code emits invalid UTF-8 on file descriptors.

        Native code can write arbitrary bytes directly to the worker's stdout and stderr, bypassing Python's text
        streams. Those diagnostics must not prevent the successful worker response from being read.

        """
        first = _make_pkg(
            tmp_path,
            name="binary_diagnostic",
            content="import os\nos.write(1, b'out\\xff')\nos.write(2, b'err\\xff')\n",
        )
        second = _make_pkg(tmp_path, name="binary_second", content="")
        report = tmp_path / "report.json"
        result = _run_cli("check", str(first), str(second), f"--report-json={report}", cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "out\ufffd" in result.stdout
        assert "err\ufffd" in result.stderr
        assert json.loads(report.read_text(encoding="utf-8"))["paths"] == [str(first), str(second)]

    def test_isolated_scan_does_not_wait_for_background_descendant(self, tmp_path: Path) -> None:
        """Finish an audit while an imported package's background process still holds its standard streams.

        A library may start a long-lived child during import. The worker can finish its scan without waiting for
        that unrelated process to close inherited output handles.

        """
        release = tmp_path / "release-child"
        child = (
            f"import pathlib, time\np = pathlib.Path({str(release)!r})\n"
            "deadline = time.monotonic() + 60\nwhile not p.exists() and time.monotonic() < deadline: time.sleep(0.1)\n"
        )
        body = f"import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', {child!r}])\n"
        first = _make_pkg(tmp_path, name="background_diagnostic", content=body)
        second = _make_pkg(tmp_path, name="background_second", content="")
        report = tmp_path / "report.json"
        try:
            result = subprocess.run(
                [sys.executable, "-m", "deprecate", "check", str(first), str(second), f"--report-json={report}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=_cli_env(),
                cwd=tmp_path,
                timeout=15,
                check=False,
            )
        finally:
            release.touch()
        assert result.returncode == 0, result.stderr
        assert json.loads(report.read_text(encoding="utf-8"))["paths"] == [str(first), str(second)]

    def test_isolated_scan_failure_keeps_exit_and_report_contract(self, tmp_path: Path) -> None:
        """A broken second scan exits 3 and leaves no report despite the first successful scan.

        A package can raise during import after another package was scanned. The worker must propagate that failure as
        a scan error without manufacturing a successful aggregate report.

        """
        first = _make_pkg(tmp_path, name="worker_good", content="")
        second = _make_pkg(tmp_path, name="worker_broken", content="raise RuntimeError('worker broke')\n")
        report = tmp_path / "report.json"
        result = _run_cli("check", str(first), str(second), f"--report-json={report}", cwd=tmp_path)
        assert result.returncode == 3
        assert "scan error" in result.stderr
        assert "worker broke" in result.stderr
        assert "Traceback" not in result.stderr
        assert not report.exists()

    def test_single_path_report_keeps_schema_one_table(self, tmp_path: Path) -> None:
        """One path keeps the table of schema 1: no package heading, in the report or on the console.

        Readers of schema-1 reports use ``table`` verbatim as the table of the one scanned package.

        """
        pkg = _make_pkg(tmp_path)
        report = tmp_path / "report.json"
        result = _run_cli(
            "all", str(pkg), "--version=2.0", f"--report-json={report}", env=_cli_env(COLUMNS="500"), cwd=tmp_path
        )
        data = json.loads(report.read_text(encoding="utf-8"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "### " not in data["table"]
        assert "### " not in result.stdout

    def test_policy_gate_fails_all_from_one_run(self, tmp_path: Path) -> None:
        """``all --gate=policy`` fails on a policy violation that plain ``all`` only reports.

        The gate replaces a second ``policy`` step: the report then lists ``policy`` among the gates and the violation
        as an error.

        """
        pkg = _make_pkg(tmp_path, content=_MYPKG_INIT_AGGRESSIVE)
        report = tmp_path / "report.json"
        plain = _run_cli("all", str(pkg), "--version=0.5", env=_cli_env(COLUMNS="500"), cwd=tmp_path)
        gated = _run_cli(
            "all",
            str(pkg),
            "--version=0.5",
            "--gate=policy",
            f"--report-json={report}",
            env=_cli_env(COLUMNS="500"),
            cwd=tmp_path,
        )
        data = json.loads(report.read_text(encoding="utf-8"))
        assert (plain.returncode, gated.returncode) == (0, 1), gated.stdout + gated.stderr
        assert "[ERROR] Found deprecation policy violations:" in gated.stdout
        assert "advisory here" not in gated.stdout
        assert "policy" in data["options"]["gates"]
        assert {finding["level"] for finding in data["findings"] if finding["check"] == "policy"} == {"error"}

    def test_legacy_positional_version_warns(self, tmp_path: Path) -> None:
        """``expiry <pkg> 9.0`` still compares against 9.0 and says the positional form goes away at 1.0.

        Existing CI scripts keep working through the deprecation window, and the notice tells their authors the
        replacement spelling.

        """
        pkg = _make_pkg(tmp_path)
        result = _run_cli("expiry", str(pkg), "9.0", env=_cli_env(COLUMNS="500"), cwd=tmp_path)
        assert result.returncode == (1 if _PACKAGING_AVAILABLE else 0), result.stdout + result.stderr
        assert "Version: 9.0 (user-provided)" in result.stdout
        assert "pass `--version 9.0` instead" in result.stderr
