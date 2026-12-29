"""Unit tests for the static source discovery."""

import os
import sys
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from typing import Any, Callable
from unittest.mock import MagicMock, patch

import pytest

from deprecate._gaps import _NAMESPACE_CHILD, _NAMESPACE_LIMIT, _GapKind
from deprecate._static.discovery import _locate_static, _StaticSource
from deprecate._static.rows import _read_static
from deprecate.audit import find_deprecation_wrappers
from deprecate.audit._scan import _collect_skipped_modules
from tests.unittests.static._helpers import (
    _DEP,
    _EXPIRED,
    _NAMESPACE,
    _PKG,
    _read_package,
    _refusing,
    _rows,
    _write,
    _write_namespace_portion,
)
from tests.unittests.static._helpers import probe_package as probe_package


def _split_namespace(root: Path, monkeypatch: pytest.MonkeyPatch, *, shadowed: bool) -> _StaticSource:
    """Locate a two-portion namespace whose first portion holds a ``child`` folder with a module two levels down.

    The second portion holds ``child.py`` when *shadowed*, which import prefers over the folder, else ``other.py``.

    """
    folder = root / "directory" / _NAMESPACE / "child" / "deep"
    folder.mkdir(parents=True)
    (folder / "inner.py").write_text("X = 1\n")
    _write_namespace_portion(root / "module", "child" if shadowed else "other")
    # the last entry prepended is searched first, so the folder's portion comes first
    monkeypatch.syspath_prepend(str(root / "module"))
    monkeypatch.syspath_prepend(str(root / "directory"))
    source = _locate_static(_NAMESPACE, None)
    assert isinstance(source, _StaticSource)
    return source


class TestDiscovery:
    """The static walk reads the files the import walk would import, and reports the ones it cannot read."""

    def test_excluded_module_is_never_read(self, tmp_path: Path) -> None:
        """An excluded submodule is skipped before reading: its syntax error never surfaces.

        ``exclude`` keeps a module out of the audit; reading it anyway could fail the run on a file the user asked
        to leave alone.

        """
        pkg = _write(tmp_path, {"__init__.py": "", "skip.py": "def broken(:\n", "keep.py": "X = 1\n"})
        _, gaps = _read_package(pkg, exclude=(f"{_PKG}.skip",))
        assert not any(item.kind is _GapKind.MODULE_NOT_AUDITED for item in gaps)

    def test_unreadable_module_is_a_gap(self, tmp_path: Path) -> None:
        """A file that does not parse is a ``module not audited`` gap, and the rest of the package is still read.

        Import mode reports a submodule that fails to import the same way; one broken file never aborts the audit.

        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "",
                "broken.py": "def broken(:\n",
                "good.py": "from deprecate import deprecated\n\n@deprecated(deprecated_in='1.0')\ndef old(x):\n"
                "    return x\n",
            },
        )
        wrappers, gaps = _read_package(pkg)
        assert _rows(wrappers) == [f"{_PKG}.good:old"]
        assert any(f"{_PKG}.broken: could not read its source" in item.detail for item in gaps)

    @pytest.mark.parametrize(
        ("lister", "blocked", "modules"),
        [
            pytest.param("scandir", "", f"{_PKG}.*", id="package-root"),
            pytest.param("listdir", "sub", f"{_PKG}.sub", id="subpackage"),
        ],
    )
    def test_unlistable_directory_is_a_gap(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        lister: str,
        blocked: str,
        modules: str,
    ) -> None:
        """A package directory the walk cannot list prints a ``module not audited`` gap naming its modules and itself.

        A directory without read permission once looked like a package with no submodules, so every wrapper below it
        passed the audit unseen; the gap names the directory and the error, while the rest of the tree is still read.
        The detail opens with the module names left out, as the import scan's does (``<package>.*`` when only the
        submodules are missing), so a baseline id under them is not taken for a stale one.

        """
        pkg = _write(tmp_path, {"__init__.py": "", "sub/__init__.py": "", "m.py": ""})
        monkeypatch.setattr(os, lister, _refusing(getattr(os, lister), pkg / blocked))
        _, gaps = _read_package(pkg)
        expected = f"{modules}: submodules of {pkg / blocked} not listed"
        assert any(expected in item.detail for item in gaps)

    @pytest.mark.parametrize(
        ("target", "replacement", "reason"),
        [
            pytest.param(
                "deprecate.audit._scan._MAX_NAMESPACE_DIRECTORIES",
                {"new": 1},
                _NAMESPACE_LIMIT,
                id="directory-limit",
            ),
            pytest.param(
                "deprecate.audit._scan._holds_module",
                {"side_effect": OSError("disk gone")},
                "cannot inspect namespace: OSError('disk gone')",
                id="inspection-error",
            ),
        ],
    )
    def test_unchecked_namespace_child_is_a_gap(
        self, tmp_path: Path, target: str, replacement: dict[str, Any], reason: str
    ) -> None:
        """A namespace child folder the search cannot finish is a ``module not audited`` gap, as in an import scan.

        A data folder too deep to search within the directory limit, or one that fails while it is inspected, may
        still hold Python files the walk never reaches. The import scan reports it and fails ``--strict``; the static
        scan only raised an ``audit: skipped`` warning, so the same package passed a strict static gate.

        """
        pkg = _write(tmp_path, {"__init__.py": "", "data/deep/notes.txt": ""})
        with patch(target, **replacement):
            _, gaps = _read_package(pkg)
        expected = f"{_PKG}.data: {pkg / 'data'}: {reason}"
        assert [item.detail for item in gaps if item.kind is _GapKind.MODULE_NOT_AUDITED] == [expected]

    @pytest.mark.parametrize(
        ("exclude", "reported"),
        [
            pytest.param("*._*", True, id="private-modules"),
            pytest.param(f"{_PKG}.plugins.api.*", True, id="modules-below-package"),
            pytest.param(f"{_PKG}.plugins.api", False, id="package-itself"),
            pytest.param(f"{_PKG}.plugins", False, id="folder"),
        ],
    )
    def test_exclusion_keeps_gap_of_package_in_scope(
        self, probe_package: Callable[..., Path], exclude: str, reported: bool
    ) -> None:
        """Report a package below a folder without an initializer unless the exclusion covers that package.

        A plugin folder has no ``__init__.py`` but holds one package, which the audit never reaches. A project that
        leaves private modules, or only the modules below that package, out of its audit still has the package itself
        in scope, so both scans must name the folder. Excluding the package or the folder leaves nothing to report.

        """
        pkg = probe_package({"__init__.py": "", "plugins/api/__init__.py": f"{_DEP}@{_EXPIRED}\ndef old(): pass\n"})
        _, gaps = _read_package(pkg, exclude=(exclude,))
        with _collect_skipped_modules() as skipped:
            find_deprecation_wrappers(_PKG, exclude=[exclude])
        assert [gap.detail for gap in gaps] == ([f"{_PKG}.plugins: {_NAMESPACE_CHILD}"] if reported else [])
        assert skipped == ({f"{_PKG}.plugins": _NAMESPACE_CHILD} if reported else {})

    def test_module_without_source_is_a_gap(self, tmp_path: Path) -> None:
        """A compiled extension module with no ``.py`` beside it is reported, since its wrappers cannot be read.

        Import mode would audit it; static mode has nothing to parse, so it says so.

        """
        pkg = _write(tmp_path, {"__init__.py": ""})
        (pkg / f"fast{EXTENSION_SUFFIXES[0]}").write_bytes(b"")  # the running interpreter's own extension suffix
        _, gaps = _read_package(pkg)
        assert any(f"{_PKG}.fast: no Python source to read" in item.detail for item in gaps)

    @pytest.mark.parametrize(
        ("files", "recursive", "exclude", "gap"),
        [
            pytest.param(
                {"__init__.py": f"import {_PKG}.broken\n"},
                False,
                (),
                f"{_PKG}.broken: could not read its source",
                id="nonrecursive-startup-import",
            ),
            pytest.param(
                {"__init__.py": f"import {_PKG}.broken\n"},
                True,
                (f"{_PKG}.broken",),
                f"{_PKG}.broken: could not read its source",
                id="excluded-startup-import",
            ),
            pytest.param(
                {"__init__.py": "from .broken import thing\n"},
                False,
                (),
                f"{_PKG}.broken: could not read its source",
                id="no-recursive",
            ),
            pytest.param(
                {"__init__.py": "", "a.py": "from .broken import thing\n"},
                True,
                (f"{_PKG}.broken",),
                f"{_PKG}.broken: could not read its source",
                id="excluded-module-imported-by-a-walked-one",
            ),
            pytest.param(
                {"__init__.py": "from .compiled import thing\n"},
                False,
                (),
                f"{_PKG}.compiled: no Python source to read",
                id="imported-module-without-python-source",
            ),
        ],
    )
    def test_module_reached_only_through_an_import_is_a_gap(
        self,
        tmp_path: Path,
        files: dict[str, str],
        recursive: bool,
        exclude: tuple[str, ...],
        gap: str,
    ) -> None:
        """A module the walk never reaches still reports why it was not audited when another module imports it.

        Under ``--no-recursive`` or ``--exclude`` the reader follows imports for names or startup side effects.
        A broken dependency must produce one gap even when the importer never reads any of its names.

        """
        pkg = _write(tmp_path, {**files, "broken.py": "def (:\n"})
        _, gaps = _read_package(pkg, recursive=recursive, exclude=exclude)
        assert sum(item.kind == _GapKind.MODULE_NOT_AUDITED and gap in item.detail for item in gaps) == 1

    @pytest.mark.parametrize(
        ("recursive", "exclude"),
        [
            pytest.param(False, (), id="no-recursive"),
            pytest.param(True, (f"{_PKG}.core",), id="excluded-module-re-exported-by-a-walked-one"),
        ],
    )
    def test_structural_gaps_of_a_module_reached_only_through_an_import_are_printed(
        self, tmp_path: Path, recursive: bool, exclude: tuple[str, ...]
    ) -> None:
        """A shape the reader cannot place in a module the walk skips is still a gap when another module re-exports it.

        The package re-exports ``old`` from ``core``, which builds its wrapper through ``partial(deprecated, ...)``, a
        shape static mode does not read. Under ``--no-recursive`` or ``--exclude`` ``core`` is analyzed only to follow
        the re-export, and the gap that analysis records is the sole sign that ``old`` went unaudited.

        """
        core = (
            f"from functools import partial\n{_DEP}\n"
            "old = partial(deprecated, deprecated_in='1.0', remove_in='2.0')(print)\n"
        )
        pkg = _write(tmp_path, {"__init__.py": "from .core import old\n", "core.py": core})
        _, gaps = _read_package(pkg, recursive=recursive, exclude=exclude)
        assert any("core.py:4: unrecognized use of `deprecated`" in item.detail for item in gaps)

    def test_plain_directory_reads_top_level_files(self, tmp_path: Path) -> None:
        """A plain directory reads its top-level modules by file name and reports nested files as not audited.

        This mirrors the import scan of a directory without ``__init__.py``, which only imports top-level modules.

        """
        (tmp_path / "nested").mkdir()
        (tmp_path / "nested" / "inner.py").write_text("X = 1\n")
        (tmp_path / "mod.py").write_text(
            "from deprecate import deprecated\n\n@deprecated(deprecated_in='1.0')\ndef old(x):\n    return x\n"
        )
        source = _locate_static(str(tmp_path), None)
        assert isinstance(source, _StaticSource)
        found, gaps = _read_static(source, recursive=True, include_members=True, exclude=[])
        assert _rows(found) == ["mod:old"]
        assert any(item.kind is _GapKind.NESTED_FILES for item in gaps)

    def test_namespace_package_reads_every_portion(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A namespace package split over two import-path entries is read from both, with no gap for its root.

        The import scan walks every directory of ``__path__`` and has no root module to report; reading only the
        first directory would drop the second one's wrappers silently, and a root gap would cry wolf.

        """
        _write_namespace_portion(tmp_path / "first", "alpha")
        _write_namespace_portion(tmp_path / "second", "beta")
        monkeypatch.syspath_prepend(str(tmp_path / "first"))
        monkeypatch.syspath_prepend(str(tmp_path / "second"))
        source = _locate_static(_NAMESPACE, None)
        assert isinstance(source, _StaticSource)
        found, gaps = _read_static(source, recursive=True, include_members=True, exclude=[])
        assert sorted(_rows(found)) == [f"{_NAMESPACE}.alpha:old", f"{_NAMESPACE}.beta:old"]
        assert not any(item.kind is _GapKind.MODULE_NOT_AUDITED for item in gaps)

    @pytest.mark.parametrize("module_first", [True, False], ids=["module-listed-first", "directory-listed-first"])
    def test_namespace_directory_shadowed_by_module_of_other_portion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module_first: bool
    ) -> None:
        """A directory of one namespace portion is no omission when another portion holds a module of that name.

        One import-path entry has a ``child`` directory without an initializer, and another has ``child.py``. Import
        prefers the regular module over the namespace directory, as the import scan decides, so the module is read
        and the directory must not be reported as left out.

        """
        directory = tmp_path / "directory" / _NAMESPACE / "child"
        directory.mkdir(parents=True)
        (directory / "inner.py").write_text("X = 1\n")
        _write_namespace_portion(tmp_path / "module", "child")
        entries = [tmp_path / "directory", tmp_path / "module"]
        for entry in entries if module_first else reversed(entries):  # the last one prepended is searched first
            monkeypatch.syspath_prepend(str(entry))
        source = _locate_static(_NAMESPACE, None)
        assert isinstance(source, _StaticSource)
        found, gaps = _read_static(source, recursive=True, include_members=True, exclude=[])
        assert _rows(found) == [f"{_NAMESPACE}.child:old"]
        assert not any(item.kind is _GapKind.MODULE_NOT_AUDITED for item in gaps)

    @pytest.mark.parametrize("shadowed", [True, False], ids=["shadowed", "unshadowed"])
    @patch("deprecate.audit._scan._holds_module", side_effect=OSError("disk gone"))
    def test_search_error_in_shadowed_child_is_no_gap(
        self, mock_search: MagicMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shadowed: bool
    ) -> None:
        """A namespace folder that fails its search is a gap only while no other portion shadows it with a module.

        One import-path entry holds a ``child`` folder the search cannot finish, and another holds ``child.py``, which
        import prefers. The folder is never imported, so its failed search leaves nothing out; reporting it anyway made
        ``--strict`` fail on a package whose module was read. Without the module the failure still is a gap.

        """
        source = _split_namespace(tmp_path, monkeypatch, shadowed=shadowed)
        _, gaps = _read_static(source, recursive=True, include_members=True, exclude=[])
        expected = f"{_NAMESPACE}.child: {source.portions[0] / 'child'}: cannot inspect namespace: OSError('disk gone')"
        details = [item.detail for item in gaps if item.kind is _GapKind.MODULE_NOT_AUDITED]
        assert details == ([] if shadowed else [expected])

    @pytest.mark.parametrize("shadowed", [True, False], ids=["shadowed", "unshadowed"])
    def test_listing_error_below_shadowed_child_is_no_gap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shadowed: bool
    ) -> None:
        """A folder below a namespace child that cannot be listed is a gap only while no module shadows that child.

        The failure is recorded under the deeper folder's dotted name (``child.deep``), so the shadow check must find
        the child it belongs to: the first part below the package, not the last.

        """
        source = _split_namespace(tmp_path, monkeypatch, shadowed=shadowed)
        deep = source.portions[0] / "child" / "deep"
        monkeypatch.setattr(Path, "iterdir", _refusing(Path.iterdir, deep, PermissionError("listing denied")))
        _, gaps = _read_static(source, recursive=True, include_members=True, exclude=[])
        expected = f"{_NAMESPACE}.child.deep: {deep}: cannot inspect namespace: PermissionError('listing denied')"
        details = [item.detail for item in gaps if item.kind is _GapKind.MODULE_NOT_AUDITED]
        assert details == ([] if shadowed else [expected])

    def test_failed_shadow_check_keeps_every_child_gap(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A portion that cannot be checked for a shadowing module is a gap, and every namespace child is still checked.

        One import-path entry holds two plugin folders without an initializer, and checking the other entry for a
        module named like the first one fails. That error once ended the whole check: neither folder was reported and
        a strict run passed with both unaudited. The import scan records the failed entry and keeps going.

        """
        _write_namespace_portion(tmp_path / "first", "mod")
        for child in ("alpha", "beta"):
            (tmp_path / "first" / _NAMESPACE / child).mkdir()
            (tmp_path / "first" / _NAMESPACE / child / "plugin.py").write_text("X = 1\n")
        _write_namespace_portion(tmp_path / "second", "other")
        monkeypatch.syspath_prepend(str(tmp_path / "second"))
        monkeypatch.syspath_prepend(str(tmp_path / "first"))
        source = _locate_static(_NAMESPACE, None)
        assert isinstance(source, _StaticSource)
        other = source.portions[1]
        blocked = other / "alpha" / "__init__.py"
        monkeypatch.setattr(Path, "stat", _refusing(Path.stat, blocked, PermissionError("stat denied")))
        _, gaps = _read_static(source, recursive=True, include_members=True, exclude=[])
        details = [item.detail for item in gaps if item.kind is _GapKind.MODULE_NOT_AUDITED]
        assert sorted(details) == [
            f"{_NAMESPACE}.*: {other}: cannot inspect package path: PermissionError('stat denied')",
            f"{_NAMESPACE}.alpha: {_NAMESPACE_CHILD}",
            f"{_NAMESPACE}.beta: {_NAMESPACE_CHILD}",
        ]

    @pytest.mark.parametrize(
        ("path", "message"),
        [
            pytest.param("os.path", "would import its parent packages", id="dotted"),
            pytest.param("no_such_module_xyz", "No such path or importable module", id="missing"),
            pytest.param("sys", "has no Python source", id="builtin"),
        ],
    )
    def test_module_names_without_readable_source(self, path: str, message: str) -> None:
        """A module name static mode cannot read without importing is a usage error, not a silent empty scan.

        Locating a dotted name imports its parents, and a built-in has no source; both would make the scan either run
        code or audit nothing.

        """
        located = _locate_static(path, None)
        assert isinstance(located, str)
        assert message in located

    def test_top_level_module_name_located_without_import(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A top-level module name is located on the import path without running the module.

        The module raises when imported; locating it for a static read must not trigger that.

        """
        (tmp_path / "standalone_static_mod.py").write_text("raise RuntimeError('imported')\n")
        monkeypatch.syspath_prepend(str(tmp_path))
        located = _locate_static("standalone_static_mod", None)
        assert isinstance(located, _StaticSource)
        assert (located.kind, located.location.name) == ("module", "standalone_static_mod.py")
        assert "standalone_static_mod" not in sys.modules
