"""Unit tests for the static source reader."""

import ast
import sys
import warnings
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from typing import Callable, Optional
from unittest.mock import MagicMock, patch

import pytest

from deprecate import TargetMode
from deprecate._gaps import _FoundGap, _GapKind
from deprecate._static.checks import _static_policy_findings, _unresolved
from deprecate._static.discovery import _StaticSource
from deprecate._static.reader import _star_deletions
from deprecate._static.rows import _read_static
from deprecate.audit import find_deprecation_wrappers
from deprecate.audit._lifecycle import _expiry_findings
from deprecate.audit._policy import _build_policy_spec, _policy_findings
from tests.unittests.static._helpers import _DEP, _EXPIRED, _PKG, _read_package, _rows, _write
from tests.unittests.static._helpers import probe_package as probe_package


class TestStaticGapData:
    """Internal source reads collect gaps without writing to either output stream."""

    def test_rows_return_gaps_silently(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """An unread external base produces a row-building gap as data.

        A library caller reads a class whose base belongs to another distribution. The reader cannot audit its
        inherited members, so it returns the reason without printing a CLI diagnostic.
        """
        pkg = _write(tmp_path, {"__init__.py": "from external_library import Base\nclass Client(Base): pass\n"})
        wrappers, gaps = _read_static(
            _StaticSource("package", _PKG, pkg, pkg.parent), recursive=True, include_members=True, exclude=[]
        )
        assert wrappers == []
        assert gaps == [
            _FoundGap(
                _GapKind.STATIC_UNRESOLVED,
                f"{_PKG}.Client: members inherited from `Base` (imported from `external_library`, whose source is not"
                " read) are not audited",
                subject=(_PKG, "Client"),
                settled_members=frozenset(),
                field_class="Client",
            )
        ]
        captured = capsys.readouterr()
        assert captured.out == captured.err == ""

    def test_discovery_returns_gaps_silently(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """Nested files produce a discovery gap without printing it.

        A library caller scans a directory of scripts with a nested helper. Discovery reports that the top-level
        scan omits that helper in the returned gaps, leaving presentation to its caller.
        """
        (tmp_path / "nested").mkdir()
        (tmp_path / "nested" / "helper.py").touch()
        wrappers, gaps = _read_static(
            _StaticSource("plain", str(tmp_path), tmp_path, None), recursive=True, include_members=True, exclude=[]
        )
        assert wrappers == []
        assert gaps == [
            _FoundGap(
                _GapKind.NESTED_FILES,
                "Skipping nested Python files in plain directory scan. Use an importable package layout with"
                " '__init__.py' files, or scan an importable module/package path instead.",
            )
        ]
        captured = capsys.readouterr()
        assert captured.out == captured.err == ""

    def test_reader_returns_gaps_silently(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """A missing source reached through imports produces one reader gap without printing it.

        A package imports two names from the same compiled-only module. The read follows both references, but its
        per-module deduplication returns the missing-source reason only once and keeps the output streams empty.
        """
        pkg = _write(tmp_path, {"__init__.py": "from .compiled import first, second\n"})
        (pkg / f"compiled{EXTENSION_SUFFIXES[0]}").write_bytes(b"")
        wrappers, gaps = _read_static(
            _StaticSource("package", _PKG, pkg, pkg.parent), recursive=True, include_members=True, exclude=[]
        )
        assert wrappers == []
        assert gaps == [_FoundGap(_GapKind.MODULE_NOT_AUDITED, f"{_PKG}.compiled: no Python source to read")]
        captured = capsys.readouterr()
        assert captured.out == captured.err == ""

    def test_long_imported_attribute(self, tmp_path: Path) -> None:
        """A valid imported name need not fit in a filename.

        A generated package gives a constant a long identifier. Probing for a submodule of the same name
        must not interrupt the scan or report a missing file for the constant, and the wrapper of the module
        importing it is still listed.
        """
        name = "A" * 300
        api = f"from . import {name}\n{_DEP}@{_EXPIRED}\ndef old(): pass\n"
        pkg = _write(tmp_path, {"__init__.py": f"{name} = 1\nfrom . import api\n", "api.py": api})
        rows, gaps = _read_package(pkg)
        assert _rows(rows) == [f"{_PKG}.api:old"]
        assert gaps == []


class TestFactoryNames:
    """Every way a module can import a pyDeprecate factory makes its wrappers visible."""

    @pytest.mark.parametrize(
        "header",
        [
            pytest.param("from deprecate import deprecated", id="from-package"),
            pytest.param("from deprecate import deprecated as deprecated", id="explicit-as"),
            pytest.param("from deprecate.deprecation import deprecated", id="from-defining-module"),
            pytest.param("from deprecate import *", id="star-import"),
        ],
    )
    def test_import_forms_bind_the_factory(self, tmp_path: Path, header: str) -> None:
        """A ``@deprecated`` function is found whatever import statement bound the decorator name.

        Projects import the factory from the package root, from its defining module, through a star import, or keep
        a reference under another name; each must still lead to the wrapper.

        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": f"{header}\n\n@deprecated(deprecated_in='1.0', remove_in='2.0')\n"
                "def old(x):\n    return x\n"
            },
        )
        found = _read_package(pkg)[0]
        assert [(info.function, info.deprecated_info.remove_in) for info in found] == [("old", "2.0")]

    @pytest.mark.parametrize(
        ("header", "decorator"),
        [
            pytest.param("import deprecate", "deprecate.deprecated", id="module"),
            pytest.param("import deprecate as d", "d.deprecated", id="module-alias"),
            pytest.param("import deprecate.proxy", "deprecate.proxy.deprecated_class", id="submodule"),
            pytest.param(
                "import deprecate\nimport deprecate.proxy", "deprecate.deprecated", id="package-imported-twice"
            ),
            pytest.param("from deprecate import proxy", "proxy.deprecated_class", id="from-submodule"),
        ],
    )
    def test_attribute_chains_name_the_factory(self, tmp_path: Path, header: str, decorator: str) -> None:
        """A factory reached through a module attribute chain is recognized.

        ``import deprecate as d`` with ``@d.deprecated(...)`` is as common as the bare name; the reader follows the
        chain to the pyDeprecate module and the object it exports.

        """
        source = f"{header}\n\n@{decorator}(deprecated_in='1.0', remove_in='2.0')\nclass Old:\n    pass\n"
        found = _read_package(_write(tmp_path, {"__init__.py": source}))[0]
        assert [info.function for info in found] == ["Old"]

    def test_in_tree_factory_reexport(self, tmp_path: Path) -> None:
        """A factory a project re-exports from its own compatibility module is followed one hop.

        ``mypkg/_compat.py`` imports ``deprecated`` and the rest of the package imports it from there; without the hop
        the decorator name would look foreign and its wrappers would vanish.

        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "",
                "_compat.py": "from deprecate import deprecated\n",
                "api.py": "from ._compat import deprecated\n\n@deprecated(deprecated_in='1.0', remove_in='2.0')\n"
                "def old(x):\n    return x\n",
            },
        )
        assert _rows(_read_package(pkg)[0]) == [f"{_PKG}.api:old"]

    def test_factory_reexport_with_lazy_import(self, tmp_path: Path) -> None:
        """Find the expired wrapper when the scan reaches the public API before its helper.

        A compatibility module supplies the decorator used by the public API. Its helper imports the old function
        only when called, so the API can still use the decorator during package startup.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "",
                "api.py": f"from .compat import deprecated\n@{_EXPIRED}\ndef old(): pass\n",
                "compat.py": f"{_DEP}def call():\n    from .api import old\n    return old()\n",
            },
        )
        wrappers, gaps = _read_package(pkg)
        (finding,) = _expiry_findings(wrappers, current_version="2.0")
        assert (finding.module, finding.symbol) == (f"{_PKG}.api", "old")
        assert gaps == []

    @pytest.mark.parametrize(
        ("body", "line"),
        [
            pytest.param("def build(fn):\n    return deprecated(deprecated_in='1.0')(fn)\n", 4, id="inside-function"),
            pytest.param("legacy = deprecated\n", 3, id="rebound-name"),
            pytest.param("import deprecate\nlegacy = deprecate.deprecated\n", 4, id="rebound-attribute"),
        ],
    )
    def test_unrecognized_use_is_a_gap(self, tmp_path: Path, body: str, line: int) -> None:
        """A factory used where the reader recognizes no wrapper shape is reported at its line, never ignored.

        Building wrappers inside a function is invisible to an import scan too, and a factory kept under another name
        could decorate anything later; a static audit cannot tell either from a wrapper it failed to read.

        """
        source = "from deprecate import deprecated\n\n" + body
        wrappers, gaps = _read_package(_write(tmp_path, {"__init__.py": source}))
        assert wrappers == []
        assert any(f"__init__.py:{line}: unrecognized use of `deprecate" in item.detail for item in gaps)


class TestBindingIdentity:
    """Rows follow the import scan's one-row-per-public-binding rule within the scanned tree."""

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            pytest.param("old = None\ndel old\n", ["old"], id="deleted"),
            pytest.param("old = object()\n", [], id="unknown-value"),
            pytest.param("old = None\ndel old\nold = object()\n", [], id="rebound"),
            pytest.param("old = None\ndel globals()['old']\n", ["old"], id="namespace-key-deleted"),
            pytest.param("import sys\nold = None\ndel sys.modules[__name__].old\n", ["old"], id="module-attr-deleted"),
            pytest.param("import sys\nold = None\ndelattr(sys.modules[__name__], 'old')\n", ["old"], id="delattr"),
            pytest.param("old = None\ndel old\nfrom .settings import *\n", [], id="restored-by-star"),
        ],
    )
    def test_star_import_preserves_wrapper_only_after_deletion(
        self, probe_package: Callable[..., Path], source: str, expected: list[str]
    ) -> None:
        """A deleted export leaves the importing module's expired wrapper visible.

        A facade defines a compatibility function before importing public names from a helper. Only a name still
        present in the helper can replace the function, even when the reader cannot identify its value. The helper
        may drop the name with a plain ``del`` or through its module namespace, or restore it from a settings module it
        star-imports afterwards; importing the package shows the same rows.
        """
        pkg = probe_package(
            {
                "__init__.py": f"{_DEP}@{_EXPIRED}\ndef old(): pass\nfrom .helper import *\n",
                "helper.py": source,
                "settings.py": "old = object()\n",
            },
        )
        rows, gaps = _read_package(pkg)
        assert [row.function for row in rows] == expected
        assert not gaps
        assert [row.function for row in find_deprecation_wrappers(_PKG)] == expected

    @pytest.mark.parametrize(
        ("change", "hop"),
        [
            pytest.param("if bool(1):\n    del old\n", "helper", id="conditional-deletion"),
            pytest.param("if bool(1):\n    del globals()['old']\n", "helper", id="conditional-namespace-deletion"),
            pytest.param(
                "del old\n[setattr(sys.modules[__name__], 'old', None) for x in ()]\n", "helper", id="skipped-write"
            ),
            pytest.param("if bool(1):\n    del old\n", "relay", id="relayed-conditional-deletion"),
            pytest.param("key = __name__\ndelattr(sys.modules[key], 'old')\n", "helper", id="unknown-owner-delattr"),
        ],
    )
    def test_conditional_export_leaves_star_import_unresolved(
        self, probe_package: Callable[..., Path], change: str, hop: str
    ) -> None:
        """A guarded change leaves the importing module's wrapper uncertain.

        A helper drops a temporary name under a runtime condition or restores it only while processing items. The
        facade's expired wrapper survives whenever the name stays absent, even though the helper never held a wrapper;
        the facade may star-import the helper directly or through a relay module that star-imports it. A deletion
        through a ``sys.modules`` entry the source does not name may hit the helper or another module, so it is
        uncertain as well. Importing the package shows that wrapper, so the source read must report the gap rather than
        drop the row silently.
        """
        pkg = probe_package(
            {
                "__init__.py": f"{_DEP}@{_EXPIRED}\ndef old(): pass\nfrom .{hop} import *\n",
                "helper.py": f"import sys\nold = None\n{change}",
                "relay.py": "from .helper import *\n",
                "settings.py": "old = None\n",
            },
        )
        rows, gaps = _read_package(pkg)
        assert not rows
        assert any(gap.kind is _GapKind.STATIC_UNRESOLVED and "`old`" in gap.detail for gap in gaps)
        assert [row.function for row in find_deprecation_wrappers(_PKG)] == ["old"]

    @pytest.mark.parametrize(
        ("facade", "expected"),
        [
            pytest.param("", [], id="no-wrapper"),
            pytest.param(f"{_DEP}@{_EXPIRED}\ndef old(): pass\n", ["old"], id="unrelated-wrapper"),
        ],
    )
    def test_conditional_deletion_without_importer_wrapper_has_no_gap(
        self, probe_package: Callable[..., Path], facade: str, expected: list[str]
    ) -> None:
        """A helper's guarded cleanup leaves no gap in a facade that holds no wrapper under that name.

        A helper drops a temporary name in debug builds, and a facade star-imports the helper's public names. The
        facade never bound that name, so whether the star import copies it can neither hide nor expose a wrapper; the
        source read lists the facade's own rows without a gap, as importing the package does.
        """
        pkg = probe_package(
            {"__init__.py": f"{facade}from .helper import *\n", "helper.py": "tmp = None\nif __debug__:\n    del tmp\n"}
        )
        rows, gaps = _read_package(pkg)
        assert [row.function for row in rows] == expected
        assert gaps == []
        assert [row.function for row in find_deprecation_wrappers(_PKG)] == expected

    @pytest.mark.parametrize(
        "cleanup",
        [
            pytest.param(f"delattr(sys.modules['{_PKG}.other'], 'old')\n", id="foreign-delattr"),
            pytest.param(f"del sys.modules['{_PKG}.other'].old\n", id="foreign-del"),
        ],
    )
    def test_foreign_module_deletion_keeps_star_export(self, probe_package: Callable[..., Path], cleanup: str) -> None:
        """A helper deleting a name from another module still exports its own wrapper under that name.

        A helper defines an expired function and then removes a stale attribute of the same name from a sibling module
        through that sibling's ``sys.modules`` entry. Its own function stays bound, so a facade star-importing the
        helper re-exports it; a scan of the facade alone lists that wrapper, as importing the package does, with no gap.
        """
        pkg = probe_package(
            {
                "__init__.py": "from .helper import *\n",
                "helper.py": f"import sys\n{_DEP}from . import other as _other\n@{_EXPIRED}\ndef old(): pass\n"
                f"{cleanup}",
                "other.py": "old = None\n",
            }
        )
        rows, gaps = _read_package(pkg, recursive=False)
        assert _rows(rows) == [f"{_PKG}:old"]
        assert gaps == []
        assert _rows(find_deprecation_wrappers(_PKG, recursive=False)) == _rows(rows)

    @pytest.mark.parametrize(
        "helper",
        [
            pytest.param("legacy = None\nif bool(1):\n    del legacy\n", id="conditional-deletion"),
            pytest.param("if False:\n    legacy = None\n", id="conditional-binding"),
            pytest.param(
                f"{_DEP}if False:\n    legacy = deprecated(deprecated_in='1.0', remove_in='3.0')\n",
                id="conditional-factory-binding",
            ),
        ],
    )
    def test_conditionally_deleted_factory_leaves_use_unresolved(
        self, probe_package: Callable[..., Path], helper: str
    ) -> None:
        """A configured decorator a helper may not export at its star import leaves the decorated function unresolved.

        A facade configures a shared removal schedule and then star-imports a helper that drops the same name under a
        runtime condition, or binds it only under a guard that never holds. Whether the facade still holds the
        configured decorator depends on that guard, so the package function decorated with it is reported as a gap
        rather than read with a schedule or dropped silently; importing the package lists it.
        """
        pkg = probe_package(
            {
                "__init__.py": "from .facade import legacy\n@legacy\ndef old(): pass\n",
                "facade.py": f"{_DEP}legacy = {_EXPIRED}\nfrom .helper import *\n",
                "helper.py": helper,
            }
        )
        rows, gaps = _read_package(pkg)
        assert rows == []
        assert any(gap.kind is _GapKind.STATIC_UNRESOLVED and "`legacy`" in gap.detail for gap in gaps)
        assert [row.function for row in find_deprecation_wrappers(_PKG)] == ["old"]

    @pytest.mark.parametrize(
        ("tail", "imported", "gap_kinds"),
        [
            pytest.param(
                "from .api import Widget\nfrom .clean import *\n",
                [f"{_PKG}:Widget", f"{_PKG}:Widget.old"],
                [_GapKind.STATIC_UNRESOLVED],
                id="captured-before-star",
            ),
            pytest.param(
                "from .clean import *\nfrom .api import Widget\n", [f"{_PKG}:Widget"], [], id="captured-after-star"
            ),
        ],
    )
    def test_sibling_capture_follows_star_rebinding(
        self, probe_package: Callable[..., Path], tail: str, imported: list[str], gap_kinds: list[_GapKind]
    ) -> None:
        """A sibling that reads a package name before a star import rebinds it is never read from the final value.

        A package defines a holder class with an expired method on its private widget, then imports a sibling that
        wraps that widget in a class proxy, and star-imports a clean module that defines the same holder name. Read
        before the star import, the sibling captures the expired widget, so importing the package lists the proxy's
        expired member and the source read reports the capture as unresolved. Read after it, the sibling captures the
        clean widget, so both scans list only the proxy and no gap.
        """
        pkg = probe_package(
            {
                "__init__.py": f"{_DEP}class sub:\n    class _Widget:\n        @{_EXPIRED}\n"
                f"        def old(self): pass\n{tail}",
                "api.py": "from deprecate import deprecated_class\nfrom . import sub\n"
                "Widget = deprecated_class(deprecated_in='1.0', remove_in='2.0')(sub._Widget)\n",
                "clean.py": "class sub:\n    class _Widget:\n        def old(self): pass\n",
                "sub.py": "",
            }
        )
        rows, gaps = _read_package(pkg)
        assert _rows(rows) == [f"{_PKG}:Widget"]
        # a member the source read leaves out sits behind a gap naming the widget read off the captured holder
        assert [gap.kind for gap in gaps] == gap_kinds
        assert all("`sub._Widget`" in gap.detail for gap in gaps)
        assert _rows(find_deprecation_wrappers(_PKG)) == imported

    @pytest.mark.parametrize(
        ("initializer", "extra"),
        [
            pytest.param(
                "from .core import Core\nfrom . import utils\nfrom .extra import *\n",
                "from .consts import *\n",
                id="loaded-before-binding",
            ),
            pytest.param(
                "from . import utils\nfrom .core import Core\nfrom .extra import *\n",
                "from os.path import *\n",
                id="star-without-copy",
            ),
        ],
    )
    def test_sibling_capture_keeps_binding_star_cannot_replace(
        self, probe_package: Callable[..., Path], initializer: str, extra: str
    ) -> None:
        """A later star import that cannot replace what a sibling captured leaves its inherited member audited.

        A package imports its ``utils`` submodule and a ``core`` module whose class extends ``utils.Base``, which has an
        expired method, and only then star-imports an ``extra`` module. Either ``core`` was loaded before the package
        bound ``utils``, or ``extra`` binds no ``utils`` name the source shows, so ``core`` keeps the real submodule;
        both scans list the inherited member and the source read reports no gap.
        """
        pkg = probe_package(
            {
                "__init__.py": initializer,
                "utils.py": f"{_DEP}class Base:\n    @{_EXPIRED}\n    def old(self): pass\n",
                "core.py": "from . import utils\nclass Core(utils.Base): pass\n",
                "extra.py": extra,
                "consts.py": "LIMIT = 1\n",
            }
        )
        rows, gaps = _read_package(pkg)
        assert _rows(rows) == [f"{_PKG}.core:Core.old", f"{_PKG}.utils:Base.old"]
        assert gaps == []
        assert _rows(find_deprecation_wrappers(_PKG)) == _rows(rows)

    def test_reexported_factory_uses_last_live_schedule(self, tmp_path: Path) -> None:
        """A star import that rebinds a shared decorator replaces its schedule.

        A package configures its removal schedule in a facade and then star-imports a helper that publishes its own
        decorator under the same name. A consumer importing that name from the facade gets the replacement, so the
        row must carry the later deadline.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "from .facade import legacy\n@legacy\ndef old(): pass\n",
                "facade.py": f"{_DEP}legacy = {_EXPIRED}\nfrom .helper import *\n",
                "helper.py": "legacy = None\ndel legacy\nfrom .settings import *\n",
                "settings.py": f"{_DEP}legacy = deprecated(deprecated_in='1.0', remove_in='3.0')\n",
            },
        )
        rows, gaps = _read_package(pkg)
        assert _rows(rows) == [f"{_PKG}:old"]
        assert rows[0].deprecated_info.remove_in == "3.0"
        assert not gaps

    def test_imported_configured_decorator(self, tmp_path: Path) -> None:
        """A decorator configured in one module and applied in another is read with the settings it was given.

        Projects hoist a shared ``deprecated_class(...)`` instance into one module and apply it across the package; its
        versions are spelled where it is configured, not where it is applied.

        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "",
                "shared.py": "from deprecate import deprecated_class\n\n"
                "legacy = deprecated_class(deprecated_in='1.0', remove_in='2.5')\n",
                "api.py": "from .shared import legacy\n\n@legacy\nclass Old:\n    pass\n",
            },
        )
        found = _read_package(pkg)[0]
        assert [(info.module, info.function, info.deprecated_info.remove_in) for info in found] == [
            (f"{_PKG}.api", "Old", "2.5")
        ]


class TestResolvedSettings:
    """Each check sees exactly the wrappers whose settings it reads were settled from source."""

    def test_local_string_constants_match_import(self, probe_package: Callable[..., Path]) -> None:
        """Read a migration message and a rename from the same constants as the running package.

        A module names its deadline, keyword, message and argument names once. Each name has one literal value
        that the reader can use to run the deadline and guidance checks.
        """
        source = (
            f"{_DEP}KEY = 'message_template'\nTEXT = 'Use new'\nOLD = 'x'\nNEW = 'y'\nREM = '0.5'\n"
            "@deprecated(deprecated_in='0.1', remove_in=REM, args_mapping={OLD: NEW}, **{KEY: TEXT})\n"
            "def old(y=0): pass\n"
        )
        wrappers, gaps = _read_package(probe_package({"__init__.py": "", "api.py": source}))
        imported = find_deprecation_wrappers(_PKG)
        assert not gaps
        (info,) = wrappers
        (live,) = imported
        assert not _unresolved(info)
        assert info.deprecated_info.remove_in == live.deprecated_info.remove_in == "0.5"
        assert info.deprecated_info.message_template == live.deprecated_info.message_template == "Use new"
        assert info.deprecated_info.args_mapping == live.deprecated_info.args_mapping == {"x": "y"}
        spec = _build_policy_spec(None, message_required=True)
        assert _static_policy_findings(wrappers, spec) == _policy_findings(imported, spec) == []
        expected = _expiry_findings(imported, current_version="1.0")
        assert [f.id for f in _expiry_findings(wrappers, current_version="1.0")] == [f.id for f in expected]
        assert [f.symbol for f in expected] == ["old"]

    @pytest.mark.parametrize(
        "bindings",
        [
            pytest.param("from .cfg import KEY, TEXT, OLD, NEW, REM", id="imported"),
            pytest.param("from .exports import KEY, HELP as TEXT, OLD, NEW, REM", id="re-exported"),
            pytest.param("from .cfg import *", id="star"),
        ],
    )
    def test_imported_strings_leave_gaps(self, probe_package: Callable[..., Path], bindings: str) -> None:
        """Report imported settings as unresolved even when the source module contains literals.

        A library shares strings through a configuration module. The running package captures the original
        message before a local reassignment, but the reader cannot assume any of the imported values.
        """
        files = {
            "__init__.py": "",
            "cfg.py": "KEY = 'message_template'\nTEXT = 'Use new'\nOLD = 'x'\nNEW = 'y'\nREM = '0.5'\n",
            "exports.py": "from .cfg import KEY, TEXT as HELP, OLD, NEW, REM\n",
            "api.py": f"{_DEP}{bindings}\n"
            "@deprecated(deprecated_in='0.1', remove_in=REM, args_mapping={OLD: NEW}, **{KEY: TEXT})\n"
            "def old(y=0): pass\nTEXT = 'Later'\n",
        }
        (info,), gaps = _read_package(probe_package(files))
        (live,) = find_deprecation_wrappers(_PKG)
        assert not gaps
        assert live.deprecated_info.remove_in == "0.5"
        assert live.deprecated_info.message_template == "Use new"
        assert live.deprecated_info.args_mapping == {"x": "y"}
        assert {"remove_in", "args_mapping", "message_template"} <= _unresolved(info).keys()

    def test_shared_decorator_leaves_imported_strings_unresolved(self, probe_package: Callable[..., Path]) -> None:
        """Keep imported attribute renames unresolved where the shared decorator is configured.

        A compatibility module prepares a class decorator from imported strings. The class that applies it
        lives elsewhere and has a different default for the replacement attribute.
        """
        pkg = probe_package(
            {
                "__init__.py": "",
                "cfg.py": "OLD = 'colour'\nNEW = 'color'\nTEXT = 'Use color'\n",
                "shared.py": "from deprecate import deprecated_class\nfrom .cfg import OLD, NEW, TEXT\n"
                "legacy = deprecated_class(deprecated_in='1', remove_in='2', message_template=TEXT, "
                "attrs_mapping={OLD: NEW, 'size': None})\n",
                "api.py": "from .shared import legacy\nNEW = 'paint'\n@legacy\nclass Widget:\n"
                "    color = 'red'\n    size = 1\n",
            },
        )
        (info,), gaps = _read_package(pkg)
        (live,) = find_deprecation_wrappers(_PKG)
        assert not gaps
        assert live.deprecated_info.attrs_mapping == {"colour": "color", "size": None}
        assert live.deprecated_info.message_template == "Use color"
        assert {"attrs_mapping", "message_template"} <= _unresolved(info).keys()

    @pytest.mark.parametrize(
        "block",
        [
            pytest.param("from .stubs import *", id="star-import"),
            pytest.param("locals().pop('REM', None)", id="locals-change"),
            pytest.param("globals()['REM'] = '9.0'", id="globals-store"),
        ],
    )
    def test_type_checking_block_keeps_local_schedule(self, probe_package: Callable[..., Path], block: str) -> None:
        """Read a local deadline past an ``if TYPE_CHECKING:`` block, whose body the import never runs.

        A library shares its removal release in one constant and gives type checkers extra names below ``if
        TYPE_CHECKING:``. That body cannot change the constant at runtime, so the audit must find the passed deadline
        the import scan finds, with no gap.
        """
        source = (
            f"{_DEP}from typing import TYPE_CHECKING\nREM = '0.5'\nif TYPE_CHECKING:\n    {block}\n"
            "@deprecated(deprecated_in='0.1', remove_in=REM)\ndef old(): pass\n"
        )
        (info,), gaps = _read_package(probe_package({"__init__.py": source, "stubs.py": "REM = '9.0'\n"}))
        (live,) = find_deprecation_wrappers(_PKG)
        assert not gaps
        assert not _unresolved(info)
        assert info.deprecated_info.remove_in == live.deprecated_info.remove_in == "0.5"

    @pytest.mark.parametrize(
        ("before", "after"),
        [
            pytest.param("import deprecate\nimport deprecate.audit\n", "", id="second-import-before-use"),
            pytest.param("import deprecate\n", "import deprecate.audit\n", id="second-import-after-use"),
        ],
    )
    def test_repeated_package_import_keeps_mode(
        self, probe_package: Callable[..., Path], before: str, after: str
    ) -> None:
        """Read ``deprecate.TargetMode`` when the module also imports a submodule of the package.

        A module spells its settings through ``import deprecate`` and also imports ``deprecate.audit``. Both statements
        bind the same package, so the wrapper that names no replacement must fail the guidance policy as it does after
        an import, instead of leaving a gap.
        """
        source = (
            f"{before}@deprecate.deprecated(target=deprecate.TargetMode.NOTIFY, deprecated_in='1', remove_in='9')\n"
            f"def old(): pass\n{after}"
        )
        wrappers, gaps = _read_package(probe_package({"__init__.py": source}))
        spec = _build_policy_spec(None, message_required=True)
        assert not gaps
        assert [set(_unresolved(info)) for info in wrappers] == [set()]
        live = [(finding.symbol, finding.rule) for finding in _policy_findings(find_deprecation_wrappers(_PKG), spec)]
        assert [(finding.symbol, finding.rule) for finding in _static_policy_findings(wrappers, spec)] == live
        assert [symbol for symbol, _ in live] == ["old"]

    @pytest.mark.parametrize(
        ("before", "after"),
        [
            pytest.param("REM = '9.0'\nfrom .cfg import *\n", "", id="star-overwrites-local"),
            pytest.param("from .cfg import *\n", "REM = '9.0'\n", id="rebound-after-use"),
            pytest.param("REM = '0.5'\n", "REM = '9.0'\n", id="local-rebound-after-use"),
            pytest.param("REM = '9.0'\nREM = '0.5'\n", "", id="local-rebound-before-use"),
        ],
    )
    def test_rebound_schedule_leaves_gap(self, probe_package: Callable[..., Path], before: str, after: str) -> None:
        """Report a gap when a name could refer to more than one schedule.

        A facade shares a schedule with its configuration module or changes the default between functions.
        The running wrapper has already expired even though the same name also holds a later deadline.
        """
        source = f"{_DEP}{before}@deprecated(deprecated_in='0.1', remove_in=REM)\ndef old(): pass\n{after}"
        pkg = probe_package({"__init__.py": source, "cfg.py": "REM = '0.5'\n"})
        (info,), gaps = _read_package(pkg)
        imported = find_deprecation_wrappers(_PKG)
        assert not gaps
        (live,) = imported
        assert live.deprecated_info.remove_in == "0.5"
        assert [f.symbol for f in _expiry_findings(imported, current_version="1.0")] == ["old"]
        assert set(_unresolved(info)) == {"remove_in"}

    @pytest.mark.parametrize(
        ("config", "patch", "setup"),
        [
            pytest.param("from . import api\ndel KEY", "", "from .cfg import *", id="early-import-before-deletion"),
            pytest.param(
                "from . import api\n__all__ = []", "", "from .cfg import *", id="early-import-before-exclusion"
            ),
            pytest.param("del KEY", "cfg.KEY = 'remove_in'", "from .cfg import *", id="restored-export"),
            pytest.param("__all__ = []", "cfg.__all__.append('KEY')", "from .cfg import *", id="extended-exports"),
            pytest.param(
                "",
                "",
                "match 'remove_in':\n    case KEY: pass",
                id="pattern-capture",
                marks=pytest.mark.skipif(sys.version_info < (3, 10), reason="pattern matching requires Python 3.10"),
            ),
        ],
    )
    def test_keyword_changed_during_startup(
        self, probe_package: Callable[..., Path], config: str, patch: str, setup: str
    ) -> None:
        """A startup change can redirect a keyword to a different setting.

        A package loads its API before hiding the deadline key, restores it through a startup module or
        selects it by pattern matching. Reading the earlier local key would hide the deadline.
        """
        files = {
            "__init__.py": "from . import cfg, patch, api\n",
            "cfg.py": f"KEY = 'remove_in'\n{config}\n",
            "patch.py": f"from . import cfg\n{patch}\n",
            "api.py": f"{_DEP}KEY = 'message_template'\n{setup}\n"
            "@deprecated(deprecated_in='0.1', **{KEY: '0.5'})\ndef old(): pass\n",
        }
        (info,), _ = _read_package(probe_package(files))
        (live,) = find_deprecation_wrappers(_PKG)
        assert live.deprecated_info.remove_in == "0.5"
        assert "remove_in" in _unresolved(info)

    @pytest.mark.parametrize(
        ("before", "after", "exports"),
        [
            pytest.param("REM = '9.0'\n", "from .cfg import *\n", "", id="late-star"),
            pytest.param("REM = '9.0'\nfrom .cfg import *\n", "", "__all__ = []\n", id="excluded"),
            pytest.param("from .cfg import *\nREM = '9.0'\n", "", "", id="local-overwrites-star"),
            pytest.param("REM = '9.0'\nfrom .cfg import *\n", "", "del REM\n", id="deleted-export"),
        ],
    )
    def test_star_preserves_local_schedule(
        self, probe_package: Callable[..., Path], before: str, after: str, exports: str
    ) -> None:
        """Only an export copied before decoration can replace a local removal date.

        A facade shares a schedule with its configuration module and overrides it for some functions. Each wrapper
        keeps the date in force at its definition, even when the facade changes the default for later functions.
        """
        source = f"{_DEP}{before}@deprecated(deprecated_in='0.1', remove_in=REM)\ndef old(): pass\n{after}"
        pkg = probe_package({"__init__.py": source, "cfg.py": f"REM = '0.5'\n{exports}"})
        wrappers, gaps = _read_package(pkg)
        (live,) = find_deprecation_wrappers(_PKG)
        assert not gaps
        (info,) = wrappers
        assert not _unresolved(info)
        assert info.deprecated_info.remove_in == live.deprecated_info.remove_in == "9.0"
        assert _expiry_findings(wrappers, current_version="1.0") == []

    @pytest.mark.parametrize(
        ("local", "export", "argument", "setting"),
        [
            pytest.param("REPL = print", "REPL = None", "target=REPL", "target", id="target"),
            pytest.param("", "REPL = None", "target=REPL", "target", id="star-only-target"),
            pytest.param("RENAMES = {'x': 'y'}", "RENAMES = {}", "args_mapping=RENAMES", "args_mapping", id="mapping"),
            pytest.param("KW = {'target': print}", "KW = {'target': None}", "**KW", "target", id="keyword-splat"),
        ],
    )
    def test_star_removes_migration_guidance(
        self, probe_package: Callable[..., Path], local: str, export: str, argument: str, setting: str
    ) -> None:
        """A star import can remove the replacement a facade initially recommended.

        The shared settings turn forwarding or argument renaming into a plain warning. The runtime guidance
        check flags the missing message while the static check leaves the imported setting unresolved.
        """
        source = (
            f"from .facade import deprecated\n{local}\nfrom .cfg import *\n"
            f"@deprecated(deprecated_in='0.1', remove_in='0.5', {argument})\ndef old(y=0): pass\n"
        )
        pkg = probe_package({"__init__.py": "", "api.py": source, "cfg.py": f"{export}\n", "facade.py": _DEP})
        spec = _build_policy_spec(None, message_required=True)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            imported = _policy_findings(find_deprecation_wrappers(_PKG), spec)
        assert [(finding.symbol, finding.rule.value) for finding in imported] == [("old", "message-required")]
        wrappers, gaps = _read_package(pkg)
        assert not gaps
        (info,) = wrappers
        assert setting in _unresolved(info)
        assert _static_policy_findings(wrappers, spec) == []

    @pytest.mark.parametrize(
        ("header", "config", "target"),
        [
            pytest.param("from .cfg import REPL", "def __getattr__(name): return print", "REPL", id="module-hook"),
            pytest.param("if True: from .cfg import *", "REPL = print", "REPL", id="conditional-star"),
            pytest.param(
                "from deprecate import TargetMode\nfrom .cfg import *",
                "class TargetMode: NOTIFY = print",
                "TargetMode.NOTIFY",
                id="shadowed-mode",
            ),
        ],
    )
    def test_dynamic_target_binding(
        self, probe_package: Callable[..., Path], header: str, config: str, target: str
    ) -> None:
        """A module hook or a star import can supply a replacement at runtime.

        A facade defers its choice of replacement to a sibling. The static check cannot infer the selected
        object from a missing name or a mode imported before the facade changed it.
        """
        source = f"{_DEP}{header}\n@deprecated(target={target}, deprecated_in='1', remove_in='2')\ndef old(): pass\n"
        (info,), _ = _read_package(probe_package({"__init__.py": source, "cfg.py": config}))
        (live,) = find_deprecation_wrappers(_PKG)
        assert live.deprecated_info.target is print
        assert "target" in _unresolved(info)

    @pytest.mark.parametrize(
        ("before", "after"),
        [
            pytest.param("REPL = (lambda: None)()", "", id="shadowed-source"),
            pytest.param("pass", "ALIAS = None", id="later-class-binding"),
            pytest.param("if not REPL: ALIAS = None", "", id="skipped-class-binding"),
        ],
    )
    def test_class_target_alias(self, probe_package: Callable[..., Path], before: str, after: str) -> None:
        """A class member can share a name with a module-level replacement or its alias.

        A method uses a module alias captured before the class body ran. A class assignment cannot
        retroactively change the replacement selected by the decorator, nor can one under a condition that fails.
        """
        source = (
            f"{_DEP}REPL = print\nALIAS = REPL\nclass API:\n    {before}\n"
            "    @deprecated(target=ALIAS, deprecated_in='1', remove_in='2')\n"
            f"    def old(self): pass\n    {after}\n"
        )
        (info,), _ = _read_package(probe_package({"__init__.py": source}))
        (live,) = find_deprecation_wrappers(_PKG)
        assert live.deprecated_info.target is print
        assert "target" in _unresolved(info)

    @pytest.mark.parametrize(
        ("body", "setting"),
        [
            pytest.param(
                "REM = '9.0'\nfrom external import *\n"
                "@deprecated(deprecated_in='0.1', remove_in=REM)\ndef old(): pass\n",
                "remove_in",
                id="unread-star",
            ),
            pytest.param(
                "from . import cfg\ncfg.REPL = None\nfrom .cfg import REPL\n"
                "@deprecated(target=REPL, deprecated_in='0.1', remove_in='0.5')\ndef old(): pass\n",
                "target",
                id="module-attribute-write",
            ),
        ],
    )
    def test_uncertain_setting_leaves_gap(self, tmp_path: Path, body: str, setting: str) -> None:
        """Report a gap when the spelling alone cannot establish the setting.

        An external star import may change a schedule, or a facade may replace a module attribute before importing
        it. Trusting the original value can silently pass an audit.
        """
        pkg = _write(tmp_path, {"__init__.py": _DEP + body, "cfg.py": "REPL = print\n"})
        (info,), _ = _read_package(pkg)
        assert setting in _unresolved(info)

    @pytest.mark.parametrize(
        ("star", "schedule"),
        [
            pytest.param("if enabled: from .cfg import *", "REM = '9.0'", id="guarded-import"),
            pytest.param("from .cfg import *", "if enabled: REM = '9.0'", id="guarded-export"),
        ],
    )
    def test_optional_override_leaves_schedule_unsettled(self, tmp_path: Path, star: str, schedule: str) -> None:
        """A conditional override cannot establish a later removal date.

        A deployment flag controls whether a release receives an extension. The original date can still apply
        when either the import or the assignment is skipped.
        """
        source = f"{_DEP}REM = '0.5'\n{star}\n@deprecated(deprecated_in='0.1', remove_in=REM)\ndef old(): pass\n"
        (info,), _ = _read_package(_write(tmp_path, {"__init__.py": source, "cfg.py": schedule}))
        assert "remove_in" in _unresolved(info)

    @pytest.mark.parametrize(
        "patch",
        [
            pytest.param("from . import cfg\ncfg.REPL = None\n", id="direct"),
            pytest.param("from . import cfg\ndef apply(): cfg.REPL = None\napply()\n", id="helper"),
        ],
    )
    def test_sibling_write_unsettles_imported_target(self, tmp_path: Path, patch: str) -> None:
        """A third module can change the replacement before a consumer imports it.

        The package initializer loads a patch before the API, but the scanner visits the API file first. The
        configuration file alone cannot prove that the imported target still gives migration guidance.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "from . import patch, api\n",
                "api.py": f"{_DEP}from .cfg import REPL\n"
                "@deprecated(target=REPL, deprecated_in='0.1', remove_in='0.5')\ndef old(): pass\n",
                "cfg.py": "REPL = print\n",
                "patch.py": patch,
            },
        )
        (info,), _ = _read_package(pkg)
        assert "target" in _unresolved(info)

    @pytest.mark.parametrize(
        "bindings",
        [
            pytest.param("from .cfg import NEW", id="direct"),
            pytest.param("from .cfg import *", id="star"),
            pytest.param("from .exports import NEW", id="re-export"),
        ],
    )
    def test_imported_destination_keeps_mapping_key(self, probe_package: Callable[..., Path], bindings: str) -> None:
        """Preserve the audited argument name when only its replacement comes from another module.

        A project shares the new spelling among several modules. The guidance check reads the old spelling
        alone, so the unknown destination can stay empty without making the mapping a gap.
        """
        files = {
            "__init__.py": "",
            "cfg.py": "NEW = 'y'\n",
            "exports.py": "from .cfg import NEW\n",
            "api.py": f"{_DEP}{bindings}\n"
            "@deprecated(deprecated_in='1', remove_in='2', args_mapping={'x': NEW})\ndef old(y=0): pass\n",
        }
        (info,), gaps = _read_package(probe_package(files))
        (live,) = find_deprecation_wrappers(_PKG)
        assert live.deprecated_info.args_mapping == {"x": "y"}
        assert info.deprecated_info.args_mapping == {"x": None}
        assert not gaps
        assert not _unresolved(info)

    @pytest.mark.parametrize(
        ("definition", "consumer", "patch"),
        [
            pytest.param("NEW = compute()", "from .cfg import NEW", "", id="computed-value"),
            pytest.param("if flag: NEW = 'y'", "from .cfg import NEW", "", id="conditional-export"),
        ],
    )
    def test_uncertain_mapping_value(self, tmp_path: Path, definition: str, consumer: str, patch: str) -> None:
        """Never name a replacement the source does not settle.

        A library computes a new argument name, or defines it only under a deployment flag. The old argument name is
        still audited, but the scan claims no new name and adds no gap, since no rule reads the destination.
        """
        source = f"{_DEP}{consumer}\n@deprecated(deprecated_in='1', remove_in='2', args_mapping={{'x': NEW}})\n"
        # Scan the patch even when discovery reaches the consumer first.
        files = {
            "__init__.py": "from . import patch, api\n",
            "api.py": source + "def old(y=0): pass\n",
            "cfg.py": definition,
            "patch.py": patch,
        }
        (info,), _ = _read_package(_write(tmp_path, files))
        assert info.deprecated_info.args_mapping == {"x": None}
        assert "args_mapping" not in _unresolved(info)

    def test_class_key_stays_unresolved(self, tmp_path: Path) -> None:
        """Avoid reading a module constant under the wrong name in a class body.

        A method decorator uses a keyword name that the class binds itself. The module's constant of the same name
        cannot prove the method has a migration message.
        """
        source = (
            f"{_DEP}KEY = 'message_template'\nclass C:\n    KEY = 'remove_in'\n"
            "    @deprecated(deprecated_in='1', **{KEY: '2'})\n    def old(self): pass\n"
        )
        (info,), _ = _read_package(_write(tmp_path, {"__init__.py": source}))
        assert "message_template" in _unresolved(info)

    @pytest.mark.parametrize(
        ("settings", "settled"),
        [
            pytest.param("MODE = TargetMode.NOTIFY\nfrom .facade import REPL", True, id="early-binding"),
            pytest.param(
                "from .defaults import *\nMODE = TargetMode.NOTIFY\nfrom .facade import REPL", True, id="earlier-star"
            ),
            pytest.param(
                "def __getattr__(name):\n    if name == 'MODE': return TargetMode.NOTIFY\n"
                "    raise AttributeError(name)\nfrom .facade import REPL\nMODE = print",
                False,
                id="late-binding",
            ),
            pytest.param(
                "from .hooks import *\nfrom .facade import REPL\nMODE = print",
                False,
                id="star-imported-hook",
                marks=pytest.mark.filterwarnings("ignore:target=None is deprecated:FutureWarning"),
            ),
            pytest.param("from .early import *\nfrom .facade import REPL, MODE", False, id="same-import"),
            pytest.param(
                "from .early import *\nfrom . import bridge\nMODE = print\nfrom .facade import REPL",
                False,
                id="indirect-import",
            ),
        ],
    )
    def test_target_returns_under_different_name(
        self, probe_package: Callable[..., Path], settings: str, settled: bool
    ) -> None:
        """A facade can re-export a target that its caller has already defined.

        The facade imports a warning mode under its public name. An early definition settles the target, but
        a later assignment can hide a value supplied dynamically while the settings module was loading.
        """
        files = {
            "__init__.py": "from . import api\n",
            "defaults.py": "__all__ = []\n",
            "hooks.py": "__all__ = ['__getattr__']\ndef __getattr__(name): return None\n",
            "early.py": "from deprecate import TargetMode\nMODE = TargetMode.NOTIFY\n",
            "bridge.py": "from . import facade\n",
            "cfg.py": f"from deprecate import TargetMode\n{settings}\n",
            "facade.py": "def MODE(): pass\nfrom .cfg import MODE as REPL\n",
            "api.py": f"{_DEP}from .cfg import REPL\n"
            "@deprecated(target=REPL, deprecated_in='0.1', remove_in='0.5')\ndef old(): pass\n",
        }
        (info,), _ = _read_package(probe_package(files))
        (live,) = find_deprecation_wrappers(_PKG)
        assert live.deprecated_info.target is TargetMode.NOTIFY
        assert ("target" not in _unresolved(info)) is settled
        if settled:
            assert info.deprecated_info.target is live.deprecated_info.target

    def test_target_reexport_cycle_leaves_gap(self, tmp_path: Path) -> None:
        """A re-export chain that repeats a binding cannot establish a replacement.

        Two modules each expect the other to supply the public target. An import-free audit still reads the
        API, but the circular reference provides no evidence of migration guidance.
        """
        files = {
            "__init__.py": "",
            "cfg.py": "from .facade import MODE as REPL\n",
            "facade.py": "from .cfg import REPL as MODE\n",
            "api.py": f"{_DEP}from .cfg import REPL\n"
            "@deprecated(target=REPL, deprecated_in='0.1', remove_in='0.5')\ndef old(): pass\n",
        }
        (info,), _ = _read_package(_write(tmp_path, files))
        assert "target" in _unresolved(info)

    @pytest.mark.parametrize(
        "origin",
        [
            pytest.param("cfg", id="direct"),
            pytest.param("exports", id="re-export"),
        ],
    )
    def test_target_captured_during_initialization(self, probe_package: Callable[..., Path], origin: str) -> None:
        """A later replacement cannot provide guidance for a wrapper already created.

        A package loads its API before installing the replacement. Even through a re-export, the decorator
        sees the initial warning-only target and the static guidance check needs to flag the uncertainty.
        """
        files = {
            "__init__.py": "from . import cfg\n",
            "cfg.py": "REPL = None\nfrom . import api\nfrom .later import *\n",
            "later.py": "REPL = print\n",
            "exports.py": "from .cfg import REPL\n",
            "api.py": f"{_DEP}from .{origin} import REPL\n"
            "@deprecated(target=REPL, deprecated_in='0.1', remove_in='0.5')\ndef old(): pass\n",
        }
        (info,), _ = _read_package(probe_package(files))
        spec = _build_policy_spec(None, message_required=True)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            findings = _policy_findings(find_deprecation_wrappers(_PKG), spec)
        assert [(item.symbol, item.rule.value) for item in findings] == [("old", "message-required")]
        assert "target" in _unresolved(info)

    @pytest.mark.parametrize(
        ("change", "origin"),
        [
            pytest.param("from . import cfg\nshared = cfg.KW\nshared.update(remove_in='0.5')", "cfg", id="alias"),
            pytest.param("from . import facade\nfacade.KW.update(remove_in='0.5')", "facade", id="re-export"),
        ],
    )
    def test_shared_dict_changed_before_star_import(
        self, probe_package: Callable[..., Path], change: str, origin: str
    ) -> None:
        """A star import copies a reference to the current settings dictionary.

        A consumer shortens the deadline through the module or an alias before importing all settings.
        The original dictionary literal no longer describes the wrapper.
        """
        files = {
            "__init__.py": "",
            "cfg.py": "KW = {'remove_in': '9.0'}\n",
            "facade.py": "from .cfg import *\n",
            "api.py": f"{_DEP}{change}\nfrom .{origin} import *\n"
            "@deprecated(deprecated_in='0.1', **KW)\ndef old(): pass\n",
        }
        (info,), _ = _read_package(probe_package(files))
        (live,) = find_deprecation_wrappers(_PKG)
        assert live.deprecated_info.remove_in == "0.5"
        assert "remove_in" in _unresolved(info)

    @pytest.mark.parametrize(
        "consumer",
        [
            pytest.param("from .cfg import KW\n", id="import-only"),
            pytest.param(f"{_DEP}from .cfg import KW\n@deprecated(**KW)\ndef other(): pass\n", id="splat"),
            pytest.param("from . import cfg\nCOPY = {**cfg.KW}\n", id="attribute-copy"),
            pytest.param(
                f"{_DEP}from .cfg import KW\n@deprecated(deprecated_in='1', remove_in='2', args_extra=KW)\n"
                "def other(): pass\n",
                id="factory",
            ),
        ],
    )
    def test_copying_sibling_keeps_settings(self, probe_package: Callable[..., Path], consumer: str) -> None:
        """Several modules share one settings dictionary and only copy its entries.

        Importing or splatting the dictionary cannot change it, so the module that defines it still has a readable
        deadline.
        """
        files = {
            "__init__.py": "",
            "cfg.py": f"{_DEP}KW = {{'deprecated_in': '0.1', 'remove_in': '9.0'}}\n"
            "@deprecated(**KW)\ndef old(): pass\n",
            "other.py": consumer,
        }
        wrappers, _ = _read_package(probe_package(files))
        info = next(item for item in wrappers if item.module.endswith(".cfg"))
        assert not _unresolved(info)
        assert info.deprecated_info.remove_in == "9.0"

    @pytest.mark.parametrize(
        ("setup", "change"),
        [
            pytest.param(
                "KW = {'remove_in': '9.0'}", "from . import cfg\ncfg.KW['remove_in'] = '0.5'", id="module-attribute"
            ),
            pytest.param(
                "KW = {'remove_in': '9.0'}", "from .cfg import *\nKW.update(remove_in='0.5')", id="star-import"
            ),
            pytest.param(
                "KEY = 'remove_in'\nKW = defaults = {KEY: '9.0'}\ndefaults[KEY] = '0.5'", "", id="chained-alias"
            ),
        ],
    )
    def test_mutated_local_settings(self, probe_package: Callable[..., Path], setup: str, change: str) -> None:
        """Shared defaults can change before the defining module decorates its own functions.

        A startup plugin or a local alias changes the deadline. Its update to the original dictionary
        affects the deadline even though the settings module only ever copies its entries.
        """
        files = {
            "__init__.py": "from . import cfg\n",
            "cfg.py": f"{_DEP}{setup}\nfrom . import patch\n@deprecated(deprecated_in='0.1', **KW)\ndef old(): pass\n",
            "patch.py": change,
        }
        (info,), _ = _read_package(probe_package(files))
        (live,) = find_deprecation_wrappers(_PKG)
        assert live.deprecated_info.remove_in == "0.5"
        assert "remove_in" in _unresolved(info)

    @pytest.mark.parametrize(
        ("change", "deadline"),
        [
            pytest.param("from . import cfg\ncfg.REM = '0.5'", "0.5", id="direct"),
            pytest.param("from . import cfg\ndeadline = cfg.REM", "9.0", id="read-only"),
        ],
    )
    def test_sibling_access_to_local_deadline(
        self, probe_package: Callable[..., Path], change: str, deadline: str
    ) -> None:
        """A sibling can replace a local deadline before its defining module uses it.

        A plugin loads during configuration and shortens the deadline through the partially initialized module.
        Trusting the single assignment would miss the expired wrapper. A plugin that only reads the date is safe.
        """
        files = {
            "__init__.py": "from . import cfg\n",
            "cfg.py": f"{_DEP}REM = '9.0'\nfrom . import patch\n"
            "@deprecated(deprecated_in='0.1', remove_in=REM)\ndef old(): pass\n",
            "bridge.py": "from . import cfg\n__all__ = ['cfg']\n",
            "patch.py": change,
        }
        (info,), _ = _read_package(probe_package(files))
        (live,) = find_deprecation_wrappers(_PKG)
        assert live.deprecated_info.remove_in == deadline
        if deadline == "9.0":
            assert not _unresolved(info)
            assert info.deprecated_info.remove_in == deadline
        else:
            assert "remove_in" in _unresolved(info)

    def test_literal_dict_splat_resolves(self, tmp_path: Path) -> None:
        """Settings splatted from a module-level dict literal are read, as the project's own collections spell them.

        The unification pattern shares ``deprecated_in``/``remove_in`` through ``**_ARGS``; treating every splat as
        a gap would leave such packages unaudited.

        """
        source = (
            "from deprecate import TargetMode, deprecated\n\n_ARGS = {'deprecated_in': '1.0', 'remove_in': '2.0'}\n\n"
            "@deprecated(target=TargetMode.NOTIFY, **_ARGS)\ndef old(x):\n    return x\n"
        )
        (info,) = _read_package(_write(tmp_path, {"__init__.py": source}))[0]
        assert (info.deprecated_info.deprecated_in, info.deprecated_info.remove_in) == ("1.0", "2.0")
        assert info.deprecated_info.target is TargetMode.NOTIFY


class TestShapeParity:
    """Less common shapes yield the rows and policy findings of the import scan."""

    @pytest.mark.parametrize(
        "source",
        [
            pytest.param("def original(): pass\nalias = original\nalias = original\n", id="rebound-alias"),
            pytest.param("first = second\nsecond = first\nalias = first\n", id="cycle"),
        ],
    )
    def test_call_form_unsettled_alias_has_no_source_location(
        self, probe_package: Callable[..., Path], source: str
    ) -> None:
        """An ambiguous or cyclic alias never gives a wrapper a guessed source location.

        Static scanning can encounter unimportable or rebound source and must terminate without inventing a location.

        """
        pkg = probe_package({"__init__.py": f"{_DEP}{source}old = {_EXPIRED}(alias)\n"})
        wrappers = _read_package(pkg)[0]
        assert len(wrappers) == 1
        assert wrappers[0].source_file is None
        assert wrappers[0].source_line is None

    def test_unattributable_wrapper_is_a_gap(self, tmp_path: Path) -> None:
        """A wrapper around an imported object the source cannot classify is reported rather than guessed.

        Whether the import scan lists it depends on the object being a class (a proxy, kept) or a function (attributed
        to its own module, dropped); without that, a silent choice would risk losing a row.

        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "",
                "other.py": "def make():\n    return 1\n\nthing = make()\n",
                "api.py": "from deprecate import deprecated\nfrom .other import thing\n\n"
                "old = deprecated(deprecated_in='1.0', remove_in='2.0')(thing)\n",
            },
        )
        wrappers, gaps = _read_package(pkg)
        assert wrappers == []
        assert any(f"{_PKG}.api.old: wraps an object imported from `{_PKG}.other`" in item.detail for item in gaps)

    def test_module_deprecating_another_module_is_a_gap(self, tmp_path: Path) -> None:
        """``deprecated_module`` naming another module is not this module's row; the call is reported instead.

        The import scan attributes it to the named module when that module is walked; static mode cannot tell when.

        """
        source = "from deprecate import deprecated_module\n\ndeprecated_module('elsewhere', deprecated_in='1.0')\n"
        wrappers, gaps = _read_package(_write(tmp_path, {"__init__.py": source}))
        assert wrappers == []
        assert any("unrecognized use of `deprecated_module`" in item.detail for item in gaps)


def _scan_deadlines_after_star(
    tmp_path: Path, count: int, walk: MagicMock
) -> tuple[list[tuple[str, Optional[str]]], int]:
    """Build and scan a package that keeps its deadlines when the star import omits deleted names."""
    names = [f"deadline{i}" for i in range(count)]
    helper = "".join(f"{name} = '3.0'\ndel {name}\n" for name in names)
    source = _DEP + "".join(f"{name} = '2.0'\n" for name in names)
    source += "from .helper import *\n"
    source += "".join(
        f"@deprecated(deprecated_in='1.0', remove_in={name})\ndef old{i}(): pass\n" for i, name in enumerate(names)
    )
    pkg = _write(tmp_path / str(count), {"__init__.py": source, "helper.py": helper})
    walk.reset_mock()
    rows, _ = _read_package(pkg)
    return [(row.function, row.deprecated_info.remove_in) for row in rows], walk.call_count


class TestStarImportWork:
    """Reading a star-imported module costs the same however many of its names a consumer uses."""

    @patch.object(ast, "walk", wraps=ast.walk)
    def test_module_walks_do_not_grow_with_used_names(self, walk: MagicMock, tmp_path: Path) -> None:
        """A consumer using forty star-imported names walks no more module trees than one using two.

        A package star-imports a large implementation module and passes its names around, as ``yaml`` and ``numpy``
        do. Walking a module tree again for every used name made their static scan take minutes. Both consumers must
        still find the one expired wrapper, so skipping the star import is no way to pass.

        """
        exporter = _DEP + "".join(f"name{i} = {i}\n" for i in range(40))
        rows, walks = [], []
        for used in (2, 40):
            consumer = f"from .exporter import *\n@{_EXPIRED}\ndef old():\n    pass\n"
            consumer += "".join(f"consume(name{i})\n" for i in range(used))
            pkg = _write(tmp_path / str(used), {"__init__.py": "", "exporter.py": exporter, "consumer.py": consumer})
            walk.reset_mock()
            rows.append(_rows(_read_package(pkg)[0]))
            walks.append(sum(isinstance(call.args[0], ast.Module) for call in walk.call_args_list))
        assert rows == [[f"{_PKG}.consumer:old"]] * 2
        assert walks[1] == walks[0]

    @patch("deprecate._static.reader._star_deletions", wraps=_star_deletions)
    def test_deletion_passes_do_not_grow_with_deadlines(self, walk: MagicMock, tmp_path: Path) -> None:
        """Separate deadline lookups reuse the no-export-list module's deletion facts.

        A module star-imports helpers after assigning deadlines that the helpers delete before exporting anything.
        Each wrapper still keeps its original deadline, independent of how many names the reader needs to inspect.
        """
        short, short_walks = _scan_deadlines_after_star(tmp_path, 2, walk)
        long, long_walks = _scan_deadlines_after_star(tmp_path, 40, walk)
        assert short == [(f"old{i}", "2.0") for i in range(2)]
        assert sorted(long) == sorted((f"old{i}", "2.0") for i in range(40))
        assert long_walks == short_walks


class TestNoSilentMiss:
    """Shapes the source alone cannot settle print a gap; shapes it can settle give the import scan's findings."""

    @pytest.mark.parametrize(
        ("source", "gap"),
        [
            pytest.param(
                # twice the interpreter's recursion limit: parses, but the analyzer's tree walk cannot follow it
                "x = a" + ".b" * (2 * sys.getrecursionlimit()) + "\n",
                f"{_PKG}.deep: its source is nested too deeply to analyze",
                id="attribute-chain-too-deep-for-the-analyzer",
            ),
            pytest.param(
                "a" + ".b" * (2 * sys.getrecursionlimit()) + ".REM = None\n",
                f"{_PKG}.deep: its source is nested too deeply to analyze",
                id="deep-attribute-store",
            ),
            pytest.param(
                # past the tokenizer's 200-level bracket limit: the parser refuses it before any analysis
                "x = " + "(" * 250 + "1" + ")" * 250 + "\n",
                f"{_PKG}.deep: could not read its source",
                id="parentheses-too-deep-for-the-parser",
            ),
        ],
    )
    def test_module_too_deep_to_read_is_a_gap(self, tmp_path: Path, source: str, gap: str) -> None:
        """A module too deeply nested to analyze is a ``module not audited`` gap while its sibling is still read.

        A package ships one generated module with an enormous expression next to a module holding an expired
        wrapper. Skipping the generated module silently would hide whatever it holds, so the gap is printed, and the
        sibling wrapper must still be found. The analyzer-level case gives up on a tree it parsed; the parse-level
        case never gets a tree.

        """
        pkg = _write(
            tmp_path, {"__init__.py": "", "deep.py": source, "ok.py": f"{_DEP}@{_EXPIRED}\ndef old():\n    pass\n"}
        )
        wrappers, gaps = _read_package(pkg)
        assert _rows(wrappers) == [f"{_PKG}.ok:old"]
        assert any(gap in item.detail for item in gaps)

    @pytest.mark.parametrize(
        ("binding", "reported"),
        [
            pytest.param("legacy = 1\n", False, id="bound-by-package"),
            pytest.param("", True, id="submodule"),
            pytest.param("from . import legacy\n", True, id="imported-by-package"),
            pytest.param("if not __debug__:\n    legacy = 1\n", True, id="skipped-binding"),
        ],
    )
    def test_unreadable_submodule_behind_package_attribute(self, tmp_path: Path, binding: str, reported: bool) -> None:
        """Report a broken submodule only where ``from .api import legacy`` may load it.

        A project excludes a file that does not parse from its audit. The package beside it exposes a value of the same
        name, so importing that name never loads the file and the audit has nothing to report. Without a sure value in
        the package the import falls back to the file, which the audit then could not read.
        """
        files = {
            "__init__.py": "from .api import legacy\n",
            "api/__init__.py": binding,
            "api/legacy.py": "def broken(:\n",
        }
        wrappers, gaps = _read_package(_write(tmp_path, files), exclude=("*.legacy",))
        assert wrappers == []
        assert [gap.kind for gap in gaps] == ([_GapKind.MODULE_NOT_AUDITED] if reported else [])

    @pytest.mark.parametrize(
        ("initializer", "reported"),
        [
            pytest.param("from . import facade\nlegacy = 1", True, id="early-import"),
            pytest.param("legacy = 1\nfrom . import facade", False, id="bound-first"),
        ],
    )
    def test_partial_package_import(self, tmp_path: Path, initializer: str, reported: bool) -> None:
        """Check submodule fallback while a package initializes.

        A facade asks for a package attribute before or after its definition. Only an early request loads the
        excluded, unreadable submodule.
        """
        files = {"__init__.py": initializer, "facade.py": "from . import legacy", "legacy.py": "def broken(:"}
        _, gaps = _read_package(_write(tmp_path, files), exclude=("*.legacy",))
        assert [gap.kind for gap in gaps] == ([_GapKind.MODULE_NOT_AUDITED] if reported else [])

    @pytest.mark.parametrize(
        ("change", "live", "gapped"),
        [
            pytest.param("names: list = helper.__all__\nnames.clear()", ["old"], True, id="annotated-alias"),
            pytest.param("def setup(): setattr(helper, '__all__', [])\nsetup()", ["old"], True, id="startup-setattr"),
            pytest.param("names = helper.__all__\nnames = names.copy()\nnames.clear()", [], False, id="rebound-copy"),
            pytest.param(
                "from typing import TYPE_CHECKING\nclass Config:\n    TYPE_CHECKING = True\n"
                "    if TYPE_CHECKING: helper.__all__.clear()",
                ["old"],
                True,
                id="shadowed-flag",
            ),
            pytest.param(
                "from types import SimpleNamespace\ntyping = SimpleNamespace(TYPE_CHECKING=True)\n"
                "if typing.TYPE_CHECKING: helper.__all__.clear()",
                ["old"],
                True,
                id="shadowed-typing-module",
            ),
            pytest.param("setattr(helper, '__all__', [])", ["old"], True, id="dynamic-store"),
            pytest.param("names = helper.__all__\nnames.clear()", ["old"], True, id="aliased-list"),
            pytest.param("names = helper.__all__\nsize = len(names)", [], False, id="read-alias"),
            pytest.param(
                "from typing import TYPE_CHECKING\nif TYPE_CHECKING: helper.__all__.clear()", [], False, id="type-only"
            ),
            pytest.param(
                "from typing import TYPE_CHECKING\nif TYPE_CHECKING: helper.__all__ = []",
                [],
                False,
                id="type-only-store",
            ),
            pytest.param(
                "from typing import TYPE_CHECKING\nclass Config:\n    if TYPE_CHECKING: helper.__all__.clear()",
                [],
                False,
                id="type-only-in-class",
            ),
            pytest.param(
                "from typing import TYPE_CHECKING\nclass Config:\n    if TYPE_CHECKING: helper.__all__.clear()\n"
                "    TYPE_CHECKING = True",
                [],
                False,
                id="flag-shadowed-after-block",
            ),
            pytest.param(
                "from typing import TYPE_CHECKING\nclass Config:\n    for _ in range(2):\n"
                "        if TYPE_CHECKING: helper.__all__.clear()\n        TYPE_CHECKING = True",
                ["old"],
                True,
                id="flag-shadowed-by-loop",
            ),
            pytest.param(
                "from typing import TYPE_CHECKING\nclass Config:\n    TYPE_CHECKING = True\n    def setup():\n"
                "        if TYPE_CHECKING: helper.__all__.clear()\n    setup()",
                [],
                False,
                id="method-does-not-see-class-flag",
            ),
            pytest.param(
                "import typing\ndef setup():\n    if typing.TYPE_CHECKING: helper.__all__.clear()\nsetup()",
                [],
                False,
                id="type-only-in-function",
            ),
            pytest.param(
                "from typing import TYPE_CHECKING\ndef setup(TYPE_CHECKING):\n"
                "    if TYPE_CHECKING: helper.__all__.clear()\nsetup(True)",
                ["old"],
                True,
                id="shadowed-by-parameter",
            ),
            pytest.param(
                "from typing import TYPE_CHECKING\nglobals()['TYPE_CHECKING'] = True\ndef setup():\n"
                "    if TYPE_CHECKING: helper.__all__.clear()\nsetup()",
                ["old"],
                True,
                id="flag-rebound-through-globals",
            ),
            pytest.param("def setup(): helper.__all__.clear()\nsetup()", ["old"], True, id="startup"),
            pytest.param("helper.__all__[0] = 'other'", ["old"], True, id="item-assignment"),
            pytest.param("helper.__all__.remove('old')", ["old"], True, id="method-call"),
            pytest.param("helper.__all__ += ['other']", [], True, id="augmented-assignment"),
            pytest.param("helper.__all__ = ['other']", ["old"], True, id="replaced-list"),
            pytest.param("from .helper import __all__ as names\nnames.clear()", ["old"], True, id="imported-list"),
            pytest.param("names = [*helper.__all__]\nnames.clear()", [], False, id="copied-list"),
            pytest.param(
                "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    helper.__all__ += ['typed']",
                [],
                False,
                id="type-checking-only",
            ),
        ],
    )
    def test_export_list_changed_by_sibling(
        self, probe_package: Callable[..., Path], change: str, live: list[str], gapped: bool
    ) -> None:
        """A star import from a module whose ``__all__`` a sibling changes is a gap, never a guess.

        A facade keeps an expired ``old`` and star-imports a helper that lists a plain ``old``. A compatibility module
        that loads first may drop the name from that list, and then the facade still serves the expired function. The
        audit cannot tell which list the star import sees, so it must say so; a module that only reads the list, or
        changes it for type checkers alone, leaves the audit exact.
        """
        pkg = probe_package(
            {
                "__init__.py": "from . import compat\n",
                "helper.py": "__all__ = ['old']\nold = other = 1\n",
                "compat.py": f"from . import helper\n{change}\n",
                "facade.py": f"{_DEP}@{_EXPIRED}\ndef old(): pass\nfrom .helper import *\n",
            }
        )
        assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}.facade:{name}" for name in live]
        wrappers, gaps = _read_package(pkg)
        assert _rows(wrappers) == []
        reason = (
            f"{_PKG}.facade: `from {_PKG}.helper import *`: `{_PKG}.helper` has an `__all__` that another module may"
            " change; its names are not audited"
        )
        assert [gap.detail for gap in gaps] == ([reason] if gapped else [])


class TestDynamicSourceBindings:
    """Dynamic bindings cannot be treated as settled replacements or factories."""

    def test_rebound_base_module_is_not_assumed(self, tmp_path: Path) -> None:
        """A dynamically replaced base module must not contribute its former class's deprecated members.

        A package replaces an imported base module through its globals before defining the subclass. The original
        module still has a deprecated method, but the subclass does not inherit it.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "from . import base\nclass Other: pass\n"
                "globals()['base'] = type('M', (), {'Base': Other})\nclass Derived(base.Base): pass\n",
                "base.py": f"{_DEP}class Base:\n    @{_EXPIRED}\n    def old(self): pass\n",
            },
        )
        wrappers, gaps = _read_package(pkg)
        assert _rows(wrappers) == [f"{_PKG}.base:Base.old"]
        assert any("members inherited from `base.Base`" in item.detail for item in gaps)


class TestStaticRegressionBindings:
    """Exercise static scans of bindings whose runtime values differ from their syntax."""

    def test_assignment_after_raise_in_suppressing_with_keeps_row(self, tmp_path: Path) -> None:
        """An assignment that follows a ``raise`` inside a suppressing context manager never runs.

        A module raises and suppresses an error before an assignment that would clear a deprecated function. The
        assignment is dead at runtime, so the wrapper stays listed with no gap.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": f"from contextlib import suppress\n{_DEP}@{_EXPIRED}\ndef old(): pass\n"
                "with suppress(ValueError):\n    raise ValueError()\n    old = None\n"
            },
        )
        rows, gaps = _read_package(pkg)
        assert [info.function for info in rows] == ["old"]
        assert gaps == []

    def test_first_with_assignment_can_fail(self, tmp_path: Path) -> None:
        """A failed assignment can be suppressed before it replaces a wrapper.

        An exception in the first statement leaves the original name live at runtime.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": f"from contextlib import suppress\n{_DEP}@{_EXPIRED}\ndef old(): pass\n"
                "with suppress(ValueError):\n    old = int('bad')\n"
            },
        )
        rows, gaps = _read_package(pkg)
        assert rows == []
        assert any("`old` may be rebound" in item.detail for item in gaps)

    @pytest.mark.parametrize(
        "interrupted_block",
        [
            # a failing call is swallowed before the wrapper is defined
            pytest.param("with suppress(ValueError):\n    int('bad')\n", id="suppressed-call"),
            # a missing optional import is swallowed before the wrapper is created
            pytest.param(
                "with suppress(ImportError):\n    import unavailable_optional_dependency\n", id="suppressed-import"
            ),
            # a generator evaluates its first iterable at once, so that call can fail
            pytest.param(
                "with suppress(Exception):\n    values = (item for item in fail())\n", id="generator-outer-iterable"
            ),
            # a default value and a decorator run when the helper is defined
            pytest.param("with suppress(Exception):\n    def helper(value=fail()): pass\n", id="default-argument"),
            pytest.param("with suppress(Exception):\n    @fail()\n    def helper(): pass\n", id="decorator"),
        ],
    )
    def test_suppressed_error_does_not_create_phantom(self, tmp_path: Path, interrupted_block: str) -> None:
        """A suppressed error can prevent a later decorator from running.

        A module builds a deprecated function inside a suppressing context manager, after a statement that may raise.
        Static analysis must not report a wrapper that may never have been created, and must report the uncertainty
        instead.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": f"from contextlib import suppress\n{_DEP}{interrupted_block}"
                f"    @{_EXPIRED}\n    def old(): pass\n"
            },
        )
        wrappers, gaps = _read_package(pkg)
        assert wrappers == []
        assert any(item.kind is _GapKind.STATIC_UNRESOLVED for item in gaps)

    def test_excluded_root_has_no_rows(self, tmp_path: Path) -> None:
        """An excluded package root must not contribute its deprecated wrappers.

        A root-only scan should honor the same exclusion as an import scan.
        """
        pkg = _write(tmp_path, {"__init__.py": f"{_DEP}@{_EXPIRED}\ndef old(): pass\n"})
        assert _read_package(pkg, exclude=(_PKG,))[0] == []

    def test_explicit_none_names_current_module(self, tmp_path: Path) -> None:
        """An explicit None module name has the same meaning as an omitted name.

        Projects passing it explicitly still need their module removal deadline audited.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "from deprecate import deprecated_module\n"
                "deprecated_module(None, deprecated_in='1.0', remove_in='2.0')\n"
            },
        )
        assert [row.function for row in _read_package(pkg)[0]] == [""]

    def test_plain_directory_sibling_reexport_is_not_silent(self, tmp_path: Path) -> None:
        """An excluded sibling can still be re-exported by a scanned module.

        A directory of scripts keeps a deprecated function in an excluded file that another file imports. A directory
        scan does not follow that import, so it must say the import is not audited.
        """
        (tmp_path / "a.py").write_text("from b import old\n")
        (tmp_path / "b.py").write_text(f"{_DEP}@{_EXPIRED}\ndef old(): pass\n")
        rows, gaps = _read_static(
            _StaticSource("plain", str(tmp_path), tmp_path, None), recursive=True, include_members=True, exclude=["b"]
        )
        assert rows == []
        assert any("import from `b` is not audited" in item.detail for item in gaps)

    def test_unknown_earlier_base_does_not_claim_inherited_wrapper(self, tmp_path: Path) -> None:
        """An external base may shadow a later local deprecated method.

        The scanner must retain the unknown-base gap without reporting an uncertain inherited row.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": f"{_DEP}from external_package import External\n"
                f"class Local:\n    @{_EXPIRED}\n    def old(self): pass\n"
                "class Child(External, Local): pass\n"
            },
        )
        wrappers, gaps = _read_package(pkg)
        assert "Child.old" not in [row.function for row in wrappers]
        assert any(item.kind is _GapKind.STATIC_UNRESOLVED for item in gaps)

    def test_function_local_sibling_import_has_no_reexport_gap(self, tmp_path: Path) -> None:
        """A function-local import does not create a module re-export.

        An uncalled helper importing a sibling should not report a missing module-level wrapper.
        """
        (tmp_path / "a.py").write_text("def helper():\n    from b import old\n")
        (tmp_path / "b.py").write_text("old = 1\n")
        _, gaps = _read_static(
            _StaticSource("plain", str(tmp_path), tmp_path, None), recursive=True, include_members=True, exclude=["b"]
        )
        assert not any(item.kind is _GapKind.STATIC_UNRESOLVED for item in gaps)

    def test_shared_unknown_base_preserves_visible_member(self, tmp_path: Path) -> None:
        """A shared external base follows both local branches in the C3 order.

        A method on the later local branch stays visible ahead of their shared unknown ancestor.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": f"{_DEP}from external_package import External\n"
                "class A(External): pass\n"
                f"class B(External):\n    @{_EXPIRED}\n    def old(self): pass\n"
                "class Child(A, B): pass\n"
            },
        )
        assert "Child.old" in [row.function for row in _read_package(pkg)[0]]

    def test_plain_directory_sibling_package_reexport_is_not_silent(self, tmp_path: Path) -> None:
        """A sibling package can be re-exported from a scanned top-level module.

        An excluded sibling package must still produce a gap when its exported wrapper cannot be read.
        """
        (tmp_path / "a.py").write_text("from b import old\n")
        (tmp_path / "b").mkdir()
        (tmp_path / "b" / "__init__.py").write_text(f"{_DEP}@{_EXPIRED}\ndef old(): pass\n")
        _, gaps = _read_static(
            _StaticSource("plain", str(tmp_path), tmp_path, None), recursive=True, include_members=True, exclude=["b"]
        )
        assert any("import from `b` is not audited" in item.detail for item in gaps)

    @pytest.mark.parametrize(
        "helper",
        [
            pytest.param("def helper():\n        return object().method()", id="function-body"),
            pytest.param("async def helper():\n        return object().method()", id="async-function-body"),
            pytest.param("helper = lambda: object().method()", id="lambda-body"),
            pytest.param("def helper():\n        import os", id="import-inside-function"),
            pytest.param("values = (fail() for item in (1, 2))", id="generator-body"),
        ],
    )
    def test_deferred_call_does_not_interrupt_with_body(self, tmp_path: Path, helper: str) -> None:
        """A call in a deferred function body cannot stop the surrounding context manager.

        An uncalled helper before a deprecated function must not hide that live wrapper from a static scan.

        - import inside function: an import inside an uncalled function does not interrupt a module-level context
          manager, so a wrapper defined after the function is created normally and must remain visible.
        - generator body: a generator expression defers its element expression until iteration, so creating an
          unconsumed generator cannot prevent a later wrapper from being bound.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": f"from contextlib import nullcontext\n{_DEP}with nullcontext():\n    {helper}\n"
                f"    @{_EXPIRED}\n    def old(): pass\n"
            },
        )
        assert [row.function for row in _read_package(pkg)[0]] == ["old"]
