"""Test the audit module functions."""

import importlib
import importlib.metadata
import importlib.util
import inspect
import pkgutil
import re
import sys
import types
import warnings
from pathlib import Path
from typing import Any, Callable, Union
from unittest.mock import MagicMock, patch

import pytest

import tests
import tests.collections.api_deprecated.core as proxy_module
import tests.collections.chains as chain_module
import tests.collections.misconfigured as sample_module
from deprecate import (
    DeprecatedCallableInfo,
    TableStyle,
    __version__,
    find_deprecated_callables,
    validate_deprecated_callable,
    validate_deprecation_expiry,
)
from deprecate._types import DeprecationConfig
from deprecate.audit import (
    ChainType,
    DeprecationWrapperInfo,
    find_deprecation_wrappers,
    generate_deprecation_table,
    validate_deprecation_chains,
    validate_deprecation_policy,
    validate_deprecation_wrapper,
    validate_mapping_compatibility,
)
from tests._helpers import _captured_warnings, _requires_packaging, _write_pkg

# Check if packaging is available for version comparison tests

# Source for a healthy submodule of a scan-target package (one-off mechanical fixture written to tmp_path).
_GOOD_SUBMODULE_SRC = """\
from deprecate import deprecated


def new_fn(x: int) -> int:
    return x


@deprecated(target=new_fn, deprecated_in="1.0", remove_in="9.0", args_mapping={"old": "x"})
def old_fn(old: int) -> int:
    pass
"""

# Package shipped under a distribution name that differs from its import name and without ``__version__``
# (written to a tmp site directory next to a matching ``*.dist-info``); its wrapper is overdue at the dist's 3.0.
_DIST_MAPPED_PKG = "uninstalled_dist_mapped_pkg"
_DIST_MAPPED_SRC = """\
from deprecate import deprecated


def new_fn(x: int) -> int:
    return x


@deprecated(target=new_fn, deprecated_in="1.0", remove_in="2.0")
def old_fn(x: int) -> int:
    pass
"""


def _module_holding(module_name: str, **members: Any) -> types.ModuleType:  # noqa: ANN401
    """Build an in-memory module that owns ``members``.

    A scan attributes a wrapper to its defining module and drops re-exports, so each member's ``__module__`` is set to
    the fake module's name.
    """
    module = types.ModuleType(module_name)
    for name, member in members.items():
        member.__module__ = module_name
        setattr(module, name, member)
    return module


class TestValidateDeprecatedWrapper:
    """Tests for validate_deprecation_wrapper()."""

    @pytest.mark.parametrize(
        ("wrapper", "findings"),
        # findings: (invalid_args, empty_args_mapping, identity_args_mapping, self_reference, no_effect)
        [
            # args_mapping names a parameter that the function signature does not have
            pytest.param(
                sample_module.invalid_args_deprecation,
                (["nonexistent_arg"], False, [], False, False),
                id="invalid-args",
            ),
            # a self-deprecation with an empty or ``None`` mapping changes nothing for the caller
            pytest.param(sample_module.empty_mapping_deprecation, ([], True, [], False, True), id="empty-mapping"),
            pytest.param(sample_module.none_mapping_deprecation, ([], True, [], False, True), id="none-mapping"),
            # key == value renames an argument to itself
            pytest.param(
                sample_module.identity_mapping_deprecation, ([], False, ["arg1"], False, True), id="single-identity"
            ),
            pytest.param(
                sample_module.all_identity_mapping_deprecation,
                ([], False, ["arg1", "arg2"], False, True),
                id="all-identity",
            ),
            # the non-identity entries still have an effect
            pytest.param(
                sample_module.partial_identity_mapping_deprecation,
                ([], False, ["arg1"], False, False),
                id="partial-identity",
            ),
            # only a target pointing back at the wrapped function itself makes the wrapper ineffective
            pytest.param(sample_module.self_referencing_deprecation, ([], False, [], True, True), id="self-reference"),
            pytest.param(proxy_module.depr_accuracy_target, ([], False, [], False, False), id="different-target"),
            pytest.param(proxy_module.decorated_pow_self, ([], False, [], False, False), id="valid-deprecation"),
        ],
    )
    def test_reports_mapping_and_target_findings(self, wrapper: Callable[..., object], findings: tuple) -> None:
        """Each way a wrapper can be ineffective or wrongly mapped sets its own field, and only that field.

        A maintainer audits one wrapper in a test suite; a healthy wrapper comes back with every finding clear, and a
        broken one names what to fix.
        """
        result = validate_deprecation_wrapper(wrapper)
        assert isinstance(result, DeprecationWrapperInfo)
        assert (
            result.invalid_args,
            result.empty_args_mapping,
            result.identity_args_mapping,
            result.self_reference,
            result.no_effect,
        ) == findings

    def test_proxy_function_name_is_source_not_target(self) -> None:
        """validate_deprecation_wrapper reports the deprecated source name, not the target's name.

        Proxy objects route ``__name__`` through ``__getattr__`` → target class, so ``getattr(proxy, "__name__")``
        returns the *target's* name.  The audit function must read ``dep_info.name`` (always set by the proxy at
        decoration time) to avoid reporting the wrong callable name.

        """
        result = validate_deprecation_wrapper(proxy_module.DeprecatedColorEnum)
        assert result.function == "DeprecatedColorEnum"
        # Confirm the proxy leaks the wrong __name__ via __getattr__:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            assert proxy_module.DeprecatedColorEnum.__name__ == "ColorEnum"
        assert result.function != getattr(result.deprecated_info.target, "__name__", None)

    def test_no_deprecated_attr(self) -> None:
        """Non-decorated callable raises ValueError."""

        def plain_function(x: int) -> int:
            return x

        with pytest.raises(ValueError, match="missing or invalid `__deprecation_config__`"):
            validate_deprecation_wrapper(plain_function)


class TestMisconfiguredTarget:
    """Tests for the misconfigured_target field in validate_deprecation_wrapper()."""

    @pytest.mark.parametrize(
        ("wrapper", "misconfigured"),
        [
            # legacy ``target=False`` stays flagged even after normalisation
            pytest.param(sample_module.target_false_deprecation, True, id="target-false"),
            pytest.param(sample_module.whole_with_mapping_deprecation, True, id="whole-with-mapping"),
            pytest.param(sample_module.whole_with_args_extra_deprecation, True, id="whole-with-args-extra"),
            pytest.param(sample_module.args_only_no_mapping_deprecation, True, id="args-only-without-mapping"),
            pytest.param(sample_module.whole_clean_deprecation, False, id="whole-clean"),
            pytest.param(sample_module.args_only_clean_deprecation, False, id="args-only-clean"),
            # self-deprecation that renames one argument within the same function
            pytest.param(proxy_module.decorated_pow_self, False, id="args-remap-self"),
        ],
    )
    def test_flag_follows_declared_target(self, wrapper: Callable[..., object], misconfigured: bool) -> None:
        """The flag follows what the author declared as target.

        A ``TargetMode`` combined with arguments it cannot use, and the legacy ``target=False``, are flagged as
        ``misconfigured_target=True``. Correctly configured ``TargetMode`` wrappers are not.
        """
        result = validate_deprecation_wrapper(wrapper)
        assert result.misconfigured_target is misconfigured


class TestValidateDeprecatedWrapperCallableProxy:
    """validate_deprecation_wrapper with deprecated_class and deprecated_instance proxies."""

    @pytest.mark.parametrize(
        ("proxy_obj", "fn_name", "target_name", "mapping"),
        [
            pytest.param(
                proxy_module.DeprecatedColorEnum, "DeprecatedColorEnum", "ColorEnum", None, id="class-enum-with-target"
            ),
            pytest.param(
                proxy_module.DeprecatedColorDataClass,
                "DeprecatedColorDataClass",
                "NewDataClass",
                None,
                id="class-dataclass-with-target",
            ),
            # constructor arguments renamed or dropped through ``args_mapping``
            pytest.param(
                proxy_module.MappedColorEnum, "MappedColorEnum", "ColorEnum", {"val": "value"}, id="class-enum-mapped"
            ),
            pytest.param(
                proxy_module.MappedDataClass,
                "MappedDataClass",
                "NewDataClass",
                {"name": "label", "count": "total"},
                id="class-dataclass-mapped",
            ),
            pytest.param(
                proxy_module.MappedDropArgDataClass,
                "MappedDropArgDataClass",
                "NewDataClass",
                {"legacy_flag": None, "name": "label"},
                id="class-dataclass-dropped-arg",
            ),
            # An omitted target with no mapping stays ``None``: ``TargetMode.NOTIFY`` is reserved for an explicit
            # caller choice, and the ``TargetMode.AUTO`` default resolves before the proxy is built.
            pytest.param(proxy_module.WarnOnlyColorEnum, "WarnOnlyColorEnum", None, None, id="class-warn-only"),
            # no ``name=`` passed, so ``deprecated_instance`` reports the wrapped type name
            pytest.param(proxy_module.depr_config_dict, "dict", None, None, id="instance-uses-type-name"),
            # ``read_only`` is a runtime concern of the proxy and does not change the audit result
            pytest.param(proxy_module.depr_config_dict_read_only, "dict", None, None, id="instance-read-only"),
        ],
    )
    def test_healthy_proxy_reports_metadata_without_findings(
        self,
        proxy_obj: Any,  # noqa: ANN401
        fn_name: str,
        target_name: Union[str, None],
        mapping: Union[dict, None],
    ) -> None:
        """A healthy class or instance proxy reports its own name, target and mapping, and no finding.

        A maintainer audits a package that kept an old enum, dataclass or settings object alive through
        ``deprecated_class`` or ``deprecated_instance``. The audit must expose the configuration unchanged and not
        flag a working proxy as self-referencing, identity-mapped or without effect.
        """
        result = validate_deprecation_wrapper(proxy_obj)
        assert result.function == fn_name
        assert result.deprecated_info.deprecated_in == "1.0"
        assert result.deprecated_info.remove_in == "2.0"
        assert getattr(result.deprecated_info.target, "__name__", None) == target_name
        assert result.deprecated_info.args_mapping == mapping
        assert result.empty_args_mapping is (mapping is None)
        assert result.identity_args_mapping == []
        assert result.self_reference is False
        assert result.no_effect is False  # even without a target the proxy still warns
        assert result.chain_type is None

    @pytest.mark.parametrize(
        ("proxy_obj", "fn_name", "has_target", "has_mapping", "invalid_args"),
        [
            # deprecated_class — no args_mapping
            (proxy_module.DeprecatedColorEnum, "DeprecatedColorEnum", True, False, []),
            (proxy_module.DeprecatedColorDataClass, "DeprecatedColorDataClass", True, False, []),
            # has_target=False: an omitted target stays None — NOTIFY is recorded only when explicit
            (proxy_module.WarnOnlyColorEnum, "WarnOnlyColorEnum", False, False, []),
            # deprecated_class — with args_mapping: signature check is skipped for proxies → invalid_args == []
            (proxy_module.MappedColorEnum, "MappedColorEnum", True, True, []),
            (proxy_module.MappedDataClass, "MappedDataClass", True, True, []),
            (proxy_module.MappedDropArgDataClass, "MappedDropArgDataClass", True, True, []),
            # deprecated_instance — no args_mapping
            (proxy_module.depr_config_dict, "dict", False, False, []),
            (proxy_module.depr_config_dict_read_only, "dict", False, False, []),
            # deprecated_instance — replacement object / attribute renames
            (proxy_module.depr_retry_settings, "depr_retry_settings", True, False, []),
            (proxy_module.depr_theme_settings, "depr_theme_settings", True, False, []),
        ],
    )
    def test_all_proxy_types_pass_basic_validation(
        self,
        proxy_obj: Any,  # noqa: ANN401
        fn_name: str,
        has_target: bool,
        has_mapping: bool,
        invalid_args: list,
    ) -> None:
        """All 10 proxy objects (6 deprecated_class + 4 deprecated_instance) pass validate_deprecation_wrapper.

        Verifies the unified DeprecationConfig schema — function name, version fields, and chain_type — for every proxy
        variant. Proxy __call__ is (*args, **kwargs) so the signature check is skipped and invalid_args is always [] for
        proxy objects.

        """
        result = validate_deprecation_wrapper(proxy_obj)
        assert result.function == fn_name
        assert result.deprecated_info.deprecated_in == "1.0"
        assert result.deprecated_info.remove_in == "2.0"
        assert result.invalid_args == invalid_args
        assert result.chain_type is None
        assert (result.deprecated_info.target is not None) == has_target
        assert (result.deprecated_info.args_mapping is not None) == has_mapping


class TestFindDeprecatedWrappers:
    """Tests for find_deprecation_wrappers()."""

    def test_finds_decorated_functions(self) -> None:
        """Scans a module and returns DeprecationWrapperInfo for every @deprecated function."""
        results = find_deprecation_wrappers(sample_module, recursive=False)
        assert len(results) > 0
        assert all(isinstance(r, DeprecationWrapperInfo) for r in results)
        func_names = [r.function for r in results]
        assert "invalid_args_deprecation" in func_names
        assert "empty_mapping_deprecation" in func_names
        assert "identity_mapping_deprecation" in func_names

    def test_detects_no_effect_wrappers(self) -> None:
        """Identifies zero-impact wrappers via empty_args_mapping and identity_args_mapping fields."""
        by_name = {r.function: r for r in find_deprecation_wrappers(sample_module, recursive=False)}
        assert by_name["empty_mapping_deprecation"].empty_args_mapping is True
        assert "arg1" in by_name["identity_mapping_deprecation"].identity_args_mapping

    def test_rows_are_located_in_their_defining_file(self) -> None:
        """Every row of a scanned module is located in an existing file, except data objects, which have none.

        CI annotations and code-scanning results need a file and line for each finding. A wrapper defined elsewhere and
        imported into the scanned module is located where it is defined; a ``deprecated_instance`` row is not located.

        """
        rows = find_deprecation_wrappers("tests.collections.api_deprecated.core", recursive=False)
        located = [row for row in rows if row.api_type != "data"]
        assert located
        assert all(row.source_file is not None and Path(row.source_file).is_file() for row in located)
        assert all(row.source_line is not None and row.source_line > 0 for row in located)
        assert {(row.source_file, row.source_line) for row in rows if row.api_type == "data"} == {(None, None)}

    @pytest.mark.parametrize(
        "recursive",
        [
            # the walk visits both the defining submodule and the re-exporting ``__init__``
            pytest.param(True, id="recursive"),
            # the only pass is the top-level module, so the defining submodule is never visited
            pytest.param(False, id="top-level-only"),
        ],
    )
    def test_reexported_wrappers_counted_once(self, recursive: bool) -> None:
        """A wrapper re-exported through a package ``__init__`` is reported exactly once.

        pyDeprecate defines its own deprecated back-compat shims (``find_deprecated_callables``,
        ``validate_deprecated_callable``, ``DeprecatedCallableInfo``) in ``deprecate.audit`` and re-exports them from
        ``deprecate/__init__.py``. A recursive self-scan must not double-count them, or an expiry gate or report would
        show every re-exported wrapper twice; a ``recursive=False`` scan of the package surface must not attribute
        them to the unvisited submodule and drop them.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            names = [r.function for r in find_deprecation_wrappers("deprecate", recursive=recursive)]

        assert names.count("find_deprecated_callables") == 1
        assert names.count("validate_deprecated_callable") == 1
        assert names.count("DeprecatedCallableInfo") == 1

    def test_results_groupable_by_issue_type(self) -> None:
        """Results can be filtered by invalid_args, empty_args_mapping, and identity_args_mapping."""
        results = find_deprecation_wrappers(sample_module, recursive=False)
        assert len([r for r in results if r.invalid_args]) > 0
        assert len([r for r in results if r.empty_args_mapping]) > 0

    def test_discovers_proxy_based_deprecations(self) -> None:
        """Proxy-based deprecations are discoverable with correct names and metadata."""
        by_name = {r.function: r for r in find_deprecation_wrappers(proxy_module, recursive=False)}
        assert "depr_config_dict" in by_name
        assert "DeprecatedColorEnum" in by_name
        assert getattr(by_name["DeprecatedColorEnum"].deprecated_info.target, "__name__", None) == "ColorEnum"
        assert by_name["MappedColorEnum"].deprecated_info.args_mapping == {"val": "value"}
        # deprecated_class on dataclass
        assert getattr(by_name["DeprecatedColorDataClass"].deprecated_info.target, "__name__", None) == "NewDataClass"
        assert by_name["MappedDataClass"].deprecated_info.args_mapping == {"name": "label", "count": "total"}

    def test_discovers_proxy_without_target_and_drop_mapping(self) -> None:
        """Proxy deprecations without targets and with dropped args are discoverable.

        An omitted, no-mapping ``target`` stays ``None`` in audit metadata — ``TargetMode.NOTIFY`` is
        recorded only when explicitly chosen.
        """
        by_name = {r.function: r for r in find_deprecation_wrappers(proxy_module, recursive=False)}
        assert by_name["WarnOnlyColorEnum"].deprecated_info.target is None
        assert by_name["WarnOnlyColorEnum"].deprecated_info.remove_in == "2.0"
        assert by_name["MappedDropArgDataClass"].deprecated_info.args_mapping == {"legacy_flag": None, "name": "label"}
        assert "depr_config_dict_read_only" in by_name

    def test_instance_proxy_function_name_comes_from_variable_not_type(self) -> None:
        """find_deprecation_wrappers reports the module variable name, not dep_info.name.

        ``deprecated_instance`` stores the wrapped type name (``"dict"``) in ``dep_info.name``, but the scanner
        overrides ``function`` with the attribute name from ``inspect.getmembers``. Calling
        ``validate_deprecation_wrapper`` directly uses ``dep_info.name`` instead.

        """
        # Direct validation: uses dep_info.name → "dict" (wrapped type)
        direct = validate_deprecation_wrapper(proxy_module.depr_config_dict)
        assert direct.function == "dict"
        # Module scan: overrides function with the attribute name
        by_name = {r.function: r for r in find_deprecation_wrappers(proxy_module, recursive=False)}
        assert "depr_config_dict" in by_name
        assert by_name["depr_config_dict"].deprecated_info.name == "dict"

    def test_include_members_discovers_deprecated_class_members(self) -> None:
        """Optional member scanning includes deprecated methods and constructors."""
        by_name = {
            r.function: r for r in find_deprecation_wrappers(proxy_module, recursive=False, include_members=True)
        }
        assert "ServiceCls.old_warn_method" in by_name
        assert "ServiceCls.old_redirect_method" in by_name
        assert "PastCls.__init__" in by_name

    def test_scan_class_no_recursion_on_self_referential_class(self) -> None:
        """Member scanning terminates and finds exactly one result on a self-referential class."""
        mod = _module_holding("selfref_test_module", SelfRef=proxy_module.make_self_referential_class())

        result = find_deprecation_wrappers(mod, include_members=True, recursive=False)
        assert len(result) == 1
        assert result[0].function == "SelfRef.old_compute"

    @pytest.mark.parametrize(
        "scan",
        [
            pytest.param(find_deprecation_wrappers, id="find-wrappers"),
            pytest.param(validate_deprecation_expiry, id="expiry-auto-version"),
            pytest.param(validate_deprecation_chains, id="chains"),
            pytest.param(generate_deprecation_table, id="table"),
        ],
    )
    def test_function_instead_of_module_is_refused(self, scan: Callable[..., Any]) -> None:
        """Passing a function where a module belongs raises instead of reporting a clean scan.

        A test that imports the wrong name, such as the deprecated function instead of its module, used to get an empty
        result and passed although nothing was audited.

        """
        with pytest.raises(TypeError, match="module or its dotted path, got the function `depr_make_new_cls`"):
            scan(proxy_module.depr_make_new_cls)

    @patch.object(inspect, "getattr_static", side_effect=TypeError("bad module"))
    def test_scan_handles_uninspectable_module(self, mock_getattr_static: MagicMock) -> None:
        """A module whose members cannot be inspected is reported as not scanned rather than crashing the audit.

        An expiry gate that only got an empty result would pass although nothing in the module was checked, so the scan
        has to say which module it skipped and why.

        """
        gap = rf"audit: skipped {re.escape(proxy_module.__name__)}: cannot inspect module members: .*bad module"
        with pytest.warns(UserWarning, match=gap):
            results = find_deprecation_wrappers(proxy_module, recursive=False)
        assert results == []

    @patch.object(pkgutil, "iter_modules", side_effect=OSError("no walk"))
    def test_recursive_scan_warns_when_iter_modules_errors(self, mock_iter_modules: MagicMock) -> None:
        """Recursive scan keeps the top-level results and warns when ``pkgutil.iter_modules`` raises.

        A package directory that cannot be listed (permissions, a vanished mount) stops the submodule walk
        before any submodule is imported. The gate must still return what the top module yielded and say why
        the walk ended, instead of silently reporting a partial tree as if it were complete.
        """
        # `tests` has __path__ so the recursive branch is entered.
        with pytest.warns(UserWarning, match=r"audit: submodule walk of tests stopped early: OSError\('no walk'\)"):
            results = find_deprecation_wrappers(tests, recursive=True)
        assert isinstance(results, list)

    def test_recursive_scan_skips_submodule_failing_import(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A submodule raising a non-ImportError at import time is skipped with a warning; the scan continues.

        Optional-dependency submodules commonly raise ``RuntimeError`` (missing driver), ``OSError``, or
        ``KeyError`` (env lookup) from module-level code. A CI expiry gate scanning the whole package must
        still report wrappers from healthy submodules instead of aborting with an error unrelated to
        deprecation — or worse, training teams to ``|| true`` the gate.

        """
        pkg = tmp_path / "brokenscan_pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "good.py").write_text(_GOOD_SUBMODULE_SRC)
        (pkg / "bad.py").write_text('raise RuntimeError("boom at import")\n')
        monkeypatch.syspath_prepend(str(tmp_path))

        with pytest.warns(UserWarning, match=r"audit: skipped brokenscan_pkg\.bad"):
            results = find_deprecation_wrappers("brokenscan_pkg", recursive=True)

        assert "old_fn" in {r.function for r in results}

    def test_excluded_subtree_is_never_imported(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """An excluded package is skipped without being imported, so its import-time failure never surfaces.

        A test-fixture or optional-backend package that blows up at import time is the reason a project excludes
        it; if the walk imported it before deciding to skip, the exclusion would still emit the ``audit: skipped``
        warning and pay the import cost it was meant to avoid.
        """
        pkg = tmp_path / "exclscan_pkg"
        (pkg / "tests").mkdir(parents=True)
        (pkg / "__init__.py").write_text("")
        (pkg / "good.py").write_text(_GOOD_SUBMODULE_SRC)
        (pkg / "tests" / "__init__.py").write_text('raise RuntimeError("fixtures must not be imported")\n')
        (pkg / "tests" / "fixtures.py").write_text(_GOOD_SUBMODULE_SRC)
        monkeypatch.syspath_prepend(str(tmp_path))

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            results = find_deprecation_wrappers("exclscan_pkg", recursive=True, exclude=["exclscan_pkg.tests"])

        assert {r.module for r in results} == {"exclscan_pkg.good"}
        assert "exclscan_pkg.tests" not in sys.modules

    @pytest.mark.parametrize(
        "pattern",
        [
            pytest.param("exclscan2_pkg.legacy_api", id="exact-name"),
            pytest.param("*.legacy*", id="glob"),
        ],
    )
    def test_exclude_pattern_drops_matching_module(
        self, pattern: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A pattern over the full dotted module name removes that module's wrappers and nothing else.

        Both spellings a project reaches for — the exact dotted name and a glob — have to select the same module,
        so the ``pyproject.toml`` list can be written either way.
        """
        pkg = tmp_path / "exclscan2_pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        (pkg / "good.py").write_text(_GOOD_SUBMODULE_SRC)
        (pkg / "legacy_api.py").write_text(_GOOD_SUBMODULE_SRC)
        monkeypatch.syspath_prepend(str(tmp_path))

        results = find_deprecation_wrappers("exclscan2_pkg", recursive=True, exclude=[pattern])

        assert {r.module for r in results} == {"exclscan2_pkg.good"}

    def test_empty_deprecated_in_flag_reported_via_find(self) -> None:
        """find_deprecation_wrappers sets empty_deprecated_in=True for wrappers with no version."""
        by_name = {r.function: r for r in find_deprecation_wrappers(sample_module, recursive=False)}
        assert "no_version_deprecation" in by_name
        assert by_name["no_version_deprecation"].empty_deprecated_in is True
        assert by_name["no_version_deprecation"].deprecated_info.deprecated_in == ""


@pytest.fixture(scope="module")
def chain_issues() -> list[DeprecationWrapperInfo]:
    """Run validate_deprecation_chains once for the chain tests below and share the result."""
    return validate_deprecation_chains(chain_module, recursive=False)


class TestValidateDeprecationChains:
    """Tests for validate_deprecation_chains()."""

    @pytest.mark.parametrize(
        ("fn_name", "expected_chain_type"),
        [
            pytest.param("caller_sum_via_depr_sum", ChainType.TARGET, id="one-hop-sum"),
            pytest.param("caller_acc_via_depr_map", ChainType.TARGET, id="one-hop-mapped"),
            # data alias whose replacement is itself a deprecated data alias
            pytest.param("chain_outer_settings", ChainType.TARGET, id="data-alias"),
            # A → B → C → final: detection reads only the immediate target, so depth must not hide the outermost hop
            pytest.param("caller_three_hop_sum", ChainType.TARGET, id="three-hop"),
        ],
    )
    def test_detects_target_chain(self, chain_issues: list, fn_name: str, expected_chain_type: ChainType) -> None:
        """Deprecated wrapper whose target is itself deprecated is flagged as TARGET chain."""
        by_name = {i.function: i for i in chain_issues}
        assert fn_name in by_name
        assert by_name[fn_name].chain_type is expected_chain_type

    def test_detects_chain_with_composed_arg_mappings(self, chain_issues: list) -> None:
        """Chain wrapper that also carries its own args_mapping exposes both facts."""
        by_name = {i.function: i for i in chain_issues}
        info = by_name["caller_acc_comp_depr_map"]
        assert info.chain_type is ChainType.TARGET
        assert info.deprecated_info.args_mapping == {"predictions": "preds", "labels": "truth"}

    @pytest.mark.parametrize(
        "fn_pattern",
        [
            "caller_stacked_args_map",
            "caller_pow_via_self_depr",
            "caller_stacked_args_enum_enum",
            "caller_stacked_args_legacy_enum",
            "caller_stacked_args_enum_legacy",
        ],
    )
    def test_detects_stacked_chain(self, chain_issues: list, fn_pattern: str) -> None:
        """Stacked arg-mapping decorators or self-deprecation targets are flagged as STACKED."""
        matched = [i for i in chain_issues if fn_pattern in i.function]
        assert len(matched) > 0
        assert matched[0].chain_type is ChainType.STACKED

    def test_no_warning_for_clean_target(self, chain_issues: list) -> None:
        """Wrapper pointing directly to a non-deprecated target is not reported."""
        assert all("caller_sum_direct" not in i.function for i in chain_issues)

    def test_data_chain_reports_outer_alias_only(self, chain_issues: list) -> None:
        """A data-object chain is reported once, on the alias that points at another deprecated alias.

        ``chain_inner_settings`` serves a plain dict, so it is not itself a chain; only ``chain_outer_settings`` is,
        because callers of the outer name hop through a second deprecated object.

        """
        functions = {i.function for i in chain_issues}
        assert ("chain_outer_settings" in functions, "chain_inner_settings" in functions) == (True, False)

    def test_returns_list_of_infos(self, chain_issues: list) -> None:
        """Return value is a non-empty list of DeprecationWrapperInfo with chain_type set."""
        assert isinstance(chain_issues, list)
        assert len(chain_issues) > 0
        assert all(isinstance(i, DeprecationWrapperInfo) and i.chain_type is not None for i in chain_issues)

    @pytest.mark.parametrize(
        "wrapper",
        [
            pytest.param(proxy_module.ChainedProxyColorEnum, id="detects_proxy_to_proxy_chain"),
            pytest.param(proxy_module.depr_func_targeting_proxy, id="detects_function_to_proxy_chain"),
        ],
    )
    def test_detects_chain_ending_in_proxy(self, wrapper: Callable[..., object]) -> None:
        """A wrapper whose target is a proxy is flagged as TARGET chain.

        This holds for a ``deprecated_class`` proxy whose target is itself a proxy, and for a ``@deprecated``
        function whose target is a proxy.
        """
        result = validate_deprecation_wrapper(wrapper)
        assert result.chain_type is ChainType.TARGET

    def test_chains_scan_includes_proxies(self) -> None:
        """validate_deprecation_chains finds proxy-based chains when scanning a module."""
        chains = validate_deprecation_chains(proxy_module, recursive=False)
        by_name = {i.function: i for i in chains}
        assert "ChainedProxyColorEnum" in by_name
        assert "depr_func_targeting_proxy" in by_name
        assert by_name["ChainedProxyColorEnum"].chain_type is ChainType.TARGET
        assert by_name["depr_func_targeting_proxy"].chain_type is ChainType.TARGET

    def test_member_chain_reported_by_default(self, chain_issues: list) -> None:
        """A stacked chain on a class method is reported without opting in.

        Class members are part of the default scan of every audit function, so a method that stacks two remapping
        layers is a chain like its module-level twin; the chain gate must not silently skip it.

        """
        by_name = {i.function: i for i in chain_issues}
        assert by_name["StackedRemapMethodHolder.scale"].chain_type is ChainType.STACKED

    def test_member_chain_skipped_without_members(self) -> None:
        """``include_members=False`` limits the chain check to module-level wrappers.

        A project that gates only its module-level API — the same scope it already picks for expiry or policy with
        ``include_members=False`` — must get the same scope from the chain check instead of a stray member finding.

        """
        issues = validate_deprecation_chains(chain_module, recursive=False, include_members=False)
        functions = {i.function for i in issues}
        assert "StackedRemapMethodHolder.scale" not in functions
        assert "caller_stacked_args_enum_enum" in functions


class TestIncludeMembersParameter:
    """Every public scanning function takes the same ``include_members`` switch."""

    @pytest.mark.parametrize(
        "function",
        [
            pytest.param(find_deprecation_wrappers, id="find_deprecation_wrappers"),
            pytest.param(validate_deprecation_expiry, id="validate_deprecation_expiry"),
            pytest.param(validate_deprecation_policy, id="validate_deprecation_policy"),
            pytest.param(validate_deprecation_chains, id="validate_deprecation_chains"),
            pytest.param(validate_mapping_compatibility, id="validate_mapping_compatibility"),
            pytest.param(generate_deprecation_table, id="generate_deprecation_table"),
        ],
    )
    def test_defaults_to_scanning_members(self, function: Any) -> None:  # noqa: ANN401
        """``include_members`` exists, defaults to ``True`` and can be passed by keyword.

        A CI script that narrows one audit call to module-level wrappers must be able to narrow every other call the
        same way; a validator without the switch forces a second, hand-filtered ``find_deprecation_wrappers`` scan.

        """
        param = inspect.signature(function).parameters["include_members"]
        assert param.default is True
        assert param.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD


class TestGenerateDeprecationMarkdown:
    """Tests for markdown deprecation report generation."""

    @staticmethod
    def _extract_markdown_symbols(report: str) -> list[str]:
        """Extract symbol column values from markdown report data rows."""
        rows = [ln for ln in report.splitlines() if ln.startswith("| `")]
        return [ln.split("|", maxsplit=3)[1].strip().strip("`") for ln in rows]

    @_requires_packaging
    def test_markdown_includes_top_level_and_class_members(self) -> None:
        """Markdown report includes functions, methods, and deprecated constructors."""
        report = generate_deprecation_table(proxy_module, current_version="1.5", recursive=False)
        assert "| Original API | API Type | New API | Deprecated | Remove | Current Status |" in report
        assert "`tests.collections.api_deprecated.core.depr_pow_args`" in report
        assert "`tests.collections.api_deprecated.core.ServiceCls.old_warn_method`" in report
        assert "`tests.collections.api_deprecated.core.PastCls.__init__`" in report
        assert "v1.0 | v1.3 | 💥 Past Removal Date" in report
        assert "v1.0 | v2.0 | 📢 Deprecation Active" in report

    @_requires_packaging
    def test_markdown_reports_api_types(self) -> None:
        """Markdown report differentiates callable/args/class/dataclass-attrs/method APIs."""
        report = generate_deprecation_table(proxy_module, current_version="1.5", recursive=False)
        assert "| `tests.collections.api_deprecated.core.depr_pow_args` | callable |" in report
        assert "| `tests.collections.api_deprecated.core.depr_accuracy_map` | args |" in report
        assert "| `tests.collections.api_deprecated.core.DeprecatedColorEnum` | class |" in report
        assert "| `tests.collections.api_deprecated.core.MappedDataClass` | dataclass attributes |" in report
        assert "| `tests.collections.api_deprecated.core.ServiceCls.old_warn_method` | class method |" in report

    @_requires_packaging
    def test_markdown_reports_data_target_by_type_name(self) -> None:
        """A data alias with a replacement object shows the replacement's type name, never its values.

        A package replaced its retry settings dict. The migration table must tell readers the alias serves a ``dict``
        without printing settings that may carry secrets or run to thousands of entries.

        """
        report = generate_deprecation_table(proxy_module, current_version="1.5", recursive=False)
        row = "| `tests.collections.api_deprecated.core.depr_retry_settings` | data | `dict` | v1.0 | v2.0 |"
        assert row in report
        assert "timeout" not in report

    def test_markdown_groups_class_members_together(self) -> None:
        """Rows are ordered by module/symbol family so class members stay contiguous."""
        report = generate_deprecation_table(proxy_module, current_version="1.5", recursive=False)
        symbols = self._extract_markdown_symbols(report)
        service_cls = [
            i
            for i, symbol in enumerate(symbols)
            if symbol.startswith("tests.collections.api_deprecated.core.ServiceCls.")
        ]
        assert service_cls
        assert service_cls == list(range(min(service_cls), max(service_cls) + 1))
        service_rows = [symbols[i] for i in service_cls]
        assert service_rows == sorted(service_rows)

    def test_markdown_handles_missing_or_unknown_version_status(self) -> None:
        """Missing remove_in and non-package modules degrade to informational statuses."""
        report = generate_deprecation_table("tests.collections.api_deprecated.core", recursive=False)
        assert "`tests.collections.api_deprecated.core.depr_func_no_remove_in`" in report
        assert "v1.0 | — | ℹ️ No Removal Target" in report
        assert "⚪ Status Unknown" in report

    @pytest.mark.parametrize(
        ("options", "message"),
        [
            pytest.param(
                {"current_version": "not-a-version"},
                "Invalid current_version",
                marks=_requires_packaging,
                id="current-version",
            ),
            # the message lists the valid choices
            pytest.param({"style": "bad-style"}, "Invalid style", id="style"),
        ],
    )
    def test_rejects_invalid_argument(self, options: dict[str, str], message: str) -> None:
        """A mistyped ``current_version`` or ``style`` raises a ``ValueError`` naming the argument.

        A docs script passes both from its own settings; a typo must stop the build instead of rendering a table with
        unknown statuses or a silently different layout.
        """
        with pytest.raises(ValueError, match=message):
            generate_deprecation_table(proxy_module, recursive=False, **options)  # type: ignore[arg-type]

    def test_empty_module_markdown_produces_header_only(self) -> None:
        """Empty module yields a valid header-only markdown table with no data rows."""
        mod = types.ModuleType("empty_test_module")
        report = generate_deprecation_table(mod, recursive=False)
        assert "| Original API | API Type | New API | Deprecated | Remove | Current Status |" in report
        assert "| :--- | :--- | :--- | :---: | :---: | :--- |" in report
        data_rows = [ln for ln in report.splitlines() if ln.startswith("| `")]
        assert data_rows == []

    @_requires_packaging
    @pytest.mark.parametrize(
        "style",
        [
            pytest.param("matrix", id="str"),
            pytest.param(TableStyle.MATRIX, id="enum"),
        ],
    )
    def test_markdown_matrix_style_marks_deprecate_and_remove_versions(self, style: Union[str, TableStyle]) -> None:
        """Matrix style adds version columns and D/R markers per symbol lifecycle.

        A caller may pass the style either as the ``"matrix"`` string alias or as the ``TableStyle.MATRIX`` enum
        member — both are accepted by ``generate_deprecation_table`` and must yield the same report, so the enum
        surface is exercised (not only string coercion) the way a downstream user importing ``TableStyle`` would use it.
        """
        report = generate_deprecation_table(proxy_module, current_version="1.5", recursive=False, style=style)
        assert "| Original API | API Type | New API |" in report
        assert "v1.0" in report
        assert "v2.0" in report
        assert "`tests.collections.api_deprecated.core.depr_pow_args`" in report
        assert " | D |" in report or "| D/R |" in report
        assert " | R |" in report or "| D/R |" in report

    def test_markdown_recursive_includes_submodules(self) -> None:
        """recursive=True discovers wrappers across submodules, not just the top-level."""
        symbols_recursive = {
            line.split("|", maxsplit=3)[1].strip().strip("`")
            for line in generate_deprecation_table(tests, recursive=True).splitlines()
            if line.startswith("| `")
        }
        symbols_top = {
            line.split("|", maxsplit=3)[1].strip().strip("`")
            for line in generate_deprecation_table(proxy_module, recursive=False).splitlines()
            if line.startswith("| `")
        }
        assert symbols_top
        assert symbols_top.issubset(symbols_recursive)
        # a sibling submodule that the top-level scan above never opened
        assert any(symbol.startswith("tests.collections.chains.") for symbol in symbols_recursive)

    @_requires_packaging
    def test_markdown_matrix_same_version_produces_dr_marker(self) -> None:
        """Matrix style emits D/R marker when deprecated_in equals remove_in."""
        report = generate_deprecation_table(
            "tests.collections.api_deprecated.core", recursive=False, style="matrix", current_version="2.0"
        )
        assert "| D/R |" in report

    def test_markdown_matrix_no_remove_in_omits_r_column(self) -> None:
        """Matrix style symbol with no remove_in has D marker but no R marker in its row."""
        report = generate_deprecation_table("tests.collections.api_deprecated.core", recursive=False, style="matrix")
        # Find the row for depr_func_no_remove_in
        rows = [ln for ln in report.splitlines() if "depr_func_no_remove_in" in ln]
        assert rows, "depr_func_no_remove_in must appear in matrix report"
        row = rows[0]
        assert " | D |" in row or "| D |" in row
        assert " | R |" not in row

    @_requires_packaging
    def test_markdown_current_version_none_resolves_installed_version(self) -> None:
        """When packaging installed and package resolvable, auto-resolved version drives status.

        A release job renders the table without passing ``current_version``, so the report must look up the
        installed distribution behind the module name.  The fake module is named ``deprecate``, which resolves to
        this package's installed version (at least 0.14), past the wrapper's ``remove_in="0.2"``; the row therefore
        reads "Past Removal Date" rather than "Status Unknown", which proves the resolved version reached the status.

        """
        mod = _module_holding("deprecate", old_fn=proxy_module.make_installed_version_notify_wrapper())
        report = generate_deprecation_table(mod, current_version=None, recursive=False)
        assert "<!-- Current version: " in report
        assert "| `deprecate.old_fn` | callable |" in report
        assert "💥 Past Removal Date" in report

    def test_markdown_include_members_false_excludes_class_methods(self) -> None:
        """include_members=False suppresses class member rows from the markdown output."""
        report = generate_deprecation_table(proxy_module, recursive=False, include_members=False)
        assert "`tests.collections.api_deprecated.core.depr_pow_args`" in report
        assert "ServiceCls.old_warn_method" not in report
        assert "PastCls.__init__" not in report

    @_requires_packaging
    def test_markdown_reports_classmethod_and_staticmethod_api_types(self) -> None:
        """Markdown report classifies classmethod and staticmethod descriptors correctly."""
        report = generate_deprecation_table(proxy_module, current_version="1.5", recursive=False)
        assert "| `tests.collections.api_deprecated.core.ServiceCls.old_class_method` | classmethod |" in report
        assert (
            "| `tests.collections.api_deprecated.core.ServiceCls.old_class_method_args` | classmethod args |" in report
        )
        assert "| `tests.collections.api_deprecated.core.ServiceCls.old_static_method` | staticmethod |" in report
        assert (
            "| `tests.collections.api_deprecated.core.ServiceCls.old_static_method_args` | staticmethod args |"
            in report
        )

    @_requires_packaging
    def test_markdown_invalid_removal_target_status(self) -> None:
        """Symbol with unparsable remove_in produces Invalid Removal Target status."""
        mod = _module_holding("test_bad_remove", bad_remove=proxy_module.make_loc_audit_wrapper("not-a-version"))
        report = generate_deprecation_table(mod, current_version="1.5", recursive=False)
        assert "⚪ Invalid Removal Target" in report


@_requires_packaging
class TestSingleWrapperExpiry:
    """What ``validate_deprecation_expiry`` reports for one wrapper of each kind around its ``remove_in``."""

    @pytest.mark.parametrize(
        ("name", "current_version", "remove_in", "expired"),
        [
            # @deprecated: before, at and past the deadline
            pytest.param("decorated_pow_self", "0.4", "0.5", False, id="function-before"),
            pytest.param("decorated_pow_self", "0.5", "0.5", True, id="function-at-deadline"),
            pytest.param("decorated_pow_self", "0.6", "0.5", True, id="function-past"),
            # a pre-release of the removal version is still inside the deprecation window
            pytest.param("decorated_sum", "0.4.9", "0.5", False, id="function-patch-before"),
            pytest.param("decorated_sum", "0.5.0a1", "0.5", False, id="function-alpha-before"),
            pytest.param("decorated_sum", "0.5.0", "0.5", True, id="function-patch-at-deadline"),
            pytest.param("decorated_sum", "0.5.1", "0.5", True, id="function-patch-past"),
            # deprecated_class: with a target, warn-only, with args_mapping
            pytest.param("DeprecatedColorEnum", "1.9", "2.0", False, id="class-with-target-before"),
            pytest.param("DeprecatedColorEnum", "2.0", "2.0", True, id="class-with-target-expired"),
            pytest.param("DeprecatedColorDataClass", "2.0", "2.0", True, id="class-dataclass-expired"),
            pytest.param("WarnOnlyColorEnum", "1.9", "2.0", False, id="class-warn-only-before"),
            pytest.param("WarnOnlyColorEnum", "2.0", "2.0", True, id="class-warn-only-expired"),
            pytest.param("MappedColorEnum", "1.9", "2.0", False, id="class-mapped-before"),
            pytest.param("MappedColorEnum", "2.0", "2.0", True, id="class-mapped-expired"),
            # deprecated_instance, writable and read-only
            pytest.param("depr_config_dict", "1.9", "2.0", False, id="instance-before"),
            pytest.param("depr_config_dict", "2.0", "2.0", True, id="instance-expired"),
            pytest.param("depr_config_dict_read_only", "1.9", "2.0", False, id="instance-read-only-before"),
            pytest.param("depr_config_dict_read_only", "2.0", "2.0", True, id="instance-read-only-expired"),
        ],
    )
    def test_reported_from_deadline_on(self, name: str, current_version: str, remove_in: str, expired: bool) -> None:
        """A wrapper yields one actionable message from its ``remove_in`` on, and nothing before it.

        A release still inside the deprecation window must leave the CI gate green. From the removal version on, a
        maintainer reading the red job must learn from the message alone which symbol to delete and why.
        """
        messages = validate_deprecation_expiry(proxy_module, current_version, recursive=False)
        symbol = f"`{proxy_module.__name__}.{name}`"
        expected = (
            f"{symbol} was scheduled for removal in version {remove_in} "
            f"but still exists in version {current_version}. Please delete this deprecated code."
        )
        # each message opens with the kind (``Callable`` or ``Instance``); the rest is the same sentence for both
        named = [message.split(" ", 1)[1] for message in messages if symbol in message]
        assert named == ([expected] if expired else [])


@_requires_packaging
class TestCheckModuleDeprecationExpiry:
    """Tests for validate_deprecation_expiry()."""

    def test_expired_class_members_detected_by_default(self) -> None:
        """Expired class-member wrappers are reported without opting in via ``include_members``.

        The expiry check is the CI enforcement gate: a team using the documented default call must not
        have deprecated constructors and methods silently excluded while discovery
        (``find_deprecation_wrappers``) and reporting (``generate_deprecation_table``) include them by
        default. ``PastCls.__init__`` carries ``remove_in="0.4"`` and must be flagged at version 0.5.

        """
        expired = validate_deprecation_expiry("tests.collections.api_deprecated.core", "0.5", recursive=False)
        assert any("PastCls.__init__" in msg for msg in expired)

    @pytest.mark.parametrize(
        "module",
        [
            pytest.param("tests.collections.api_deprecated.core", id="string-path"),
            pytest.param(proxy_module, id="module-object"),
        ],
    )
    def test_accepts_path_or_module_object(self, module: Union[str, types.ModuleType]) -> None:
        """A dotted path and an imported module are both scanned: nothing before any deadline, messages after one."""
        assert validate_deprecation_expiry(module, "0.1", recursive=False) == []
        assert len(validate_deprecation_expiry(module, "1.0", recursive=False)) > 0

    def test_recursive_scans_submodules(self) -> None:
        """Recursive mode finds expired callables across the full package tree."""
        expired = validate_deprecation_expiry("tests", "10.0", recursive=True)
        # the top ``tests`` package defines no wrapper, so this can only come from the walk
        assert any("`tests.collections.api_deprecated.core.decorated_sum`" in message for message in expired)

    def test_skips_callables_without_remove_in(self) -> None:
        """Warning-only deprecations without remove_in never expire.

        A team that announces a deprecation before picking a removal release keeps a green gate however far the
        version moves, while scheduled wrappers of the same module are reported.
        """
        expired = validate_deprecation_expiry("tests.collections.api_deprecated.core", "100.0", recursive=False)
        assert expired
        assert not [message for message in expired if "depr_func_no_remove_in`" in message]

    @pytest.mark.parametrize(
        "current_version",
        [
            pytest.param("invalid", id="non-numeric"),
            pytest.param("", id="empty-string"),
        ],
    )
    def test_invalid_current_version_raises_before_scan(self, current_version: str) -> None:
        """Malformed current_version raises ValueError before any callable is checked.

        The removal skill instructs an agent to pass an arbitrary target-release string straight into
        ``validate_deprecation_expiry``; both a non-numeric string and an empty string are garbage input
        that must raise clearly before any wrapper is checked, not be silently treated as "not expired".
        """
        with pytest.raises(ValueError, match="Invalid current_version"):
            validate_deprecation_expiry("tests.collections.api_deprecated.core", current_version, recursive=False)

    def test_auto_detect_version_fails_for_non_package(self) -> None:
        """Auto-detection raises ImportError when the package has no version metadata."""
        with pytest.raises(ImportError, match="Could not determine version"):
            validate_deprecation_expiry("tests.collections.api_deprecated.core", None, recursive=False)

    def test_auto_detect_surfaces_package_import_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Auto-detection lets the scanned package's own import error through instead of a version error.

        A maintainer runs the expiry gate without a version on a package that is not installed and whose
        ``__init__`` raises. The version resolver would import it, swallow the failure and report "Could not
        determine version", sending the maintainer to fix version metadata instead of the real error; the package is
        imported before the version is looked up, so its own exception reaches the caller unchanged.
        """
        _write_pkg(tmp_path, "aud_broken_init_pkg", "raise RuntimeError('aud broken init')\n")
        monkeypatch.syspath_prepend(str(tmp_path))
        with pytest.raises(RuntimeError, match="aud broken init"):
            validate_deprecation_expiry("aud_broken_init_pkg", None, recursive=False)

    def test_auto_detect_missing_module_raises_module_not_found(self) -> None:
        """Auto-detection on a module path that cannot be imported raises ``ModuleNotFoundError`` naming it.

        A maintainer mistypes the package in ``validate_deprecation_expiry("my_pkgg", None)``. The module is imported
        before its version is looked up, so the error names the missing module instead of a vague "could not
        determine version"; it stays an ``ImportError`` subclass, so callers catching ``ImportError`` keep working.
        """
        with pytest.raises(ModuleNotFoundError) as excinfo:
            validate_deprecation_expiry("aud_no_such_package_xyz", None, recursive=False)
        assert excinfo.value.name == "aud_no_such_package_xyz"

    def test_auto_detect_requires_module_name(self) -> None:
        """Auto-detection raises ValueError when the module object has no __name__."""
        with pytest.raises(ValueError, match="Cannot auto-detect version.*__name__"):
            validate_deprecation_expiry(object(), None, recursive=False)

    @patch.object(importlib.metadata, "version", side_effect=importlib.metadata.PackageNotFoundError)
    def test_version_fallback_to_dunder_version(self, mock_version: MagicMock) -> None:
        """Without installed metadata, the version comes from the package's ``__version__``.

        A maintainer runs the audit from a source checkout that was never installed; the report must still compare
        against the version the package declares instead of failing to determine one.
        """
        table = generate_deprecation_table("deprecate", recursive=False)
        assert table.startswith(f"<!-- Current version: {__version__} -->")

    def test_skips_invalid_remove_in_version_with_warning(self) -> None:
        """A wrapper with a malformed ``remove_in`` is skipped with a ``UserWarning``, not raised.

        One typo in a schedule must not crash the whole expiry gate; the warning says which value to fix.
        """
        mod = _module_holding("test_bad_remove", bad_remove=proxy_module.make_loc_audit_wrapper("not-a-version"))
        with pytest.warns(UserWarning, match="unparsable `remove_in` version"):
            result = validate_deprecation_expiry(mod, "2.0", recursive=False)
        assert result == []

    @patch.object(importlib, "import_module", side_effect=ImportError("bad submodule"))
    def test_gracefully_skips_import_errors(self, mock_import_module: MagicMock) -> None:
        """Recursive scan continues gracefully when submodule imports raise ImportError.

        The ``tests`` package object is passed directly to skip the string→module resolution step, ensuring only the
        recursive per-submodule imports are patched. Those are wrapped in ``contextlib.suppress(ImportError)``, so the
        scan must not raise and must return a plain list.

        """
        with pytest.warns(UserWarning, match="audit: skipped tests"):
            result = validate_deprecation_expiry(tests, "2.0", recursive=True)
        # no submodule was imported and the top ``tests`` package defines no wrapper
        assert result == []

    @pytest.mark.parametrize(
        ("target_release", "expired"),
        [
            pytest.param("0.1", False, id="before"),
            pytest.param("0.2rc1", False, id="prerelease"),
            pytest.param("0.2", True, id="boundary"),
            pytest.param("0.10", True, id="multi-digit-minor"),
        ],
    )
    def test_preserves_multi_digit_minor_release_string(self, target_release: str, expired: bool) -> None:
        """PEP 440 ordering treats "0.10" as newer than "0.2", not as float 0.10 == 0.1.

        A maintainer prepares a release after ``DeprecatedEnum``'s 0.2 removal deadline. The exact
        string must reach the audit unchanged: comparing "0.10" as a float would read it as 0.1 and
        miss the removal deadline that PEP 440 ordering correctly detects.
        """
        messages = validate_deprecation_expiry(proxy_module, current_version=target_release, recursive=False)
        expected = (
            "Callable `tests.collections.api_deprecated.core.DeprecatedEnum` was scheduled for removal in version 0.2 "
            f"but still exists in version {target_release}. Please delete this deprecated code."
        )
        assert (expected in messages) is expired


@pytest.fixture
def dist_mapped_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Install a package whose distribution name differs from its import name into a tmp site directory."""
    pkg = tmp_path / _DIST_MAPPED_PKG
    pkg.mkdir()
    (pkg / "__init__.py").write_text(_DIST_MAPPED_SRC)
    dist_info = tmp_path / "mapped_fixture_dist-3.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: mapped-fixture-dist\nVersion: 3.0\n")
    (dist_info / "top_level.txt").write_text(f"{_DIST_MAPPED_PKG}\n")
    (dist_info / "RECORD").write_text(f"{_DIST_MAPPED_PKG}/__init__.py,,\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, _DIST_MAPPED_PKG, raising=False)
    return _DIST_MAPPED_PKG


@_requires_packaging
class TestPackageVersionAutoDetection:
    """The public audit API resolves a package version exactly like the CLI does.

    Pillow/PIL and scikit-learn/sklearn ship under a distribution name that differs from the import name, and many
    packages publish no ``__version__``. The CLI maps the import name to its distribution; the Python API must reach
    the same version instead of raising ``ImportError`` for the same package.
    """

    def test_expiry_auto_detects_distribution_version(self, dist_mapped_package: str) -> None:
        """``validate_deprecation_expiry`` without ``current_version`` flags a wrapper overdue at the dist version.

        A test suite that calls the expiry check without pinning a version relies on auto-detection; for a
        dist-mapped package it must report the overdue wrapper like ``pydeprecate expiry`` does, not fail to run.
        """
        expired = validate_deprecation_expiry(dist_mapped_package, recursive=False)
        assert len(expired) == 1
        assert "old_fn" in expired[0]
        assert "still exists in version 3.0" in expired[0]

    def test_table_auto_detects_distribution_version(self, dist_mapped_package: str) -> None:
        """``generate_deprecation_table`` without ``current_version`` compares rows against the dist version.

        A docs build that renders the deprecation table must mark the overdue wrapper as past its removal date;
        an unresolved version silently degrades every row to an unknown status.
        """
        table = generate_deprecation_table(dist_mapped_package)
        assert "<!-- Current version: 3.0 -->" in table
        assert "Past Removal Date" in table
        assert "Status Unknown" not in table


class TestBackwardCompatShims:
    """Coverage for the three v0.6-era public aliases preserved in :mod:`deprecate.audit`.

    The three shims are themselves wrapped with :func:`~deprecate.deprecation.deprecated` /
    :func:`~deprecate.proxy.deprecated_class` (``deprecated_in="0.6"``, ``remove_in="1.0"``),
    so calling them must (a) emit a :class:`FutureWarning` (the project default warning
    category) and (b) forward to the new-name implementation transparently.

    Only the shim's own deprecation warning is asserted.  The underlying audit helpers
    (:func:`~deprecate.audit.validate_deprecation_wrapper`, :func:`~deprecate.audit.find_deprecation_wrappers`)
    read ``__deprecation_config__`` metadata without invoking the deprecated callable, so no additional
    warning originates from the fixture functions themselves.

    """

    @pytest.mark.parametrize(
        ("shim", "successor", "subject", "options"),
        [
            pytest.param(
                validate_deprecated_callable,
                validate_deprecation_wrapper,
                proxy_module.decorated_pow_self,
                {},
                id="validate_deprecated_callable",
            ),
            pytest.param(
                find_deprecated_callables,
                find_deprecation_wrappers,
                proxy_module,
                {"recursive": False},
                id="find_deprecated_callables",
            ),
        ],
    )
    def test_old_function_warns_and_forwards(
        self,
        shim: Callable[..., object],
        successor: Callable[..., object],
        subject: object,
        options: dict[str, bool],
    ) -> None:
        """An old function name warns about its own deprecation and returns what the new name returns.

        A CI script written against v0.6 keeps working after an upgrade and is told what to rename.
        """
        with _captured_warnings() as recorded:
            result_old = shim(subject, **options)

        # The shim's own deprecation warning must appear in the record; identify it by message.
        shim_warns = [w for w in recorded if shim.__name__ in str(w.message)]
        assert shim_warns, "Calling the shim must emit a FutureWarning about its own deprecation"
        assert shim_warns[0].category is FutureWarning
        assert result_old == successor(subject, **options)

    def test_deprecated_callable_info_alias_resolves(self) -> None:
        """``DeprecatedCallableInfo`` is a :func:`deprecated_class` proxy aliasing ``DeprecationWrapperInfo``.

        A real :class:`DeprecationWrapperInfo` instance (obtained from
        :func:`find_deprecation_wrappers`) must satisfy ``isinstance(_, DeprecatedCallableInfo)`` —
        the proxy implements ``__instancecheck__`` to delegate to the target class.

        """
        results = find_deprecation_wrappers(proxy_module, recursive=False)
        assert results, "Fixture module must contain at least one deprecated wrapper"
        # Filter to deterministic instance — first item from a non-empty list.
        info = results[0]
        assert isinstance(info, DeprecationWrapperInfo)
        assert isinstance(info, DeprecatedCallableInfo)

    def test_deprecated_callable_info_instantiation_warns(self) -> None:
        """Calling ``DeprecatedCallableInfo(...)`` directly emits a ``FutureWarning`` about its own deprecation."""
        # pytest introspection (inspect.hasattr '__wrapped__') may consume num_warns=1 before this
        # test body runs; reset the proxy's warn counter so the call below always fires the warning.
        DeprecatedCallableInfo._cfg.state.warned_calls = 0  # type: ignore[attr-defined]
        with _captured_warnings() as recorded:
            info = DeprecatedCallableInfo(  # type: ignore[call-arg]
                module="tests", function="f", deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="2.0")
            )
        shim_warns = [w for w in recorded if "DeprecatedCallableInfo" in str(w.message)]
        assert shim_warns, "Calling DeprecatedCallableInfo(...) must emit FutureWarning about its own deprecation"
        assert shim_warns[0].category is FutureWarning
        assert isinstance(info, DeprecationWrapperInfo)
