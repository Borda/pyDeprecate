"""Unit tests for :mod:`deprecate.audit._findings`: the finding records the CLI gates on."""

from types import ModuleType
from typing import Any

import pytest

from deprecate._types import DeprecationConfig, TargetMode
from deprecate.audit import ChainType, DeprecationWrapperInfo, PolicyRule, find_deprecation_wrappers
from deprecate.audit._findings import _Check, _Rule, _wrapper_findings
from deprecate.audit._lifecycle import _check_expiry_for_callables, _expiry_findings
from deprecate.audit._policy import _build_policy_spec, _check_policy_for_callables, _policy_findings
from deprecate.proxy import deprecated_class

_DEPRS_CASE_DIAGNOSTIC_ARGS: dict[str, Any] = {"deprecated_in": "1.0", "remove_in": "2.0"}

_EXPIRED_WRAPPER = DeprecationWrapperInfo(
    module="pkg", function="old_fn", deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="1.0")
)


class TestWrapperFindings:
    """``_wrapper_findings`` turns the flags of one scanned wrapper into one finding per rule."""

    def test_one_finding_per_rule_with_details(self) -> None:
        """Three invalid argument names are one ``invalid-args`` finding with three details.

        One finding per ``(rule, module, symbol)`` keeps the finding id unique without line numbers, so a report or
        a later baseline can name the wrapper once whatever number of arguments it gets wrong.

        """
        info = DeprecationWrapperInfo(module="pkg", function="old_fn", invalid_args=["a", "b", "c"])
        findings = _wrapper_findings(info)
        assert [(finding.id, finding.details) for finding in findings] == [("invalid-args:pkg:old_fn", ("a", "b", "c"))]

    @pytest.mark.parametrize(
        ("field", "rule"),
        [
            pytest.param("invalid_args", "invalid-args", id="unknown-argument"),
            pytest.param("identity_args_mapping", "identity-mapping", id="mapped-to-itself"),
            pytest.param("args_mapping_positional_only", "positional-only-mapping", id="positional-only"),
        ],
    )
    def test_argument_names_that_are_no_strings(self, field: str, rule: str) -> None:
        """Name an argument key that is not a string by its text instead of failing on it.

        A maintainer writes ``args_mapping={1: "amount"}``, meaning the first argument. The audit has to report that
        mistake, and one such wrapper must not end an audit of the whole package.
        """
        wrong: Any = [1, "b"]
        (finding,) = _wrapper_findings(DeprecationWrapperInfo(module="pkg", function="old_fn", **{field: wrong}))
        assert (finding.rule.value, finding.details) == (rule, ("1", "b"))
        assert finding.message.endswith(": 1, b")

    def test_rules_come_in_fixed_order(self) -> None:
        """A wrapper with every flag set yields the rules in report order, the chain one from the ``chains`` family.

        A badly misconfigured wrapper trips every audit rule at once, and a report or CI gate then walks its
        findings.  The findings must come out in one fixed order (``invalid-args`` first, ``chain`` last) so that
        output stays stable between runs, and the ``chain`` finding, the last one, must belong to the ``chains``
        check while all other findings belong to the plain ``check`` family.

        """
        info = DeprecationWrapperInfo(
            module="pkg",
            function="old_fn",
            deprecated_info=DeprecationConfig(target=TargetMode.NOTIFY, args_mapping={"a": "a"}),
            invalid_args=["x"],
            identity_args_mapping=["a"],
            no_effect=True,
            misconfigured_target=True,
            chain_type=ChainType.TARGET,
            args_mapping_positional_only=["a"],
            inner_order_property=True,
        )
        findings = _wrapper_findings(info)
        actual = [finding.rule.value for finding in findings]
        expected = [
            "invalid-args",
            "misconfigured-target",
            "inner-order-property",
            "identity-mapping",
            "no-effect",
            "positional-only-mapping",
            "chain",
        ]
        assert actual == expected
        assert {finding.check for finding in findings} == {_Check.CHECK, _Check.CHAINS}
        assert findings[-1].check is _Check.CHAINS

    @pytest.mark.parametrize(
        ("config", "case"),
        [
            pytest.param(
                DeprecationConfig(target=TargetMode.NOTIFY, args_mapping={"old_x": "x"}),
                "`TargetMode.NOTIFY` with `args_mapping`",
                id="notify-with-args-mapping",
            ),
            pytest.param(
                DeprecationConfig(target=TargetMode.NOTIFY, args_extra={"bias": 1}),
                "`TargetMode.NOTIFY` with `args_extra`",
                id="notify-with-args-extra",
            ),
            pytest.param(
                DeprecationConfig(target=TargetMode.ARGS_REMAP, args_mapping={}),
                "`TargetMode.ARGS_REMAP` with an empty `args_mapping`",
                id="args-remap-without-mapping",
            ),
            pytest.param(
                DeprecationConfig(target=TargetMode.ATTRS_REMAP, attrs_mapping=None),
                "`TargetMode.ATTRS_REMAP` without an `attrs_mapping`",
                id="attrs-remap-without-mapping",
            ),
            pytest.param(
                DeprecationConfig(target=TargetMode.ATTRS_REMAP, attrs_mapping={"a": "b"}, args_mapping={"x": "y"}),
                "`TargetMode.ATTRS_REMAP` with `args_mapping`",
                id="attrs-remap-with-args-mapping",
            ),
            pytest.param(
                DeprecationConfig(target=TargetMode.ATTRS_REMAP, attrs_mapping={"a": "b"}, args_extra={"bias": 1}),
                "`TargetMode.ATTRS_REMAP` with `args_extra`",
                id="attrs-remap-with-args-extra",
            ),
            pytest.param(
                DeprecationConfig(target=TargetMode.ARGS_REMAP, args_mapping={"x": "y"}, attrs_mapping={"a": "b"}),
                "`TargetMode.ARGS_REMAP` with both mappings (attribute redirects remain active)",
                id="args-remap-with-attrs-mapping",
            ),
            pytest.param(
                DeprecationConfig(target=TargetMode.NOTIFY, misconfigured=True), "`target=False`", id="target-false"
            ),
            pytest.param(
                DeprecationConfig(target=TargetMode.ARGS_REMAP, args_mapping={"old_x": "x"}, call_options_inert=True),
                "`args_mapping` on a served object that is not callable",
                id="args-mapping-on-uncalled-object",
            ),
            pytest.param(
                DeprecationConfig(target=None, args_extra={"bias": 1}, call_options_inert=True),
                "`args_extra` on a served object that is not callable",
                id="args-extra-on-uncalled-object",
            ),
            pytest.param(
                DeprecationConfig(target={"timeout": 30}, args_mapping={"old_x": "x"}, call_options_inert=True),
                "`args_mapping` on a served object that is not callable",
                id="args-mapping-on-uncalled-replacement",
            ),
        ],
    )
    def test_misconfigured_target_names_the_case(self, config: DeprecationConfig, case: str) -> None:
        """A misconfigured target names the contradiction, so the report says what to change.

        All spellings of the misconfiguration (a mapping or extra arguments the notify-only mode ignores, a remap mode
        with nothing to remap, the invalid ``target=False`` sentinel, call-time options on an object that is never
        called) are errors in ``check``; the reader needs to know which one the wrapper has. The last case stores a
        target that reads as ``ARGS_REMAP``, as unset, or as the data replacement, so it must be named from its own
        signal rather than from the target.

        """
        info = DeprecationWrapperInfo(
            module="pkg", function="old_fn", deprecated_info=config, misconfigured_target=True
        )
        (finding,) = _wrapper_findings(info)
        assert (finding.rule, finding.details) == (_Rule.MISCONFIGURED_TARGET, (case,))
        assert case in finding.message

    def test_legacy_class_target_remap_yields_a_finding(self) -> None:
        """A legacy invalid target still yields a finding after normalization.

        Older libraries may use the false target sentinel together with an attribute alias. The factory records the
        invalid sentinel before picking the effective remap mode, leaving no call-time options for the audit to name.
        """
        module = ModuleType("legacy")
        with pytest.warns(UserWarning, match="target=False"):
            proxy = deprecated_class(target=False, attrs_mapping={"clone": "copy"}, **_DEPRS_CASE_DIAGNOSTIC_ARGS)(dict)
        vars(module)["OldDict"] = proxy

        (wrapper,) = find_deprecation_wrappers(module)
        (finding,) = _wrapper_findings(wrapper)

        assert finding.rule is _Rule.MISCONFIGURED_TARGET
        assert "target=False" in finding.details[0]

    def test_cleared_call_options_still_yield_a_finding(self) -> None:
        """An audit retains the misconfiguration when the original extras dict is emptied.

        A callable class uses attribute remapping with an ignored constructor override. If the caller clears its
        extras dict after decoration, older metadata can retain only the misconfiguration flag.
        """
        extras = {"default": 1}
        with pytest.warns(UserWarning, match="ignores `args_extra`"):
            proxy = deprecated_class(
                target=TargetMode.ATTRS_REMAP,
                attrs_mapping={"clone": "copy"},
                args_extra=extras,
                **_DEPRS_CASE_DIAGNOSTIC_ARGS,
            )(dict)
        extras.clear()
        module = ModuleType("legacy")
        vars(module)["OldDict"] = proxy

        (wrapper,) = find_deprecation_wrappers(module)
        (finding,) = _wrapper_findings(wrapper)

        assert finding.rule is _Rule.MISCONFIGURED_TARGET
        assert "ATTRS_REMAP" in finding.details[0]

    def test_call_remap_diagnostic_keeps_attribute_redirects(self) -> None:
        """A flag for mixed remapping should not imply the supported attribute reads can be removed.

        The mode describes call-time remapping, but a deprecated attribute name on the same proxy still
        redirects. Verify the decoration warning and audit wording alongside the actual attribute read.
        """

        class Options:
            """Expose the replacement attribute and receive remapped constructor arguments."""

            active = 3

            def __init__(self, flag: bool = False) -> None:
                """Store the renamed keyword."""
                self.flag = flag

        with pytest.warns(UserWarning, match=r"attribute reads still use `attrs_mapping`"):
            proxy = deprecated_class(
                target=TargetMode.ARGS_REMAP,
                args_mapping={"old_flag": "flag"},
                attrs_mapping={"old_active": "active"},
                **_DEPRS_CASE_DIAGNOSTIC_ARGS,
            )(Options)
        module = ModuleType("legacy")
        vars(module)["Options"] = proxy

        with pytest.warns(FutureWarning, match="old_active"):
            assert proxy.old_active == 3  # type: ignore[attr-defined]
        (wrapper,) = find_deprecation_wrappers(module)
        (finding,) = _wrapper_findings(wrapper)
        assert "attribute redirects remain active" in finding.details[0]

    def test_clean_wrapper_has_no_finding(self) -> None:
        """A wrapper with no flag set yields nothing."""
        assert _wrapper_findings(DeprecationWrapperInfo(module="pkg", function="old_fn")) == []


class TestCheckFindings:
    """The expiry and policy builders carry exactly the messages the Python API returns."""

    def test_expiry_messages_match_the_api(self) -> None:
        """Each ``expired`` finding's message is the string ``validate_deprecation_expiry`` reports.

        The CLI prints and gates on findings while the API returns strings; both must say the same thing.

        """
        findings = _expiry_findings([_EXPIRED_WRAPPER], "2.0")
        assert [finding.rule for finding in findings] == [_Rule.EXPIRED]
        assert [finding.message for finding in findings] == _check_expiry_for_callables([_EXPIRED_WRAPPER], "2.0")
        assert (findings[0].deprecated_in, findings[0].remove_in) == ("1.0", "1.0")

    def test_policy_findings_carry_their_rule(self) -> None:
        """A wrapper breaking both policy rules gives one finding per rule, each with the API's message."""
        spec = _build_policy_spec("0.3", True)
        findings = _policy_findings([_EXPIRED_WRAPPER], spec)
        assert [finding.rule for finding in findings] == [_Rule.MIN_GRACE, _Rule.MESSAGE_REQUIRED]
        assert [finding.message for finding in findings] == _check_policy_for_callables([_EXPIRED_WRAPPER], spec)

    @pytest.mark.parametrize("rule", list(PolicyRule))
    def test_policy_rule_slugs_match(self, rule: PolicyRule) -> None:
        """Each finding rule of a policy check has the slug of the public ``PolicyRule`` it reports."""
        assert _Rule(rule.value).value == rule.value
