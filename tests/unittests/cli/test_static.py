"""CLI checks, gap output and import-scan parity for static rows."""

import json
import os
import sys
import warnings
from importlib.machinery import EXTENSION_SUFFIXES
from operator import attrgetter
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from deprecate._cli import cli
from deprecate._cli.commands import cmd_expiry
from deprecate._cli.report import _REPORT_SCHEMA, _record_run
from deprecate._cli.static import _report_unresolved, _static_policy_findings
from deprecate._gaps import _GapKind
from deprecate._static.checks import _resolved
from deprecate._static.consts import _GUIDANCE_KEYWORDS
from deprecate.audit import _version, find_deprecation_wrappers
from deprecate.audit._lifecycle import _expiry_findings
from deprecate.audit._policy import _build_policy_spec, _policy_findings
from tests.unittests.cli._helpers import _expiry_ids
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
    """The CLI gap text, ordering and JSON schema that users and report consumers read."""

    @pytest.mark.parametrize("command", ["expiry", "policy"])
    def test_collection_lines(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str
    ) -> None:
        """Structural uncertainty precedes the per-wrapper settings the selected check cannot resolve.

        A release job audits a module that mixes an unsupported factory use with unsettled removal dates and a computed
        target. Each line must name the file, line and reason, because a gap is all that keeps a wrapper left out of a
        rule from passing silently. The module is located at top level: static CLI lookup refuses dotted names.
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

        A CI checkout can hold a directory the job is not allowed to list. The user must see which part of the package
        went unaudited, and the report must carry the same gap with the scan path.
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

        A namespace package is split over two installation roots. A readable namespace has no root gap; refusing one
        portion must produce exactly one gap while the other portion remains readable.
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

        A user points the scan at a plain directory with one top-level and one nested module. The top-level scan
        succeeds, so only the advisory tells them the nested file was never read and how to include it.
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

        A package combines a broken imported module, an unsupported factory call, an external base and a re-export
        cycle. A user comparing two CI logs needs the gaps in a stable order across modules. A null byte makes the
        parser failure independent of Python's syntax-error offsets.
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

        The defining module builds an object with a call, and another module wraps it. The CLI must explain why it
        cannot choose between class and function attribution.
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

        A user narrows the scan with ``--no-recursive`` or ``--exclude``, yet the package still re-exports from the
        skipped module. That module's unsupported factory use must be reported after the walked module's own.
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

        A package ships a compiled extension that its root imports from. There is no source to audit, and the user
        must be told once, however the module is reached.
        """
        pkg = _write(tmp_path, {"__init__.py": "from .compiled import thing\n"})
        (pkg / f"compiled{EXTENSION_SUFFIXES[0]}").write_bytes(b"")
        monkeypatch.chdir(tmp_path)
        lines, _ = _run_static_cli(tmp_path, monkeypatch, capsys, "staticprobe", *options)
        assert lines == ["pydeprecate gap: module not audited: staticprobe.compiled: no Python source to read"]


#: A model with a retired field name; ``{indent}`` places it inside a block.
_PARCEL = (
    "{indent}@deprecated_fields({{'weight': 'mass'}}, deprecated_in='1.0', remove_in='2.0')\n"
    "{indent}class Parcel:\n{indent}    mass: int\n"
)


class TestBaselineOfUnreadLine:
    """Accepted ids of a module stay when ``--static`` names only a line of it that it could not follow."""

    @pytest.mark.parametrize(
        "source",
        [
            pytest.param(
                f"import sys\nif sys.version_info >= (3,):\n{_PARCEL.format(indent='    ')}", id="class-in-if"
            ),
            pytest.param(
                "try:\n    import missing_backend\nexcept ImportError:\n    missing_backend = None\n"
                f"if missing_backend is None:\n{_PARCEL.format(indent='    ')}",
                id="class-in-fallback-branch",
            ),
            pytest.param(
                f"try:\n    class API:\n        @{_EXPIRED}\n        def old(self): pass\nexcept NameError: pass\n",
                id="method-in-try",
            ),
            pytest.param(f"if deprecated:\n    @{_EXPIRED}\n    def old(): pass\n", id="function-in-if"),
            pytest.param(
                f"{_PARCEL.format(indent='')}globals().update(Box=Parcel)\ndel Box\n", id="module-writes-its-namespace"
            ),
            pytest.param(
                "class Parcel:\n    mass: int\n"
                "deprecated_fields({'weight': 'mass'}, deprecated_in='1.0', remove_in='2.0')(Parcel)\n",
                id="decorator-called-as-statement",
            ),
        ],
    )
    def test_ids_are_not_stale(self, probe_package: Callable[..., Path], tmp_path: Path, source: str) -> None:
        """Keep every accepted id of a module with a line the source scan could not follow.

        A team accepts overdue findings from an import scan and gates with ``--static`` afterwards. One wrapper of the
        module sits in a version check, a ``try`` block or another place where the source scan reports only the line.
        Its accepted ids have no chance to match, and a call to regenerate the baseline would drop them until the next
        full run fails on them again. An entry of a removed function in a module the scan read in full is still stale.

        """
        header = f"{_DEP}from deprecate import deprecated_fields\n"
        pkg = probe_package({"__init__.py": "", "models.py": header + source, "other.py": "LIMIT = 1\n"})
        accepted = _expiry_ids(find_deprecation_wrappers(_PKG))
        assert accepted
        assert all(item.startswith(f"expired:{_PKG}.models:") for item in accepted)
        ids = [*accepted, f"expired:{_PKG}.other:removed_fn"]
        baseline = tmp_path / "baseline.json"
        baseline.write_text(json.dumps({"schema": _REPORT_SCHEMA, "findings": [{"id": item} for item in ids]}))
        with _record_run() as run:
            assert cmd_expiry(str(pkg), version="3.0", static=True, baseline=str(baseline)) == 0
        assert any(gap.module == f"{_PKG}.models" for gap in run.gaps)
        assert run.baseline_unmatched == 1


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

    @pytest.mark.parametrize(
        "fields",
        [
            pytest.param(("function", "api_type"), id="names-and-api-types"),
            # code scanning only shows a SARIF result with a location, so a dropped or shifted line leaves a static
            # CI gate with alerts nobody can place
            pytest.param(("function", "source_file", "source_line"), id="source-locations"),
        ],
    )
    def test_rows_match_import_scan(self, fields: tuple[str, ...]) -> None:
        """The static read names, orders and locates the static-forms wrappers as the import scan does.

        The one wrapper built through ``partial(deprecated, ...)`` has no row; its factory use is reported as a gap.
        A wrapper the source cannot place gives ``None`` for its location in both modes.

        """
        module = "tests.collections.static_forms"
        row = attrgetter(*fields)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = find_deprecation_wrappers(module, recursive=False)
        static = _read_module(module)[0]
        assert [row(info) for info in static] == [row(info) for info in imported if info.function != "partial_built"]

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


class TestTargetSemantics:
    """``message-required`` reaches the same verdict from source as from the imported wrapper."""

    @pytest.mark.parametrize(
        ("body", "flagged"),
        [
            pytest.param(
                "REPL = None\n\n@deprecated(target=REPL, deprecated_in='1.0', remove_in='2.0')\n"
                "def old(x):\n    return x\n",
                1,
                id="name-bound-to-none",
            ),
            pytest.param(
                "def new(x):\n    return x\n\n@deprecated(target=new, deprecated_in='1.0', remove_in='2.0')\n"
                "def old(x):\n    return x\n",
                0,
                id="function-target",
            ),
            pytest.param(
                "@deprecated(target=lambda x: x, deprecated_in='1.0', remove_in='2.0')\ndef old(x):\n    return x\n",
                0,
                id="lambda-target",
            ),
            pytest.param(
                "@deprecated(deprecated_in='1.0', remove_in='2.0', args_mapping={'a': 'b'})\ndef old(a=0, b=0):\n"
                "    return b\n",
                0,
                id="auto-with-mapping",
            ),
            pytest.param(
                "@deprecated(TargetMode.NOTIFY, '1.0', '2.0', message_template='Use `new` instead.')\ndef old(x):\n"
                "    return x\n",
                0,
                id="notify-with-template",
            ),
            pytest.param(
                "@deprecated(True, deprecated_in='1.0', remove_in='2.0', message_template='Use `New`.')\nclass Old:\n"
                "    pass\n",
                # legacy True becomes ARGS_REMAP without a mapping, so the proxy never warns; a change that makes
                # it show the template flips this count to 0
                1,
                id="legacy-true-on-class",
            ),
            pytest.param(
                "class New:\n    pass\n\n@deprecated(target=New, deprecated_in='1.0', remove_in='2.0')\nclass Old:\n"
                "    pass\n",
                0,
                id="class-target-on-class",
            ),
            pytest.param(
                "def new(x):\n    return x\n\n@deprecated(target=new, deprecated_in='1.0', remove_in='2.0')\n"
                "class Old:\n    pass\n",
                1,
                id="function-target-on-class-ignored",
            ),
            pytest.param(
                "class Old:\n    colour = 'red'\n    color = 'red'\n\nLegacy = deprecated_class(deprecated_in='1.0',"
                " remove_in='2.0', attrs_mapping={'color': 'colour'})(Old)\n",
                0,
                id="class-attrs-mapping",
            ),
            pytest.param(
                "def source(x):\n    return x\n\n"
                "old = deprecated_callable(deprecated_in='1.0', remove_in='2.0')(source)\n",
                1,
                id="strict-callable-default-notify",
            ),
            # a non-callable replacement needs an attrs_mapping or a custom message to count as guidance
            pytest.param(
                "NEW = {'a': 1}\n"
                "old = deprecated_instance({'a': 1}, target=NEW, deprecated_in='1.0', remove_in='2.0')\n",
                1,
                id="instance-data-replacement",
            ),
            # a call mapping on a dictionary proxy cannot guide callers
            pytest.param(
                "old = deprecated_instance({}, args_mapping={'old': 'new'}, deprecated_in='1.0', remove_in='2.0')\n",
                1,
                id="noncallable-instance-mapping",
            ),
            # a class-local alias of NOTIFY must not pass as a replacement
            pytest.param(
                "class API:\n    MODE = TargetMode.NOTIFY\n    REPL = MODE\n"
                "    @deprecated(target=REPL, deprecated_in='1.0', remove_in='2.0')\n    def old(self): pass\n",
                1,
                id="class-scope-target-alias",
            ),
        ],
    )
    def test_guidance_matches_import_scan(self, probe_package: Callable[..., Path], body: str, flagged: int) -> None:
        """The static read and the import scan agree on whether each wrapper names a replacement.

        Each case is a different path through the factories' target normalisation: legacy sentinels, the front door's
        inferred mode, a class route that ignores a function target, a proxy whose mapping resolves the mode, a data
        replacement or mapping that cannot forward a call.

        """
        header = (
            "from deprecate import TargetMode, deprecated, deprecated_callable, deprecated_class, "
            "deprecated_instance\n\n"
        )
        pkg = probe_package({"__init__.py": header + body})
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            live = find_deprecation_wrappers(_PKG)
            imported = [f.id for f in _policy_findings(live, _GUIDANCE_ONLY)]
        wrappers = _read_package(pkg)[0]
        # two empty finding lists agree even when a scan misses the wrapper, so both scans must have rows
        assert live
        assert wrappers
        assert [f.id for f in _static_policy_findings(wrappers, _GUIDANCE_ONLY)] == imported
        assert len(imported) == flagged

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

    @pytest.mark.parametrize(
        ("source", "reason"),
        [
            # an instance of a class with __call__ may forward calls, so a data reading would misjudge it
            pytest.param(
                "from deprecate import deprecated_instance\n\nclass Handler:\n    def __call__(self):\n"
                "        return 1\n\n"
                "old = deprecated_instance(Handler(), target=Handler(), deprecated_in='1.0', remove_in='2.0')\n",
                "`target` is `Handler()`, not a literal or a name",
                id="instance-of-callable-class",
            ),
            # only deprecated_instance may take a data target; on @deprecated the runtime rejects a dict
            pytest.param(
                "from deprecate import deprecated\n\n"
                "@deprecated(target={'a': 1}, deprecated_in='1.0', remove_in='2.0')\ndef old(x):\n    return x\n",
                "`target` is `{'a': 1}`, not a literal or a name",
                id="dict-target-of-callable-wrapper",
            ),
            # a factory may return data or a callable, so an argument mapping cannot establish guidance
            pytest.param(
                "from deprecate import deprecated_instance\ndef factory(): return {}\n"
                "old = deprecated_instance(factory(), args_mapping={'old': 'new'}, deprecated_in='1.0', "
                "remove_in='2.0')\n",
                "callability of the proxied object is not settled",
                id="proxied-factory-result",
            ),
            # an imported class-body binding named __call__ makes instances callable
            pytest.param(
                "from deprecate import deprecated_instance\nclass Target:\n    from math import sin as __call__\n"
                "old = deprecated_instance({}, target=Target(), deprecated_in='1.0', remove_in='2.0')\n",
                "`target` is `Target()`, not a literal or a name",
                id="imported-call-method",
            ),
        ],
    )
    def test_unsettled_callability_is_a_gap(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str, reason: str
    ) -> None:
        """A replacement or proxied object that may or may not be callable is reported, not judged.

        ``message-required`` depends on whether calls are forwarded. When the source cannot show it, the wrapper must
        get a gap naming the reason instead of a finding or a silent pass.
        """
        findings = _static_policy_findings(_read_package(_write(tmp_path, {"__init__.py": source}))[0], _GUIDANCE_ONLY)
        assert findings == []
        assert reason in capsys.readouterr().err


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
        ],
    )
    def test_plain_bindings_stay_silent(self, probe_package: Callable[..., Path], source: str, sibling: str) -> None:
        """Keep ordinary aliases and star imports out of strict audit diagnostics.

        A facade shares undecorated helpers or star-imports a name over a plain value of its own.
        Neither case involves a wrapper to audit.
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
            pytest.param(
                f"class API:\n    @{_EXPIRED}\n    def old(self): pass\n    alias = old\n    old = None\n",
                ["API.alias"],
                id="class-member-alias-survives-rebinding",
            ),
            # class lookup falls back to globals, so a class can expose a module-level wrapper as a method
            pytest.param(
                f"@{_EXPIRED}\ndef old(): pass\nclass API:\n    alias = old\n",
                ["API.alias", "old"],
                id="module-wrapper-aliased-into-class",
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

    @pytest.mark.parametrize(
        ("files", "recursive", "expected"),
        [
            # functools.wraps gives a function wrapper the module it was defined in, so the package root skips it;
            # a proxy has no such module, so the root, walked first, claims it
            pytest.param(
                {
                    "__init__.py": "from .core import Old, old_fn\n",
                    "core.py": "from deprecate import deprecated, deprecated_class\n\n"
                    "@deprecated(deprecated_in='1.0', remove_in='2.0')\ndef old_fn(x):\n    return x\n\n"
                    "@deprecated_class(deprecated_in='1.0', remove_in='2.0')\nclass Old:\n    pass\n",
                },
                True,
                [f"{_PKG}:Old", f"{_PKG}.core:old_fn"],
                id="attributed-like-import-scan",
            ),
            # --no-recursive never visits core, so both scans list the re-export under the package
            pytest.param(
                {
                    "__init__.py": "from .core import old_fn\n",
                    "core.py": "from deprecate import deprecated\n\n@deprecated(deprecated_in='1.0', remove_in='2.0')\n"
                    "def old_fn(x):\n    return x\n",
                },
                False,
                [f"{_PKG}:old_fn"],
                id="reported-on-package-without-submodules",
            ),
        ],
    )
    def test_reexport_rows_match_import_scan(
        self, probe_package: Callable[..., Path], files: dict[str, str], recursive: bool, expected: list[str]
    ) -> None:
        """A re-exported wrapper is listed under the same module by both scans.

        A package exposes wrappers from an implementation module. A baseline keyed by module and name must not change
        when a CI job switches to static mode, with or without recursion.

        """
        pkg = probe_package(files)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            imported = _rows(find_deprecation_wrappers(_PKG, recursive=recursive))
        assert _rows(_read_package(pkg, recursive=recursive)[0]) == imported == expected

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
                "`remove_in` is `REMOVE`, not a literal",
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
                    "m.py": f"{_DEP}\nclass API:\n    @{_EXPIRED}\n    def old(self):\n        pass\n\n"
                    "    with open(__file__):\n        def old(self):\n            pass\n"
                },
                "m.py:8: `old` may be rebound by this `with` statement",
                id="class-member-replaced-inside-with",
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
        rebinds, a deprecated class member that an ``if``, ``try`` or ``with`` in the class body may replace (the import
        scan reports it whenever that statement does not run), and a re-export chain longer than the reader follows.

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
        assert "`target` is `Settings.target`, whose attribute value is not settled" in capsys.readouterr().err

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

    @pytest.mark.parametrize(
        "body",
        [
            # a helper class nested in the replacement is callable, the replacement object itself is not
            pytest.param("class Inner:\n        def __call__(self): pass", id="nested-class"),
            # a comprehension variable is local to the comprehension, not a class attribute
            pytest.param("values = [__call__ for __call__ in range(2)]", id="comprehension-variable"),
        ],
    )
    def test_call_name_in_nested_scope_still_needs_message(self, tmp_path: Path, body: str) -> None:
        """A ``__call__`` bound in a scope nested in the class body does not make the class callable.

        A data replacement whose class only mentions ``__call__`` in a nested scope cannot forward a call, so it gives
        callers no migration guidance and the policy check must flag it.
        """
        pkg = _write(
            tmp_path,
            {
                "__init__.py": f"from deprecate import deprecated_instance\nclass Target:\n    {body}\n"
                "old = deprecated_instance({}, target=Target(), deprecated_in='1.0', remove_in='2.0')\n"
            },
        )
        findings = _static_policy_findings(_read_package(pkg)[0], _GUIDANCE_ONLY)
        assert [finding.id for finding in findings] == [f"message-required:{_PKG}:old"]
