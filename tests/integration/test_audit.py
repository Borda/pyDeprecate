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
    deprecated,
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
from deprecate.audit._lifecycle import _check_expiry_for_callables, _get_package_version, _parse_version
from tests._helpers import _requires_packaging, captured_warnings, write_pkg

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


class TestValidateDeprecatedWrapper:
    """Tests for validate_deprecation_wrapper()."""

    def test_valid_deprecation(self) -> None:
        """Properly configured deprecated function returns a clean validation result."""
        result = validate_deprecation_wrapper(proxy_module.decorated_pow_self)
        assert isinstance(result, DeprecationWrapperInfo)
        assert result.invalid_args == []
        assert result.empty_args_mapping is False
        assert result.identity_args_mapping == []
        assert result.self_reference is False
        assert result.no_effect is False

    def test_invalid_args(self) -> None:
        """args_mapping keys absent from the function signature are reported."""
        result = validate_deprecation_wrapper(sample_module.invalid_args_deprecation)
        assert result.invalid_args == ["nonexistent_arg"]
        assert result.empty_args_mapping is False
        assert result.identity_args_mapping == []
        assert result.self_reference is False

    @pytest.mark.parametrize("func_name", ["empty_mapping_deprecation", "none_mapping_deprecation"])
    def test_empty_args_mapping(self, func_name: str) -> None:
        """Empty or None args_mapping on a self-deprecation yields no_effect=True."""
        result = validate_deprecation_wrapper(getattr(sample_module, func_name))
        assert result.invalid_args == []
        assert result.empty_args_mapping is True
        assert result.identity_args_mapping == []
        assert result.self_reference is False
        assert result.no_effect is True

    def test_single_identity_args_mapping(self) -> None:
        """A single key==value entry in args_mapping is detected as identity."""
        result = validate_deprecation_wrapper(sample_module.identity_mapping_deprecation)
        assert result.invalid_args == []
        assert result.empty_args_mapping is False
        assert result.identity_args_mapping == ["arg1"]
        assert result.no_effect is True

    def test_all_identity_mappings(self) -> None:
        """All key==value entries in args_mapping yield no_effect=True."""
        result = validate_deprecation_wrapper(sample_module.all_identity_mapping_deprecation)
        assert result.identity_args_mapping == ["arg1", "arg2"]
        assert result.no_effect is True

    def test_partial_identity_args_mapping(self) -> None:
        """Partially identity args_mapping still has effect via non-identity entries."""
        result = validate_deprecation_wrapper(sample_module.partial_identity_mapping_deprecation)
        assert result.identity_args_mapping == ["arg1"]
        assert result.no_effect is False

    @pytest.mark.parametrize(
        ("wrapper", "self_reference", "no_effect"),
        [
            pytest.param(sample_module.self_referencing_deprecation, True, True, id="self_reference"),
            pytest.param(proxy_module.depr_accuracy_target, False, False, id="different_target"),
        ],
    )
    def test_target_identity_decides_effect(
        self, wrapper: Callable[..., object], self_reference: bool, no_effect: bool
    ) -> None:
        """Only a target pointing back at the wrapped function itself makes the wrapper ineffective.

        A target pointing to the same function yields ``self_reference=True`` and ``no_effect=True``. Forwarding to a
        different function has effect, so both are ``False``. Neither case has any argument-mapping finding.
        """
        result = validate_deprecation_wrapper(wrapper)
        assert result.invalid_args == []
        assert result.empty_args_mapping is False
        assert result.identity_args_mapping == []
        assert result.self_reference is self_reference
        assert result.no_effect is no_effect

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
        "func_name",
        [
            "target_false_deprecation",
            "whole_with_mapping_deprecation",
            "whole_with_args_extra_deprecation",
            "args_only_no_mapping_deprecation",
        ],
    )
    def test_target_true(self, func_name: str) -> None:
        """Invalid target configurations are flagged as misconfigured_target=True."""
        result = validate_deprecation_wrapper(getattr(sample_module, func_name))
        assert result.misconfigured_target is True

    @pytest.mark.parametrize("func_name", ["whole_clean_deprecation", "args_only_clean_deprecation"])
    def test_target_false_for_valid_configs(self, func_name: str) -> None:
        """Correctly configured TargetMode wrappers have misconfigured_target=False."""
        result = validate_deprecation_wrapper(getattr(sample_module, func_name))
        assert result.misconfigured_target is False

    @pytest.mark.parametrize(
        ("wrapper", "misconfigured"),
        [
            pytest.param(proxy_module.decorated_pow_self, False, id="valid_wrapper_also_not_misconfigured"),
            pytest.param(sample_module.target_false_deprecation, True, id="flag_detected_when_target_false_used"),
        ],
    )
    def test_flag_follows_declared_target(self, wrapper: Callable[..., object], misconfigured: bool) -> None:
        """The flag follows what the author declared as target.

        A callable-target wrapper is not flagged as misconfigured. The audit flags ``misconfigured_target=True`` when
        legacy ``target=False`` was passed, even after normalisation.
        """
        result = validate_deprecation_wrapper(wrapper)
        assert result.misconfigured_target is misconfigured


class TestValidateDeprecatedWrapperCallableProxy:
    """validate_deprecation_wrapper with deprecated_class and deprecated_instance proxies."""

    @pytest.mark.parametrize(
        ("proxy_obj", "fn_name", "target_name"),
        [
            (proxy_module.DeprecatedColorEnum, "DeprecatedColorEnum", "ColorEnum"),
            (proxy_module.DeprecatedColorDataClass, "DeprecatedColorDataClass", "NewDataClass"),
        ],
    )
    def test_deprecated_class_with_target(self, proxy_obj: Any, fn_name: str, target_name: str) -> None:  # noqa: ANN401
        """deprecated_class proxy with a forwarding target reports correct metadata."""
        result = validate_deprecation_wrapper(proxy_obj)
        assert result.function == fn_name
        assert result.deprecated_info.deprecated_in == "1.0"
        assert result.deprecated_info.remove_in == "2.0"
        assert getattr(result.deprecated_info.target, "__name__", None) == target_name
        assert result.deprecated_info.args_mapping is None
        assert result.empty_args_mapping is True  # no args_mapping
        assert result.self_reference is False
        assert result.no_effect is False  # has a different target → effective
        assert result.chain_type is None

    @pytest.mark.parametrize(
        ("proxy_obj", "fn_name", "expected_mapping", "target_name"),
        [
            (proxy_module.MappedColorEnum, "MappedColorEnum", {"val": "value"}, "ColorEnum"),
            (proxy_module.MappedDataClass, "MappedDataClass", {"name": "label", "count": "total"}, "NewDataClass"),
            (
                proxy_module.MappedDropArgDataClass,
                "MappedDropArgDataClass",
                {"legacy_flag": None, "name": "label"},
                "NewDataClass",
            ),
        ],
    )
    def test_deprecated_class_with_args_mapping(
        self,
        proxy_obj: Any,  # noqa: ANN401
        fn_name: str,
        expected_mapping: dict,
        target_name: str,
    ) -> None:
        """deprecated_class proxy with args_mapping reports mapping with no identity entries.

        A maintainer audits a package that kept its old enum or dataclass name alive through ``deprecated_class`` and
        renamed (or dropped) constructor arguments through ``args_mapping``.  Each parametrized proxy is handed to
        ``validate_deprecation_wrapper``, which must report the proxy's own name, expose the configured mapping
        unchanged, resolve the forwarding target by name, and flag none of the mapping problems (empty, identity or
        no-effect).  A healthy mapped proxy therefore passes the audit without false positives.

        """
        result = validate_deprecation_wrapper(proxy_obj)
        assert result.function == fn_name
        assert result.deprecated_info.args_mapping == expected_mapping
        assert getattr(result.deprecated_info.target, "__name__", None) == target_name
        assert result.empty_args_mapping is False
        assert result.identity_args_mapping == []
        assert result.no_effect is False

    def test_deprecated_class_warn_only(self) -> None:
        """deprecated_class with no target is still effective — it emits warnings.

        The omitted-target, no-mapping proxy stores ``None`` as its target: ``TargetMode.NOTIFY`` is
        reserved for an explicit caller choice, and the ``@deprecated`` front door's ``TargetMode.AUTO``
        default resolves before the proxy is built, so it never appears in audit metadata.
        """
        result = validate_deprecation_wrapper(proxy_module.WarnOnlyColorEnum)
        assert result.function == "WarnOnlyColorEnum"
        assert result.deprecated_info.target is None
        assert result.empty_args_mapping is True
        assert result.no_effect is False  # NOTIFY still warns

    def test_deprecated_instance_uses_type_name(self) -> None:
        """deprecated_instance with no explicit name defaults function to the wrapped type name."""
        result = validate_deprecation_wrapper(proxy_module.depr_config_dict)
        # No name= passed → resolved to type({}).__name__ = "dict"
        assert result.function == "dict"
        assert result.deprecated_info.deprecated_in == "1.0"
        assert result.deprecated_info.remove_in == "2.0"
        assert result.deprecated_info.target is None
        assert result.empty_args_mapping is True
        assert result.no_effect is False  # still emits warnings

    def test_deprecated_instance_read_only_same_audit_result(self) -> None:
        """read_only flag is a runtime proxy concern and does not appear in DeprecationConfig."""
        read_only = validate_deprecation_wrapper(proxy_module.depr_config_dict_read_only)
        read_write = validate_deprecation_wrapper(proxy_module.depr_config_dict)
        assert read_only.function == read_write.function == "dict"
        assert read_only.deprecated_info.deprecated_in == read_write.deprecated_info.deprecated_in
        assert read_only.deprecated_info.remove_in == read_write.deprecated_info.remove_in
        assert read_only.empty_args_mapping == read_write.empty_args_mapping
        assert read_only.no_effect == read_write.no_effect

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

    def test_accepts_string_module_path(self) -> None:
        """String module paths are accepted in addition to module objects."""
        results = find_deprecation_wrappers("tests.collections.api_deprecated.core", recursive=False)
        assert len(results) > 0
        assert all(isinstance(r, DeprecationWrapperInfo) for r in results)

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

    def test_reexported_wrappers_counted_once(self) -> None:
        """A wrapper re-exported through a package ``__init__`` is reported once, not per importing module.

        pyDeprecate re-exports its own deprecated back-compat shims (``find_deprecated_callables``,
        ``validate_deprecated_callable``, ``DeprecatedCallableInfo``) from ``deprecate.audit`` through
        ``deprecate/__init__.py``. A recursive self-scan must not double-count them: an expiry gate or
        report that sums or lists these would otherwise show every re-exported wrapper twice.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            names = [r.function for r in find_deprecation_wrappers("deprecate")]

        assert names.count("find_deprecated_callables") == 1
        assert names.count("validate_deprecated_callable") == 1
        assert names.count("DeprecatedCallableInfo") == 1

    def test_reexported_wrappers_found_without_recursion(self) -> None:
        """Re-exported wrappers are visible in a non-recursive scan of the package surface.

        When ``recursive=False`` the only pass is the top-level module scan, so wrappers that are
        *defined* in a submodule but *re-exported* via ``__init__`` must be reported in that single
        pass — not attributed to the (unvisited) defining submodule and silently dropped.
        ``find_deprecated_callables``, ``validate_deprecated_callable``, and ``DeprecatedCallableInfo``
        are defined in ``deprecate.audit`` but re-exported from ``deprecate/__init__.py``; they must
        appear in a ``recursive=False`` scan of the ``deprecate`` package.
        """
        deprecate_module = importlib.import_module(DeprecatedCallableInfo.__module__.split(".")[0])

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            names = [r.function for r in find_deprecation_wrappers(deprecate_module, recursive=False)]

        assert "find_deprecated_callables" in names
        assert "validate_deprecated_callable" in names
        assert "DeprecatedCallableInfo" in names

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
        recorded only when explicitly chosen; see ``test_deprecated_class_warn_only`` for the same note.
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
        mod = types.ModuleType("selfref_test_module")
        self_ref_cls = proxy_module.make_self_referential_class()
        self_ref_cls.__module__ = "selfref_test_module"
        mod.SelfRef = self_ref_cls  # type: ignore[attr-defined]

        result = find_deprecation_wrappers(mod, include_members=True, recursive=False)
        assert len(result) == 1
        assert result[0].function == "SelfRef.old_compute"

    @patch.object(inspect, "getattr_static", side_effect=TypeError("bad module"))
    def test_scan_handles_uninspectable_module(self, mock_getattr_static: MagicMock) -> None:
        """Scan skips a module whose member inspection raises rather than crashing."""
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
            ("caller_sum_via_depr_sum", ChainType.TARGET),
            ("caller_acc_via_depr_map", ChainType.TARGET),
            # data alias whose replacement is itself a deprecated data alias
            ("chain_outer_settings", ChainType.TARGET),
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

    def test_detects_three_hop_target_chain(self, chain_issues: list) -> None:
        """Chain depth > 2 (A → B → C → final, all deprecated) is detected at the outermost hop.

        The detection logic inspects only the immediate target (it does not recursively walk the
        chain), so ``caller_three_hop_sum`` reports ``ChainType.TARGET`` because its target
        ``caller_sum_via_depr_sum`` is itself deprecated.  Each intermediate hop is reported
        independently when scanned — this test pins the outermost hop only, validating that
        depth ≥ 3 does not break chain detection on the leading wrapper.

        """
        by_name = {i.function: i for i in chain_issues}
        assert "caller_three_hop_sum" in by_name, "Three-hop chain fixture must be discovered by the audit"
        assert by_name["caller_three_hop_sum"].chain_type is ChainType.TARGET
        # Every intermediate hop is independently a deprecation chain — the audit reports
        # all three (outer, middle, and inner-via-decorated_sum already covered) when scanning the module.
        assert "caller_sum_via_depr_sum" in by_name, "Middle hop must also be flagged as TARGET chain"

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

    @_requires_packaging
    def test_invalid_current_version_raises(self) -> None:
        """Explicit invalid current_version raises a clear ValueError."""
        with pytest.raises(ValueError, match="Invalid current_version"):
            generate_deprecation_table(proxy_module, current_version="not-a-version", recursive=False)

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

    def test_markdown_invalid_style_raises(self) -> None:
        """Unknown style value raises ValueError with valid choices listed."""
        with pytest.raises(ValueError, match="Invalid style"):
            generate_deprecation_table(proxy_module, recursive=False, style="bad-style")  # type: ignore[arg-type]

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
        assert symbols_top.issubset(symbols_recursive)
        assert len(symbols_recursive) >= len(symbols_top)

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

    def test_markdown_current_version_none_auto_resolves_from_package(self) -> None:
        """current_version=None for an installed package resolves a real version, not Status Unknown."""
        report = generate_deprecation_table(deprecated, current_version=None, recursive=True)
        # deprecate has no deprecated symbols, so report is header-only — but no crash, no ImportError
        assert "| Original API |" in report

    @_requires_packaging
    def test_markdown_current_version_none_resolves_installed_version(self) -> None:
        """When packaging installed and package resolvable, auto-resolved version drives status.

        A release job renders the table without passing ``current_version``, so the report must look up the
        installed distribution behind the module name.  The fake module is named ``deprecate``, which resolves to
        this package's installed version (at least 0.14), past the wrapper's ``remove_in="0.2"``; the row therefore
        reads "Past Removal Date" rather than "Status Unknown", which proves the resolved version reached the status.

        """
        mod = types.ModuleType("deprecate")
        old_fn = proxy_module.make_installed_version_notify_wrapper()
        # find_deprecation_wrappers attributes wrappers to their defining module; align the wrapper's
        # __module__ with the fake module so the re-export filter keeps it (mirrors the class fixtures).
        old_fn.__module__ = mod.__name__
        mod.old_fn = old_fn  # type: ignore[attr-defined]
        report = generate_deprecation_table(mod, current_version=None, recursive=False)
        assert "<!-- Current version: " in report
        assert "| `deprecate.old_fn` | callable |" in report
        assert "💥 Past Removal Date" in report

    def test_markdown_include_members_false_excludes_class_methods(self) -> None:
        """include_members=False suppresses class member rows from the markdown output."""
        report = generate_deprecation_table(proxy_module, recursive=False, include_members=False)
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
        mod = types.ModuleType("test_bad_remove")
        bad_remove = proxy_module.make_loc_audit_wrapper("not-a-version")
        # find_deprecation_wrappers attributes wrappers to their defining module; align the wrapper's
        # __module__ with the fake module so the re-export filter keeps it (mirrors the class fixtures).
        bad_remove.__module__ = mod.__name__
        mod.bad_remove = bad_remove  # type: ignore[attr-defined]
        mod.__name__ = "test_bad_remove"  # type: ignore[attr-defined]
        report = generate_deprecation_table(mod, current_version="1.5", recursive=False)
        assert "⚪ Invalid Removal Target" in report


@_requires_packaging
class TestSingleWrapperExpiry:
    """Expiry of one wrapper through the batch check on a single ``validate_deprecation_wrapper`` result.

    Every wrapper kind (``@deprecated``, ``deprecated_class``, ``deprecated_instance``) is compared against its own
    ``remove_in`` the same way. Error paths of the batch check for a missing or malformed ``remove_in`` are covered in
    ``tests/unittests/audit/test__lifecycle.py``, a malformed current version through the public
    ``validate_deprecation_expiry`` (``test_invalid_current_version_raises`` and
    ``test_invalid_current_version_raises_before_scan`` in this module), and a non-wrapper is rejected by
    ``validate_deprecation_wrapper`` itself (``test_no_deprecated_attr``).
    """

    @pytest.mark.parametrize(
        ("callable_", "current_version"),
        [
            (proxy_module.decorated_pow_self, "0.4"),  # @deprecated, remove_in="0.5", before deadline
            (proxy_module.decorated_sum, "0.4.9"),  # @deprecated, pre-release
            (proxy_module.decorated_sum, "0.5.0a1"),  # @deprecated, alpha before stable deadline
            (proxy_module.DeprecatedColorEnum, "1.9"),  # deprecated_class, with target
            (proxy_module.WarnOnlyColorEnum, "1.9"),  # deprecated_class, no target
            (proxy_module.MappedColorEnum, "1.9"),  # deprecated_class, with args_mapping
            (proxy_module.depr_config_dict, "1.9"),  # deprecated_instance
            (proxy_module.depr_config_dict_read_only, "1.9"),  # deprecated_instance, read_only
        ],
    )
    def test_not_expired_before_deadline(self, callable_: Any, current_version: str) -> None:  # noqa: ANN401
        """A wrapper before its remove_in deadline yields no expiry message.

        A release still inside the deprecation window, including a pre-release of the removal version, must leave the
        CI gate green for every wrapper kind, so the check reports nothing rather than a false expiry.
        """
        expired = _check_expiry_for_callables([validate_deprecation_wrapper(callable_)], current_version)
        assert expired == []

    @pytest.mark.parametrize(
        ("callable_", "current_version", "remove_in"),
        [
            (proxy_module.decorated_pow_self, "0.5", "0.5"),  # @deprecated, at deadline
            (proxy_module.decorated_pow_self, "0.6", "0.5"),  # @deprecated, past deadline
            (proxy_module.decorated_sum, "0.5.0", "0.5"),  # @deprecated, at deadline (patch)
            (proxy_module.decorated_sum, "0.5.1", "0.5"),  # @deprecated, past deadline (patch)
            (proxy_module.DeprecatedColorEnum, "2.0", "2.0"),  # deprecated_class, with target
            (proxy_module.WarnOnlyColorEnum, "2.0", "2.0"),  # deprecated_class, no target
            (proxy_module.MappedColorEnum, "2.0", "2.0"),  # deprecated_class, with args_mapping
            (proxy_module.depr_config_dict, "2.0", "2.0"),  # deprecated_instance
            (proxy_module.depr_config_dict_read_only, "2.0", "2.0"),  # deprecated_instance, read_only
        ],
    )
    def test_reported_at_or_after_deadline(self, callable_: Any, current_version: str, remove_in: str) -> None:  # noqa: ANN401
        """A wrapper at or past its remove_in deadline yields one message naming both versions.

        Reaching the removal version, or any later release, is the moment the deprecated code must be deleted; the gate
        reports exactly one message for the wrapper, quoting the scheduled and the current version.
        """
        (message,) = _check_expiry_for_callables([validate_deprecation_wrapper(callable_)], current_version)
        assert re.search(
            rf"scheduled for removal in version {remove_in}.*still exists in version {current_version}", message
        )

    def test_message_content(self) -> None:
        """The expiry message names the wrapper, both versions and the action to take.

        A maintainer reading a red CI job must learn which symbol to delete and why from the message alone, without
        re-running the scan locally.
        """
        wrapper = validate_deprecation_wrapper(proxy_module.decorated_pow_self)  # remove_in="0.5"
        (message,) = _check_expiry_for_callables([wrapper], "1.0")
        assert "decorated_pow_self" in message
        assert "0.5" in message
        assert "1.0" in message
        assert "scheduled for removal" in message
        assert "Please delete this deprecated code" in message

    def test_version_stage_ordering(self) -> None:
        """Pre-release stages order correctly per PEP 440: alpha < beta < rc < stable < post."""
        versions = ["1.5.0a1", "1.5.0b1", "1.5.0rc1", "1.5.0", "1.5.0.post1"]
        parsed = [_parse_version(v) for v in versions]
        assert parsed == sorted(parsed)


@_requires_packaging
class TestCheckModuleDeprecationExpiry:
    """Tests for validate_deprecation_expiry()."""

    def test_no_expired_before_deadline(self) -> None:
        """Module scan before any removal deadlines returns an empty list."""
        assert validate_deprecation_expiry("tests.collections.api_deprecated.core", "0.1", recursive=False) == []

    def test_expired_callables_detected(self) -> None:
        """Scan at or past a removal deadline returns error messages for expired callables."""
        expired = validate_deprecation_expiry("tests.collections.api_deprecated.core", "2.0", recursive=False)
        assert len(expired) > 0
        assert all(isinstance(msg, str) for msg in expired)
        assert all("scheduled for removal" in msg and "still exists" in msg for msg in expired)

    def test_expired_class_members_detected_by_default(self) -> None:
        """Expired class-member wrappers are reported without opting in via ``include_members``.

        The expiry check is the CI enforcement gate: a team using the documented default call must not
        have deprecated constructors and methods silently excluded while discovery
        (``find_deprecation_wrappers``) and reporting (``generate_deprecation_table``) include them by
        default. ``PastCls.__init__`` carries ``remove_in="0.4"`` and must be flagged at version 0.5.

        """
        expired = validate_deprecation_expiry("tests.collections.api_deprecated.core", "0.5", recursive=False)
        assert any("PastCls.__init__" in msg for msg in expired)

    def test_accepts_module_object(self) -> None:
        """Module objects are accepted alongside string paths."""
        assert validate_deprecation_expiry(proxy_module, "0.1", recursive=False) == []
        assert len(validate_deprecation_expiry(proxy_module, "1.0", recursive=False)) > 0

    def test_recursive_scans_submodules(self) -> None:
        """Recursive mode finds expired callables across the full package tree."""
        expired = validate_deprecation_expiry("tests", "10.0", recursive=True)
        assert len(expired) > 0

    def test_skips_callables_without_remove_in(self) -> None:
        """Warning-only deprecations without remove_in are silently skipped."""
        expired = validate_deprecation_expiry("tests.collections.api_deprecated.core", "100.0", recursive=False)
        assert isinstance(expired, list)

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
        write_pkg(tmp_path, "aud_broken_init_pkg", "raise RuntimeError('aud broken init')\n")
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
        """_get_package_version falls back to module.__version__ when importlib.metadata fails."""
        version = _get_package_version("deprecate")
        assert isinstance(version, str)
        assert len(version) > 0

    def test_proxy_objects_included_in_scan(self) -> None:
        """deprecated_class and deprecated_instance proxies appear in the expired list."""
        expired = validate_deprecation_expiry("tests.collections.api_deprecated.core", "3.0", recursive=False)
        expired_names = " ".join(expired)
        assert "DeprecatedColorEnum" in expired_names
        assert "DeprecatedColorDataClass" in expired_names
        assert "WarnOnlyColorEnum" in expired_names
        assert "depr_config_dict" in expired_names

    def test_skips_invalid_remove_in_version_with_warning(self) -> None:
        """Callables with a malformed remove_in are skipped with a ``UserWarning``, not raised."""
        bad_info = DeprecationWrapperInfo(
            module="tests.collections.api_deprecated.core",
            function="bad_version_fn",
            deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="not-semver"),
        )
        with (
            pytest.warns(UserWarning, match="unparsable `remove_in` version"),
            patch("deprecate.audit._lifecycle.find_deprecation_wrappers", return_value=[bad_info]),
        ):
            result = validate_deprecation_expiry("tests.collections.api_deprecated.core", "2.0", recursive=False)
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
        assert isinstance(result, list)

    def test_return_format(self) -> None:
        """Returns a list of string error messages; each message names the callable and version."""
        expired = validate_deprecation_expiry("tests.collections.api_deprecated.core", "2.0", recursive=False)
        assert all(isinstance(msg, str) for msg in expired)
        for msg in expired:
            assert "Callable" in msg or "scheduled" in msg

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
    """The public audit API resolves a package version exactly like the CLI does."""

    def test_package_version_maps_import_name_to_distribution(self, dist_mapped_package: str) -> None:
        """The import package resolves to the version of the distribution that ships it.

        Pillow/PIL and scikit-learn/sklearn ship under a distribution name that differs from the import name,
        and many packages publish no ``__version__``. The CLI already maps the import name to its distribution;
        the Python API must reach the same version instead of raising ``ImportError`` for the same package.
        """
        assert _get_package_version(dist_mapped_package) == "3.0"

    def test_expiry_auto_detects_distribution_version(self, dist_mapped_package: str) -> None:
        """``validate_deprecation_expiry`` without ``current_version`` flags a wrapper overdue at the dist version.

        A test suite that calls the expiry check without pinning a version relies on auto-detection; for a
        dist-mapped package it must report the overdue wrapper like ``pydeprecate expiry`` does, not fail to run.
        """
        expired = validate_deprecation_expiry(dist_mapped_package, recursive=False)
        assert len(expired) == 1
        assert "old_fn" in expired[0]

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

    def test_validate_deprecated_callable_emits_warning_and_forwards(self) -> None:
        """``validate_deprecated_callable`` warns and returns the same result as the new name."""
        with captured_warnings() as recorded:
            result_old = validate_deprecated_callable(proxy_module.decorated_pow_self)

        # The shim's own deprecation warning must appear in the record; identify it by message.
        shim_warns = [w for w in recorded if "validate_deprecated_callable" in str(w.message)]
        assert shim_warns, "Calling the shim must emit a FutureWarning about its own deprecation"
        assert shim_warns[0].category is FutureWarning

        # Result must equal the underlying new-name implementation called on the same input.
        result_new = validate_deprecation_wrapper(proxy_module.decorated_pow_self)
        assert result_old == result_new

    def test_find_deprecated_callables_emits_warning_and_forwards(self) -> None:
        """``find_deprecated_callables`` warns and returns the same list as ``find_deprecation_wrappers``."""
        with captured_warnings() as recorded:
            result_old = find_deprecated_callables(proxy_module, recursive=False)

        shim_warns = [w for w in recorded if "find_deprecated_callables" in str(w.message)]
        assert shim_warns, "Calling the shim must emit a FutureWarning about its own deprecation"
        assert shim_warns[0].category is FutureWarning

        result_new = find_deprecation_wrappers(proxy_module, recursive=False)
        assert {r.function for r in result_old} == {r.function for r in result_new}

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
        with captured_warnings() as recorded:
            info = DeprecatedCallableInfo(  # type: ignore[call-arg]
                module="tests", function="f", deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="2.0")
            )
        shim_warns = [w for w in recorded if "DeprecatedCallableInfo" in str(w.message)]
        assert shim_warns, "Calling DeprecatedCallableInfo(...) must emit FutureWarning about its own deprecation"
        assert shim_warns[0].category is FutureWarning
        assert isinstance(info, DeprecationWrapperInfo)
