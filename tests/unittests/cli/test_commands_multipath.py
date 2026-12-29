"""Unit tests for :mod:`deprecate._cli.commands`: several paths in one run and the ``--static`` gaps they print."""

import sys
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from deprecate._cli.commands import cmd_all, cmd_check, cmd_expiry, cmd_policy, cmd_status
from deprecate._cli.config import _FROM_PYPROJECT, _ConfigFlag
from deprecate._cli.report import _record_run, _ScanRecord
from deprecate._cli.scan import _ScanError
from tests._helpers import _requires_packaging, _write_pkg

# Importing the autouse fixture applies it here too: the packages each test scans from its `tmp_path` are dropped again.
from tests.unittests.cli._helpers import (
    _ALL_TABLE,
    _REMOVED_IN_TWO,
    _UNSETTLED_PKG,
    _forget_scanned_tmp_packages,  # noqa: F401
    _project,
)

_REMOVAL_GAP = "`remove_in` is `f'{_MAJOR}.0'`, not a literal"
_TARGET_GAP = "`target` is `_REPLACEMENTS['new']`, not a literal or a name"


class TestStaticUnsettledGaps:
    """A ``--static`` gap names a wrapper "not checked" only when the rule that needs its setting ran on the others."""

    @pytest.mark.parametrize(
        ("version_line", "gap_kind"),
        [
            pytest.param("", "version not resolved", id="version-unresolved"),
            pytest.param("__version__ = 'next'\n", "version not PEP 440", id="version-invalid"),
        ],
    )
    def test_expiry_prints_no_unsettled_gap_when_version_unusable(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], version_line: str, gap_kind: str
    ) -> None:
        """``expiry --static`` without a usable version skips the whole check and names no wrapper "not checked".

        The package's source holds no ``__version__``, or one that is not PEP 440, and no ``--version`` is given, so
        no removal deadline is compared with anything. The one gap saying so is the truth; an extra line per
        unsettled wrapper would imply that the other wrappers were checked.

        """
        pkg = _write_pkg(tmp_path, "unsettledpkg", version_line + _UNSETTLED_PKG)

        result = cmd_expiry(path=str(pkg), static=True)

        captured = capsys.readouterr()
        assert result == 0
        assert f"pydeprecate gap: {gap_kind}: " in captured.err
        assert "not statically resolvable" not in captured.err

    def test_expiry_prints_no_unsettled_gap_without_packaging(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``expiry --static`` without ``packaging`` skips the check and names no wrapper "not checked".

        A base-install hook cannot compare versions at all. It is told so once, with the install hint, rather than
        also being told that one wrapper was left out of a comparison that never happened.

        """
        pkg = _write_pkg(tmp_path, "unsettledpkg", _UNSETTLED_PKG)
        monkeypatch.setitem(sys.modules, "packaging.version", None)

        result = cmd_expiry(path=str(pkg), version="3.0", static=True)

        captured = capsys.readouterr()
        assert result == 0
        assert "pydeprecate gap: packaging missing: " in captured.err
        assert "not statically resolvable" not in captured.err

    @_requires_packaging
    def test_expiry_names_the_wrapper_it_left_out(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """``expiry --static`` that ran names the one wrapper whose ``remove_in`` the source did not settle.

        With a version to compare against, the wrapper with a literal ``remove_in`` is judged (and is expired at
        ``3.0``) and the f-string one is the single gap, so the report stays complete once the check has run.

        """
        pkg = _write_pkg(tmp_path, "unsettledpkg", _UNSETTLED_PKG)

        result = cmd_expiry(path=str(pkg), version="3.0", static=True)

        captured = capsys.readouterr()
        assert result == 1
        assert captured.err.count("pydeprecate gap: not statically resolvable: ") == 1
        assert f"{_REMOVAL_GAP} (" in captured.err
        assert "formatted_removal` not checked" in captured.err

    @_requires_packaging
    def test_policy_names_the_wrappers_each_rule_left_out(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``policy --static`` with both rules running names the wrapper each of them left out.

        ``min-grace`` cannot read the f-string ``remove_in`` and ``message-required`` cannot read the subscripted
        ``target``; each rule ran on the wrapper it could read, so each unsettled setting is reported once.

        """
        pkg = _write_pkg(tmp_path, "unsettledpkg", _UNSETTLED_PKG)

        cmd_policy(path=str(pkg), static=True)

        captured = capsys.readouterr()
        assert _REMOVAL_GAP in captured.err
        assert _TARGET_GAP in captured.err

    def test_policy_prints_no_grace_gap_without_packaging(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``policy --static`` without ``packaging`` names no wrapper "not checked" for the skipped ``min-grace``.

        The grace-window rule is skipped for every wrapper, so the one that also had an unreadable ``remove_in`` is not
        special. ``message-required`` still runs, gates the exit code and names the wrapper whose ``target`` it could
        not read — the gap of a rule that ran stays, the gap of a rule that did not is gone.

        """
        pkg = _write_pkg(tmp_path, "unsettledpkg", _UNSETTLED_PKG)
        monkeypatch.setitem(sys.modules, "packaging.version", None)

        result = cmd_policy(path=str(pkg), static=True)

        captured = capsys.readouterr()
        assert result == 1
        assert "pydeprecate gap: packaging missing: " in captured.err
        assert _TARGET_GAP in captured.err
        assert _REMOVAL_GAP not in captured.err


#: A ``[tool.pydeprecate]`` table that leaves the top-level ``util`` module out of a plain-directory scan.
_EXCLUDE_UTIL = '[tool.pydeprecate]\nexclude = ["util"]\n'


def _plain_dir(root: Path, main: str, pyproject: str) -> Path:
    """Create the plain directory *root* holding ``util.py``, ``<main>.py`` and a ``pyproject.toml`` of *pyproject*."""
    root.mkdir()
    (root / "util.py").write_text("")
    (root / f"{main}.py").write_text("")
    (root / "pyproject.toml").write_text(pyproject)
    return root


class TestMultiPath:
    """Several paths in one run: one preflight before any import, one scan each, one exit code over all of them."""

    @_requires_packaging
    def test_each_path_expires_against_its_own_version(self, tmp_path: Path) -> None:
        """Two packages of a monorepo released at different versions are each checked against their own version.

        ``pkg_a`` is at 1.0 and ``pkg_b`` at 3.0, and both carry a wrapper scheduled for removal in 2.0. Only the one in
        ``pkg_b`` is overdue; a run that took the first package's version for both would miss it.

        """
        pkg_a = _project(tmp_path / "a", "pkg_a", pyproject='[project]\nversion = "1.0"\n', body=_REMOVED_IN_TWO)
        pkg_b = _project(tmp_path / "b", "pkg_b", pyproject='[project]\nversion = "3.0"\n', body=_REMOVED_IN_TWO)
        with _record_run() as run:
            result = cmd_expiry(path=[str(pkg_a), str(pkg_b)])
        assert result == 1
        assert [(finding.id, path) for finding, path in zip(run.findings, run.finding_paths)] == [
            ("expired:pkg_b:old_fn", str(pkg_b))
        ]
        assert [(item.package, item.version) for item in run.scanned] == [("pkg_a", "1.0"), ("pkg_b", "3.0")]

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_malformed_config_of_second_path_stops_before_first_scan(
        self, mock_find: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A broken ``pyproject.toml`` of the second path exits 2 before the first path is imported.

        Scanning the first package and then failing on the second would leave a half-audited run that a CI log could
        mistake for a pass; every path's configuration is read before the first import.

        """
        pkg_a = _project(tmp_path / "a", "pkg_a")
        pkg_b = _project(tmp_path / "b", "pkg_b", pyproject="[tool.pydeprecate\nexclude = oops\n")
        result = cmd_check(path=[str(pkg_a), str(pkg_b)])
        captured = capsys.readouterr()
        assert result == 2
        assert "Cannot read" in captured.err
        assert "Scanning:" not in captured.out
        mock_find.assert_not_called()

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_same_import_name_from_two_places_exits_two(
        self, mock_find: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Two checkouts of ``mypkg`` cannot share one run: the second scan would get the first copy.

        Both directories import as ``mypkg``, and ``sys.modules`` keeps the first one imported, so the second scan would
        audit the wrong files while reporting them under the second path.

        """
        first = _project(tmp_path / "x", "mypkg")
        second = _project(tmp_path / "y", "mypkg")
        result = cmd_check(path=[str(first), str(second)])
        assert result == 2
        assert f"{first} and {second} both import as mypkg; scan them in separate runs" in capsys.readouterr().err
        mock_find.assert_not_called()

    @pytest.mark.parametrize(
        "second",
        [
            pytest.param("{pkg}", id="same-path"),
            pytest.param("{pkg}/sub", id="own-subpackage"),
        ],
    )
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_covered_path_is_scanned_once(
        self, mock_find: MagicMock, second: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A path given twice, or a package together with its own subpackage, is scanned once with one note.

        A pre-commit ``args`` list and the hook's own default can name the same package twice; the recursive scan of a
        package already covers its subpackages, so a second scan would only duplicate every finding.

        """
        pkg = _project(tmp_path / "a", "mypkg")
        _write_pkg(pkg, "sub", "")
        result = cmd_check(path=[str(pkg), second.format(pkg=pkg)])
        captured = capsys.readouterr()
        assert result == 0
        assert mock_find.call_count == 1
        assert captured.out.count("Scanning:") == 1
        assert captured.err.count("scanning it once") == 1

    @pytest.mark.parametrize("dynamic", [False, True])
    @pytest.mark.parametrize("via_bridge", [False, True])
    def test_expiry_refreshes_modules_bound_to_an_earlier_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via_bridge: bool, dynamic: bool
    ) -> None:
        """A later package uses its own dependency even if it or an intermediary was imported earlier.

        The first checkout supplies a later removal version. The second checkout supplies an expired version. A target
        or an installed intermediary imported during the first scan must not retain the first checkout's binding.

        """
        first = tmp_path / "first"
        second = tmp_path / "second"
        site = tmp_path / "site"
        site.mkdir()
        first.mkdir()
        second.mkdir()
        (first / "scan_common.py").write_text('REMOVE_IN = "4.0"\n')
        (second / "scan_common.py").write_text('REMOVE_IN = "2.0"\n')
        (site / "scan_bridge.py").write_text("from scan_common import REMOVE_IN\n")
        source = "scan_bridge" if via_bridge else "scan_common"
        body = f"from {source} import REMOVE_IN\n" + _REMOVED_IN_TWO.replace('remove_in="2.0"', "remove_in=REMOVE_IN")
        beta = _write_pkg(second, "scan_beta", body)
        imported = "scan_bridge" if via_bridge else "scan_beta"
        alpha_body = f"import importlib\nimportlib.import_module({imported!r})\n" if dynamic else f"import {imported}\n"
        alpha = _write_pkg(first, "scan_alpha", alpha_body)
        monkeypatch.syspath_prepend(str(site))
        monkeypatch.syspath_prepend(str(second))

        assert cmd_expiry(path=[str(alpha), str(beta)], version="3.0") == 1

    def test_persistent_import_path_initializes_per_scan_process(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A package available on the persistent import path is initialized in each isolated scan process.

        A later module imports the first package from the same persistent path. Each scan runs in a fresh interpreter,
        so package initialization and its externally visible side effects occur once per process.

        """
        counter = tmp_path / "count.txt"
        body = (
            f"from pathlib import Path\np = Path({str(counter)!r})\n"
            'p.write_text(str(int(p.read_text()) + 1) if p.exists() else "1")\n'
        )
        alpha = _write_pkg(tmp_path, "persistent_alpha", body)
        (tmp_path / "persistent_gamma.py").write_text("import persistent_alpha\n")
        monkeypatch.syspath_prepend(str(tmp_path))

        assert cmd_check(path=[str(alpha), "persistent_gamma"]) == 0
        assert counter.read_text() == "2"

    def test_excluded_leaf_is_not_covered_by_discarded_intermediate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A discarded intermediate cannot hide an explicitly requested leaf excluded by the retained parent.

        The parent project excludes the leaf, while dotted paths have no project-specific exclusions. The intermediate
        is covered by the parent, but it is not itself scanned and therefore cannot cover the explicitly named leaf.

        """
        pkg = _write_pkg(tmp_path, "coveragepkg", "")
        sub = _write_pkg(pkg, "sub", "")
        _write_pkg(sub, "leaf", _REMOVED_IN_TWO)
        (pkg / "pyproject.toml").write_text('[tool.pydeprecate]\nexclude = ["coveragepkg.sub.leaf"]\n')
        monkeypatch.chdir(tmp_path)
        monkeypatch.syspath_prepend(str(tmp_path))

        with _record_run() as run:
            result = cmd_check(path=[str(pkg), "coveragepkg.sub", "coveragepkg.sub.leaf"])

        assert result == 0
        assert [scan.path for scan in run.scans] == [str(pkg), "coveragepkg.sub.leaf"]
        assert capsys.readouterr().err.count("scanning it once") == 1

    @pytest.mark.parametrize("strict", [False, True])
    @pytest.mark.parametrize("child_first", [False, True])
    def test_covered_broken_module_retains_root_import_error(
        self, strict: bool, child_first: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An explicitly named broken child remains a root import error when its parent covers it.

        A recursive parent scan treats failed child imports as advisory gaps, but a caller who explicitly requests the
        child must receive the same root import error regardless of path order or strict mode.

        """
        pkg = _write_pkg(tmp_path, "coveredpkg", "")
        (pkg / "broken.py").write_text("raise RuntimeError('broken import')\n")
        monkeypatch.syspath_prepend(str(tmp_path))
        paths = ["coveredpkg.broken", "coveredpkg"] if child_first else ["coveredpkg", "coveredpkg.broken"]
        with (
            pytest.warns(UserWarning, match="audit: skipped coveredpkg.broken"),
            pytest.raises(_ScanError, match="broken import"),
        ):
            cmd_check(path=paths, strict=strict)

    def test_covered_broken_ancestor_names_requested_module(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A covered target's error identifies the requested descendant when its ancestor fails.

        A user may request a nested module while the parent walk fails before reaching it; the diagnostic should name
        both the failed ancestor and the explicitly requested descendant.

        """
        pkg = _write_pkg(tmp_path, "coveredancestor", "")
        child = pkg / "broken"
        child.mkdir()
        (child / "__init__.py").write_text("raise RuntimeError('broken ancestor')\n")
        (child / "nested.py").write_text("")
        monkeypatch.syspath_prepend(str(tmp_path))
        with (
            pytest.warns(UserWarning, match="audit: skipped coveredancestor.broken"),
            pytest.raises(_ScanError, match="explicitly requested module 'coveredancestor.broken.nested'"),
        ):
            cmd_check(path=["coveredancestor", "coveredancestor.broken.nested"])

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_covered_path_with_own_settings_exits_two(
        self, mock_find: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A subpackage with its own ``[tool.pydeprecate]`` settings cannot be folded into its parent's scan.

        The parent's recursive scan already audits the subpackage, but with the parent's settings; dropping the
        subpackage's own ``strict`` or ``ignore`` silently would gate it differently from what its owner configured.

        """
        pkg = _project(tmp_path / "a", "mypkg", pyproject="[tool.pydeprecate]\nexclude = []\n")
        sub = _write_pkg(pkg, "sub", "")
        (sub / "pyproject.toml").write_text("[tool.pydeprecate]\nstrict = true\n")
        result = cmd_check(path=[str(pkg), str(sub)])
        assert result == 2
        assert "has its own `[tool.pydeprecate]` settings" in capsys.readouterr().err
        mock_find.assert_not_called()

    @pytest.mark.parametrize(
        ("covered", "exclude"),
        [
            pytest.param("data/sub", _FROM_PYPROJECT, id="under-plain-directory"),
            pytest.param("sub", "mypkg.sub", id="excluded-by-cover"),
        ],
    )
    def test_subpackage_the_walk_skips_keeps_own_scan(
        self,
        covered: str,
        exclude: _ConfigFlag,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A subpackage the package's recursive walk never imports is scanned on its own instead of being dropped.

        The walk enters only package directories and skips what the package's ``exclude`` names, so ``data/sub`` under
        a ``data`` directory without ``__init__.py``, or a subpackage the package excludes, would be audited zero times
        if the run dropped it as covered while its stderr note claimed the opposite.

        """
        pkg = _project(tmp_path / "a", "mypkg")
        _write_pkg(pkg, "sub", "")
        (pkg / "data").mkdir()
        _write_pkg(pkg / "data", "sub", "")
        with _record_run() as run:
            result = cmd_check(path=[str(pkg), str(pkg / covered)], exclude=exclude)
        captured = capsys.readouterr()
        assert result == 0
        assert [scan.path for scan in run.scans] == [str(pkg), str(pkg / covered)]
        assert captured.out.count("Scanning:") == 2
        assert "already audited" not in captured.err

    def test_missing_submodule_beside_its_package_exits_two(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``pkg pkg.nosuch`` reports the misspelt submodule instead of folding it into the package's scan.

        Listed alone, ``pkg.nosuch`` exits 2 as no importable module. Next to its parent package it was dropped as
        already audited, so a typo in a CI command line passed with exit 0 and audited nothing it named.

        """
        _write_pkg(tmp_path, "parentpkg", "")
        monkeypatch.syspath_prepend(str(tmp_path))
        result = cmd_check(path=["parentpkg", "parentpkg.nosuch"])
        captured = capsys.readouterr()
        assert result == 2
        assert "No such path or importable module: 'parentpkg.nosuch'" in captured.err
        assert "already audited" not in captured.err

    @_requires_packaging
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_src_layout_subpackage_inherits_root_settings(
        self, mock_find: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A subpackage of a src-layout package is folded into the package's scan, not refused for settings it lacks.

        The only ``pyproject.toml`` sits at the repository root, two levels above ``src/mypkg`` but three above
        ``src/mypkg/sub``, so the subpackage's own lookup finds no settings and no version. Both are the root
        project's, which the package's scan applies to the subpackage anyway.

        """
        root_pyproject = '[project]\nversion = "1.0"\n\n[tool.pydeprecate]\nexclude = []\n'
        pkg = _project(tmp_path / "repo" / "src", "mypkg")
        (tmp_path / "repo" / "pyproject.toml").write_text(root_pyproject)
        _write_pkg(pkg, "sub", "")
        result = cmd_expiry(path=[str(pkg), str(pkg / "sub")])
        captured = capsys.readouterr()
        assert result == 0
        assert mock_find.call_count == 1
        assert captured.err.count("scanning it once") == 1

    @pytest.mark.parametrize(
        ("command", "kwargs", "expected", "scans"),
        [
            pytest.param(cmd_expiry, {}, 2, 0, id="expiry-auto-version"),
            pytest.param(cmd_status, {}, 2, 0, id="status-auto-version"),
            pytest.param(cmd_expiry, {"version": "3.0"}, 0, 1, id="expiry-typed-version"),
            pytest.param(cmd_check, {}, 0, 1, id="check-uses-no-version"),
        ],
    )
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_nested_project_keeps_its_own_version(
        self,
        mock_find: MagicMock,
        command: Callable[..., int],
        kwargs: dict[str, str],
        expected: int,
        scans: int,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A subpackage released as its own project is not judged at its parent's version, nor silently dropped.

        ``mypkg`` is at 1.0 and ``mypkg/component`` has its own ``[project]`` at 3.0, without settings of its own. A
        run that auto-detects each path's version refuses to fold the component into the parent's scan, which would
        check it against 1.0; a typed version, or a check without a version, loses nothing by scanning it once.

        """
        pkg = _project(tmp_path / "repo", "mypkg", pyproject='[project]\nversion = "1.0"\n')
        component = _write_pkg(pkg, "component", "")
        (component / "pyproject.toml").write_text('[project]\nversion = "3.0"\n')
        result = command(path=[str(pkg), str(component)], **kwargs)
        err = capsys.readouterr().err
        assert result == expected
        assert ("has its own version" in err) is (expected == 2)
        assert mock_find.call_count == scans

    @pytest.mark.parametrize(
        ("distribution", "expected"),
        [
            pytest.param("ownpkg-component", 2, id="own-distribution"),
            pytest.param("other-dist", 0, id="none"),
        ],
    )
    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_dotted_component_with_own_distribution_is_refused(
        self,
        mock_find: MagicMock,
        distribution: str,
        expected: int,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """``pkg pkg.component`` is refused when ``pkg.component`` is installed as a distribution of its own.

        The version resolver reads the ``pkg-component`` distribution first for the dotted name, so scanned alone the
        component is checked against its own release; folded into ``pkg``'s scan it would be checked against ``pkg``'s.

        """
        pkg = _write_pkg(tmp_path, "ownpkg", "")
        _write_pkg(pkg, "component", "")
        dist_info = tmp_path / f"{distribution.replace('-', '_')}-3.0.dist-info"
        dist_info.mkdir()
        (dist_info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {distribution}\nVersion: 3.0\n")
        monkeypatch.syspath_prepend(str(tmp_path))
        result = cmd_expiry(path=["ownpkg", "ownpkg.component"])
        err = capsys.readouterr().err
        assert result == expected
        assert ("has its own version (from the distribution 'ownpkg-component')" in err) is (expected == 2)

    @_requires_packaging
    @pytest.mark.parametrize(
        "order",
        [
            pytest.param(("c/src/gamma", "b/common"), id="checkout-sibling-first"),
            pytest.param(("b/common", "c/src/gamma"), id="checkout-sibling-last"),
            pytest.param(("g/gamma", "b/common"), id="installed-copy-first"),
            pytest.param(("b/common", "g/gamma"), id="installed-copy-last"),
        ],
    )
    def test_verdict_does_not_depend_on_path_order(
        self,
        order: tuple[str, str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A package that imports ``common`` and a checkout of ``common`` give the same verdict in either order.

        ``gamma`` imports ``common`` from its own checkout (``c/src``) or from an installed copy (``site``), and the
        checkout ``b/common`` holds an expired wrapper. One interpreter runs both scans, so the copy one scan imported
        must not be handed to the other: the expired wrapper is found, and no other copy is audited, in both orders.

        """
        _project(tmp_path / "c" / "src", "gamma", pyproject='[project]\nversion = "1.0"\n', body="import common\n")
        _write_pkg(tmp_path / "c" / "src", "common", "")
        _project(tmp_path / "g", "gamma", pyproject='[project]\nversion = "1.0"\n', body="import common\n")
        (tmp_path / "site").mkdir()
        _write_pkg(tmp_path / "site", "common", "")
        _project(tmp_path / "b", "common", pyproject='[project]\nversion = "3.0"\n', body=_REMOVED_IN_TWO)
        monkeypatch.syspath_prepend(str(tmp_path / "site"))
        with _record_run() as run:
            result = cmd_expiry(path=[str(tmp_path / order[0]), str(tmp_path / order[1])])
        assert result == 1
        assert [finding.id for finding in run.findings] == ["expired:common:old_fn"]
        assert "other copy audited" not in capsys.readouterr().err

    @patch("deprecate._cli.scan.find_deprecation_wrappers", return_value=[])
    def test_plain_directories_sharing_a_file_name_exit_two(
        self, mock_find: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Two plain directories that each hold ``util.py`` cannot share a run.

        A plain directory imports its top-level files by bare name, so the second directory's ``util`` would resolve to
        the first one's module from ``sys.modules`` and its own wrappers would never be audited.

        """
        for name in ("da", "db"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "util.py").write_text("")
        result = cmd_check(path=[str(tmp_path / "da"), str(tmp_path / "db")])
        assert result == 2
        assert "both import as util; scan them in separate runs" in capsys.readouterr().err
        mock_find.assert_not_called()

    @pytest.mark.parametrize(
        ("exclude", "pyproject_a", "pyproject_b", "scans"),
        [
            pytest.param("util", "", "", 2, id="flag"),
            pytest.param(_FROM_PYPROJECT, _EXCLUDE_UTIL, _EXCLUDE_UTIL, 2, id="both-pyprojects"),
            pytest.param(_FROM_PYPROJECT, _EXCLUDE_UTIL, "", 3, id="one-pyproject"),
        ],
    )
    def test_excluded_shared_file_name_does_not_collide(
        self,
        exclude: _ConfigFlag,
        pyproject_a: str,
        pyproject_b: str,
        scans: int,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Two plain directories that both hold ``util.py`` share a run once ``util`` is left out of a scan.

        A directory scan imports only the files its ``exclude`` keeps, so a ``util`` that at most one of the two scans
        imports binds no name twice; refusing the run anyway blocked a valid combined audit of the other modules.

        """
        first = _plain_dir(tmp_path / "da", "a_main", pyproject_a)
        second = _plain_dir(tmp_path / "db", "b_main", pyproject_b)
        counter = tmp_path / "imports.txt"
        body = f"from pathlib import Path\np = Path({str(counter)!r})\nwith p.open('a') as f: f.write('x')\n"
        (first / "a_main.py").write_text(body)
        (first / "util.py").write_text(body)
        (second / "b_main.py").write_text(body)
        (second / "util.py").write_text(body)
        result = cmd_check(path=[str(first), str(second)], exclude=exclude)
        assert result == 0
        assert "both import as" not in capsys.readouterr().err
        assert len(counter.read_text()) == scans

    def test_excluded_helper_imported_by_siblings_resolves_per_path(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Each directory's scanned module imports its own excluded ``helper``, not the one the other path loaded.

        Both script directories exclude ``helper.py``, so the run accepts them together, but a scanned sibling in each
        still imports ``helper``. The second directory's ``b_main`` needs a name only its own ``helper`` defines; handed
        the first directory's copy, it would fail to import and go unaudited.

        """
        (tmp_path / "da").mkdir()
        (tmp_path / "db").mkdir()
        (tmp_path / "da" / "helper.py").write_text("")
        (tmp_path / "da" / "a_main.py").write_text("import helper\n")
        (tmp_path / "db" / "helper.py").write_text("def new_fn(x: int) -> int:\n    return x\n")
        (tmp_path / "db" / "b_main.py").write_text("from helper import new_fn\n")
        result = cmd_check(path=[str(tmp_path / "da"), str(tmp_path / "db")], exclude="helper")
        assert result == 0
        assert "module not audited" not in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("broken", "expected"),
        [
            pytest.param("a", 1, id="gap-of-strict-path-fails"),
            pytest.param("b", 0, id="gap-of-other-path-passes"),
        ],
    )
    @pytest.mark.filterwarnings("ignore:audit. skipped pkg_.\\.broken:UserWarning")
    def test_strict_mode_applies_per_path(
        self, broken: str, expected: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``strict = true`` in one package's ``pyproject.toml`` fails the run on that package's gaps only.

        In a monorepo one team may have opted into strict audits while another has not. An unimportable module of the
        strict package fails the run; the same gap in the other package is reported and leaves the exit code alone.

        """
        pkg_a = _project(tmp_path / "a", "pkg_a", pyproject="[tool.pydeprecate]\nstrict = true\n", broken=broken == "a")
        pkg_b = _project(tmp_path / "b", "pkg_b", broken=broken == "b")
        result = cmd_check(path=[str(pkg_a), str(pkg_b)])
        err = capsys.readouterr().err
        assert result == expected
        assert "pydeprecate gap: module not audited:" in err

    @pytest.mark.parametrize(
        ("select", "scanned"),
        [
            pytest.param(lambda pkg_a, pkg_b: pkg_a, ["pkg_a"], id="one-path"),
            pytest.param(lambda pkg_a, pkg_b: [pkg_a, str(pkg_b)], ["pkg_a", "pkg_b"], id="mixed-list"),
        ],
    )
    def test_pathlib_paths_are_scanned(
        self, select: Callable[[Path, Path], object], scanned: list[str], tmp_path: Path
    ) -> None:
        """A direct call may pass ``pathlib.Path`` objects, alone or in a list beside strings, as it passes strings.

        ``deprecate._cli`` documents direct ``cmd_*`` calls, and a script building its paths with ``pathlib`` once
        crashed with ``TypeError: 'PosixPath' object is not iterable`` instead of scanning the package it named.

        """
        pkg_a = _project(tmp_path / "a", "pkg_a")
        pkg_b = _project(tmp_path / "b", "pkg_b")
        with _record_run() as run:
            result = cmd_check(path=select(pkg_a, pkg_b))  # type: ignore[arg-type]
        assert result == 0
        assert [path.package for path in run.scanned] == scanned

    @patch("deprecate._cli.commands._worker_scan")
    def test_unrendered_table_keeps_its_heading(self, mock_worker: MagicMock, tmp_path: Path) -> None:
        """``all`` over two packages saves a note under the heading of a table it could not render.

        The first package's table raises, the second renders. The ``--output`` file and the run's table (the report's
        ``table`` and the Action's job summary) must keep both headings, or the surviving table would read as the only
        package of the run and the missing one would not show.

        """
        pkg_a = _project(tmp_path / "a", "pkg_a")
        pkg_b = _project(tmp_path / "b", "pkg_b")
        out_file = tmp_path / "DEPRECATIONS.md"
        phases = {name: {"stdout": "", "stderr": ""} for name in ("expiry", "policy", "chains", "table")}
        checks: dict[str, list] = {"expiry": [], "policy": [], "chains": []}
        payload = {"wrapper_count": 0, "checks": checks, "phases": phases, "exempt_ids": []}
        mock_worker.side_effect = [
            _ScanRecord(str(pkg_a), [], "1.0", worker={**payload, "table": None, "table_error": "boom"}),
            _ScanRecord(str(pkg_b), [], "1.0", worker={**payload, "table": _ALL_TABLE, "table_error": None}),
        ]
        with _record_run() as run:
            result = cmd_all(path=[str(pkg_a), str(pkg_b)], version="1.0", output=str(out_file))
        expected = f"### pkg_a\n\n_The deprecation table could not be rendered: boom_\n\n### pkg_b\n\n{_ALL_TABLE}"
        assert result == 0
        assert run.table == expected
        assert out_file.read_text(encoding="utf-8") == expected
