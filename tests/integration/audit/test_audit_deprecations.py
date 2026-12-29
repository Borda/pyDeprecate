"""End-to-end tests of ``audit_deprecations``, the typed Python counterpart of ``pydeprecate all``."""

import importlib
import json
import pickle
import subprocess
import sys
import warnings
from collections.abc import Collection, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Optional
from unittest.mock import MagicMock, patch

import pytest

from deprecate.audit import (
    AuditResult,
    Finding,
    FindingRule,
    PolicyRule,
    audit_deprecations,
    find_deprecation_wrappers_static,
)
from tests._helpers import _captured_warnings, _requires_packaging, _write_pkg
from tests.integration.audit._helpers import _REPORT_SCHEMA_FILE, _cli_env, _run_cli

_REPO_ROOT = Path(__file__).resolve().parents[3]
#: A shop package at 2.0: ``pay`` and ``pay_all`` are overdue, ``settle`` maps an argument it does not have.
_SHOP_INIT = """\
from deprecate import deprecated

__version__ = "2.0"


def charge(amount: int) -> int:
    return amount


@deprecated(target=charge, deprecated_in="1.0", remove_in="2.0")
def pay(amount: int) -> int:
    pass


@deprecated(target=charge, deprecated_in="1.0", remove_in="1.5")
def pay_all(amount: int) -> int:
    pass


@deprecated(target=charge, deprecated_in="1.9", remove_in="3.0", args_mapping={"total": "amount"})
def settle(amount: int) -> int:
    pass
"""
#: The ids of the findings in ``_SHOP_INIT`` that need no version of the package.
_VERSION_FREE_IDS = ["invalid-args:shop:settle"]
_EXPIRED_IDS = ["expired:shop:pay", "expired:shop:pay_all"]
#: Writes the pickled result of auditing the test collections to stdout.
_AUDIT_COLLECTIONS = """\
import pickle, sys
from deprecate.audit import audit_deprecations
result = audit_deprecations("tests.collections", current_version="0.5")
sys.stdout.buffer.write(pickle.dumps(result))
"""
_ShopFactory = Callable[..., Path]


@pytest.fixture
def make_shop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_ShopFactory]:
    """Return a factory that writes the importable package ``shop``; its modules are forgotten after the test."""

    def _make_shop(init_body: str = _SHOP_INIT, **submodules: str) -> Path:
        pkg = _write_pkg(tmp_path, "shop", init_body)
        for name, source in submodules.items():
            (pkg / f"{name}.py").write_text(source)
        return pkg

    monkeypatch.syspath_prepend(str(tmp_path))
    yield _make_shop
    for name in [name for name in sys.modules if name == "shop" or name.startswith("shop.")]:
        del sys.modules[name]


def _ids(result: AuditResult) -> list[str]:
    """Return the ids of the findings in the order the result holds them."""
    return [finding.id for finding in result.findings]


def _as_report_record(finding: Finding) -> dict[str, Any]:
    """Return the fields a finding shares with its ``--report-json`` record, in the layout of the report."""
    source = finding.source_file
    # the report names a file relative to the repository it runs in
    location = source and {"file": Path(source).relative_to(_REPO_ROOT).as_posix(), "line": finding.source_line}
    return {
        "id": finding.id,
        "rule": finding.rule.value,
        "check": finding.check,
        "message": finding.message,
        "details": list(finding.details),
        "subject": {name: getattr(finding, name) for name in ("module", "symbol", "api_type", "label")},
        "deprecated_in": finding.deprecated_in,
        "remove_in": finding.remove_in,
        "location": location,
    }


class TestReportParity:
    """The function and ``pydeprecate all`` describe one package with the same findings and gaps."""

    @pytest.mark.subprocess
    @_requires_packaging
    def test_findings_and_gaps_equal_cli_report(self, tmp_path: Path) -> None:
        """Every rule fires on the test collections with the ids, fields and gaps the CLI writes to its report.

        A project moves its gate from ``pydeprecate all`` into its test suite and keeps the baseline ids it accepted.
        Any finding or gap that only one of the two reports would silently change what the gate accepts.
        """
        report_file = tmp_path / "report.json"
        options = ("--version=0.5", "--ignore=", "--baseline=", f"--report-json={report_file}")
        _run_cli("all", "tests.collections", *options, cwd=_REPO_ROOT)
        report = json.loads(report_file.read_text(encoding="utf-8"))
        # a fresh process, as for the CLI: other tests decorate classes of the collections in place
        audited = subprocess.run(
            [sys.executable, "-c", _AUDIT_COLLECTIONS], capture_output=True, check=True, cwd=_REPO_ROOT, env=_cli_env()
        )
        result = pickle.loads(audited.stdout)  # noqa: S301
        # `level` and `path` describe the CLI run, not the finding
        expected = [
            {key: value for key, value in record.items() if key not in ("level", "path")}
            for record in report["findings"]
        ]
        assert {finding.rule for finding in result.findings} == set(FindingRule)
        assert [_as_report_record(finding) for finding in result.findings] == sorted(expected, key=lambda x: x["id"])
        assert list(result.gaps) == [f"{gap['kind']}: {gap['detail']}" for gap in report["gaps"]]
        assert result.version == "0.5"

    def test_rules_equal_report_schema(self) -> None:
        """``FindingRule`` lists exactly the rules the shipped report schema accepts.

        The schema closes the ``rule`` field, so a rule added to the enum alone would make every report that holds
        it invalid for the consumers that validate first.
        """
        schema = json.loads(_REPORT_SCHEMA_FILE.read_text(encoding="utf-8"))
        assert schema["$defs"]["finding"]["properties"]["rule"]["enum"] == [rule.value for rule in FindingRule]

    @pytest.mark.subprocess
    @_requires_packaging
    @pytest.mark.parametrize("target", ["shop", "shop.bootstrap"])
    def test_auto_version_precedes_child_import(self, make_shop: _ShopFactory, target: str) -> None:
        """Both entry points snapshot package version before a child updates it.

        An uninstalled package exposes an initial version on its root. Importing the bootstrap child updates it,
        but that side effect should not change which release an audit uses. The child holds a wrapper of its own, due
        at the updated version, so auditing the child alone also shows which version was taken.
        """
        bootstrap = (
            "import shop\n"
            "from deprecate import deprecated\n"
            'shop.__version__ = "2.0"\n'
            '@deprecated(target=shop.charge, deprecated_in="1.0", remove_in="2.0")\n'
            "def refund(amount: int) -> int:\n"
            "    pass\n"
        )
        source = _SHOP_INIT.replace('__version__ = "2.0"', '__version__ = "1.0"')
        source = source.replace('remove_in="1.5"', 'remove_in="2.0"')
        path = make_shop(source, bootstrap=bootstrap)
        report_file = path.parent / "report.json"
        cli = _run_cli("expiry", target, f"--report-json={report_file}", cwd=path.parent)
        result = audit_deprecations(target, rules=[FindingRule.EXPIRED])
        assert cli.returncode == 0, cli.stderr
        assert json.loads(report_file.read_text(encoding="utf-8"))["findings"] == []
        assert result.version == "1.0"
        assert result.findings == ()


@_requires_packaging
class TestFindings:
    """Findings are typed records with an id that names one wrapper and one rule."""

    def test_cached_dotted_module_needs_no_parent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A dotted module that is already imported is audited although its parent package is not.

        A plugin loader can register ``vendor.ext`` in ``sys.modules`` itself. Importing the missing parent first would
        fail on a module that is ready to be scanned.
        """
        name = "audit_probe_vendor.ext"
        module = ModuleType(name)
        monkeypatch.setitem(sys.modules, name, module)
        result = audit_deprecations(name, rules=[FindingRule.EXPIRED])
        assert result.findings == ()
        assert result.gaps[0].startswith("version not resolved: ")
        assert result.version is None

    @pytest.mark.parametrize("as_object", [pytest.param(False, id="path"), pytest.param(True, id="module-object")])
    def test_detected_version_expires_wrappers(self, make_shop: _ShopFactory, as_object: bool) -> None:
        """Audit a module path or an imported module at the version the package itself declares.

        A test suite audits its own package without pinning a version. The result names the version it was judged
        against, so a reader sees which release made the wrappers overdue.
        """
        make_shop()
        module = importlib.import_module("shop") if as_object else "shop"
        result = audit_deprecations(module)
        assert _ids(result) == [*_EXPIRED_IDS, *_VERSION_FREE_IDS]
        assert (result.gaps, result.version) == ((), "2.0")

    def test_accepted_id_keeps_similar_finding(self, make_shop: _ShopFactory) -> None:
        """Accepting the overdue ``pay`` leaves the overdue ``pay_all`` open.

        A downstream release still needs ``shop.pay``, so the team accepts that one expiry. Matching message text on
        ``shop.pay`` would also hide ``shop.pay_all``, which nobody accepted.
        """
        make_shop()
        result = audit_deprecations("shop", rules=[FindingRule.EXPIRED])
        accepted = {"expired:shop:pay"}
        assert [finding.symbol for finding in result.findings if finding.id not in accepted] == ["pay_all"]

    def test_non_string_version_becomes_none(self, make_shop: _ShopFactory) -> None:
        """A finding of a wrapper with a numeric version holds ``None`` for it, as the report does.

        A decorator accepts ``deprecated_in=1`` although a version is a string. A caller that formats or compares the
        field must not meet a type its annotation excludes.
        """
        make_shop(_SHOP_INIT.replace('deprecated_in="1.9"', "deprecated_in=1"))
        with _captured_warnings():
            result = audit_deprecations("shop", rules=[FindingRule.INVALID_ARGS])
        (finding,) = result.findings
        assert (finding.deprecated_in, finding.remove_in) == (None, "3.0")

    @pytest.mark.parametrize(
        ("rules", "min_grace", "expected"),
        [
            pytest.param([FindingRule.INVALID_ARGS], "0.3", _VERSION_FREE_IDS, id="one-rule"),
            pytest.param({"expired"}, "0.3", _EXPIRED_IDS, id="rule-by-value"),
            pytest.param([PolicyRule.MIN_GRACE], "2.0", ["min-grace:shop:pay", "min-grace:shop:pay_all"], id="policy"),
            pytest.param([FindingRule.MIN_GRACE, "invalid-args"], None, _VERSION_FREE_IDS, id="window-switched-off"),
        ],
    )
    def test_selected_rules(
        self, make_shop: _ShopFactory, rules: Collection[Any], min_grace: Optional[str], expected: list[str]
    ) -> None:
        """Only the selected rules report, and the grace window follows ``min_grace``.

        A project adopts the audit one rule at a time, or asks for a wider grace window than the default; findings of
        the other rules must not fail its test. One wrapper of the shop leaves callers a single minor release, less than
        the default window, so a project that switches the window off must not hear about it either.
        """
        make_shop(_SHOP_INIT.replace('remove_in="1.5"', 'remove_in="1.1"'))
        result = audit_deprecations("shop", rules=rules, min_grace=min_grace)
        assert _ids(result) == expected

    @_requires_packaging
    @pytest.mark.parametrize("scan", [pytest.param("import", id="import"), pytest.param("static", id="static")])
    def test_single_exclude_pattern(self, make_shop: _ShopFactory, scan: str) -> None:
        """One ``exclude`` pattern given as a plain string leaves out only what it matches.

        ``--exclude`` takes one string, so a developer passes the same to the Python functions. Read letter by letter,
        its ``*`` would drop every wrapper and the audit would look clean.
        """
        pkg = make_shop(legacy=_SHOP_INIT)
        if scan == "import":
            modules = {finding.module for finding in audit_deprecations("shop", exclude="*.legacy").findings}
        else:
            modules = {info.module for info in find_deprecation_wrappers_static(pkg, exclude="*.legacy").wrappers}
        assert modules == {"shop"}

    @_requires_packaging
    @patch("deprecate.audit._evaluate._resolve_package_version", side_effect={"shop.billing": "2.0"}.get)
    def test_component_version(self, lookup: MagicMock, make_shop: _ShopFactory) -> None:
        """A component with its own release is judged by its own version, as ``pydeprecate all`` judges it.

        Several distributions share one namespace package, and each has its own version. Reading the version of the
        namespace would compare the deadlines of one component with the release of another.
        """
        make_shop('__version__ = "1.0"\n', billing=_SHOP_INIT)
        result = audit_deprecations("shop.billing", rules=[FindingRule.EXPIRED])
        lookup.assert_called_once_with("shop.billing")
        assert (len(result.findings), result.version) == (2, "2.0")

    def test_text_of_public_enums(self, make_shop: _ShopFactory) -> None:
        """``rule`` and ``check`` print as their plain values on every Python version.

        A test prints ``f"{finding.rule}"`` in its failure message; a CI matrix must not show two spellings of it.
        """
        make_shop()
        (finding,) = audit_deprecations("shop", rules=[FindingRule.INVALID_ARGS]).findings
        assert f"{finding.rule} {finding.check}" == "invalid-args check"


class TestGaps:
    """A part of the audit that did not run is a gap, and every other rule still reports."""

    @_requires_packaging
    def test_silenced_package_with_broken_submodule(self, make_shop: _ShopFactory) -> None:
        """A submodule that cannot be imported is a gap although the package silences every warning.

        One submodule needs an optional dependency the test environment lacks, and the package ignores warnings in its
        ``__init__``. A test that only watches for the ``audit: skipped`` warning passes on a partly audited package.
        """
        silenced = "import warnings\n\nwarnings.filterwarnings('ignore')\n"
        make_shop(silenced + _SHOP_INIT, extra="import shop_optional_dependency\n")
        with _captured_warnings() as caught:
            result = audit_deprecations("shop")
        assert [str(warning.message) for warning in caught if "skipped" in str(warning.message)] == []
        (gap,) = result.gaps
        assert gap.startswith("module not audited: shop.extra: ModuleNotFoundError(")
        assert _ids(result) == [*_EXPIRED_IDS, *_VERSION_FREE_IDS]

    def test_broken_submodule_still_warns(self, make_shop: _ShopFactory) -> None:
        """The scan's own ``UserWarning`` is emitted next to the gap when no filter hides it.

        A developer runs the audit in a console and never prints the gaps; the warning is what tells them.
        """
        make_shop(extra="import shop_optional_dependency\n")
        with pytest.warns(UserWarning, match=r"audit: skipped shop\.extra"):
            result = audit_deprecations("shop", rules=[FindingRule.CHAIN])
        assert len(result.gaps) == 1

    @_requires_packaging
    @pytest.mark.parametrize(
        ("version_line", "gap"),
        [
            pytest.param("", "version not resolved: Cannot check expiry: ", id="no-version"),
            pytest.param('__version__ = "main"', "version not PEP 440: Cannot check expiry: ", id="not-pep440"),
        ],
    )
    def test_unusable_detected_version(self, make_shop: _ShopFactory, version_line: str, gap: str) -> None:
        """Without a usable version only the expiry rule is a gap; its text names the argument to pass.

        An uninstalled checkout has no version metadata, or a build system writes a branch name into ``__version__``.
        Neither is the caller's mistake, so the audit goes on, but it must not read as a clean expiry check.
        """
        make_shop(_SHOP_INIT.replace('__version__ = "2.0"', version_line))
        result = audit_deprecations("shop")
        (found,) = result.gaps
        assert found.startswith(gap)
        assert "current_version" in found
        assert "--version" not in found
        assert (_ids(result), result.version) == (_VERSION_FREE_IDS, None)

    @pytest.mark.parametrize("current_version", [pytest.param("2.0", id="passed"), pytest.param(None, id="detected")])
    def test_missing_packaging(
        self, make_shop: _ShopFactory, monkeypatch: pytest.MonkeyPatch, current_version: Optional[str]
    ) -> None:
        """Without ``packaging`` the two version rules are gaps while configuration and guidance still report.

        The ``[audit]`` extra is missing in one CI job. The rules that compare versions cannot run there, and each
        says so in one line instead of raising and hiding the other findings.
        """
        warn_only = _SHOP_INIT.replace("import deprecated", "import TargetMode, deprecated")
        make_shop(warn_only.replace("target=charge", "target=TargetMode.NOTIFY", 1))
        monkeypatch.setitem(sys.modules, "packaging.version", None)
        result = audit_deprecations("shop", current_version)
        assert _ids(result) == [*_VERSION_FREE_IDS, "message-required:shop:pay"]
        assert [gap.partition(": ")[0] for gap in result.gaps] == ["packaging missing", "packaging missing"]
        assert not any("\n" in gap for gap in result.gaps)
        assert result.version is None

    @_requires_packaging
    def test_invalid_removal_version_is_one_gap(self, make_shop: _ShopFactory) -> None:
        """A wrapper whose ``remove_in`` is no version is named once, although two rules skip it.

        A typo in ``remove_in`` stops both the expiry and the grace-window rule for that wrapper. One gap per wrapper
        and reason keeps the list as short as the CLI prints it.
        """
        make_shop(_SHOP_INIT.replace('remove_in="2.0"', 'remove_in="soon"'))
        with pytest.warns(UserWarning, match="unparsable `remove_in`"):
            result = audit_deprecations("shop")
        (gap,) = result.gaps
        assert gap.startswith("remove_in not PEP 440: ")
        assert "shop.pay" in gap
        assert _ids(result) == ["expired:shop:pay_all", *_VERSION_FREE_IDS]

    @_requires_packaging
    def test_expiry_warning_error_propagates(self, make_shop: _ShopFactory, monkeypatch: pytest.MonkeyPatch) -> None:
        """A warning hook failure for one bad deadline must surface as the hook's error.

        An integration can route warnings to its own telemetry. If that renderer fails, expiry has not determined
        whether the package is clean and should surface the failure to its caller.
        """

        def _failing_renderer(message: Warning, *_args: object, **_kwargs: object) -> None:
            if "its expiry cannot be checked" in str(message):
                raise ValueError("renderer failed")

        make_shop(_SHOP_INIT.replace('remove_in="2.0"', 'remove_in="soon"'))
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            monkeypatch.setattr(warnings, "showwarning", _failing_renderer)
            with pytest.raises(ValueError, match="renderer failed"):
                audit_deprecations("shop", current_version="3.0", rules=[FindingRule.EXPIRED])

    @patch("deprecate.audit._evaluate._resolve_package_version")
    def test_unselected_expiry_looks_up_no_version(self, lookup: MagicMock, make_shop: _ShopFactory) -> None:
        """A selection without ``EXPIRED`` neither searches for a version nor reports a missing one.

        A project without version metadata checks only its wrapper configuration; a gap about a version no rule reads
        would fail its test for nothing.
        """
        make_shop()
        result = audit_deprecations("shop", rules=[FindingRule.INVALID_ARGS, FindingRule.CHAIN])
        lookup.assert_not_called()
        assert (_ids(result), result.gaps, result.version) == (_VERSION_FREE_IDS, (), None)


class TestInvalidCalls:
    """A mistake in the call raises, so it never reads as a clean audit."""

    @pytest.mark.parametrize(
        ("arguments", "message"),
        [
            pytest.param({"current_version": "soon"}, "soon", marks=_requires_packaging, id="version-not-pep440"),
            pytest.param({"min_grace": "later"}, "later", id="bad-window"),
            pytest.param({"rules": ["expird"]}, "expird", id="unknown-rule"),
            pytest.param({"rules": []}, "rules", id="empty-selection"),
            pytest.param({"rules": ["min-grace"], "min_grace": None}, "rules", id="only-rule-switched-off"),
            pytest.param(
                {"rules": ["min-grace"], "min_grace": dict.fromkeys(["function", "class", "instance", "module"])},
                "rules",
                id="only-rule-off-per-kind",
            ),
        ],
    )
    def test_bad_argument(self, arguments: dict[str, Any], message: str) -> None:
        """A bad version, window or rule is refused before the package is imported.

        A typo in a CI configuration must stop the job. An empty selection is refused as well, since it evaluates
        nothing and its empty result would look clean.
        """
        with pytest.raises(ValueError, match=message):
            audit_deprecations("shop_that_does_not_exist", **arguments)

    @pytest.mark.parametrize(
        ("target", "named"),
        [
            pytest.param(json.dumps, "the function `dumps`", id="function"),
            pytest.param(Path, "type", id="class"),
        ],
    )
    def test_target_that_is_no_module_is_refused(self, target: object, named: str) -> None:
        """A function or class imported in place of its module raises, and the error says what was passed.

        ``from shop import checkout`` can bind a function where the author meant the submodule of that name. A scan of
        it finds nothing, so a CI audit would read as clean.
        """
        with pytest.raises(TypeError, match=f"expects a module or its dotted path, got {named}"):
            audit_deprecations(target, rules=[FindingRule.INVALID_ARGS])

    def test_unimportable_package(self) -> None:
        """A package that cannot be imported raises its import error, as in every ``validate_*`` function.

        A renamed package or a broken environment leaves nothing to audit, so there is no partial result to return.
        """
        with pytest.raises(ModuleNotFoundError, match="shop_that_does_not_exist"):
            audit_deprecations("shop_that_does_not_exist")

    def test_static_result(self, make_shop: _ShopFactory) -> None:
        """A static scan result is refused, and the error names the two validators that accept one.

        Static rows carry no configuration checks, so auditing them would report no finding and no gap for the rules
        that never ran.
        """
        scan = find_deprecation_wrappers_static(make_shop())
        with pytest.raises(TypeError, match=r"validate_deprecation_expiry.*validate_deprecation_policy"):
            audit_deprecations(scan)
