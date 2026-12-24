"""CLI checks, gap output and import-scan parity for static rows."""

import json
import os
import sys
import textwrap
import warnings
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from deprecate._cli import cli
from deprecate._cli.report import _record_run
from deprecate._cli.static import _report_unresolved, _static_policy_findings
from deprecate._gaps import _GapKind
from deprecate._static.checks import _resolved
from deprecate._static.consts import _GUIDANCE_KEYWORDS
from deprecate.audit import (
    DeprecationWrapperInfo,
    _version,
    find_deprecation_wrappers,
    find_deprecation_wrappers_static,
    validate_deprecation_expiry,
)
from deprecate.audit._lifecycle import _expiry_findings
from deprecate.audit._policy import _build_policy_spec, _policy_findings
from deprecate.audit._scan import _collect_skipped_modules
from tests.unittests.static._helpers import (
    _DEP,
    _EXPIRED,
    _NAMESPACE,
    _PKG,
    _ROOT,
    _line_of,
    _read_module,
    _read_package,
    _refusing,
    _rows,
    _write,
    _write_namespace_portion,
)
from tests.unittests.static._helpers import probe_package as probe_package

_GUIDANCE_ONLY = _build_policy_spec(None, True)


@pytest.mark.parametrize("command", ["policy", "expiry"])
def test_static_cli_skips_unused_version_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    """Avoid version discovery when a static CLI command cannot use the result.

    Policy without a report and expiry with an explicit version should not enumerate installed distributions.
    """
    source = tmp_path / "sample.py"
    source.write_text("value = 1\n")

    def _unexpected_lookup(*args: object, **kwargs: object) -> None:
        raise AssertionError("unused version lookup")

    monkeypatch.setattr(_version, "_resolve_package_version", _unexpected_lookup)
    args = ["pydeprecate", command, str(tmp_path), "--static", "--exit-zero"]
    if command == "expiry":
        args += ["--version", "2.0"]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as exited:
        cli()
    assert exited.value.code == 0


_IMPORTED_TARGET_USE = (
    "from deprecate import deprecated\nfrom .consts import REPL\n\n"
    "@deprecated(target=REPL, deprecated_in='1.0', remove_in='2.0')\ndef old(x):\n    return x\n"
)


def _expiry_ids(wrappers: list[DeprecationWrapperInfo]) -> list[str]:
    """Return the ids of the ``expired`` findings the wrappers whose removal version resolved produce at ``99.0``."""
    return [f.id for f in _expiry_findings(_resolved(wrappers, ("remove_in",)), "99.0")]


def _json_gap(detail: str) -> dict[str, str]:
    """Return the report row of a ``not statically resolvable`` gap of ``static_forms`` that carries ``detail``."""
    return {
        "kind": "not statically resolvable",
        "detail": detail,
        "hint": "run without `--static` for a full audit, or use literal version strings",
        "path": "static_forms",
    }


def _run_static_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    path: str,
    *options: str,
    command: str = "expiry",
) -> tuple[list[str], list[dict[str, Any]]]:
    """Run the real CLI and return its stderr lines and serialized gaps, preserving their order."""
    report = tmp_path / "gaps.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pydeprecate",
            command,
            path,
            "--static",
            *(["--version", "99.0"] if command == "expiry" else ["--min-grace", "0.3", "--message-required"]),
            "--exit-zero",
            "--report-json",
            str(report),
            *options,
        ],
    )
    with pytest.raises(SystemExit) as exited:
        cli()
    assert exited.value.code == 0
    return capsys.readouterr().err.splitlines(), json.loads(report.read_text(encoding="utf-8"))["gaps"]


_FIELD_RENAMES = """
    from dataclasses import dataclass
    from deprecate._fields import deprecated_fields
    rename = deprecated_fields({"size": "count"}, deprecated_in="1.0", remove_in="2.0")

    @deprecated_fields({"label": "name"}, deprecated_in="1.1", remove_in="3.0")
    @rename
    @dataclass
    class Product:
        name: str
        count: int
"""


def _field_report(
    pkg: Path, monkeypatch: pytest.MonkeyPatch, command: str, *options: str, exit_code: int = 1
) -> dict[str, Any]:
    """Run a field audit and return the JSON report for this invocation."""
    report = pkg.parent / ("static.json" if "--static" in options else "import.json")
    monkeypatch.setattr(sys, "argv", ["pydeprecate", command, str(pkg), *options, f"--report-json={report}"])
    with pytest.raises(SystemExit) as exited:
        cli()
    assert exited.value.code == exit_code
    return json.loads(report.read_text(encoding="utf-8"))


class TestFieldRenames:
    """Check independent removal schedules for two field renames on one class."""

    @pytest.mark.parametrize(
        ("command", "option", "count"),
        [
            pytest.param("expiry", "--version=2.5", 3, id="between-deadlines"),
            pytest.param("expiry", "--version=3.0", 6, id="both-expired"),
            pytest.param("policy", "--min-grace=3.0", 6, id="short-grace"),
        ],
    )
    def test_json_matches_import_scan(
        self, probe_package: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, command: str, option: str, count: int
    ) -> None:
        """Match each imported field finding to its deadline in a static report.

        A release job switches to static scanning after recording a baseline. Each field alias and its two
        shared hooks must retain their identifiers even when only the earlier rename has expired.
        """
        pkg = probe_package({"__init__.py": _FIELD_RENAMES})
        imported = _field_report(pkg, monkeypatch, command, option)
        static = _field_report(pkg, monkeypatch, command, option, "--static")
        assert static["gaps"] == imported["gaps"] == []
        expected = sorted((item["id"], item["remove_in"]) for item in imported["findings"])
        assert len(expected) == count
        assert sorted((item["id"], item["remove_in"]) for item in static["findings"]) == expected

    def test_sarif_distinguishes_constructor_deadlines(
        self, probe_package: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Give each overdue constructor rename its own SARIF fingerprint.

        Code scanning receives two results at the same constructor. Resolving the older keyword must leave
        the other alert open even though the symbol and source file match.
        """
        pkg = probe_package({"__init__.py": _FIELD_RENAMES})
        report = pkg.parent / "report.sarif"
        _field_report(pkg, monkeypatch, "expiry", "--static", "--version=3.0", f"--report-sarif={report}")
        results = json.loads(report.read_text(encoding="utf-8"))["runs"][0]["results"]
        # Both declarations use the same symbol, so the fingerprints must identify the retired keywords.
        fingerprints = [
            result["partialFingerprints"]["pydeprecateFindingId/v1"]
            for result in results
            if result["properties"]["symbol"] == "Product.__init__"
        ]
        assert sorted(fingerprints) == [
            f"expired:{_PKG}:[label]Product.__init__",
            f"expired:{_PKG}:[size]Product.__init__",
        ]

    def test_without_members(self, probe_package: Callable[..., Path], monkeypatch: pytest.MonkeyPatch) -> None:
        """Omit field renames when scanning only top-level APIs.

        A team checks class deadlines separately from member deadlines. Neither generated hooks nor field
        properties should trigger a finding or leave an unresolved gap in the top-level check.
        """
        pkg = probe_package({"__init__.py": _FIELD_RENAMES})
        flags = ["--static", "--version=3.0", "--no-include-members"]
        data = _field_report(pkg, monkeypatch, "expiry", *flags, exit_code=0)
        assert data["gaps"] == data["findings"] == []

    def test_computed_deadline_keeps_literal_sibling(
        self, probe_package: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Report a computed removal date without hiding a known expired rename.

        A package looks up the end of support for one field at runtime. CI can still enforce the earlier
        literal deadline on the constructor, state hook and alias.
        """
        source = _FIELD_RENAMES.replace('remove_in="3.0"', "remove_in=str(3.0)")
        pkg = probe_package({"__init__.py": source})
        data = _field_report(pkg, monkeypatch, "expiry", "--static", "--version=3.0")
        assert sorted(item["id"] for item in data["findings"]) == [
            f"expired:{_PKG}:Product.size",
            f"expired:{_PKG}:[size]Product.__init__",
            f"expired:{_PKG}:[size]Product.__setstate__",
        ]
        assert data["gaps"]
        assert all("remove_in" in gap["detail"] and "str(3.0)" in gap["detail"] for gap in data["gaps"])


class TestStaticGapOutput:
    """Pin the CLI gap text, ordering and JSON schema before the reader's gap seam changes."""

    @pytest.mark.parametrize("command", ["expiry", "policy"])
    def test_collection_lines(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str
    ) -> None:
        """Structural uncertainty precedes the per-wrapper settings the selected check cannot resolve.

        The existing static-forms collection mixes unsupported factory use with unsettled removal dates and a
        computed target. Locate it as a top-level module because static CLI lookup refuses dotted module names.
        """
        monkeypatch.chdir(_ROOT / "tests" / "collections")
        monkeypatch.syspath_prepend(str(_ROOT / "tests" / "collections"))
        lines, _ = _run_static_cli(tmp_path, monkeypatch, capsys, "static_forms", command=command)
        expected = [
            "pydeprecate gap: not statically resolvable: static_forms.py:237: unrecognized use of `deprecated`",
            "pydeprecate gap: not statically resolvable: static_forms.py:213: "
            "`remove_in` is `REMOVAL`, not a literal (Callable `static_forms.ambiguous_removal` not checked)",
            "pydeprecate gap: not statically resolvable: static_forms.py:225: "
            "arguments come from `**dict(deprecated_in='1.0', remove_in='2.0')` "
            "(Callable `static_forms.called_splat` not checked)",
            "pydeprecate gap: not statically resolvable: static_forms.py:219: "
            "`remove_in` is `f'{_MAJOR}.0'`, not a literal (Callable `static_forms.formatted_removal` not checked)",
        ]
        extra = {
            "expiry": [],
            "policy": [
                "pydeprecate gap: not statically resolvable: static_forms.py:231: "
                "`target` is `_REPLACEMENTS['double']`, not a literal or a name "
                "(Callable `static_forms.looked_up_target` not checked)"
            ],
        }
        assert lines == expected + extra[command]

    def test_collection_json(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The report preserves structural and setting gaps in stderr order without serializing internal subjects.

        Consumers of the existing static-forms expiry report receive a path and remedy for every gap, including
        structural gaps with no wrapper subject and settings gaps that internally identify a wrapper.
        """
        monkeypatch.chdir(_ROOT / "tests" / "collections")
        monkeypatch.syspath_prepend(str(_ROOT / "tests" / "collections"))
        _, gaps = _run_static_cli(tmp_path, monkeypatch, capsys, "static_forms")
        expected = [
            _json_gap("static_forms.py:237: unrecognized use of `deprecated`"),
            _json_gap(
                "static_forms.py:213: `remove_in` is `REMOVAL`, not a literal "
                "(Callable `static_forms.ambiguous_removal` not checked)"
            ),
            _json_gap(
                "static_forms.py:225: arguments come from `**dict(deprecated_in='1.0', remove_in='2.0')` "
                "(Callable `static_forms.called_splat` not checked)"
            ),
            _json_gap(
                "static_forms.py:219: `remove_in` is `f'{_MAJOR}.0'`, not a literal "
                "(Callable `static_forms.formatted_removal` not checked)"
            ),
        ]
        assert gaps == expected

    def test_policy_collection_external_proxy_bases(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Report only the two external bases when auditing members of in-place class proxies.

        Scanning the policy fixture alone cannot establish what the imported base classes contribute. Without member
        scans all policy settings are literal and the same collection must remain free of gaps.
        """
        monkeypatch.syspath_prepend(str(_ROOT / "tests" / "collections"))
        lines, gaps = _run_static_cli(tmp_path, monkeypatch, capsys, "policy", command="policy")
        expected = [
            f"policy.{name}: members inherited from `{base}` (imported from `tests.collections.api_current.core`,"
            " whose source is not read) are not audited"
            for name, base in (("AttrsMappingOnlyGuidance", "Palette"), ("WarnOnlyLegacyClass", "NewCls"))
        ]
        assert lines == [f"pydeprecate gap: not statically resolvable: {detail}" for detail in expected]
        assert [gap["detail"] for gap in gaps] == expected
        assert _run_static_cli(tmp_path, monkeypatch, capsys, "policy", "--no-include-members", command="policy") == (
            [],
            [],
        )

    @pytest.mark.parametrize(
        ("lister", "blocked", "expected"),
        [
            pytest.param(
                "scandir",
                "",
                "pydeprecate gap: module not audited: staticprobe.*: submodules of staticprobe not listed: "
                "listing denied",
                id="package-root",
            ),
            pytest.param(
                "listdir",
                "sub",
                "pydeprecate gap: module not audited: staticprobe.sub: submodules of staticprobe/sub not listed: "
                "listing denied",
                id="subpackage",
            ),
        ],
    )
    def test_directory_listing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        lister: str,
        blocked: str,
        expected: str,
    ) -> None:
        """An unlistable root or child directory reports the exact scope left unaudited.

        Reuse the existing discovery fixture and OS listing failure boundary through the CLI, rather than merely
        checking a substring from the reader. The report must retain the same gap and scan path.
        """
        pkg = _write(tmp_path, {"__init__.py": "", "sub/__init__.py": "", "m.py": ""})
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            os, lister, _refusing(getattr(os, lister), pkg / blocked, PermissionError("listing denied"))
        )
        lines, gaps = _run_static_cli(tmp_path, monkeypatch, capsys, "staticprobe")
        assert lines == [expected.replace("/", os.sep)]
        assert gaps[0]["path"] == "staticprobe"

    @pytest.mark.parametrize("blocked", [False, True])
    def test_namespace_portions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], blocked: bool
    ) -> None:
        """A namespace reports only the portion whose directory cannot be walked.

        Reuse the two-portion discovery fixture in import-path order. A readable namespace has no root gap;
        refusing the first portion must produce exactly one gap while the other portion remains readable.
        """
        _write_namespace_portion(tmp_path / "first", "alpha")
        _write_namespace_portion(tmp_path / "second", "beta")
        monkeypatch.syspath_prepend(str(tmp_path / "first"))
        monkeypatch.syspath_prepend(str(tmp_path / "second"))
        monkeypatch.chdir(tmp_path)
        refused = tmp_path / "second" / _NAMESPACE if blocked else tmp_path / "absent"
        monkeypatch.setattr(os, "scandir", _refusing(os.scandir, refused, PermissionError("listing denied")))
        lines, _ = _run_static_cli(tmp_path, monkeypatch, capsys, _NAMESPACE)
        expected = {
            False: [],
            True: [
                "pydeprecate gap: module not audited: staticnamespaceprobe.*: submodules of "
                "second/staticnamespaceprobe not listed: listing denied"
            ],
        }
        assert lines == [line.replace("/", os.sep) for line in expected[blocked]]

    def test_plain_directory_nested_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A plain-directory scan announces the nested Python files it leaves out.

        The existing discovery fixture has one readable top-level module and one nested module. Pin the complete
        advisory even though the top-level scan succeeds, so discovery cannot silently drop it during the move.
        """
        (tmp_path / "nested").mkdir()
        (tmp_path / "nested" / "inner.py").write_text("X = 1\n")
        (tmp_path / "mod.py").write_text("X = 1\n")
        lines, _ = _run_static_cli(tmp_path, monkeypatch, capsys, str(tmp_path))
        assert lines == [
            "pydeprecate gap: nested files not audited: Skipping nested Python files in plain directory scan. "
            "Use an importable package layout with '__init__.py' files, "
            "or scan an importable module/package path instead."
        ]

    def test_reader_and_rows_interleave(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Parse failures encountered through imports precede structural and row-resolution gaps.

        A minimal package combines a broken imported module, an unsupported factory call, an external base and a
        re-export cycle. A null byte makes the real parser failure independent of Python's syntax-error offsets.
        These tiny sources supplement the existing fixtures to pin the cross-module emission order in one run.
        """
        _write(
            tmp_path,
            {
                "__init__.py": "from .broken import thing\nfrom .a import loop\n"
                "from external_package import Base\nfrom functools import partial\nfrom deprecate import deprecated\n"
                "class Child(Base): pass\nfactory = partial(deprecated, remove_in='2.0')\n",
                "a.py": "from .b import loop\n",
                "b.py": "from .a import loop\n",
                "broken.py": "\x00",
            },
        )
        monkeypatch.chdir(tmp_path)
        lines, _ = _run_static_cli(tmp_path, monkeypatch, capsys, "staticprobe")
        parse_error = (
            "ValueError('source code string cannot contain null bytes')"
            if sys.version_info < (3, 11)
            else "SyntaxError('source code string cannot contain null bytes')"
        )
        expected = [
            "pydeprecate gap: module not audited: staticprobe.broken: could not read its source: " + parse_error,
            "pydeprecate gap: not statically resolvable: staticprobe/__init__.py:7: unrecognized use of `deprecated`",
            "pydeprecate gap: not statically resolvable: staticprobe.Child: members inherited from `Base` "
            "(imported from `external_package`, whose source is not read) are not audited",
            "pydeprecate gap: not statically resolvable: staticprobe.loop: "
            "is re-exported in an import cycle; not followed",
            "pydeprecate gap: not statically resolvable: staticprobe.a.loop: "
            "is re-exported in an import cycle; not followed",
            "pydeprecate gap: not statically resolvable: staticprobe.b.loop: "
            "is re-exported in an import cycle; not followed",
        ]
        assert lines == [line.replace("/", os.sep) for line in expected]

    def test_imported_object_attribution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An imported object of unknown kind cannot be assigned a wrapper row silently.

        Reuse the existing attribution fixture: the defining module builds an object with a call, and another
        module wraps it. The CLI must explain why it cannot choose between class and function attribution.
        """
        _write(
            tmp_path,
            {
                "__init__.py": "",
                "other.py": "def make():\n    return 1\n\nthing = make()\n",
                "api.py": "from deprecate import deprecated\nfrom .other import thing\n\n"
                "old = deprecated(deprecated_in='1.0', remove_in='2.0')(thing)\n",
            },
        )
        monkeypatch.chdir(tmp_path)
        lines, _ = _run_static_cli(tmp_path, monkeypatch, capsys, "staticprobe")
        assert lines == [
            "pydeprecate gap: not statically resolvable: staticprobe.api.old: wraps an object imported from "
            "`staticprobe.other` that the source does not show to be a class or a function, "
            "so its row cannot be attributed"
        ]

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param(("--no-recursive",), id="no-recursive"),
            pytest.param(("--exclude", "staticprobe.core"), id="excluded-reexport"),
        ],
    )
    def test_import_only_structural_gaps(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        options: tuple[str, ...],
    ) -> None:
        """Structural gaps in an imported but unwalked module are flushed after the walked module's gaps.

        Reuse the existing partial-factory re-export fixture under no-recursive and exclude. A second unsupported
        use in the package root distinguishes the normal emission from the deferred unwalked-module emission.
        """
        _write(
            tmp_path,
            {
                "__init__.py": "from .core import old\nfrom functools import partial\n"
                "from deprecate import deprecated\n"
                "factory = partial(deprecated, remove_in='2.0')\n",
                "core.py": "from functools import partial\nfrom deprecate import deprecated\n\n"
                "old = partial(deprecated, deprecated_in='1.0', remove_in='2.0')(print)\n",
            },
        )
        monkeypatch.chdir(tmp_path)
        lines, _ = _run_static_cli(tmp_path, monkeypatch, capsys, "staticprobe", *options)
        expected = [
            "pydeprecate gap: not statically resolvable: staticprobe/__init__.py:4: unrecognized use of `deprecated`",
            "pydeprecate gap: not statically resolvable: staticprobe/core.py:4: unrecognized use of `deprecated`",
        ]
        assert lines == [line.replace("/", os.sep) for line in expected]

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param((), id="walked-extension"),
            pytest.param(("--no-recursive",), id="import-only-extension"),
            pytest.param(("--exclude", "staticprobe.compiled"), id="excluded-extension"),
        ],
    )
    def test_missing_python_source(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        options: tuple[str, ...],
    ) -> None:
        """An extension with no Python source reports one gap whether walked or reached only through an import.

        The existing discovery fixtures cover extensions and imports into unwalked modules. Combine those shapes
        to pin the missing-source message and deduplication when both traversal and an import encounter it.
        """
        pkg = _write(tmp_path, {"__init__.py": "from .compiled import thing\n"})
        (pkg / f"compiled{EXTENSION_SUFFIXES[0]}").write_bytes(b"")
        monkeypatch.chdir(tmp_path)
        lines, _ = _run_static_cli(tmp_path, monkeypatch, capsys, "staticprobe", *options)
        assert lines == ["pydeprecate gap: module not audited: staticprobe.compiled: no Python source to read"]


class TestCollectionParity:
    """Static and import scans of the same module agree finding by finding, except where a gap says why."""

    @pytest.mark.parametrize(
        ("module", "exempt"),
        [
            pytest.param("tests.collections.policy", set(), id="policy"),
            pytest.param(
                "tests.collections.static_forms",
                {"ambiguous_removal", "formatted_removal", "called_splat", "partial_built"},
                id="static-forms",
            ),
        ],
    )
    def test_expiry_findings_match(self, module: str, exempt: set[str]) -> None:
        """Every ``expired`` finding of an import scan has a byte-equal static twin unless a gap explains its absence.

        A static read that worded a finding differently, or named another symbol, would split a baseline between the
        two modes; the exempt wrappers are the ones the collection spells with settings the source does not settle.

        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = {f.id: f.message for f in _expiry_findings(find_deprecation_wrappers(module, False), "99.0")}
        static = {f.id: f.message for f in _expiry_findings(_resolved(_read_module(module)[0], ("remove_in",)), "99.0")}
        assert static == {fid: msg for fid, msg in imported.items() if fid.rsplit(":", 1)[1] not in exempt}

    @pytest.mark.parametrize("module", ["tests.collections.policy", "tests.collections.static_forms"])
    def test_policy_findings_match(self, module: str) -> None:
        """Both policy rules produce the same findings, in the same order, from source as from the imported module.

        The policy collection spells every wrapper with literal settings, and the static-forms collection adds the
        shapes static mode has to recognize: positional settings, module aliases, members, proxies, configured and
        aliased decorators, dict splats and ``with`` blocks.

        """
        spec = _build_policy_spec("0.3", True)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [(f.id, f.message) for f in _policy_findings(find_deprecation_wrappers(module, False), spec)]
        assert [(f.id, f.message) for f in _static_policy_findings(_read_module(module)[0], spec)] == imported

    def test_rows_match_import_scan(self) -> None:
        """The static read names and orders the static-forms wrappers as the import scan does, ``api_type`` included.

        The one wrapper built through ``partial(deprecated, ...)`` has no row; its factory use is reported as a gap.

        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = find_deprecation_wrappers("tests.collections.static_forms", recursive=False)
        static = _read_module("tests.collections.static_forms")[0]
        expected = [(i.function, i.api_type) for i in imported if i.function != "partial_built"]
        assert [(info.function, info.api_type) for info in static] == expected

    def test_source_locations_match_import_scan(self) -> None:
        """Each static row names the file and first line the import scan records for the same wrapper.

        ``expiry --static --report-sarif`` uploads results GitHub code scanning only shows with a location, and a
        report's ``location`` is what a reviewer clicks; a static read that dropped or shifted it would leave a static
        CI gate with alerts nobody can place. A wrapper the source cannot place gives ``None`` in both modes.

        """
        module = "tests.collections.static_forms"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = find_deprecation_wrappers(module, recursive=False)
        static = _read_module(module)[0]
        expected = [(i.function, i.source_file, i.source_line) for i in imported if i.function != "partial_built"]
        assert [(info.function, info.source_file, info.source_line) for info in static] == expected

    def test_every_missing_finding_has_its_gap(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Each import-scan finding the static read lacks is named by a gap, and no other finding is missing.

        Dropping the exempt wrappers from a comparison proves nothing on its own: a wrapper that vanished silently would
        pass it too. Here every absent finding must map to the gap that explains it — by subject for an unsettled
        setting, by file and line for a factory use static mode does not follow.

        """
        module = "tests.collections.static_forms"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = {f.symbol for f in _expiry_findings(find_deprecation_wrappers(module, False), "99.0")}
        wrappers, gaps = _read_module(module)
        _report_unresolved(wrappers, {"expired": ("remove_in",)})
        static = {f.symbol for f in _expiry_findings(_resolved(wrappers, ("remove_in",)), "99.0")}
        err = capsys.readouterr().err
        partial_line = _line_of(module, "= partial(deprecated")
        expected = {
            "ambiguous_removal": f"`{module}.ambiguous_removal` not checked",
            "formatted_removal": f"`{module}.formatted_removal` not checked",
            "called_splat": f"`{module}.called_splat` not checked",
            "partial_built": f"static_forms.py:{partial_line}: unrecognized use of `deprecated`",
        }
        explained = {
            symbol: expected.get(symbol, "") in err or any(expected.get(symbol, "") in item.detail for item in gaps)
            for symbol in imported - static
        }
        assert explained == dict.fromkeys(expected, True)

    def test_unsettled_forms_are_gaps(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Each form the source does not settle prints a gap naming its file, line and reason.

        A gap is what keeps a static audit honest: the wrapper is left out of the rule that needs the unsettled value,
        and the line says so instead of the wrapper silently passing.

        """
        wrappers, gaps = _read_module("tests.collections.static_forms")
        _report_unresolved(wrappers, {"expired": ("remove_in",), "message-required": ("target",)})
        err = capsys.readouterr().err
        assert "`remove_in` is `REMOVAL`, not a literal" in err
        assert "`remove_in` is `f'{_MAJOR}.0'`, not a literal" in err
        assert "arguments come from `**dict(deprecated_in='1.0', remove_in='2.0')`" in err
        assert "`target` is `_REPLACEMENTS['double']`, not a literal or a name" in err
        assert "static_forms.py" in err
        assert any("unrecognized use of `deprecated`" in item.detail for item in gaps)


class TestTargetSemantics:
    """``message-required`` reaches the same verdict from source as from the imported wrapper."""

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(
                "REPL = None\n\n@deprecated(target=REPL, deprecated_in='1.0', remove_in='2.0')\n"
                "def old(x):\n    return x\n",
                id="name-bound-to-none",
            ),
            pytest.param(
                "def new(x):\n    return x\n\n@deprecated(target=new, deprecated_in='1.0', remove_in='2.0')\n"
                "def old(x):\n    return x\n",
                id="function-target",
            ),
            pytest.param(
                "@deprecated(target=lambda x: x, deprecated_in='1.0', remove_in='2.0')\ndef old(x):\n    return x\n",
                id="lambda-target",
            ),
            pytest.param(
                "@deprecated(deprecated_in='1.0', remove_in='2.0', args_mapping={'a': 'b'})\ndef old(a=0, b=0):\n"
                "    return b\n",
                id="auto-with-mapping",
            ),
            pytest.param(
                "@deprecated(TargetMode.NOTIFY, '1.0', '2.0', message_template='Use `new` instead.')\ndef old(x):\n"
                "    return x\n",
                id="notify-with-template",
            ),
            pytest.param(
                "@deprecated(True, deprecated_in='1.0', remove_in='2.0', message_template='Use `New`.')\nclass Old:\n"
                "    pass\n",
                id="legacy-true-on-class",
            ),
            pytest.param(
                "class New:\n    pass\n\n@deprecated(target=New, deprecated_in='1.0', remove_in='2.0')\nclass Old:\n"
                "    pass\n",
                id="class-target-on-class",
            ),
            pytest.param(
                "def new(x):\n    return x\n\n@deprecated(target=new, deprecated_in='1.0', remove_in='2.0')\n"
                "class Old:\n    pass\n",
                id="function-target-on-class-ignored",
            ),
            pytest.param(
                "class Old:\n    colour = 'red'\n    color = 'red'\n\nLegacy = deprecated_class(deprecated_in='1.0',"
                " remove_in='2.0', attrs_mapping={'color': 'colour'})(Old)\n",
                id="class-attrs-mapping",
            ),
            pytest.param(
                "def source(x):\n    return x\n\n"
                "old = deprecated_callable(deprecated_in='1.0', remove_in='2.0')(source)\n",
                id="strict-callable-default-notify",
            ),
        ],
    )
    def test_guidance_matches_import_scan(self, probe_package: Callable[..., Path], body: str) -> None:
        """The static read and the import scan agree on whether each wrapper names a replacement.

        Each case is a different path through the factories' target normalisation: legacy sentinels, the front door's
        inferred mode, a class route that ignores a function target, a proxy whose mapping resolves the mode.

        """
        header = "from deprecate import TargetMode, deprecated, deprecated_callable, deprecated_class\n\n"
        pkg = probe_package({"__init__.py": header + body})
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [f.id for f in _policy_findings(find_deprecation_wrappers(_PKG), _GUIDANCE_ONLY)]
        static = [f.id for f in _static_policy_findings(_read_package(pkg)[0], _GUIDANCE_ONLY)]
        assert static == imported

    @pytest.mark.parametrize(
        "files",
        [
            pytest.param({"consts.py": "REPL = None\n", "m.py": _IMPORTED_TARGET_USE}, id="constant-none"),
            pytest.param(
                {
                    "consts.py": "from deprecate import TargetMode\n\nREPL = TargetMode.NOTIFY\n",
                    "m.py": _IMPORTED_TARGET_USE,
                },
                id="target-mode-member",
            ),
            pytest.param(
                {"consts.py": "def REPL(x):\n    return x\n", "m.py": _IMPORTED_TARGET_USE}, id="function-replacement"
            ),
            pytest.param(
                {"consts.py": "def new(x):\n    return x\n\nREPL = new\n", "m.py": _IMPORTED_TARGET_USE},
                id="alias-of-a-function",
            ),
            pytest.param(
                {
                    "base.py": "REPL = None\n",
                    "consts.py": "from .base import REPL\n",
                    "m.py": _IMPORTED_TARGET_USE,
                },
                id="constant-re-exported-through-a-module",
            ),
            pytest.param(
                {
                    "consts.py": "REPL = None\n",
                    "m.py": "from deprecate import deprecated\nfrom .consts import REPL\n\nclass Old:\n"
                    "    @deprecated(target=REPL, deprecated_in='1.0', remove_in='2.0')\n    def run(self, x):\n"
                    "        return x\n",
                },
                id="constant-on-a-class-member",
            ),
        ],
    )
    def test_imported_target_matches_import_scan(
        self, probe_package: Callable[..., Path], files: dict[str, str]
    ) -> None:
        """A ``target`` imported from another module of the package is judged by what that module binds it to.

        A project keeps its sentinel values in a constants module and passes one as ``target=``: ``None`` or
        ``TargetMode.NOTIFY`` names no replacement, so ``message-required`` must report the wrapper as the import scan
        does, while an imported function or an alias of one is still a replacement and passes. Reading every imported
        name as a replacement let the first two pass unseen.

        """
        pkg = probe_package({"__init__.py": "", **files})
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [f.id for f in _policy_findings(find_deprecation_wrappers(_PKG), _GUIDANCE_ONLY)]
        assert [f.id for f in _static_policy_findings(_read_package(pkg)[0], _GUIDANCE_ONLY)] == imported

    def test_unsettled_target_skips_only_guidance(self, tmp_path: Path) -> None:
        """A target the source does not settle leaves the wrapper out of ``message-required`` but not ``min-grace``.

        One unsettled setting must not hide a violation another rule can prove: the grace window here is one minor,
        which ``min-grace`` still reports.

        """
        source = (
            "from deprecate import deprecated\n\nTABLE = {}\n\n"
            "@deprecated(target=TABLE['x'], deprecated_in='1.0', remove_in='1.1')\ndef old(x):\n    return x\n"
        )
        wrappers = _read_package(_write(tmp_path, {"__init__.py": source}))[0]
        findings = _static_policy_findings(wrappers, _build_policy_spec("0.3", True))
        assert [f.rule.value for f in findings] == ["min-grace"]

    def test_instance_replacement_matches_import_scan(self, probe_package: Callable[..., Path]) -> None:
        """A data replacement given to ``deprecated_instance`` is judged by ``message-required`` as at runtime.

        A non-callable replacement needs an ``attrs_mapping`` or a custom message to count as guidance, so static mode
        must not treat it as a forwarding callable.

        """
        body = "NEW = {'a': 1}\nold = deprecated_instance({'a': 1}, target=NEW, deprecated_in='1.0', remove_in='2.0')\n"
        pkg = probe_package({"__init__.py": "from deprecate import deprecated_instance\n\n" + body})
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [f.id for f in _policy_findings(find_deprecation_wrappers(_PKG), _GUIDANCE_ONLY)]
        assert [f.id for f in _static_policy_findings(_read_package(pkg)[0], _GUIDANCE_ONLY)] == imported

    @pytest.mark.parametrize(
        ("target", "extra"),
        [
            pytest.param("[1, 2]", "", id="list-display"),
            pytest.param("Plain()", "", id="same-file-class-instance"),
            pytest.param("Plain()", ", message_template='use the new object'", id="template-guides"),
        ],
    )
    def test_instance_data_target_needs_a_message(self, tmp_path: Path, target: str, extra: str) -> None:
        """A data replacement counts as guidance only with a message, never as a forwarding callable.

        A team serves a new configuration object under the old name. The warning cannot name a plain data object, so
        only a hand-written template tells callers where to go, and the other wrappers are flagged.

        """
        source = (
            "from deprecate import deprecated_instance\n\nclass Plain:\n    pass\n\n"
            f"old = deprecated_instance(Plain(), target={target}, deprecated_in='1.0', remove_in='2.0'{extra})\n"
        )
        findings = _static_policy_findings(_read_package(_write(tmp_path, {"__init__.py": source}))[0], _GUIDANCE_ONLY)
        assert [f.rule.value for f in findings] == ([] if extra else ["message-required"])

    def test_instance_target_of_callable_class_stays_a_gap(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An instance of a class that defines ``__call__`` may be a forwarding callable, so it is reported, not judged.

        The replacement object is built from a class the same file defines with ``__call__``: calling it would forward,
        which a data reading would misjudge as a missing message.

        """
        source = (
            "from deprecate import deprecated_instance\n\nclass Handler:\n    def __call__(self):\n        return 1\n\n"
            "old = deprecated_instance(Handler(), target=Handler(), deprecated_in='1.0', remove_in='2.0')\n"
        )
        findings = _static_policy_findings(_read_package(_write(tmp_path, {"__init__.py": source}))[0], _GUIDANCE_ONLY)
        assert findings == []
        assert "`target` is `Handler()`, not a literal or a name" in capsys.readouterr().err

    def test_dict_target_of_a_callable_wrapper_stays_a_gap(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A dict ``target`` on a function wrapper is still reported: only a served object may take a data target.

        Reading the dict as data is specific to ``deprecated_instance``; on ``@deprecated`` the runtime rejects it, so
        the source cannot be judged.

        """
        source = (
            "from deprecate import deprecated\n\n"
            "@deprecated(target={'a': 1}, deprecated_in='1.0', remove_in='2.0')\ndef old(x):\n    return x\n"
        )
        findings = _static_policy_findings(_read_package(_write(tmp_path, {"__init__.py": source}))[0], _GUIDANCE_ONLY)
        assert findings == []
        assert "not a literal or a name" in capsys.readouterr().err


class TestBindingIdentity:
    """Rows follow the import scan's one-row-per-public-binding rule within the scanned tree."""

    @pytest.mark.parametrize(
        ("source", "sibling", "symbol", "detail"),
        [
            pytest.param(
                "from . import sibling\nclass Api:\n    old = sibling.instance.old\n",
                f"{_DEP}class _Service:\n    @{_EXPIRED}\n    def old(self): pass\ninstance = _Service()\n",
                "Api.old",
                "`sibling.instance.old` is not resolved, so member `old` is not audited",
                id="bound-method",
            ),
            pytest.param(
                f"{_DEP}@{_EXPIRED}\ndef old(): pass\nfrom .sibling import *\n",
                "if False:\n    old = None\n",
                "old",
                "`old` may be rebound by this `from .sibling import *` statement",
                id="conditional-star-export",
            ),
            pytest.param(
                f"{_DEP}@{_EXPIRED}\ndef old(): pass\n[(old := item) for item in ()]\n",
                "",
                "old",
                "`old` may be rebound by this comprehension",
                id="empty-comprehension",
            ),
        ],
    )
    def test_gap_explains_missing_expiry(
        self, probe_package: Callable[..., Path], source: str, sibling: str, symbol: str, detail: str
    ) -> None:
        """Explain each expired public binding the source cannot settle.

        A facade can publish a bound method or keep its original wrapper when a star import or a comprehension
        leaves the name untouched. A strict audit needs a gap whenever the expired binding goes unreported.
        """
        pkg = probe_package({"__init__.py": source, "sibling.py": sibling})
        assert _expiry_ids(find_deprecation_wrappers(_PKG)) == [f"expired:{_PKG}:{symbol}"]
        rows, gaps = _read_package(pkg)
        assert rows == []
        (gap,) = gaps
        assert gap.kind is _GapKind.STATIC_UNRESOLVED
        assert detail in gap.detail

    @pytest.mark.parametrize(
        ("source", "sibling"),
        [
            pytest.param(
                "from . import sibling\nclass Api:\n    old = sibling.instance.old\n",
                "class _Service:\n    def old(self): pass\ninstance = _Service()\n",
                id="plain-bound-method",
            ),
            pytest.param(
                "from . import sibling\nclass Api:\n    tools = sibling\n    old = tools._old\n",
                "def _old(): pass\n",
                id="plain-class-alias",
            ),
            pytest.param("old = None\nfrom .sibling import *\n", "if False:\n    old = 1\n", id="plain-star-import"),
            pytest.param("old = None\n[(old := item) for item in ()]\n", "", id="plain-comprehension"),
            pytest.param(
                f"{_DEP}@{_EXPIRED}\ndef old(): pass\nfrom .sibling import *\n",
                "if False:\n    old = 1\nold = None\n",
                id="definite-star-export",
            ),
            pytest.param(
                f"{_DEP}@{_EXPIRED}\ndef old(): pass\n[(old := item) for item in (None,)]\n",
                "",
                id="nonempty-comprehension",
            ),
        ],
    )
    def test_plain_bindings_stay_silent(self, probe_package: Callable[..., Path], source: str, sibling: str) -> None:
        """Keep ordinary aliases and definite replacements out of strict audit diagnostics.

        A facade shares undecorated helpers or replaces its last deprecated export with a plain value.
        Neither case leaves a wrapper to audit.
        """
        pkg = probe_package({"__init__.py": source, "sibling.py": sibling})
        assert find_deprecation_wrappers(_PKG) == []
        assert _read_package(pkg) == ([], [])

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            pytest.param(
                "def _impl(x):\n    return x\n\n_old = deprecated(deprecated_in='1.0', remove_in='2.0')(_impl)\n"
                "public = _old\n",
                ["public"],
                id="private-wrapper-public-alias",
            ),
            pytest.param(
                "@deprecated(deprecated_in='1.0', remove_in='2.0')\ndef zeta(x):\n    return x\n\nalpha = zeta\n"
                "omega = zeta\n",
                ["zeta"],
                id="binding-named-like-the-wrapper-wins",
            ),
            pytest.param(
                "def _impl(x):\n    return x\n\n_old = deprecated(deprecated_in='1.0', remove_in='2.0')(_impl)\n"
                "z_old = _old\na_old = _old\n",
                ["a_old"],
                id="no-binding-named-like-the-wrapper-takes-the-alphabetically-first",
            ),
            pytest.param(
                "def zeta(x):\n    return x\n\nzeta = deprecated(deprecated_in='1.0', remove_in='2.0')(zeta)\n"
                "alpha = zeta\n",
                ["zeta"],
                id="expression-wrapper-canonical-binding",
            ),
            pytest.param(
                "def zeta(x):\n    return x\n\nsource = zeta\nzeta = deprecated(deprecated_in='1.0', "
                "remove_in='2.0')(source)\nalpha = zeta\n",
                ["zeta"],
                id="expression-wrapper-aliased-source",
            ),
            pytest.param(
                "class API:\n    def zeta(self):\n        return 1\n\n"
                "    zeta = deprecated(deprecated_in='1.0', remove_in='2.0')(zeta)\n    alpha = zeta\n",
                ["API.alpha", "API.zeta"],
                id="expression-wrapper-class-members",
            ),
            pytest.param(
                "class Base:\n    @deprecated(deprecated_in='1.0', remove_in='2.0')\n    def old(self):\n"
                "        return 1\n\nclass Sub(Base):\n    pass\n",
                ["Base.old", "Sub.old"],
                id="inherited-member",
            ),
            pytest.param(
                "class Base:\n    @deprecated(deprecated_in='1.0', remove_in='2.0')\n    def old(self):\n"
                "        return 1\n\nclass Sub(Base):\n    def old(self):\n        return 2\n",
                ["Base.old"],
                id="overridden-member",
            ),
            pytest.param(
                "class Long:\n    @deprecated(deprecated_in='1.0', remove_in='2.0')\n    def old(self):\n"
                "        return 1\n\nShort = Long\n",
                ["Long.old", "Short.old"],
                id="class-alias-repeats-members",
            ),
            pytest.param(
                "class Holder:\n    @deprecated(deprecated_in='1.0', remove_in='2.0')\n    @property\n"
                "    def size(self):\n        return 1\n\n    @size.setter\n    def size(self, value):\n        pass\n",
                ["Holder.size"],
                id="setter-keeps-deprecated-getter",
            ),
            pytest.param(
                "from typing import cast\n\ndef impl(x):\n    return x\n\nold = deprecated(deprecated_in='1.0',"
                " remove_in='2.0')(impl)\naaa = cast(object, old)\n",
                ["aaa"],
                id="cast-alias",
            ),
        ],
    )
    def test_rows_follow_binding_rules(self, probe_package: Callable[..., Path], source: str, expected: list) -> None:
        """Static rows carry the same names the import scan reports for aliases, subclasses and accessors.

        A finding id carries the binding name; a mode switch that renamed rows would orphan every baseline entry.

        """
        pkg = probe_package({"__init__.py": "from deprecate import deprecated\n\n" + source})
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [info.function for info in find_deprecation_wrappers(_PKG)]
        assert [info.function for info in _read_package(pkg)[0]] == imported == expected

    def test_reexports_attributed_like_import_scan(self, probe_package: Callable[..., Path]) -> None:
        """A re-exported function stays with its defining module; a re-exported proxy goes to the first module walked.

        ``functools.wraps`` gives a function wrapper the module it was defined in, so the package root skips it; a
        proxy has no such module, so the root, walked first, claims it.

        """
        pkg = probe_package(
            {
                "__init__.py": "from .core import Old, old_fn\n",
                "core.py": "from deprecate import deprecated, deprecated_class\n\n"
                "@deprecated(deprecated_in='1.0', remove_in='2.0')\ndef old_fn(x):\n    return x\n\n"
                "@deprecated_class(deprecated_in='1.0', remove_in='2.0')\nclass Old:\n    pass\n",
            }
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = _rows(find_deprecation_wrappers(_PKG))
        assert _rows(_read_package(pkg)[0]) == imported == [f"{_PKG}:Old", f"{_PKG}.core:old_fn"]

    def test_reexports_reported_on_package_without_submodules(self, probe_package: Callable[..., Path]) -> None:
        """Without recursion the package root reports what it re-exports, as the import scan does.

        ``--no-recursive`` never visits ``core``, so the import scan turns attribution off and lists the function under
        the package; static mode follows the import into ``core``'s source for the same row.

        """
        pkg = probe_package(
            {
                "__init__.py": "from .core import old_fn\n",
                "core.py": "from deprecate import deprecated\n\n@deprecated(deprecated_in='1.0', remove_in='2.0')\n"
                "def old_fn(x):\n    return x\n",
            }
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = _rows(find_deprecation_wrappers(_PKG, recursive=False))
        assert _rows(_read_package(pkg, recursive=False)[0]) == imported == [f"{_PKG}:old_fn"]

    def test_deprecated_module_row(self, probe_package: Callable[..., Path]) -> None:
        """``deprecated_module`` called in a module's body reports the module itself, first.

        A module row has no symbol; its message-required verdict comes from a replacement module, a mapping or a
        custom message.

        """
        pkg = probe_package(
            {
                "__init__.py": "",
                "old.py": "from deprecate import deprecated_module\n\nX = 1\n\n"
                "deprecated_module(__name__, deprecated_in='1.0', remove_in='2.0', message_template='Use `new`.')\n",
            }
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [(i.module, i.function, i.api_type) for i in find_deprecation_wrappers(_PKG)]
        static = _read_package(pkg)[0]
        assert [(i.module, i.function, i.api_type) for i in static] == imported == [(f"{_PKG}.old", "", "module")]
        assert _static_policy_findings(static, _GUIDANCE_ONLY) == []

    @pytest.mark.parametrize(
        "target",
        [
            pytest.param("True", id="constant"),
            pytest.param("helper", id="function"),
            pytest.param("Helper", id="class"),
            pytest.param("json", id="imported-module"),
        ],
    )
    def test_module_target_guidance_matches_import_scan(self, probe_package: Callable[..., Path], target: str) -> None:
        """A module wrapper's ``message-required`` verdict from source matches the import scan for each target kind.

        A module, function or class passed as ``target`` is named in the warning ``deprecated_module`` renders, which
        import mode counts as guidance; a constant such as ``True`` has no name and gives none. Reading every
        non-``None`` target as a module let a module with no guidance pass the rule in static mode while import mode
        reported it.

        """
        pkg = probe_package(
            {
                "__init__.py": "",
                "old.py": "import json\nfrom deprecate import deprecated_module\n\ndef helper():\n    pass\n\n"
                f"class Helper:\n    pass\n\ndeprecated_module(__name__, target={target}, deprecated_in='1.0',"
                " remove_in='2.0')\n",
            }
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [(f.id, f.message) for f in _policy_findings(find_deprecation_wrappers(_PKG), _GUIDANCE_ONLY)]
        assert [(f.id, f.message) for f in _static_policy_findings(_read_package(pkg)[0], _GUIDANCE_ONLY)] == imported

    @pytest.mark.parametrize(
        "template",
        [
            pytest.param("Use `new`.", id="plain-text"),
            pytest.param("%(source_name)s moved to `new`.", id="placeholder-in-custom-text"),
            pytest.param("%(target_name)s", id="placeholder-that-renders-empty"),
            pytest.param(
                "The `%(source_name)s` module was deprecated since v%(deprecated_in)s."
                " It will be removed in v%(remove_in)s.",
                id="text-that-renders-to-the-built-in-notice",
            ),
        ],
    )
    def test_module_template_guidance_matches_import_scan(
        self, probe_package: Callable[..., Path], template: str
    ) -> None:
        """A module wrapper's ``message-required`` verdict reads the rendered template, as the import scan does.

        ``deprecated_module`` renders its ``message_template`` at decoration time and stores the result, so a
        template that renders empty (``%(target_name)s`` with no ``target``) or to exactly the built-in notice gives
        callers no guidance, however different the raw text looks. Judging the raw text let such a module pass the
        rule in static mode while import mode reported it.

        """
        pkg = probe_package(
            {
                "__init__.py": "",
                "old.py": "from deprecate import deprecated_module\n\n"
                f"deprecated_module(__name__, deprecated_in='1.0', remove_in='2.0', message_template={template!r})\n",
            }
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [(f.id, f.message) for f in _policy_findings(find_deprecation_wrappers(_PKG), _GUIDANCE_ONLY)]
        assert [(f.id, f.message) for f in _static_policy_findings(_read_package(pkg)[0], _GUIDANCE_ONLY)] == imported

    def test_module_template_using_an_unsettled_version_is_a_gap(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A module template that renders a version the source does not settle is reported, not judged on its raw text.

        The rendered notice depends on the version: ``TABLE['x']`` may hold anything, so whether the stored text
        equals the built-in notice is unknown and the module's guidance is left unjudged, with a gap naming why.

        """
        source = (
            "from deprecate import deprecated_module\n\nTABLE = {}\n\n"
            "deprecated_module(__name__, deprecated_in='1.0', remove_in=TABLE['x'], message_template='%(remove_in)s')\n"
        )
        wrappers = _read_package(_write(tmp_path, {"__init__.py": source}))[0]
        _static_policy_findings(wrappers, _GUIDANCE_ONLY)
        assert "`message_template` renders `remove_in`" in capsys.readouterr().err


class TestResolvedSettings:
    """Each check sees exactly the wrappers whose settings it reads were settled from source."""

    @pytest.mark.parametrize(
        ("grace", "message_required", "expected"),
        [
            pytest.param("0.3", True, ("deprecated_in", "remove_in", *_GUIDANCE_KEYWORDS), id="both"),
            pytest.param(None, True, _GUIDANCE_KEYWORDS, id="guidance-only"),
            pytest.param("0.3", False, ("deprecated_in", "remove_in"), id="grace-only"),
            pytest.param(None, False, (), id="disabled"),
        ],
    )
    def test_only_enabled_rules_report_unsettled_settings(
        self, tmp_path: Path, grace: Optional[str], message_required: bool, expected: tuple[str, ...]
    ) -> None:
        """Only the settings an enabled rule reads can make a wrapper a gap for ``policy``.

        A version held in a variable must not be reported when ``min-grace`` is switched off.

        """
        source = (
            "from deprecate import deprecated\n\n"
            "@deprecated(deprecated_in=VERSION, remove_in=VERSION, target=TARGET['x'], args_mapping=MAPPING, "
            "attrs_mapping=MAPPING, message_template=MESSAGE)\ndef old(): pass\n"
        )
        wrappers = _read_package(_write(tmp_path, {"__init__.py": source}))[0]
        with _record_run() as record:
            _static_policy_findings(wrappers, _build_policy_spec(grace, message_required))
        assert [gap.detail.split("`")[1] for gap in record.gaps] == list(expected)

    @pytest.mark.parametrize(
        ("body", "reason"),
        [
            pytest.param(
                "ARGS = ('1.0', '2.0')\n\n@deprecated(None, *ARGS)", "arguments come from `*ARGS`", id="star-args"
            ),
            pytest.param(
                "V = '2.0'\nV = '3.0'\n\n@deprecated(deprecated_in='1.0', remove_in=V)",
                "`remove_in` is `V`, not a literal",
                id="rebound-version",
            ),
            pytest.param(
                "R = None\nR = print\n\n@deprecated(target=R, deprecated_in='1.0', remove_in='2.0')",
                "`target` is `R`, which is bound more than once",
                id="rebound-target",
            ),
            pytest.param(
                "R = dict(a=1)\n\n@deprecated(target=R, deprecated_in='1.0', remove_in='2.0')",
                "`target` is `R`, which is not bound to a literal or a definition",
                id="target-bound-to-call",
            ),
            pytest.param(
                "M = dict(a='b')\n\n@deprecated(deprecated_in='1.0', remove_in='2.0', args_mapping=M)",
                "`args_mapping` is `M`, not a literal",
                id="mapping-from-call",
            ),
        ],
    )
    def test_unsettled_setting_reason(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], body: str, reason: str
    ) -> None:
        """Each way a setting escapes the source is named in the gap, so the author knows what to spell literally.

        The gap is the whole remedy for a static audit: the line, the setting and why it could not be read.

        """
        source = f"from deprecate import deprecated\n\n{body}\ndef old(a=0):\n    return a\n"
        wrappers = _read_package(_write(tmp_path, {"__init__.py": source}))[0]
        _report_unresolved(
            wrappers, {"min-grace": ("deprecated_in", "remove_in"), "message-required": _GUIDANCE_KEYWORDS}
        )
        assert reason in capsys.readouterr().err


class TestShapeParity:
    """Less common shapes yield the rows and policy findings of the import scan."""

    @pytest.mark.parametrize(
        ("source", "definition"),
        [
            pytest.param("def original(): pass\nalias = original\n", "def original", id="function-alias"),
            pytest.param("def original(): pass\nfirst = original\nalias = first\n", "def original", id="alias-chain"),
            pytest.param("original = lambda: None\nalias = original\n", "original = lambda", id="named-lambda"),
        ],
    )
    def test_call_form_alias_source_location_matches_import(
        self, probe_package: Callable[..., Path], source: str, definition: str
    ) -> None:
        """A wrapper around an alias points to the original callable in both scans.

        An audit baseline should retain its source location when a callable is wrapped through an intermediate name.

        """
        pkg = probe_package({"__init__.py": f"{_DEP}{source}old = {_EXPIRED}(alias)\n"})
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [(i.function, i.source_file, i.source_line) for i in find_deprecation_wrappers(_PKG)]
        static = [(i.function, i.source_file, i.source_line) for i in _read_package(pkg)[0]]
        line = next(i for i, text in enumerate((pkg / "__init__.py").read_text().splitlines(), 1) if definition in text)
        assert len(imported) == 1
        assert imported[0][2] == line
        assert static == imported

    def test_source_locations_match_per_shape(self, probe_package: Callable[..., Path]) -> None:
        """Every wrapper shape gets the file and first line the import scan records, or no location in both modes.

        A package mixing a deprecated module, decorated and call-form functions, a lambda, decorated and call-form
        classes, a ``deprecated_instance`` and deprecated property and classmethod members is read both ways. A
        report or SARIF result from ``--static`` must point at the line an import run points at, so a baseline or a
        code-scanning alert does not move when a CI job switches modes.

        """
        pkg = probe_package(
            {
                "__init__.py": """
                from deprecate import deprecated, deprecated_class, deprecated_instance, deprecated_module

                deprecated_module(__name__, deprecated_in="1.0", remove_in="2.0")

                def new_fn(x):
                    return x

                @deprecated(target=new_fn, deprecated_in="1.0", remove_in="2.0")
                def decorated(x):
                    pass

                def plain(x):
                    return x

                called = deprecated(target=new_fn, deprecated_in="1.0", remove_in="2.0")(plain)
                lam = deprecated(target=None, deprecated_in="1.0", remove_in="2.0")(lambda x: x)

                class NewThing:
                    pass

                @deprecated_class(target=NewThing, deprecated_in="1.0", remove_in="2.0")
                class OldThing:
                    pass

                OldAlias = deprecated_class(target=NewThing, deprecated_in="1.0", remove_in="2.0")(NewThing)
                CONFIG = deprecated_instance({"a": 1}, deprecated_in="1.0", remove_in="2.0")

                class Holder:
                    @property
                    @deprecated(target=None, deprecated_in="1.0", remove_in="2.0")
                    def prop(self):
                        return 1

                    @classmethod
                    @deprecated(target=None, deprecated_in="1.0", remove_in="2.0")
                    def cm(cls):
                        return 1
            """
            }
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [(i.function, i.source_file, i.source_line) for i in find_deprecation_wrappers(_PKG)]
        static = [(i.function, i.source_file, i.source_line) for i in _read_package(pkg)[0]]
        assert static == imported

    @pytest.mark.parametrize(
        "files",
        [
            pytest.param(
                {
                    "__init__.py": "",
                    "sub/__init__.py": "",
                    "sub/mod.py": "from deprecate import deprecated\n\n@deprecated(deprecated_in='1.0')\n"
                    "def old(x):\n    return x\n",
                },
                id="subpackage",
            ),
            pytest.param(
                {
                    "__init__.py": "from .core import *\n",
                    "core.py": "from deprecate import deprecated_class\n\n"
                    "@deprecated_class(deprecated_in='1.0', remove_in='2.0')\nclass Old:\n    pass\n",
                },
                id="star-reexport-of-proxy",
            ),
            pytest.param(
                {
                    "__init__.py": "",
                    "core.py": "def impl(x):\n    return x\n\nclass Impl:\n    pass\n",
                    "api.py": "from deprecate import deprecated\nfrom .core import Impl, impl\n\n"
                    "old = deprecated(deprecated_in='1.0', remove_in='2.0')(impl)\n"
                    "Old = deprecated(deprecated_in='1.0', remove_in='2.0')(Impl)\n",
                },
                id="wrapping-imported-function-and-class",
            ),
            pytest.param(
                {
                    "__init__.py": "from deprecate import deprecated, deprecated_class, deprecated_instance\n\n"
                    "class Holder:\n"
                    "    def impl(self):\n        return 1\n\n"
                    "    legacy = deprecated(deprecated_in='1.0', remove_in='2.0')(impl)\n\n"
                    "    @deprecated_class(deprecated_in='1.0', remove_in='2.0')\n    class Inner:\n        pass\n\n"
                    "class Plain:\n    pass\n\n"
                    "proxied = deprecated_instance(Plain, deprecated_in='1.0', remove_in='2.0')\n",
                },
                id="class-body-assign-nested-class-instance-of-class",
            ),
            pytest.param(
                {
                    "__init__.py": "import json\nfrom json import dumps\nfrom deprecate import deprecated\n\n"
                    "old_dumps = deprecated(deprecated_in='1.0', remove_in='2.0')(dumps)\n"
                    "with open(__file__) as handle:\n    first, second = 1, 2\n",
                },
                id="external-object-with-as-and-unpacking",
            ),
            pytest.param(
                {
                    "__init__.py": "from .shared import legacy\n",
                    "shared.py": "from deprecate import deprecated\n\n"
                    "legacy = deprecated(deprecated_in='1.0', remove_in='2.0')\n",
                    "api.py": "from . import legacy\n\n@legacy\ndef old(x):\n    return x\n",
                },
                id="configured-decorator-through-package-root",
            ),
        ],
    )
    def test_rows_and_findings_match(self, probe_package: Callable[..., Path], files: dict[str, str]) -> None:
        """Rows, their order and every policy finding agree with an import scan of the same package.

        These shapes exercise the attribution rules: a function wrapper takes the module of what it wraps, a proxy the
        first module that binds it, and a class body binds members by assignment as well as by definition.

        """
        pkg = probe_package(files)
        spec = _build_policy_spec("0.3", True)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = find_deprecation_wrappers(_PKG)
            imported_findings = [f.id for f in _policy_findings(imported, spec)]
        static = _read_package(pkg)[0]
        assert (_rows(static), [f.id for f in _static_policy_findings(static, spec)]) == (
            _rows(imported),
            imported_findings,
        )

    @pytest.mark.parametrize(
        "files",
        [
            pytest.param(
                {
                    "__init__.py": "from dataclasses import dataclass as record\n"
                    "from deprecate import deprecated_class\n\n"
                    "@deprecated_class(deprecated_in='1.0', remove_in='2.0')\n@record\nclass Old:\n    x: int = 0\n"
                },
                id="aliased-decorator",
            ),
            pytest.param(
                {
                    "__init__.py": "import dataclasses as dc\nfrom deprecate import deprecated_class\n\n"
                    "@deprecated_class(deprecated_in='1.0', remove_in='2.0')\n@dc.dataclass(frozen=True)\n"
                    "class Old:\n    x: int = 0\n"
                },
                id="aliased-module",
            ),
            pytest.param(
                {
                    "__init__.py": "from deprecate import deprecated_class\n\ndef dataclass(cls):\n    return cls\n\n"
                    "@deprecated_class(deprecated_in='1.0', remove_in='2.0')\n@dataclass\nclass Old:\n    x: int = 0\n"
                },
                id="local-function-named-dataclass",
            ),
            pytest.param(
                {
                    "__init__.py": "",
                    "core.py": "from dataclasses import dataclass as record\n\n@record\nclass Impl:\n    x: int = 0\n",
                    "api.py": "from deprecate import deprecated_class\nfrom .core import Impl\n\n"
                    "Old = deprecated_class(deprecated_in='1.0', remove_in='2.0')(Impl)\n",
                },
                id="dataclass-defined-in-another-module",
            ),
        ],
    )
    def test_dataclass_label_matches_import_scan(
        self, probe_package: Callable[..., Path], files: dict[str, str]
    ) -> None:
        """A proxied class is labelled ``dataclass`` exactly when the import scan's runtime check says it is one.

        The decorator name alone misleads both ways: an alias of ``dataclasses.dataclass`` builds a dataclass under
        another name, and a project's own function named ``dataclass`` builds none; the name is resolved through the
        imports of the module that defines the class, which may not be the module that wraps it.

        """
        pkg = probe_package(files)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [(i.function, i.api_type) for i in find_deprecation_wrappers(_PKG)]
        assert [(i.function, i.api_type) for i in _read_package(pkg)[0]] == imported


class TestNoSilentMiss:
    """Shapes the source alone cannot settle print a gap; shapes it can settle give the import scan's findings."""

    @pytest.mark.parametrize(
        ("files", "gap"),
        [
            pytest.param(
                {
                    "m.py": f"{_DEP}_dep = {_EXPIRED}\ntry:\n    @_dep\n    def old():\n        pass\n"
                    "except Exception:\n    pass\n"
                },
                "m.py:4: unrecognized use of `_dep`",
                id="configured-decorator-in-try",
            ),
            pytest.param(
                {"a.py": "from .broken import thing\n", "broken.py": "def (:\n"},
                f"{_PKG}.broken: could not read its source",
                id="unparsable-module-first-read-through-an-import",
            ),
            pytest.param(
                {"m.py": f"{_DEP}from extlib import Base\n\nclass Child(Base):\n    pass\n"},
                f"{_PKG}.m.Child: members inherited from `Base` (imported from `extlib`, whose source is not read)",
                id="base-class-outside-the-tree",
            ),
            pytest.param(
                {
                    "consts.py": "REPL = None\n",
                    "m.py": f"{_DEP}from .consts import *\n\n"
                    "@deprecated(target=REPL, deprecated_in='1.0', remove_in='2.0')\ndef old():\n    pass\n",
                },
                "`target` is `REPL`, which a star import may bind",
                id="target-from-a-star-import",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}from extlib import *\n\n"
                    "@deprecated(target=REPL, deprecated_in='1.0', remove_in='2.0')\ndef old():\n    pass\n",
                },
                "`target` is `REPL`, which a star import may bind",
                id="target-from-external-star-import",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}KW = {{'deprecated_in': '1.0', 'remove_in': '9.0'}}\nKW['remove_in'] = '2.0'\n\n"
                    "@deprecated(**KW)\ndef old():\n    pass\n"
                },
                "arguments come from `**KW`",
                id="splat-of-a-mutated-dict",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}KW = {{'deprecated_in': '1.0', 'remove_in': '9.0'}}\nALIAS = KW\n"
                    "ALIAS['remove_in'] = '2.0'\n\n@deprecated(**KW)\ndef old():\n    pass\n"
                },
                "arguments come from `**KW`",
                id="splat-of-a-dict-changed-through-an-alias",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}def _bump(settings):\n    settings['remove_in'] = '2.0'\n\n"
                    "KW = {'deprecated_in': '1.0', 'remove_in': '9.0'}\n_bump(KW)\n\n"
                    "@deprecated(**KW)\ndef old():\n    pass\n"
                },
                "arguments come from `**KW`",
                id="splat-of-a-dict-a-helper-call-changes",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}REMOVE = '9.0'\nglobals()['REMOVE'] = '2.0'\n\n"
                    "@deprecated(deprecated_in='1.0', remove_in=REMOVE)\ndef old():\n    pass\n"
                },
                "`remove_in` is `REMOVE`, not a literal",
                id="version-rebound-through-globals",
            ),
            pytest.param(
                {
                    "m.py": f"import sys\n{_DEP}REMOVE = '9.0'\nsetattr(sys.modules[__name__], 'REMOVE', '2.0')\n\n"
                    "@deprecated(deprecated_in='1.0', remove_in=REMOVE)\ndef old():\n    pass\n"
                },
                "`remove_in` is `REMOVE`, not a literal",
                id="version-rebound-through-setattr-on-the-module",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}REMOVE = '9.0'\nglobals().update(REMOVE='2.0')\n\n"
                    "@deprecated(deprecated_in='1.0', remove_in=REMOVE)\ndef old():\n    pass\n"
                },
                "unrecognized use of `deprecated`",
                id="version-in-a-module-that-updates-its-globals",
            ),
            pytest.param(
                {
                    "__init__.py": "from .core import *\n",
                    "core.py": f"{_DEP}__all__ = ['old'] + []\n\n@{_EXPIRED}\ndef old():\n    pass\n",
                },
                f"`from {_PKG}.core import *`: `{_PKG}.core` has an `__all__` that is not one literal list of names",
                id="star-import-of-a-computed-all",
            ),
            pytest.param(
                {
                    "__init__.py": "from .core import *\n",
                    "core.py": f"{_DEP}__all__ = []\n__all__.append('old')\n\n@{_EXPIRED}\ndef old():\n    pass\n",
                },
                f"`from {_PKG}.core import *`: `{_PKG}.core` has an `__all__` that is not one literal list of names",
                id="star-import-of-an-all-appended-to",
            ),
            pytest.param(
                {
                    "m.py": "try:\n    from deprecate import deprecated\nexcept ImportError:\n    deprecated = None\n\n"
                    f"@{_EXPIRED}\ndef old():\n    pass\n"
                },
                "m.py:6: unrecognized use of `deprecated`",
                id="factory-name-bound-twice",
            ),
            pytest.param(
                {"a.py": "from .b import old\n", "b.py": "from .a import old\n"},
                f"{_PKG}.a.old: is re-exported in an import cycle; not followed",
                id="wrapper-re-exported-in-an-import-cycle",
            ),
            pytest.param(
                {"a.py": "from .b import legacy\n\n@legacy\ndef old():\n    pass\n", "b.py": "from .a import legacy\n"},
                "a.py:3: `legacy` is re-exported in an import cycle; not followed",
                id="configured-decorator-re-exported-in-an-import-cycle",
            ),
            pytest.param(
                {"m.py": f"from extcompat import deprecated\n\n@{_EXPIRED}\ndef old():\n    pass\n"},
                "m.py:3: `deprecated` is called with `remove_in` but comes from a module static mode does not read",
                id="factory-re-exported-by-a-module-outside-the-tree",
            ),
            pytest.param(
                {"m.py": f"from extcompat import *\n\n@{_EXPIRED}\ndef old():\n    pass\n"},
                "m.py:3: `deprecated` is called with `remove_in` but comes from a module static mode does not read",
                id="factory-from-a-star-import-of-a-module-outside-the-tree",
            ),
            pytest.param(
                {"m.py": f"{_DEP}def command(f):\n    return f\n\n@command\n@{_EXPIRED}\ndef old():\n    pass\n"},
                "m.py:6: `@command` is applied over the deprecation wrapper and may replace it",
                id="unknown-decorator-stacked-over-a-function-wrapper",
            ),
            pytest.param(
                {
                    "m.py": "from deprecate import deprecated_class\n\ndef register(c):\n    return c\n\n"
                    "@register\n@deprecated_class(deprecated_in='1.0', remove_in='2.0')\nclass Old:\n    pass\n"
                },
                "m.py:7: `@register` is applied over the deprecation wrapper and may replace it",
                id="unknown-decorator-stacked-over-a-class-proxy",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}KW = {{'deprecated_in': '1.0', 'remove_in': '9.0'}}\n\nclass Holder:\n"
                    "    KW = {'deprecated_in': '1.0', 'remove_in': '2.0'}\n\n"
                    "    @deprecated(**KW)\n    def old(self):\n        pass\n"
                },
                "arguments come from `**KW`",
                id="splat-of-a-dict-the-class-body-shadows",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}M = {{'a': 'b'}}\n\nclass Holder:\n    M = None\n\n"
                    "    @deprecated(deprecated_in='1.0', remove_in='2.0', args_mapping=M)\n"
                    "    def old(self, a=0):\n        pass\n"
                },
                "`args_mapping` is `M`, not a literal",
                id="mapping-the-class-body-shadows",
            ),
            pytest.param(
                {
                    "m.py": f"import sys\n{_DEP}\n@{_EXPIRED}\ndef old():\n    pass\n\n"
                    "if sys.version_info >= (3,):\n    def old():\n        pass\n"
                },
                "m.py:8: `old` may be rebound by this `if` statement",
                id="wrapper-rebound-inside-if",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}\nclass API:\n    @{_EXPIRED}\n    def old(self):\n        pass\n\n"
                    "    if False:\n        def old(self):\n            pass\n"
                },
                "m.py:8: `old` may be rebound by this `if` statement",
                id="class-member-replaced-inside-if",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}\nclass API:\n    @{_EXPIRED}\n    def old(self):\n        pass\n\n"
                    "    try:\n        old = None\n    except NameError:\n        pass\n"
                },
                "m.py:8: `old` may be rebound by this `try` statement",
                id="class-member-replaced-inside-try",
            ),
            pytest.param(
                {
                    "m.py": "from deprecate import deprecated_module\n\n"
                    "deprecated_module(__name__, deprecated_in='1.0', remove_in='2.0', message_template='%(nope)s')\n"
                },
                "m.py:3: `message_template` cannot be rendered",
                id="module-template-the-factory-rejects",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}\nclass Holder:\n    deprecated = staticmethod(lambda **kw: lambda f: f)\n\n"
                    f"    @{_EXPIRED}\n    def old(self):\n        pass\n"
                },
                "m.py:6: `deprecated` is rebound in the class body",
                id="factory-name-the-class-body-rebinds",
            ),
            pytest.param(
                {
                    "m.py": "from deprecate import deprecated_instance\n\n"
                    "class Holder:\n    deprecated_instance = dict\n"
                    "    SETTINGS = deprecated_instance({}, deprecated_in='1.0', remove_in='2.0')\n"
                },
                "m.py:5: `deprecated_instance` is rebound in the class body",
                id="instance-factory-name-the-class-body-rebinds",
            ),
            pytest.param(
                {
                    "m.py": "from deprecate import deprecated_module\n\n"
                    "deprecated_module(__name__, target='json', deprecated_in='1.0', remove_in='2.0')\n"
                },
                "`target` is `'json'`, not a literal or a name",
                id="module-target-given-as-an-expression",
            ),
            pytest.param(
                {
                    "consts.py": "import os\n\nREPL = os.environ.get('REPL')\n",
                    "m.py": f"{_DEP}from .consts import REPL\n\n@deprecated(target=REPL, deprecated_in='1.0',"
                    " remove_in='2.0')\ndef old():\n    pass\n",
                },
                f"m.py:4: `target` is `REPL`, imported from `{_PKG}.consts`, which does not settle its value",
                id="imported-target-computed-at-runtime",
            ),
        ],
    )
    def test_unsettled_shape_is_a_gap(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str], gap: str
    ) -> None:
        """A wrapper the static read cannot place prints a gap naming why, instead of passing the audit unseen.

        Each case once gave neither a row nor a gap: a configured decorator inside ``try``, a broken file first parsed
        through another module's import, a base class from another distribution, a target or a splat whose value
        depends on runtime, a star import of a computed or in-place mutated ``__all__``, a factory name the module
        rebinds, a deprecated class member that an ``if`` or ``try`` in the class body may replace (the import scan
        reports it whenever that statement does not run), and a re-export chain longer than the reader follows.

        """
        wrappers, gaps = _read_package(_write(tmp_path, {"__init__.py": "", **files}))
        _report_unresolved(wrappers, {"expired": ("remove_in",), "message-required": _GUIDANCE_KEYWORDS})
        assert gap in capsys.readouterr().err or any(gap in item.detail for item in gaps)

    @pytest.mark.parametrize(
        "files",
        [
            pytest.param(
                {
                    "m.py": "from functools import partial\n\n"
                    "SETTINGS = dict(deprecated_in='1.0', remove_in='2.0')\nLATER = partial(print, remove_in='2.0')\n"
                },
                id="remove-in-passed-to-a-builtin-or-standard-library-callee",
            ),
            pytest.param(
                {"__init__.py": "from . import sub\n", "sub.py": f"{_DEP}@{_EXPIRED}\ndef old():\n    pass\n"},
                id="package-init-imports-its-own-submodule-relatively",
            ),
            pytest.param(
                {"__init__.py": f"from {_PKG} import sub\n", "sub.py": f"{_DEP}@{_EXPIRED}\ndef old():\n    pass\n"},
                id="package-init-imports-its-own-submodule-absolutely",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}UNSET = None\n\n"
                    "@deprecated(deprecated_in=None, remove_in=UNSET)\ndef old():\n    pass\n"
                },
                id="versions-given-as-none-inline-and-through-a-name",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}KW = {{'deprecated_in': '1.0', 'remove_in': '2.0'}}\nM = {{'a': 'b'}}\n"
                    "COPY = {**KW, 'remove_in': '3.0'}\nprint(**KW)\n\n"
                    "@deprecated(args_mapping=M, **KW)\ndef old(a=0):\n    pass\n"
                },
                id="dict-only-copied-or-given-to-a-factory",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}\nclass API:\n    @{_EXPIRED}\n    def old(self):\n        pass\n\n"
                    "    def old(self):\n        pass\n"
                },
                id="class-member-replaced-by-a-plain-definition",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}\nclass API:\n    @{_EXPIRED}\n    def old(self):\n        pass\n\n"
                    "    with open(__file__):\n        def old(self):\n            pass\n"
                },
                id="class-member-replaced-in-a-with-body-that-always-runs",
            ),
        ],
    )
    def test_settled_source_prints_no_gap(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str]
    ) -> None:
        """Source the reader settles in full prints no ``not statically resolvable`` gap at all.

        A gap the source does not warrant is noise that teaches users to skim past the channel: a builtin or
        standard-library call that happens to take a ``remove_in`` keyword, for example, can never hold a factory.

        """
        wrappers, gaps = _read_package(_write(tmp_path, {"__init__.py": "", **files}))
        _report_unresolved(
            wrappers, {"min-grace": ("deprecated_in", "remove_in"), "message-required": _GUIDANCE_KEYWORDS}
        )
        assert "not statically resolvable" not in capsys.readouterr().err
        assert not any(item.kind is _GapKind.STATIC_UNRESOLVED for item in gaps)

    @pytest.mark.parametrize(
        ("files", "recursive"),
        [
            pytest.param(
                {
                    "a.py": f"{_DEP}from {_PKG}.b import helper\n_dep = {_EXPIRED}\n\n@helper\ndef x():\n    pass\n",
                    "b.py": f"def helper(f):\n    return f\n\nfrom {_PKG}.a import _dep\n\n"
                    "@_dep\ndef old():\n    pass\n",
                },
                True,
                id="configured-decorator-across-an-import-cycle",
            ),
            pytest.param(
                {
                    "compat2.py": _DEP,
                    "compat.py": "from .compat2 import deprecated\n",
                    "mod.py": f"from .compat import deprecated\n\n@{_EXPIRED}\ndef old():\n    pass\n",
                },
                True,
                id="factory-re-exported-twice",
            ),
            pytest.param(
                {
                    "m0.py": f"{_DEP}@{_EXPIRED}\ndef old():\n    pass\n",
                    **{f"m{n}.py": f"from .m{n - 1} import old\n" for n in range(1, 7)},
                    "__init__.py": "from .m6 import old\n",
                },
                True,
                id="wrapper-re-exported-through-a-long-chain",
            ),
            pytest.param(
                {
                    "deep.py": "x = " + "+".join(["1"] * 3000) + "\n",
                    "ok.py": f"{_DEP}@{_EXPIRED}\ndef old():\n    pass\n",
                },
                True,
                id="deeply-nested-expression-next-to-a-wrapper",
            ),
            pytest.param(
                {
                    "m.py": f"{_DEP}class A:\n    def old(self):\n        pass\n\nclass B:\n    @{_EXPIRED}\n"
                    "    def old(self):\n        pass\n\nclass C(A, B):\n    pass\n"
                },
                True,
                id="plain-member-of-an-earlier-base-hides-a-deprecated-one",
            ),
            pytest.param(
                {
                    "__init__.py": "from .core import *\n",
                    "core.py": f"{_DEP}__all__ = []\n\n@{_EXPIRED}\ndef old():\n    pass\n",
                },
                False,
                id="star-import-honours-all",
            ),
            pytest.param(
                {
                    "__init__.py": "def old():\n    pass\n\nfrom .core import *\n",
                    "core.py": f"{_DEP}@{_EXPIRED}\ndef old():\n    pass\n",
                },
                False,
                id="star-import-after-a-local-binding-wins",
            ),
            pytest.param(
                {
                    "__init__.py": "from .core import *\n\ndef old():\n    pass\n",
                    "core.py": f"{_DEP}@{_EXPIRED}\ndef old():\n    pass\n",
                },
                False,
                id="local-binding-after-a-star-import-wins",
            ),
            pytest.param(
                {
                    "__init__.py": "from .a import *\nfrom .b import *\n",
                    "a.py": f"{_DEP}@{_EXPIRED}\ndef old():\n    pass\n",
                    "b.py": "def old():\n    pass\n",
                },
                False,
                id="later-star-import-of-a-plain-name-wins",
            ),
            pytest.param(
                {
                    "__init__.py": "from .b import *\nfrom .a import *\n",
                    "a.py": f"{_DEP}@{_EXPIRED}\ndef old():\n    pass\n",
                    "b.py": "def old():\n    pass\n",
                },
                False,
                id="later-star-import-of-a-wrapper-wins",
            ),
            pytest.param(
                {
                    "cfg.py": f"{_DEP}dep = {_EXPIRED}\n",
                    "x.py": "def dep(f):\n    return f\n\nfrom .cfg import *\n",
                    "m.py": "from .x import dep\n\n@dep\ndef old():\n    pass\n",
                },
                True,
                id="configured-decorator-star-imported-over-a-local-binding",
            ),
            pytest.param(
                {
                    "m.py": f"from typing import TYPE_CHECKING\n{_DEP}\nclass API:\n    @{_EXPIRED}\n"
                    "    def old(self):\n        pass\n\n"
                    "    if TYPE_CHECKING:\n        def old(self):\n            pass\n"
                },
                True,
                id="member-redefined-under-type-checking-keeps-its-wrapper",
            ),
            pytest.param(
                {"m.py": f"import abc\n{_DEP}\nclass K(abc.ABC):\n    @{_EXPIRED}\n    def old(self):\n        pass\n"},
                True,
                id="standard-library-base",
            ),
            pytest.param(
                {
                    "m.py": f"import abc\nimport functools\nfrom functools import lru_cache\n{_DEP}\n"
                    f"@functools.lru_cache(maxsize=None)\n@{_EXPIRED}\ndef cached():\n    pass\n\n"
                    f"@lru_cache\n@{_EXPIRED}\ndef bare_cached():\n    pass\n\n"
                    f"class K(abc.ABC):\n    @property\n    @{_EXPIRED}\n    def size(self):\n        return 1\n\n"
                    f"    @classmethod\n    @abc.abstractmethod\n    @{_EXPIRED}\n    def make(cls):\n        pass\n"
                },
                True,
                id="transparent-decorators-stacked-over-the-factory",
            ),
        ],
    )
    def test_settled_shape_matches_import_scan(
        self, probe_package: Callable[..., Path], files: dict[str, str], recursive: bool
    ) -> None:
        """Shapes the source settles give exactly the import scan's ``expired`` findings: none missing, none extra.

        Covers an import cycle between modules, a factory re-exported through two modules, a module holding a long
        ``1 + 1 + ...`` chain that the reader handles without a gap, a plain member that shadows an inherited deprecated
        one, a star import filtered by ``__all__``, star imports bound in statement order (a later star import, or a
        local binding after one, wins, also for a configured decorator), a member redefined under
        ``if TYPE_CHECKING:`` (that body never runs, so the deprecated member stays), and a standard-library base
        class, which carries no deprecated member and so needs no gap. A module the reader cannot walk at all is a gap,
        not a parity case; see ``test_module_too_deep_to_read_is_a_gap``.

        """
        pkg = probe_package({"__init__.py": "", **files})
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [f.id for f in _expiry_findings(find_deprecation_wrappers(_PKG, recursive), "99.0")]
        assert _expiry_ids(_read_package(pkg, recursive=recursive)[0]) == imported


class TestDynamicSourceBindings:
    """Dynamic bindings cannot be treated as settled replacements or factories."""

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("None", id="none"),
            pytest.param("TargetMode.NOTIFY", id="notify"),
        ],
    )
    def test_attribute_target_is_not_assumed_callable(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], value: str
    ) -> None:
        """A class attribute holding a non-callable target must not hide missing guidance.

        A project centralizes its deprecation policy on a class, so static analysis must report uncertainty if it
        cannot resolve the attribute rather than treating it as a replacement function.
        """
        source = (
            f"from deprecate import deprecated, TargetMode\nclass Settings:\n    target = {value}\n"
            "@deprecated(target=Settings.target, deprecated_in='1.0', remove_in='2.0')\ndef old(): pass\n"
        )
        wrappers = _read_package(_write(tmp_path, {"__init__.py": source}))[0]
        _report_unresolved(wrappers, {"message-required": _GUIDANCE_KEYWORDS})
        assert "target" in capsys.readouterr().err

    def test_factory_rebound_through_globals_is_a_gap(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """A factory overwritten through the module namespace cannot produce a settled wrapper.

        A compatibility module replaces its imported factory dynamically before applying a decorator.
        """
        source = (
            "from deprecate import deprecated\nglobals()['deprecated'] = lambda **kw: lambda f: f\n"
            "@deprecated(deprecated_in='1.0', remove_in='2.0')\ndef old(): pass\n"
        )
        wrappers, gaps = _read_package(_write(tmp_path, {"__init__.py": source}))
        _report_unresolved(wrappers, {"expired": ("remove_in",)})
        assert _expiry_ids(wrappers) == []
        assert any(item.kind is _GapKind.STATIC_UNRESOLVED for item in gaps)

    def test_module_qualified_base_matches_import_scan(self, probe_package: Callable[..., Path]) -> None:
        """A subclass inherits deprecated methods from an imported in-tree module.

        A package exposes a subclass using its base module's qualified name, and both class bindings must be audited.
        """
        pkg = probe_package(
            {
                "__init__.py": "from . import base\nclass Derived(base.Base): pass\n",
                "base.py": f"{_DEP}class Base:\n    @{_EXPIRED}\n    def old(self): pass\n",
            }
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [f.id for f in _expiry_findings(find_deprecation_wrappers(_PKG, True), "99.0")]
        assert _expiry_ids(_read_package(pkg)[0]) == imported


class TestStaticRegressionBindings:
    """Exercise static scans of bindings whose runtime values differ from their syntax."""

    def test_class_member_alias_survives_rebinding(self, probe_package: Callable[..., Path]) -> None:
        """An old method remains exposed through an alias after its original name is replaced.

        Both scanners must identify the remaining class attribute as the deprecated wrapper.
        """
        pkg = probe_package(
            {
                "__init__.py": f"{_DEP}class API:\n    @{_EXPIRED}\n    def old(self): pass\n"
                "    alias = old\n    old = None\n"
            }
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [info.function for info in find_deprecation_wrappers(_PKG)]
        assert [info.function for info in _read_package(pkg)[0]] == imported == ["API.alias"]

    def test_module_wrapper_aliased_into_class(self, probe_package: Callable[..., Path]) -> None:
        """A class can expose a deprecated module-level function as a method.

        Class lookup falls back to globals when the class has not bound the name.
        """
        pkg = probe_package({"__init__.py": f"{_DEP}@{_EXPIRED}\ndef old(): pass\nclass API:\n    alias = old\n"})
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [info.function for info in find_deprecation_wrappers(_PKG)]
        assert [info.function for info in _read_package(pkg)[0]] == imported

    def test_unknown_proxy_callability_reports_gap(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """A factory can return non-callable data to a deprecated instance proxy.

        Without knowing whether the object can be called, the mapping cannot establish guidance.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "from deprecate import deprecated_instance\n"
                "def factory(): return {}\n"
                "old = deprecated_instance(factory(), args_mapping={'old': 'new'}, "
                "deprecated_in='1.0', remove_in='2.0')\n"
            },
        )
        _static_policy_findings(_read_package(pkg)[0], _GUIDANCE_ONLY)
        assert "callability" in capsys.readouterr().err

    def test_class_target_alias_uses_class_scope(self, probe_package: Callable[..., Path]) -> None:
        """A class-local alias of NOTIFY must not masquerade as migration guidance.

        The static policy check must agree with the imported class's policy result.
        """
        pkg = probe_package(
            {
                "__init__.py": f"from deprecate import TargetMode\n{_DEP}class API:\n"
                "    MODE = TargetMode.NOTIFY\n    REPL = MODE\n"
                "    @deprecated(target=REPL, deprecated_in='1.0', remove_in='2.0')\n"
                "    def old(self): pass\n"
            }
        )
        imported = [f.id for f in _policy_findings(find_deprecation_wrappers(_PKG), _GUIDANCE_ONLY)]
        assert [f.id for f in _static_policy_findings(_read_package(pkg)[0], _GUIDANCE_ONLY)] == imported
        assert imported

    def test_noncallable_instance_mapping_is_inert(self, probe_package: Callable[..., Path]) -> None:
        """A call mapping on a dictionary proxy cannot guide callers.

        Both policy paths must report the missing migration guidance.
        """
        pkg = probe_package(
            {
                "__init__.py": "from deprecate import deprecated_instance\n"
                "old = deprecated_instance({}, args_mapping={'old': 'new'}, "
                "deprecated_in='1.0', remove_in='2.0')\n"
            }
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = [f.id for f in _policy_findings(find_deprecation_wrappers(_PKG), _GUIDANCE_ONLY)]
        assert [f.id for f in _static_policy_findings(_read_package(pkg)[0], _GUIDANCE_ONLY)] == imported
        assert imported

    def test_conditional_callable_target_is_unresolved(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A conditional call method may make a target callable.

        The scanner must not classify that instance as definitely non-callable data.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "from deprecate import deprecated_instance\n"
                "class Target:\n    if True:\n        def __call__(self): pass\n"
                "old = deprecated_instance({}, target=Target(), deprecated_in='1.0', remove_in='2.0')\n"
            },
        )
        _static_policy_findings(_read_package(pkg)[0], _GUIDANCE_ONLY)
        assert "not statically resolvable" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "nested",
        [
            pytest.param("def run(self):\n        def __call__(self): pass", id="nested-function"),
            pytest.param("class Inner:\n        def __call__(self): pass", id="nested-class"),
        ],
    )
    def test_nested_call_method_does_not_make_target_callable(self, tmp_path: Path, nested: str) -> None:
        """A call method in a nested scope does not make the enclosing class callable.

        Static policy must still flag a data replacement that provides no migration guidance.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": f"from deprecate import deprecated_instance\nclass Target:\n    {nested}\n"
                "old = deprecated_instance({}, target=Target(), deprecated_in='1.0', remove_in='2.0')\n"
            },
        )
        findings = _static_policy_findings(_read_package(pkg)[0], _GUIDANCE_ONLY)
        assert [finding.id for finding in findings] == [f"message-required:{_PKG}:old"]

    def test_comprehension_target_does_not_make_class_callable(self, tmp_path: Path) -> None:
        """A comprehension variable is local to the comprehension, not a class attribute.

        A data target with a comprehension variable named like the call method still needs guidance.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "from deprecate import deprecated_instance\n"
                "class Target:\n    values = [__call__ for __call__ in range(2)]\n"
                "old = deprecated_instance({}, target=Target(), deprecated_in='1.0', remove_in='2.0')\n"
            },
        )
        findings = _static_policy_findings(_read_package(pkg)[0], _GUIDANCE_ONLY)
        assert [finding.id for finding in findings] == [f"message-required:{_PKG}:old"]

    def test_imported_call_method_makes_class_callability_unresolved(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An imported class-body binding can make instances callable.

        An imported call method must not be treated as proof that a replacement is plain data.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": "from deprecate import deprecated_instance\n"
                "class Target:\n    from math import sin as __call__\n"
                "old = deprecated_instance({}, target=Target(), deprecated_in='1.0', remove_in='2.0')\n"
            },
        )
        assert _static_policy_findings(_read_package(pkg)[0], _GUIDANCE_ONLY) == []
        assert "not statically resolvable" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        pytest.param(
            {
                "__init__.py": "from .impl import _old as public, _old as second\n",
                "impl.py": _DEP + f"@{_EXPIRED}\ndef _old(): pass\n",
            },
            ["public"],
            id="private-reexport",
        ),
        pytest.param(
            {
                "__init__.py": "from .impl import _old as public\n",
                "impl.py": _DEP + f"@{_EXPIRED}\ndef _old(): pass\nalias = _old\n",
            },
            ["alias"],
            id="defining-alias-wins",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import deprecated_class\n"
                "@deprecated_class(deprecated_in='1', remove_in='4')\nclass Widget:\n"
                f"    @{_EXPIRED}\n    def old(self): pass\nAlias = Widget\n"
            },
            ["Alias", "Alias.old"],
            id="in-place-class-method",
        ),
        pytest.param(
            {
                "__init__.py": "from .impl import Widget\n",
                "impl.py": _DEP + "from deprecate import deprecated_class\n"
                "@deprecated_class(deprecated_in='1', remove_in='4')\nclass Widget:\n"
                f"    @{_EXPIRED}\n    def old(self): pass\n",
            },
            ["Widget", "Widget.old"],
            id="reexported-class",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import deprecated_class\n"
                f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n"
                "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_Widget)\n"
            },
            ["Widget", "Widget.old"],
            id="class-factory",
        ),
        pytest.param(
            {
                "__init__.py": "from .impl import _Widget\nfrom deprecate import deprecated_class\n"
                "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_Widget)\n",
                "impl.py": _DEP + f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n",
            },
            ["Widget", "Widget.old"],
            id="imported-class-factory",
        ),
        pytest.param(
            {
                "__init__.py": "from . import impl\nfrom deprecate import deprecated_class\n"
                "Widget = deprecated_class(deprecated_in='1', remove_in='4')(impl._Widget)\n",
                "impl.py": _DEP + f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n",
            },
            ["Widget", "Widget.old"],
            id="qualified-class-factory",
        ),
        pytest.param(
            {
                "__init__.py": "from . import impl as source\nfrom deprecate import deprecated_class\n"
                "_Alias = source._Widget\nWidget = deprecated_class(deprecated_in='1', remove_in='4')(_Alias)\n",
                "impl.py": _DEP + f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n",
            },
            ["Widget", "Widget.old"],
            id="qualified-class-alias",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from . import impl\n"
                "Widget = deprecated(deprecated_in='1', remove_in='4')(impl._Widget)\n",
                "impl.py": _DEP + f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n",
            },
            ["Widget", "Widget.old"],
            id="qualified-front-door",
        ),
        pytest.param(
            {"__init__.py": _DEP + f"@{_EXPIRED}\ndef old(): pass\ndef __dir__(): return []\n"},
            ["old"],
            id="curated-directory",
        ),
        pytest.param(
            {"__init__.py": _DEP + f"@{_EXPIRED}\ndef old(): pass\ndef __dir__(): raise ImportError('optional')\n"},
            ["old"],
            id="broken-directory",
        ),
        pytest.param(
            {"__init__.py": _DEP + f"@{_EXPIRED}\ndef old(): pass\ndef __dir__(): raise KeyError('optional')\n"},
            ["old"],
            id="directory-missing-setting",
        ),
    ],
)
def test_visible_schedules_survive_discovery(
    probe_package: Callable[..., Path], files: dict[str, str], expected: list[str]
) -> None:
    """Discover each live schedule once under its public binding.

    Packages can expose a private implementation, curate introspection or deprecate a class before its methods expire.
    Both audit modes must still find the method or function with the earlier deadline.
    """
    pkg = probe_package(files)
    static, gaps = _read_package(pkg)
    imported = find_deprecation_wrappers(_PKG)
    assert not gaps
    assert [row.function for row in imported] == [row.function for row in static] == expected
    assert imported[-1].deprecated_info.remove_in == static[-1].deprecated_info.remove_in == "2.0"
    assert imported[-1].source_line == static[-1].source_line


_RENAME_FACTORY = "deprecated(TargetMode.ARGS_REMAP, args_mapping={'before':'after'}, deprecated_in='1', remove_in='4')"
_RENAME_LAYER = f"@{_RENAME_FACTORY}\n"
_WIDGET_CLASS = f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n"
_STAR_WIDGET = _DEP + "__all__ = ['_Widget']\n" + _WIDGET_CLASS
_STAR_FUNCTION = _DEP + f"__all__ = ['_old']\n@{_EXPIRED}\ndef _old(before=None, after=None): pass\n"
_PUBLIC_WIDGET = "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_Widget)\n"


@pytest.mark.parametrize(
    "write",
    [
        "globals()['f'] = _Widget",
        "vars()['f'] = _Widget",
        "sys.modules[__name__].f = _Widget",
        "setattr(sys.modules[__name__], 'f', _Widget)",
    ],
)
def test_namespace_write_snapshot(probe_package: Callable[..., Path], write: str) -> None:
    """Keep the original function for earlier wrappers and use the new class after a namespace write.

    A compatibility module wraps a function, installs a class under the same name and wraps it again.
    Only the second wrapper exposes the expired method, even after the module deletes the shared name.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "import sys\n" + _WIDGET_CLASS + "def f(): pass\n"
            "Before = deprecated(deprecated_in='1', remove_in='4')(f)\n"
            f"{write}\nAfter = deprecated(deprecated_in='1', remove_in='4')(f)\ndel f\n"
        }
    )
    static, gaps = _read_package(pkg)
    imported = find_deprecation_wrappers(_PKG)
    assert not gaps
    assert _rows(static) == _rows(imported) == [f"{_PKG}:{name}" for name in ("After", "After.old", "Before")]
    assert (
        [row.api_type for row in static] == [row.api_type for row in imported] == ["class", "class method", "callable"]
    )


@pytest.mark.parametrize("write", ["if True: globals()['f'] = _Widget", "globals()['f'] = choose()"])
def test_unsettled_namespace_write(probe_package: Callable[..., Path], write: str) -> None:
    """Keep earlier inputs settled when a later namespace write cannot be evaluated.

    The implementation changes by configuration. Only the second wrapper needs a gap, under
    the surviving public alias, even if the factory itself is shared.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + _WIDGET_CLASS + "def choose(): return _Widget\ndef f(): pass\n"
            "legacy = deprecated(deprecated_in='1', remove_in='4')\nBefore = legacy(f)\n"
            f"{write}\n_after = legacy(f)\nAfter = Alias = _after\ndel f\n"
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:{name}" for name in ("After", "After.old", "Before")]
    assert _rows(static) == [f"{_PKG}:After", f"{_PKG}:Before"]
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "After"))


@pytest.mark.parametrize("load", ["from .bridge import Widget", "if True: from .bridge import Widget"])
@pytest.mark.parametrize(
    ("sibling", "later", "expected"),
    [
        pytest.param(_WIDGET_CLASS, "class _Widget: pass\n", [f"{_PKG}.api:Widget.old"], id="expired-sibling"),
        pytest.param("class _Widget: pass\n", _WIDGET_CLASS, [], id="expired-later-attribute"),
    ],
)
def test_indirect_sibling_base(
    probe_package: Callable[..., Path], load: str, sibling: str, later: str, expected: list[str]
) -> None:
    """Avoid resolving an indirectly imported base against a later package attribute.

    A bridge imports the subclass while the initializer still exposes the sibling module. Only one
    of the two implementations has an expired method, so choosing the later one fails in either direction.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + f"{load}\nclass sub:\n" + textwrap.indent(later, "    "),
            "bridge.py": "from .api import Widget\n",
            "api.py": "from . import sub\nclass Widget(sub._Widget): pass\n",
            "sub.py": _DEP + sibling,
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == expected
    assert static == []
    (gap,) = gaps
    assert gap.kind == _GapKind.STATIC_UNRESOLVED
    assert "Widget: members inherited from `sub._Widget`" in gap.detail


def test_registered_member_export(probe_package: Callable[..., Path]) -> None:
    """Report uncertainty about an exported method on a decorated private class.

    Registration returns the class unchanged at runtime. The static reader cannot assume that
    any registration decorator preserves the method exposed under a public module name.
    """
    pkg = probe_package(
        {"__init__.py": _DEP + "def register(cls): return cls\n@register\n" + _WIDGET_CLASS + "old = _Widget.old\n"}
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:old"]
    assert static == []
    (gap,) = gaps
    assert gap.kind == _GapKind.STATIC_UNRESOLVED
    assert "`_Widget.old`" in gap.detail
    assert "decorator" in gap.detail


@pytest.mark.parametrize(
    ("alias", "write", "imported"),
    [
        pytest.param("old", "if False: globals()['old'] = None", ["old"], id="conditional-literal"),
        pytest.param(
            "old",
            "with suppress(ValueError):\n    fail()\n    globals()['old'] = None",
            ["old"],
            id="suppressed-literal",
        ),
        pytest.param("old", "if False: globals()[key] = None", ["old"], id="conditional-computed"),
        pytest.param("old", "globals()[key] = None", [], id="computed"),
        pytest.param("_held", "globals()[key] = _held", ["old"], id="computed-publish"),
    ],
)
def test_uncertain_namespace_write_over_import(
    probe_package: Callable[..., Path], alias: str, write: str, imported: list[str]
) -> None:
    """Flag a namespace write that may or may not replace an alias imported from a private implementation.

    A facade re-exports an expired function and later writes its globals: under a branch that never runs, after a call
    whose error a context manager swallows, or under a key computed at runtime. Static reading cannot tell whether the
    write replaced the alias or published the function under a new name, so the alias must become a gap rather than a
    settled row or a silent drop.
    """
    pkg = probe_package(
        {
            "__init__.py": f"from contextlib import suppress\nfrom .core import _old as {alias}\nkey = 'old'\n"
            f"def fail(): raise ValueError\n{write}\n",
            "core.py": _DEP + f"@{_EXPIRED}\ndef _old(): pass\n",
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:{name}" for name in imported]
    assert static == []
    (gap,) = gaps
    assert gap.kind == _GapKind.STATIC_UNRESOLVED
    assert f"`{alias}` may be rebound" in gap.detail


def test_sibling_prefers_package_attribute(probe_package: Callable[..., Path]) -> None:
    """Resolve the package binding before a same-named sibling file.

    The facade loads its API while a private implementation is available as a package attribute.
    Importing the sibling module later cannot change the class already captured by the proxy.
    """
    pkg = probe_package(
        {
            "__init__.py": "from .impl import _Widget as sub\nfrom .api import Widget\n",
            "api.py": _DEP + "from . import sub\nWidget = deprecated(deprecated_in='1', remove_in='4')(sub)\n",
            "impl.py": _DEP + _WIDGET_CLASS,
            "sub.py": "",
        }
    )
    static, gaps = _read_package(pkg)
    assert not gaps
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]


def test_sibling_before_package_attribute(probe_package: Callable[..., Path]) -> None:
    """Keep the sibling module captured before the package installs a same-named class.

    The facade executes while the package initializer is still running. Its proxy retains the
    module's old implementation even after the package publishes a different class.
    """
    pkg = probe_package(
        {
            "__init__.py": "from .api import Widget\nclass sub:\n    class _Widget: pass\n",
            "api.py": "from deprecate import deprecated_class\nfrom . import sub\n"
            "Widget = deprecated_class(deprecated_in='1', remove_in='4')(sub._Widget)\n",
            "sub.py": _DEP + _WIDGET_CLASS,
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
    assert not gaps


def test_sibling_base_uses_package_attribute(probe_package: Callable[..., Path]) -> None:
    """Use a base class on the imported object even when a sibling module has the same name.

    The initializer installs a nested class under a public alias. A subclass in the facade
    must not inherit an expired method that exists only in the sibling file.
    """
    pkg = probe_package(
        {
            "__init__.py": "class sub:\n    class _Widget: pass\nfrom .api import Widget\n",
            "api.py": "from . import sub as source\nclass Widget(source._Widget): pass\n",
            "sub.py": _DEP + _WIDGET_CLASS,
        }
    )
    static, gaps = _read_package(pkg)
    assert static == find_deprecation_wrappers(_PKG) == []
    assert not gaps


@pytest.mark.parametrize("later", ["del sub", "from . import other as sub"])
def test_changed_package_attribute(probe_package: Callable[..., Path], later: str) -> None:
    """Keep uncertainty when the initializer changes an attribute after its sibling captures it.

    The final package namespace cannot show which object a circular import received. A same-named
    submodule has a different implementation and must not supply a spurious expired method.
    """
    pkg = probe_package(
        {
            "__init__.py": f"class sub:\n    class _Widget: pass\nfrom .api import Widget\n{later}\n",
            "api.py": "from deprecate import deprecated_class\nfrom . import sub\n"
            "Widget = deprecated_class(deprecated_in='1', remove_in='4')(sub._Widget)\n",
            "sub.py": _DEP + _WIDGET_CLASS,
            "other.py": _DEP + _WIDGET_CLASS,
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget"]
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))
    assert "sub._Widget" in gap.detail


@pytest.mark.parametrize("factory", ["deprecated_class", "deprecated_instance"])
def test_opaque_package_attribute(probe_package: Callable[..., Path], factory: str) -> None:
    """Keep the gap when the initializer constructs its own namespace.

    The implementation is available at runtime through an object attribute. Its same-named
    sibling module contains an unrelated expired method.
    """
    call = (
        "deprecated_instance(sub._Widget, deprecated_in='1', remove_in='4')"
        if factory == "deprecated_instance"
        else "deprecated_class(deprecated_in='1', remove_in='4')(sub._Widget)"
    )
    pkg = probe_package(
        {
            "__init__.py": "from types import SimpleNamespace\nclass _New: pass\n"
            "sub = SimpleNamespace(_Widget=_New)\nfrom .api import Widget\n",
            "api.py": f"from deprecate import {factory}\nfrom . import sub\nWidget = {call}\n",
            "sub.py": _DEP + _WIDGET_CLASS,
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget"]
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))
    assert "sub._Widget" in gap.detail


@pytest.mark.parametrize(
    "later",
    [
        pytest.param("globals()['sub'] = _New", id="namespace-write"),
        pytest.param("for sub in (_New,): pass", id="loop-target"),
    ],
)
def test_opaque_package_write_after_facade(probe_package: Callable[..., Path], later: str) -> None:
    """Keep the gap when the only package binding of a sibling name has no position to compare.

    The facade loads first and captures the sibling module, whose class has an expired method. The initializer then
    publishes a clean class under the same name, so following that final binding would hide the expired method.
    """
    pkg = probe_package(
        {
            "__init__.py": f"from .api import Widget\nclass _New:\n    class _Widget: pass\n{later}\n",
            "api.py": "from deprecate import deprecated_class\nfrom . import sub\n"
            "Widget = deprecated_class(deprecated_in='1', remove_in='4')(sub._Widget)\n",
            "sub.py": _DEP + _WIDGET_CLASS,
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
    assert _rows(static) == [f"{_PKG}:Widget"]
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))
    assert "sub._Widget" in gap.detail


def test_star_bound_package_attribute(probe_package: Callable[..., Path]) -> None:
    """Report a sibling import whose package attribute a star import may have installed.

    The initializer star-imports an implementation that exports a holder named like a sibling module, then loads a
    facade. The facade's relative import receives the holder, whose class has an expired method, not the clean sibling.
    """
    pkg = probe_package(
        {
            "__init__.py": "from .impl import *\nfrom .api import *\n",
            "impl.py": _DEP + f"class _Holder:\n    class _Widget:\n        @{_EXPIRED}\n        def old(self): pass\n"
            "sub = _Holder\n__all__ = ['sub']\n",
            "api.py": "from deprecate import deprecated_class\nfrom . import sub\n"
            "Widget = deprecated_class(deprecated_in='1', remove_in='4')(sub._Widget)\n__all__ = ['Widget']\n",
            "sub.py": "class _Widget: pass\n",
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
    assert _rows(static) == [f"{_PKG}:Widget"]
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))
    assert "sub._Widget" in gap.detail


@pytest.mark.parametrize(
    ("served", "sibling", "imported"),
    [
        pytest.param("class _Widget: pass", _WIDGET_CLASS, ["Widget"], id="expired-sibling"),
        pytest.param(_WIDGET_CLASS, "class _Widget: pass\n", ["Widget", "Widget.old"], id="expired-served"),
    ],
)
def test_package_getattr_before_submodule(
    probe_package: Callable[..., Path], served: str, sibling: str, imported: list[str]
) -> None:
    """Report a package name that module ``__getattr__`` may serve instead of a same-named submodule.

    A lazy-loading package answers ``sub`` from its own ``__getattr__``, so ``from pkg import sub`` never loads the
    submodule file. Only one of the two classes has an expired method, so auditing the file fails in either direction.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "class _Impl:\n" + textwrap.indent(served, "    ") + "\n"
            "def __getattr__(name):\n    if name == 'sub':\n        return _Impl\n    raise AttributeError(name)\n",
            "api.py": f"from deprecate import deprecated_class\nfrom {_PKG} import sub\n"
            "Widget = deprecated_class(deprecated_in='1', remove_in='4')(sub._Widget)\n",
            "sub.py": _DEP + sibling,
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}.api:{name}" for name in imported]
    assert _rows(static) == [f"{_PKG}.api:Widget"]
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (f"{_PKG}.api", "Widget"))
    assert "sub._Widget" in gap.detail


@pytest.mark.parametrize(
    "definition",
    [
        pytest.param("@legacy\n" + _WIDGET_CLASS + "Widget = _Widget\n", id="decorator"),
        pytest.param(_WIDGET_CLASS + "Widget = legacy(_Widget)\n", id="call"),
    ],
)
def test_skipped_class_replacement(probe_package: Callable[..., Path], definition: str) -> None:
    """Keep source methods when a class proxy always skips its replacement.

    A configured decorator routes callers to a new class only when enabled. The expired method
    remains available under the public proxy name while the feature is disabled.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "from deprecate import deprecated_class\nclass New: pass\n"
            "legacy = deprecated_class(target=New, deprecated_in='1', remove_in='4', skip_if=True)\n" + definition
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
    assert not gaps


def test_replaced_public_class(probe_package: Callable[..., Path]) -> None:
    """Avoid reporting methods that a public class decorator can discard.

    The registry replaces the decorated class directly, without a second factory call.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "class _New: pass\ndef replace(cls): return _New\n"
            f"@replace\nclass Widget:\n    @{_EXPIRED}\n    def old(self): pass\nAlias = Widget\n"
        }
    )
    static, gaps = _read_package(pkg)
    assert static == find_deprecation_wrappers(_PKG) == []
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))


@pytest.mark.parametrize("decorators", ["@replace", "@replace\n@dataclass"])
@pytest.mark.parametrize("factory", ["deprecated", "deprecated_class", "deprecated_instance"])
def test_replaced_class_input(probe_package: Callable[..., Path], decorators: str, factory: str) -> None:
    """Report one gap for a proxy input whose decorator can discard its methods.

    A registration decorator returns a different class. The original implementation has an expired
    method that cannot be reached through the new public API.
    """
    call = (
        "deprecated_instance(_Widget, deprecated_in='1', remove_in='4')"
        if factory == "deprecated_instance"
        else f"{factory}(deprecated_in='1', remove_in='4')(_Widget)"
    )
    pkg = probe_package(
        {
            "__init__.py": _DEP
            + "from dataclasses import dataclass\nfrom deprecate import deprecated_class, deprecated_instance\n"
            "class _New: pass\ndef replace(cls): return _New\n"
            f"{decorators}\n{_WIDGET_CLASS}Widget = {call}\n"
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget"]
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))
    assert "_Widget" in gap.detail


@pytest.mark.parametrize(
    "definition",
    [
        pytest.param("@legacy\n@register\n" + _WIDGET_CLASS + "Widget = _Widget\n", id="decorator"),
        pytest.param("@register\n" + _WIDGET_CLASS + "Widget = legacy(_Widget)\n", id="call"),
    ],
)
def test_replaced_class_behind_settled_target(probe_package: Callable[..., Path], definition: str) -> None:
    """Report no gap for a registered class whose proxy always serves its replacement.

    The class proxy forwards every attribute to a new class and never skips, so the original methods cannot be reached
    whatever the registration decorator returns. Flagging them would fail a strict run with nothing left to audit.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "from deprecate import deprecated_class\nclass New: pass\n"
            "def register(cls): return cls\n"
            "legacy = deprecated_class(target=New, deprecated_in='1', remove_in='4', skip_if=False)\n" + definition
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget"]
    assert not gaps


@pytest.mark.parametrize(
    "local",
    [
        pytest.param("_Base = tuple", id="builtin"),
        pytest.param("_Base = _Clean", id="module-class"),
    ],
)
def test_class_local_base_shadows_module(probe_package: Callable[..., Path], local: str) -> None:
    """Never inherit members from a module class that a class-body binding shadows.

    The enclosing class rebinds the base name before its nested class is defined, so Python resolves the base in the
    class body. The module-level class of that name has an expired method that the nested class never inherits.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + f"class _Base:\n    @{_EXPIRED}\n    def old(self): pass\nclass _Clean: pass\n"
            f"class Outer:\n    {local}\n    class Item(_Base): pass\n"
        }
    )
    static, gaps = _read_package(pkg)
    assert static == find_deprecation_wrappers(_PKG) == []
    (gap,) = gaps
    assert gap.kind == _GapKind.STATIC_UNRESOLVED
    assert "Outer.Item: members inherited from `_Base`" in gap.detail


@pytest.mark.parametrize("origin", ["impl", "bridge"])
def test_star_factory_function_owner(probe_package: Callable[..., Path], origin: str) -> None:
    """Keep the original function module when a star import replaces a class.

    An excluded implementation module owns the function, so even a wrapper built in the facade is omitted.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + f"class _old: pass\nfrom .{origin} import *\n"
            "public = deprecated(deprecated_in='1', remove_in='4')(_old)\n",
            "bridge.py": "from .impl import *\n__all__ = ['_old']\n",
            "impl.py": "__all__ = ['_old']\ndef _old(): pass\n",
        }
    )
    exclude = (f"{_PKG}.impl",)
    rows, gaps = _read_package(pkg=pkg, exclude=exclude)
    assert not gaps
    assert rows == find_deprecation_wrappers(module=_PKG, exclude=exclude) == []


@pytest.mark.parametrize(
    ("bridge", "obj"),
    [
        pytest.param("def _Widget(): pass\nfrom .impl import *\n__all__ = ['_Widget']\n", "_Widget", id="rebound"),
        pytest.param("from . import impl\n__all__ = ['impl']\n", "impl._Widget", id="qualified"),
    ],
)
def test_star_factory_reexport(probe_package: Callable[..., Path], bridge: str, obj: str) -> None:
    """Keep the original class kind through a chain of star imports.

    An intermediate compatibility module publishes a private class or its defining module. The facade
    uses the general decorator, which must dispatch to the class proxy and keep the original method.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP
            + f"from .bridge import *\nWidget = deprecated(deprecated_in='1', remove_in='4')({obj})\n",
            "bridge.py": bridge,
            "impl.py": _STAR_WIDGET,
        }
    )
    static, gaps = _read_package(pkg)
    imported = find_deprecation_wrappers(_PKG)
    assert not gaps
    assert _rows(static) == _rows(imported) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
    assert static[0].api_type == imported[0].api_type == "class"


def test_star_without_private_export(tmp_path: Path) -> None:
    """Report one unresolved factory input under its selected public name.

    The implementation forgot to export its private class. A private wrapper, a second public alias and an
    overwritten wrapper must not multiply the gap or claim methods that the star import never supplied.
    """
    pkg = _write(
        root=tmp_path,
        files={
            "__init__.py": "from deprecate import deprecated_class\nfrom .impl import *\n"
            + _PUBLIC_WIDGET
            + "Second = Widget\n_hidden = "
            + _PUBLIC_WIDGET
            + "Widget = None\n",
            "impl.py": _DEP + f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n",
        },
    )
    rows, gaps = _read_package(pkg)
    assert _rows(rows) == [f"{_PKG}:Second"]
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "Second"))
    assert "_Widget" in gap.detail


def test_star_factory_cycle(tmp_path: Path) -> None:
    """Preserve usable bindings on the near side of a star import cycle.

    A compatibility module imports the facade while it is being initialized. Report the back edge without
    losing the class that the compatibility module itself defines.
    """
    pkg = _write(
        root=tmp_path,
        files={
            "__init__.py": "from deprecate import deprecated_class\nfrom .impl import *\n" + _PUBLIC_WIDGET,
            "impl.py": "from . import *\n" + _STAR_WIDGET,
        },
    )
    rows, gaps = _read_package(pkg)
    assert _rows(rows) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
    (gap,) = gaps
    assert gap.kind is _GapKind.STATIC_UNRESOLVED
    assert "import cycle" in gap.detail


@pytest.mark.parametrize("static", [False, True])
@pytest.mark.parametrize(
    ("statement", "implementation", "publish", "expected", "inner"),
    [
        pytest.param(
            "from deprecate import deprecated_instance\nfrom .impl import _Widget\n",
            _STAR_WIDGET,
            "Widget = deprecated_instance(_Widget, deprecated_in='1', remove_in='4')\n",
            [("Widget", "class", "4"), ("Widget.old", "class method", "2.0")],
            False,
            id="instance-class",
        ),
        pytest.param(
            "from deprecate import deprecated_instance\n" + _WIDGET_CLASS,
            "",
            "Widget = deprecated_instance(_Widget, target=TargetMode.ATTRS_REMAP, attrs_mapping={'prior': 'old'}, "
            "deprecated_in='1', remove_in='4')\n",
            [("Widget", "class", "4"), ("Widget.old", "class method", "2.0")],
            False,
            id="instance-remap",
        ),
        pytest.param(
            "from deprecate import deprecated_instance\n" + _WIDGET_CLASS,
            "",
            "Widget = deprecated_instance(_Widget, target={}, deprecated_in='1', remove_in='4')\n",
            [("Widget", "class", "4")],
            False,
            id="instance-replacement",
        ),
        pytest.param(
            "from deprecate import deprecated_instance\n" + _WIDGET_CLASS,
            "",
            "Widget = deprecated_instance(_Widget(), deprecated_in='1', remove_in='4')\n",
            [("Widget", "data", "4")],
            False,
            id="instance-data",
        ),
        pytest.param(
            "from .impl import *\n",
            _STAR_WIDGET,
            _PUBLIC_WIDGET,
            [("Widget", "class", "4"), ("Widget.old", "class method", "2.0")],
            False,
            id="class",
        ),
        pytest.param(
            "from .impl import _Widget\n",
            _STAR_WIDGET,
            _PUBLIC_WIDGET,
            [("Widget", "class", "4"), ("Widget.old", "class method", "2.0")],
            False,
            id="explicit-class",
        ),
        pytest.param(
            "def _Widget(): pass\nfrom .impl import *\n",
            _STAR_WIDGET,
            "Widget = deprecated(deprecated_in='1', remove_in='4')(_Widget)\nclass _Widget: pass\n",
            [("Widget", "class", "4"), ("Widget.old", "class method", "2.0")],
            False,
            id="star-replaces-function",
        ),
        pytest.param(
            "from .impl import *\nclass _Widget: pass\n",
            _STAR_WIDGET,
            _PUBLIC_WIDGET,
            [("Widget", "class", "4")],
            False,
            id="local-replaces-star",
        ),
        pytest.param(
            "from .impl import *\n",
            _STAR_FUNCTION,
            f"public = {_RENAME_FACTORY}(_old)\n",
            [("public", "args", "4")],
            True,
            id="function",
        ),
        pytest.param(
            "from .impl import _old\n",
            _STAR_FUNCTION,
            f"public = {_RENAME_FACTORY}(_old)\n",
            [("public", "args", "4")],
            True,
            id="explicit-function",
        ),
        pytest.param(
            "from .impl import *\n",
            _STAR_FUNCTION,
            f"class Table:\n    _old = {_RENAME_FACTORY}(_old)\n",
            [("Table._old", "class method args", "4")],
            True,
            id="method-rebinds-import",
        ),
    ],
)
def test_factory_input_at_statement(
    probe_package: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    static: bool,
    statement: str,
    implementation: str,
    publish: str,
    expected: list[tuple[str, str, str]],
    inner: bool,
) -> None:
    """Audit the implementation visible when the public wrapper was built.

    A facade imports private code, then gives the public API a later deadline. Strict expiry must still fail
    for an expired method or an inner schedule, unless the facade replaced the implementation before wrapping.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "from deprecate import TargetMode, deprecated_class\n" + statement + publish,
            "impl.py": implementation,
        }
    )
    args = ["pydeprecate", "expiry", str(pkg), "--strict", "--version=3"]
    monkeypatch.setattr(sys, "argv", args + (["--static"] if static else []))
    with pytest.raises(SystemExit) as exited:
        cli()
    assert exited.value.code == int(inner or len(expected) > 1)
    rows, gaps = _read_package(pkg) if static else (find_deprecation_wrappers(_PKG), [])
    assert [(row.module, row.function, row.api_type, row.deprecated_info.remove_in) for row in rows] == [
        (_PKG, *row) for row in expected
    ]
    # the wrapped implementation's own schedule rides on the public row, so no gap is left
    assert [[config.remove_in for config in row._inner_schedules] for row in rows][:1] == [["2.0"] if inner else []]
    assert gaps == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param("class _Child(_Widget): pass\nold = _Child.old", ["old"], id="exported-alias"),
        pytest.param("class _Child(_Widget):\n    def old(self): pass\nold = _Child.old", [], id="override"),
        pytest.param("class Child(_Widget): pass\nfrom .clean import *", ["Child.old"], id="later-star"),
        pytest.param(
            f"import {_PKG}.legacy as _base\nclass Child(_base._Widget): pass\nfrom .clean import *",
            ["Child.old"],
            id="qualified-base-before-star",
        ),
        pytest.param(
            f"import {_PKG}.legacy as _base\nfrom .clean import *\nclass Child(_base._Widget): pass",
            [],
            id="qualified-base-after-star",
        ),
        pytest.param("from .clean import *\nclass Child(_Widget): pass", [], id="earlier-star"),
        pytest.param(
            "from .legacy import *\nclass Child(_Base): pass\nfrom .clean import *", ["Child.old"], id="two-stars"
        ),
    ],
)
def test_inherited_deadlines_follow_original_base(
    probe_package: Callable[..., Path], body: str, expected: list[str]
) -> None:
    """Keep the deadline of the base in scope at class creation.

    A facade exposes a private class through a subclass or an alias of its inherited method.
    A wildcard import replaces the private binding without changing existing subclasses.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + _WIDGET_CLASS + body + "\n",
            "clean.py": (
                "__all__ = ['_Widget', '_Base', '_base']\nclass _Widget: pass\n_Base = _Widget\n"
                "class _base:\n    class _Widget: pass\n"
            ),
            "legacy.py": _DEP + "__all__ = ['_Base']\n" + _WIDGET_CLASS + "_Base = _Widget\n",
        }
    )
    rows, gaps = _read_package(pkg)
    assert gaps == []
    assert [row.function for row in rows] == [row.function for row in find_deprecation_wrappers(_PKG)] == expected
    assert _expiry_ids(rows) == [f"expired:{_PKG}:{name}" for name in expected]


@pytest.mark.parametrize("computed", [pytest.param("deprecated_in", id="start"), pytest.param("remove_in", id="end")])
def test_inner_grace_with_computed_outer_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], computed: str
) -> None:
    """Enforce an inner grace window even when a release function supplies an outer date.

    A package renames a parameter on an already deprecated function. The outer schedule needs a runtime
    value but the inner one gives callers only one minor release to migrate.
    """
    literal = "deprecated_in='1'" if computed == "deprecated_in" else "remove_in='4'"
    outer = _RENAME_LAYER.replace(literal, f"{computed}=date()")
    # Keep the inner schedule literal while varying which outer date needs runtime evaluation.
    source = (
        _DEP
        + "from deprecate import TargetMode\ndef date(): return '3.0'\n"
        + outer
        + "@deprecated(deprecated_in='1.0', remove_in='1.1')\ndef old(before=None, after=None): pass\n"
    )
    pkg = _write(tmp_path, {"__init__.py": source})
    report = tmp_path / "policy.json"
    monkeypatch.setattr(sys, "argv", ["pydeprecate", "policy", str(pkg), "--static", f"--report-json={report}"])
    with pytest.raises(SystemExit) as exited:
        cli()
    assert exited.value.code == 1
    assert "outer schedule not checked" in capsys.readouterr().err
    data = json.loads(report.read_text(encoding="utf-8"))
    (finding,) = data["findings"]
    assert finding["id"] == f"min-grace:{_PKG}:old"
    assert (finding["deprecated_in"], finding["remove_in"]) == ("1.0", "1.1")
    assert computed in data["gaps"][0]["detail"]


def test_star_import_of_unbound_child_module(probe_package: Callable[..., Path]) -> None:
    """Resolve a submodule exported by a package that never explicitly imports it.

    A public facade uses a star import to access a child named in the package export list.
    Only the facade exposes the child's private deprecated function.
    """
    pkg = probe_package(
        {
            "__init__.py": "from .pkg import *\nold = child._old\n",
            "pkg/__init__.py": "__all__ = ['child']\n",
            "pkg/child.py": _DEP + f"@{_EXPIRED}\ndef _old(): pass\n",
        }
    )
    rows, gaps = _read_package(pkg)
    assert gaps == []
    assert _expiry_ids(rows) == _expiry_ids(find_deprecation_wrappers(_PKG)) == [f"expired:{_PKG}:old"]


@pytest.mark.parametrize("shadowed", [pytest.param(True, id="module-first"), pytest.param(False, id="package-first")])
def test_namespace_child_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shadowed: bool) -> None:
    """Only descend into the first regular child on a namespace package's search path.

    A project module shadows a vendor package containing an unscanned namespace grandchild.
    Reversing the path order makes the vendor package visible and its gap relevant again.
    """
    local, vendor = tmp_path / "local", tmp_path / "vendor"
    _write_namespace_portion(local, "child")
    child = vendor / _NAMESPACE / "child"
    (child / "hidden").mkdir(parents=True)
    (child / "__init__.py").touch()
    (child / "hidden" / "api.py").touch()
    for entry in (vendor, local) if shadowed else (local, vendor):
        monkeypatch.syspath_prepend(str(entry))
    scan = find_deprecation_wrappers_static(_NAMESPACE)
    assert [row.function for row in scan.wrappers] == (["old"] if shadowed else [])
    if shadowed:
        assert not scan.gaps
    else:
        (gap,) = scan.gaps
        assert f"{_NAMESPACE}.child.hidden" in gap


def test_conditional_inherited_alias_reports_gap(tmp_path: Path) -> None:
    """Keep uncertainty visible when only the inherited alias is public.

    An application may override a private subclass's method during setup. The exported method
    can still hold the base's deprecation when the condition is false.
    """
    source = _DEP + _WIDGET_CLASS + "class _Child(_Widget):\n    if bool(0): old = None\nold = _Child.old\n"
    rows, gaps = _read_package(_write(tmp_path, {"__init__.py": source}))
    assert rows == []
    (gap,) = gaps
    assert gap.kind is _GapKind.STATIC_UNRESOLVED
    assert "_Child.old" in gap.detail


@pytest.mark.parametrize(
    ("setup", "later", "gapped"),
    [
        pytest.param(
            "FLAG = True\nwith warnings.catch_warnings():\n    from .flags import *", "", True, id="nested-star"
        ),
        pytest.param("FLAG = True\nif enabled():\n    from .flags import *", "", True, id="conditional-star"),
        pytest.param("FLAG = True; from .flags import *", "", True, id="same-line-star"),
        pytest.param("from .flags import *; FLAG = True", "", False, id="earlier-star"),
        pytest.param("from .flags import *", "FLAG = True", True, id="later-assignment"),
        pytest.param("FLAG = True", "from .flags import *", False, id="later-star"),
        pytest.param("FLAG = True", "", False, id="literal-only"),
    ],
)
def test_strict_flags_possible_star_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: str, later: str, gapped: bool
) -> None:
    """Keep inherited expiry visible when a star import can replace a feature flag.

    A service disables an expired method by default. Importing deployment settings can re-enable it before
    the subclass is defined, so a strict audit cannot rely on the earlier default.
    """
    source = (
        _DEP
        + _WIDGET_CLASS
        + "import warnings\ndef enabled(): return True\n"
        + f"{setup}\nclass Widget(_Widget):\n    if FLAG: old = None\n{later}\n"
    )
    pkg = _write(tmp_path, {"__init__.py": source, "flags.py": "FLAG = False\n"})
    monkeypatch.setattr(sys, "argv", ["pydeprecate", "expiry", str(pkg), "--static", "--strict", "--version=3"])
    with pytest.raises(SystemExit) as exited:
        cli()
    assert exited.value.code == int(gapped)
    rows, gaps = _read_package(pkg)
    assert rows == []
    assert [gap.kind for gap in gaps] == ([_GapKind.STATIC_UNRESOLVED] if gapped else [])
    assert all("conditional override of `old`" in gap.detail for gap in gaps)


@pytest.mark.parametrize(
    ("flag", "override", "expected", "gap"),
    [
        pytest.param("False", "", ["Outer.Child.old"], False, id="inactive"),
        pytest.param("True", "", [], False, id="active"),
        pytest.param("bool(0)", "", [], True, id="unknown"),
        pytest.param("bool(0)", "        old = None\n", [], False, id="later-definite"),
    ],
)
def test_conditional_inherited_override(
    tmp_path: Path, flag: str, override: str, expected: list[str], gap: bool
) -> None:
    """Distinguish a definite override from an inherited deadline hidden by a feature flag.

    A nested implementation disables its legacy method only on some installations. An unknown
    flag needs a gap until an unconditional assignment settles the member.
    """
    source = (
        _DEP
        + f"FLAG = {flag}\nclass Outer:\n"
        + textwrap.indent(_WIDGET_CLASS, "    ")
        + "    class Child(_Widget):\n        if FLAG: old = None\n"
        + override
    )
    rows, gaps = _read_package(_write(tmp_path, {"__init__.py": source}))
    assert [row.function for row in rows] == expected
    assert [item.kind for item in gaps] == ([_GapKind.STATIC_UNRESOLVED] if gap else [])


@pytest.mark.parametrize(
    ("start", "end"),
    [
        pytest.param("version()", "'4'", id="computed-inner-start"),
        pytest.param("'1'", "version()", id="computed-outer-end"),
    ],
)
def test_partial_schedule_keeps_expired_inner_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], start: str, end: str
) -> None:
    """Fail ordinary expiry for a readable inner deadline despite another computed date.

    A package calculates one version at runtime. The expiry check can still enforce the literal
    removal date, while grace calculations require a complete pair on the same layer.
    """
    source = (
        _DEP
        + "from deprecate import TargetMode\ndef version(): return '1'\n"
        + _RENAME_LAYER.replace("remove_in='4'", f"remove_in={end}")
        + f"@deprecated(deprecated_in={start}, remove_in='2')\ndef old(before=None, after=None): pass\n"
    )
    pkg = _write(tmp_path, {"__init__.py": source})
    report = tmp_path / "report.json"
    args = ["pydeprecate", "expiry", str(pkg), "--static", "--version=3", f"--report-json={report}"]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as exited:
        cli()
    data = json.loads(report.read_text(encoding="utf-8"))
    assert exited.value.code == 1
    assert [(item["id"], item["remove_in"]) for item in data["findings"]] == [(f"expired:{_PKG}:old", "2")]
    if end == "version()":
        assert "outer deadline not checked" in capsys.readouterr().err
    scan = find_deprecation_wrappers_static(pkg)
    (gap,) = scan.gaps
    assert ("deprecated_in" if start == "version()" else "remove_in") in gap
    (message,) = validate_deprecation_expiry(scan, current_version="3")
    assert "inner deprecation" in message
    assert _static_policy_findings(list(scan.wrappers), _build_policy_spec("1.0", False)) == []


@pytest.mark.parametrize("static", [False, True])
@pytest.mark.parametrize(
    ("files", "symbol"),
    [
        pytest.param(
            {
                "__init__.py": _DEP
                + "from deprecate import TargetMode\n"
                + _RENAME_LAYER
                + f"@{_EXPIRED}\ndef old(before=None, after=None): pass\n"
            },
            "old",
            id="stacked-schedule",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import TargetMode\nfrom functools import lru_cache\n"
                "@lru_cache\n" + _RENAME_LAYER + f"@{_EXPIRED}\ndef old(before=None, after=None): pass\n"
            },
            "old",
            id="copied-stack",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import TargetMode\n"
                f"@{_EXPIRED}\ndef _old(before=None, after=None): pass\n"
                f"public = {_RENAME_FACTORY}(_old)\n"
            },
            "public",
            id="factory-stack",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from .impl import _old\nfrom deprecate import TargetMode\n"
                f"public = {_RENAME_FACTORY}(_old)\n",
                "impl.py": _DEP + f"@{_EXPIRED}\ndef _old(before=None, after=None): pass\n",
            },
            "public",
            id="imported-factory-stack",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from . import impl\nfrom deprecate import TargetMode\n"
                f"public = {_RENAME_FACTORY}(impl._old)\n",
                "impl.py": _DEP + f"@{_EXPIRED}\ndef _old(before=None, after=None): pass\n",
            },
            "public",
            id="qualified-factory-stack",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import TargetMode\nclass Table:\n"
                f"    @{_EXPIRED}\n    def old(self, before=None, after=None): pass\n"
                f"    old = {_RENAME_FACTORY}(old)\n"
            },
            "Table.old",
            id="method-factory-stack",
        ),
    ],
)
def test_strict_fails_on_expired_inner_schedule(
    probe_package: Callable[..., Path],
    files: dict[str, str],
    symbol: str,
    static: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Fail strict CI on a passed inner deadline behind a wrapper whose own deadline is still ahead.

    A library gives its public API a new deprecation with a later removal, stacked over an older deprecation that is
    already due. Both scan modes must report the older deadline as a finding under the public name, not as a gap.
    """
    pkg = probe_package(files)
    report = tmp_path / "report.json"
    args = ["pydeprecate", "expiry", str(pkg), "--strict", "--version=3", f"--report-json={report}"]
    monkeypatch.setattr(sys, "argv", args + (["--static"] if static else []))
    with pytest.raises(SystemExit) as exited:
        cli()
    data = json.loads(report.read_text(encoding="utf-8"))
    assert exited.value.code == 1
    assert (data["gate"]["reasons"], data["gaps"]) == (["findings"], [])
    assert [(finding["id"], finding["remove_in"]) for finding in data["findings"]] == [
        (f"expired:{_PKG}:{symbol}", "2.0")
    ]


@pytest.mark.parametrize("static", [False, True])
@pytest.mark.parametrize(
    "files",
    [
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import TargetMode\n"
                "def _version(): return '2.0'\n"
                + _RENAME_LAYER
                + "@deprecated(deprecated_in='1.0', remove_in=_version())\ndef old(before=None, after=None): pass\n"
            },
            id="computed-inner-version",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import TargetMode\nfrom functools import wraps\n"
                "def _traced(func):\n    @wraps(func)\n    def inner(*args, **kwargs):\n"
                "        return func(*args, **kwargs)\n    return inner\n"
                + _RENAME_LAYER
                + f"@_traced\n@{_EXPIRED}\ndef old(before=None, after=None): pass\n"
            },
            id="unknown-decorator-between",
        ),
    ],
)
def test_strict_reports_unreadable_inner_schedule(
    probe_package: Callable[..., Path], files: dict[str, str], static: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail strict CI on a passed inner deadline, or on an inner layer the source alone does not show.

    The inner decorator computes its deadline, or another decorator sits between the two layers. Importing the
    package reads the inner schedule and reports it as a finding; the static reader cannot, so it reports the gap.
    """
    pkg = probe_package(files)
    args = ["pydeprecate", "expiry", str(pkg), "--strict", "--version=3"]
    monkeypatch.setattr(sys, "argv", args + (["--static"] if static else []))
    with pytest.raises(SystemExit) as exited:
        cli()
    assert exited.value.code == 1
    rows, gaps = _read_package(pkg) if static else (find_deprecation_wrappers(_PKG), [])
    assert [(row.function, [config.remove_in for config in row._inner_schedules]) for row in rows] == [
        ("old", [] if static else ["2.0"])
    ]
    assert [(gap.kind, gap.detail) for gap in gaps] == (
        [(_GapKind.STATIC_UNRESOLVED, f"{_PKG}.old: inner deprecation not audited")] if static else []
    )


@pytest.mark.parametrize("static", [False, True])
def test_inner_schedules_match_import_scan(probe_package: Callable[..., Path], static: bool) -> None:
    """Read every inner layer of a three-deep decorator stack the way the import scan reads it.

    A function was deprecated three times over the years, and a cache decorator sits on top. Each layer keeps its own
    deadline; the cache only copies the outer one. Both scan modes must list the same inner schedules, outermost first.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP
            + "from deprecate import TargetMode\nfrom functools import lru_cache\n@lru_cache\n"
            + _RENAME_LAYER
            + "@deprecated(TargetMode.ARGS_REMAP, args_mapping={'after': 'latest'}, deprecated_in='2', remove_in='3')\n"
            f"@{_EXPIRED}\ndef old(before=None, after=None, latest=None): pass\n"
        }
    )
    rows, gaps = _read_package(pkg) if static else (find_deprecation_wrappers(_PKG), [])
    assert [(row.function, [(c.deprecated_in, c.remove_in) for c in row._inner_schedules]) for row in rows] == [
        ("old", [("2", "3"), ("1.0", "2.0")])
    ]
    assert gaps == []


@pytest.mark.parametrize("static", [False, True])
def test_strict_reports_incomplete_discovery(
    probe_package: Callable[..., Path], static: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fail strict CI when a reachable schedule was left out of the scan.

    An empty parent package whose only deprecated code sits in a directory without ``__init__.py`` would otherwise
    look clean to a release job.
    """
    pkg = probe_package({"__init__.py": "", "nested/impl.py": _DEP + f"@{_EXPIRED}\ndef old(): pass\n"})
    report = tmp_path / "report.json"
    args = ["pydeprecate", "expiry", str(pkg), "--strict", "--version=3", f"--report-json={report}"]
    monkeypatch.setattr(sys, "argv", args + (["--static"] if static else []))
    with pytest.raises(SystemExit) as exited:
        cli()
    data = json.loads(report.read_text(encoding="utf-8"))
    assert exited.value.code == 1
    assert data["gate"]["reasons"] == ["gaps"]
    assert len(data["gaps"]) == 1
    assert "nested" in data["gaps"][0]["detail"]
    assert "__init__.py" in data["gaps"][0]["hint"]


def test_discovery_respects_excluded_and_inert_bindings(probe_package: Callable[..., Path]) -> None:
    """Keep resource directories, copied metadata and excluded modules out of gap reporting.

    A package caches a decorated function, ships a resource directory and explicitly omits two internal trees.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "from functools import lru_cache\nfrom .impl import _old as public\n"
            f"@lru_cache\n@{_EXPIRED}\ndef cached(): pass\n"
            "from deprecate import TargetMode\n"
            + _RENAME_LAYER
            + f"@{_EXPIRED}\ndef _private(before=None, after=None): pass\n",
            "impl.py": _DEP + f"@{_EXPIRED}\ndef _old(): pass\n",
            "nested/impl.py": _DEP + f"@{_EXPIRED}\ndef old(): pass\n",
            "data/file.txt": "resource",
        }
    )
    exclude = (f"{_PKG}.impl", f"{_PKG}.nested")
    rows, gaps = _read_package(pkg=pkg, exclude=exclude)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        imported = find_deprecation_wrappers(module=_PKG, exclude=exclude)
    assert not gaps
    assert _rows(rows) == _rows(imported) == [f"{_PKG}:cached"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            f"class Outer:\n    class Widget:\n        @{_EXPIRED}\n        def old(self): pass\n"
            "    Alias = Widget\nOuter.Widget.Parent = Outer\nOuter.Self = Outer\nAlias = Outer\n",
            ["Outer.Widget.old"],
            id="canonical-alias-and-cycle",
        ),
        pytest.param(
            f"class Outer:\n    class Widget:\n        @{_EXPIRED}\n        def old(self): pass\n"
            "    Alias = Widget\n    Widget = None\n",
            ["Outer.Alias.old"],
            id="surviving-alias",
        ),
        pytest.param(
            f"class Outer:\n    class Widget:\n        @{_EXPIRED}\n        def old(self): pass\n"
            "Widget = Outer.Widget\n",
            ["Widget.old"],
            id="module-level-alias",
        ),
        pytest.param(
            "class _Base: pass\nclass Outer:\n"
            f"    class _Base:\n        @{_EXPIRED}\n        def old(self): pass\n"
            "    class Widget(_Base): pass\nclass Child(Outer): pass\nclass Hidden(Outer): Widget = None\n",
            ["Child.Widget.old", "Outer.Widget.old"],
            id="inherited-nested-and-sibling-base",
        ),
        pytest.param(
            "from typing import Generic, TypeVar\nT = TypeVar('T')\nclass _Base: pass\nclass Outer:\n"
            f"    class _Base(Generic[T]):\n        @{_EXPIRED}\n        def old(self): pass\n"
            "    class Widget(_Base[int]): pass\n",
            ["Outer.Widget.old"],
            id="generic-sibling-base",
        ),
        pytest.param(
            f"class Outer:\n    class Widget:\n        @{_EXPIRED}\n        def old(self): pass\n"
            f"        class Deep:\n            @{_EXPIRED}\n            def deeper(self): pass\n"
            f"    class _Private:\n        @{_EXPIRED}\n        def hidden(self): pass\n",
            ["Outer.Widget.old"],
            id="one-public-level",
        ),
        pytest.param(
            f"class Standalone:\n    @{_EXPIRED}\n    def old(self): pass\n"
            "class Outer:\n    Other = Standalone\n    from .impl import External\n",
            ["Standalone.old", "External.old"],
            id="unrelated-classes-keep-owner",
        ),
    ],
)
def test_nested_member_ownership(probe_package: Callable[..., Path], body: str, expected: list[str]) -> None:
    """Scan owned nested methods once per enclosing class and stop before the next level.

    An API can expose the same nested class under several names, inherit it or attach unrelated classes.
    Only a live public path to an owned nested class adds rows to the enclosing API.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + body,
            "impl.py": _DEP + f"class External:\n    @{_EXPIRED}\n    def old(self): pass\n"
            if "External" in body
            else "",
        }
    )
    static, gaps = _read_package(pkg)
    imported = find_deprecation_wrappers(_PKG)
    assert not gaps
    assert _rows(static) == _rows(imported)
    assert [row.function for row in imported] == expected
    assert [row.deprecated_info.remove_in for row in static] == ["2.0"] * len(expected)
    assert _expiry_ids(static) == _expiry_ids(imported)


@pytest.mark.parametrize("alias", ["", "Product = _Base.Product\n"], ids=["inherited-only", "module-alias"])
def test_foreign_nested_class_alias(probe_package: Callable[..., Path], alias: str) -> None:
    """Keep the inherited nested method when the module also aliases the nested class it did not define.

    A package builds its public class on a private base from another module and exposes the nested class directly too.
    The alias has no scan of its own, because its class belongs to the other module, so it must not hide the method.
    """
    pkg = probe_package(
        {
            "__init__.py": f"from .base import _Base\nclass Catalog(_Base): pass\n{alias}",
            "base.py": _DEP + f"class _Base:\n    class Product:\n        @{_EXPIRED}\n        def old(self): pass\n",
        }
    )
    static, gaps = _read_package(pkg)
    assert not gaps
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Catalog.Product.old"]


@pytest.mark.parametrize(
    "sibling", [pytest.param({"sub.py": ""}, id="sibling-file"), pytest.param({}, id="no-sibling-file")]
)
@pytest.mark.parametrize("load", ["from . import sub as public", f"from {_PKG} import sub as public"])
@pytest.mark.parametrize("later", ["del sub", "from .impl import clean as sub"])
def test_wrapper_captured_before_package_rebinds(
    probe_package: Callable[..., Path], sibling: dict[str, str], load: str, later: str
) -> None:
    """Report a wrapper a facade captured from the package before the initializer dropped or replaced the name.

    The initializer lends an expired private function to its facade under a temporary name. The facade keeps it under a
    public name, while the finished package no longer shows it, so a strict static gate must not pass silently.
    """
    pkg = probe_package(
        {
            "__init__.py": f"from .impl import _old as sub\nfrom .api import public\n{later}\n",
            "impl.py": _DEP + f"@{_EXPIRED}\ndef _old(): pass\ndef clean(): pass\n",
            "api.py": f"{load}\n",
            **sibling,
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:public"]
    assert static == []
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "public"))
    assert f"`{_PKG}.impl`" in gap.detail


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        pytest.param(
            {
                "__init__.py": "from .impl import old as sub\nfrom .api import public\ndel sub\n",
                "impl.py": _DEP + f"@{_EXPIRED}\ndef old(): pass\n",
            },
            [f"{_PKG}.impl:old"],
            id="reported-by-its-own-module",
        ),
        pytest.param(
            {
                "__init__.py": "from .impl import clean as sub\nfrom .api import public\ndel sub\n",
                "impl.py": "def clean(): pass\n",
            },
            [],
            id="no-wrapper-involved",
        ),
    ],
)
def test_captured_name_without_missed_wrapper(
    probe_package: Callable[..., Path], files: dict[str, str], expected: list[str]
) -> None:
    """Stay quiet when a captured name hides no finding.

    The same temporary name is lent to the facade, but either the wrapper has a public name in its own module, which
    the scan reports there, or the function is not deprecated. A gap would fail a strict run for no reason.
    """
    pkg = probe_package({**files, "api.py": "from . import sub as public\n", "sub.py": ""})
    static, gaps = _read_package(pkg)
    assert not gaps
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == expected


@pytest.mark.parametrize("static", [False, True])
@pytest.mark.parametrize("flags", [pytest.param([], id="members"), pytest.param(["--no-include-members"], id="skip")])
def test_nested_member_expiry(
    probe_package: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, static: bool, flags: list[str]
) -> None:
    """Gate an expired nested method only when member discovery is enabled.

    The package re-exports a class deprecated in place. Its nested method expires before the outer class.
    """
    pkg = probe_package(
        {
            "__init__.py": "from .impl import Outer\n",
            "impl.py": _DEP + "@deprecated(deprecated_in='1', remove_in='4')\nclass Outer:\n"
            f"    class Widget:\n        @{_EXPIRED}\n        def old(self): pass\n",
        }
    )
    args = ["pydeprecate", "expiry", str(pkg), "--strict", "--version=3", *flags]
    monkeypatch.setattr(sys, "argv", args + (["--static"] if static else []))
    with pytest.raises(SystemExit) as exited:
        cli()
    assert exited.value.code == int(not flags)
    exclude = (f"{_PKG}.impl",)
    assert (
        _rows(_read_package(pkg=pkg, exclude=exclude)[0])
        == _rows(find_deprecation_wrappers(module=_PKG, exclude=exclude))
        == [f"{_PKG}:Outer"]
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param("class Catalog(_Base):\n    Product = _Base.Product\n", ["Catalog.Product.old"], id="base"),
        pytest.param(
            "class _Middle(_Base): pass\nclass Catalog(_Middle):\n    Product = _Base.Product\n",
            ["Catalog.Product.old"],
            id="distant-base",
        ),
        pytest.param(
            "_Product = _Base.Product\nclass Catalog(_Base):\n    Product = _Product\n",
            ["Catalog.Product.old"],
            id="module-alias",
        ),
        pytest.param("class Catalog:\n    Product = _Base.Product\n", [], id="unrelated-owner"),
        pytest.param(
            "_Product = _Base.Product\nclass Catalog:\n    Product = _Product\n", [], id="unrelated-module-alias"
        ),
    ],
)
def test_republished_nested_class_matches_import_scan(
    probe_package: Callable[..., Path], source: str, expected: list[str]
) -> None:
    """Report a base's nested class under the public subclass that republishes it, as the import scan does.

    A catalog inherits from a private base in a sibling module and spells out the product class it exposes. Its
    expired method has no other public path. A class that only borrows the product class owns none of its members.
    """
    nested = f"class _Base:\n    class Product:\n        @{_EXPIRED}\n        def old(self): pass\n"
    pkg = probe_package({"__init__.py": f"from .base import _Base\n{source}", "base.py": _DEP + nested})
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:{name}" for name in expected]
    assert gaps == []


@pytest.mark.parametrize(
    "inner",
    [
        pytest.param("", id="single"),
        pytest.param("_Widget = deprecated_class(deprecated_in='1', remove_in='3')(_Widget)\n", id="stacked"),
    ],
)
def test_in_place_proxies_keep_expired_method(tmp_path: Path, inner: str) -> None:
    """Report the original method once under the public proxy name.

    A library retires a private implementation and later wraps it again for its public facade.
    The method's earlier deadline remains visible through every in-place proxy.
    """
    source = (
        _DEP
        + "from deprecate import deprecated_class\n"
        + _WIDGET_CLASS
        + inner
        + "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_Widget)\n"
    )
    rows, gaps = _read_package(_write(tmp_path, {"__init__.py": source}))
    assert [(row.function, row.deprecated_info.remove_in) for row in rows] == [("Widget", "4"), ("Widget.old", "2.0")]
    assert not gaps


@pytest.mark.parametrize(
    ("outer_keys", "expected"),
    [
        pytest.param({"old": None, "save": None}, ["Widget", "Widget.old"], id="overlap"),
        pytest.param({"save": None}, ["Widget"], id="disjoint"),
    ],
)
def test_stacked_proxies_intersect_fallbacks(tmp_path: Path, outer_keys: dict[str, None], expected: list[str]) -> None:
    """Keep only fallback methods available through every proxy.

    Two replacements preserve different parts of a retired API. A method hidden by either replacement
    cannot be reached through the public name.
    """
    source = (
        _DEP
        + "from deprecate import deprecated_instance\n"
        + _WIDGET_CLASS
        + f"    @{_EXPIRED}\n    def load(self): pass\n    @{_EXPIRED}\n    def save(self): pass\n"
        + "_Widget = deprecated_instance(_Widget, target={}, attrs_mapping={'old': None, 'load': None}, "
        "deprecated_in='1', remove_in='3')\n"
        f"Widget = deprecated_instance(_Widget, target={{}}, attrs_mapping={outer_keys!r}, "
        "deprecated_in='1', remove_in='4')\n"
    )
    rows, gaps = _read_package(_write(tmp_path, {"__init__.py": source}))
    assert [row.function for row in rows] == expected
    assert not gaps


@pytest.mark.parametrize(
    ("body", "gapped"),
    [
        pytest.param(_WIDGET_CLASS, True, id="expired-method"),
        pytest.param("class _Widget: pass\n", False, id="empty-source"),
    ],
)
def test_unsettled_inner_proxy_reports_only_auditable_members(tmp_path: Path, body: str, gapped: bool) -> None:
    """Report an uncertain inner replacement once when it might expose a retired method.

    An outer proxy keeps the inner API intact, but a runtime switch controls whether callers see the
    original methods. A class with no deprecated members needs no warning.
    """
    source = (
        _DEP
        + "from deprecate import deprecated_class\nclass New: pass\n"
        + body
        + "_Widget = deprecated_class(target=New, skip_if=lambda: False, deprecated_in='1', remove_in='3')(_Widget)\n"
        + "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_Widget)\n"
    )
    rows, gaps = _read_package(_write(tmp_path, {"__init__.py": source}))
    assert [row.function for row in rows] == ["Widget"]
    assert [gap.detail for gap in gaps] == (
        [f"{_PKG}.Widget: a dynamic skip_if may expose additional source members"] if gapped else []
    )


@pytest.mark.parametrize(
    ("inner", "outer"),
    [
        pytest.param(", skip_if=lambda: False", "", id="condition-inside"),
        pytest.param("", ", skip_if=lambda: False", id="condition-outside"),
    ],
)
def test_settled_replacement_hides_dynamic_condition(
    probe_package: Callable[..., Path], inner: str, outer: str
) -> None:
    """Report no gap when one layer replaces the class for good, as the import scan does.

    A facade was replaced twice, once behind a runtime switch. The other replacement is unconditional, so no value of
    the switch lets a caller reach the original methods and strict CI has nothing to complain about.
    """
    source = (
        _DEP
        + "from deprecate import deprecated_class\nclass New: pass\n"
        + _WIDGET_CLASS
        + f"_Widget = deprecated_class(target=New{inner}, deprecated_in='1', remove_in='3')(_Widget)\n"
        + f"Widget = deprecated_class(target=New{outer}, deprecated_in='1', remove_in='4')(_Widget)\n"
    )
    static, gaps = _read_package(probe_package({"__init__.py": source}))
    with _collect_skipped_modules() as skipped:
        live = find_deprecation_wrappers(_PKG)
    assert _rows(static) == _rows(live) == [f"{_PKG}:Widget"]
    assert gaps == []
    assert skipped == {}


def test_proxy_import_cycle_reports_gap(tmp_path: Path) -> None:
    """Stop when a proxy's input leads back to the same proxy.

    A facade wraps an implementation imported from a bridge module. The bridge re-exports the facade's own
    binding, leaving no source class whose methods the scanner can audit.
    """
    pkg = _write(
        tmp_path,
        {
            "__init__.py": "from deprecate import deprecated_class\nfrom .bridge import _input\n"
            "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_input)\n",
            "bridge.py": "from . import Widget as _input\n",
        },
    )
    rows, gaps = _read_package(pkg)
    assert [row.function for row in rows] == ["Widget"]
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))
    assert "cycle" in gap.detail


def test_proxy_reexport_excludes_implementation_members(probe_package: Callable[..., Path]) -> None:
    """Leave excluded class implementations out of member scans.

    A facade exposes a proxy while the audit deliberately excludes the module defining the class.
    """
    pkg = probe_package(
        {
            "__init__.py": "from .impl import Widget\n",
            "impl.py": _DEP + "from deprecate import deprecated_class\n"
            "@deprecated_class(deprecated_in='1', remove_in='4')\nclass Widget:\n"
            f"    @{_EXPIRED}\n    def old(self): pass\n",
        }
    )
    exclude = (f"{_PKG}.impl",)
    static, gaps = _read_package(pkg=pkg, exclude=exclude)
    imported = find_deprecation_wrappers(module=_PKG, exclude=exclude)
    assert not gaps
    assert _rows(static) == _rows(imported) == [f"{_PKG}:Widget"]
    shallow, gaps = _read_package(pkg=pkg, recursive=False)
    assert not gaps
    assert (
        _rows(shallow)
        == _rows(find_deprecation_wrappers(module=_PKG, recursive=False))
        == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
    )


@pytest.mark.parametrize(
    ("source_body", "gapped"),
    [
        pytest.param("    def keep(self): pass\n", False, id="no-deprecated-members"),
        pytest.param(f"    @{_EXPIRED}\n    def old(self): pass\n", True, id="deprecated-member"),
    ],
)
def test_unsettled_proxy_share_needs_members_to_gap(
    probe_package: Callable[..., Path], source_body: str, gapped: bool
) -> None:
    """Report an unsettled warn-only fallback only when the source class has members to audit.

    A package keeps a plain source class behind a proxy whose replacement class is named in the source, so the
    replacement's attributes are not read statically. With nothing deprecated in the source there is nothing the proxy
    could hide, and a strict run must not fail for it.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "from deprecate import deprecated_class\nclass New:\n    x = 1\n"
            f"class _Widget:\n    x = 2\n{source_body}"
            "Widget = deprecated_class(target=New, deprecated_in='1', remove_in='4', attrs_mapping={'x': None})"
            "(_Widget)\n"
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget"]
    assert len(gaps) == int(gapped)


def test_proxied_nested_class_bound_at_module_level(probe_package: Callable[..., Path]) -> None:
    """Report a nested class of a proxied source once, under the module-level alias that already owns it.

    A package keeps a retired catalog class behind a proxy and also exposes its nested product class under a name of its
    own. Listing the expired method under both ``Catalog.Product`` and ``Product`` would double every finding.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "from deprecate import deprecated_class\n"
            f"class _Catalog:\n    class Product:\n        @{_EXPIRED}\n        def lookup(self): pass\n"
            "Product = _Catalog.Product\n"
            "Catalog = deprecated_class(deprecated_in='1', remove_in='4')(_Catalog)\n"
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Catalog", f"{_PKG}:Product.lookup"]
    assert not gaps


@pytest.mark.parametrize(
    ("include_members", "exclude", "gaps"),
    [
        pytest.param(True, (), 1, id="members-audited"),
        pytest.param(False, (), 0, id="members-not-requested"),
        pytest.param(True, (f"{_PKG}.impl",), 0, id="source-module-excluded"),
    ],
)
def test_replaced_class_gap_follows_member_scan(
    probe_package: Callable[..., Path], include_members: bool, exclude: tuple[str, ...], gaps: int
) -> None:
    """Report a class a decorator may replace only while its members are audited and its module is not excluded.

    A package registers its retired class through a decorator that may return another class, then re-exports a proxy
    over it. A run that leaves members out, or excludes the module holding the class, asked not to audit them, so a
    strict run must not fail for members the caller excluded.
    """
    pkg = probe_package(
        {
            "__init__.py": "from .impl import Widget\n",
            "impl.py": _DEP
            + "from deprecate import deprecated_class\nclass _New: pass\ndef replace(cls): return _New\n@replace\n"
            + _WIDGET_CLASS
            + "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_Widget)\n",
        }
    )
    _, found = _read_package(pkg, include_members=include_members, exclude=exclude)
    assert len(found) == gaps


@pytest.mark.parametrize("static", [False, True])
@pytest.mark.parametrize(
    ("target", "members"),
    [
        pytest.param("_Widget", True, id="same-class"),
        pytest.param("_Alias", True, id="same-class-alias"),
        pytest.param("_Other", False, id="distinct-class"),
    ],
)
@pytest.mark.parametrize(
    "expression",
    [
        pytest.param("deprecated_class({settings})(_Widget)", id="class"),
        pytest.param("deprecated_instance(_Widget, {settings})", id="instance"),
    ],
)
def test_proxy_target_identity(
    probe_package: Callable[..., Path], expression: str, target: str, members: bool, static: bool
) -> None:
    """Keep expired methods when a proxy still serves the same class.

    A package publishes a private class only through a deprecated alias. The old method remains reachable unless
    the target names a different class, even when two names refer to the private class.
    """
    settings = f"target={target}, deprecated_in='1', remove_in='4'"
    pkg = probe_package(
        {
            "__init__.py": _DEP
            + "from deprecate import deprecated_class, deprecated_instance\n"
            + _WIDGET_CLASS
            + "_Alias = _Widget\nclass _Other: pass\n"
            + f"Widget = {expression.format(settings=settings)}\n"
        }
    )
    rows, gaps = _read_package(pkg) if static else (find_deprecation_wrappers(_PKG), [])
    expected = [("Widget", "4"), ("Widget.old", "2.0")] if members else [("Widget", "4")]
    assert [(row.function, row.deprecated_info.remove_in) for row in rows] == expected
    assert not gaps


@pytest.mark.parametrize(
    ("settings", "members"),
    [
        pytest.param("target={}, skip_if=True", True, id="always-skipped"),
        pytest.param("target=TargetMode.NOTIFY", True, id="no-replacement"),
        pytest.param("target={}", False, id="replacement-without-fallback"),
        pytest.param("target={}, attrs_mapping={'copy': None}", False, id="fallback-the-replacement-has"),
        pytest.param("target={}, attrs_mapping={'old': None}", True, id="fallback-the-replacement-lacks"),
    ],
)
def test_proxy_source_share_matches_import_scan(
    probe_package: Callable[..., Path], settings: str, members: bool
) -> None:
    """Serve the same source members of a proxied class whether the package is imported or read statically.

    A package keeps its retired class behind a proxy that forwards to a literal replacement. Which expired source
    methods stay reachable depends on the skip condition and the warn-only attributes the replacement lacks; both
    scans must apply one rule, or a CI gate would change its verdict with the discovery mode.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP
            + "from deprecate import TargetMode, deprecated_instance\n"
            + _WIDGET_CLASS
            + f"Widget = deprecated_instance(_Widget, {settings}, deprecated_in='1', remove_in='4')\n"
        }
    )
    static, gaps = _read_package(pkg)
    expected = [f"{_PKG}:Widget", f"{_PKG}:Widget.old"] if members else [f"{_PKG}:Widget"]
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == expected
    assert not gaps


@pytest.mark.parametrize(
    ("future", "definition", "live", "uncertain"),
    [
        pytest.param(
            False, "def helper(x=setattr(sys.modules[__name__], 'old', None)): pass", False, False, id="default"
        ),
        pytest.param(False, "def helper(): globals()['old'] = None", True, False, id="uncalled"),
        pytest.param(False, "class Helper: globals()['old'] = None", False, False, id="class-global"),
        pytest.param(False, "if True:\n    class Helper: vars()['old'] = None", True, False, id="class-local"),
        pytest.param(False, "if True:\n    class Helper: globals()['old'] = None", False, True, id="guarded-global"),
        pytest.param(True, "if True:\n    def helper(x: globals().update(old=None)): pass", True, False, id="future"),
        pytest.param(
            True, "if True:\n    def helper(x=globals().update(old=None)): pass", False, True, id="future-default"
        ),
        pytest.param(True, "@(globals().update(old=None) or str)\ndef helper(): pass", False, True, id="decorator"),
        pytest.param(
            False,
            "if True:\n    def helper() -> globals().update(old=None): pass",
            sys.version_info >= (3, 14),
            sys.version_info < (3, 14),
            id="runtime-annotation",
        ),
    ],
)
def test_definition_namespace_writes(
    probe_package: Callable[..., Path], future: bool, definition: str, live: bool, uncertain: bool
) -> None:
    """Track only module writes executed while defining helpers.

    A facade exports an expired function before installing helpers. A definition can replace the export,
    but a class-local write or deferred expression leaves the original deadline visible.
    """
    prefix = "from __future__ import annotations\n" if future else ""
    pkg = probe_package(
        {
            "__init__.py": f"{prefix}import sys\nfrom .core import _old as old\n{definition}\n",
            "core.py": _DEP + f"@{_EXPIRED}\ndef _old(): pass\n",
        }
    )
    static, gaps = _read_package(pkg)
    expected = [f"{_PKG}:old"] if live else []
    assert _rows(find_deprecation_wrappers(_PKG)) == expected
    assert _rows(static) == expected
    rebinds = [gap for gap in gaps if "`old` may be rebound" in gap.detail]
    # a settled write leaves no gap of any kind, and an uncertain one leaves only the rebind gap
    assert len(rebinds) == len(gaps) == int(uncertain), [gap.detail for gap in gaps]


@pytest.mark.parametrize(
    "definition",
    [
        pytest.param("class Helper:\n    if enabled: globals()['old'] = None", id="conditional-class-write"),
        pytest.param("def helper(x=enabled and setattr(sys.modules[__name__], 'old', None)): pass", id="short-circuit"),
    ],
)
def test_conditional_definition_write(probe_package: Callable[..., Path], definition: str) -> None:
    """Keep a possible overwrite visible as a gap when evaluation depends on a runtime option.

    A helper clears a legacy export only in selected environments. The live wrapper must never
    disappear silently from a strict audit in environments where the option is disabled.
    """
    pkg = probe_package(
        {
            "__init__.py": f"import sys\nfrom .core import _old as old\nenabled = bool(0)\n{definition}\n",
            "core.py": _DEP + f"@{_EXPIRED}\ndef _old(): pass\n",
        }
    )
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:old"]
    rows, gaps = _read_package(pkg)
    assert rows == []
    (gap,) = gaps
    assert "`old` may be rebound" in gap.detail
