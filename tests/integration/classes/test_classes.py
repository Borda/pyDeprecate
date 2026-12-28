"""Tests for deprecated classes and methods."""

import warnings
from collections.abc import Callable
from typing import cast

import pytest

from deprecate import TargetMode, assert_no_warnings, deprecated_class
from deprecate._types import DeprecationConfig, _DeprecatedCallable
from deprecate.proxy import _DeprecatedProxy
from tests._helpers import _captured_warnings
from tests.collections.api_current.core import NewCls, NewDataClass, NewEnum, NewIntEnum, Palette
from tests.collections.api_current.forwarding import SubclassableBase
from tests.collections.api_deprecated.core import (
    DecoratedDataClass,
    DecoratedEnum,
    DeprecatedDataClass,
    DeprecatedEnum,
    DeprecatedIntEnum,
    MappedEnum,
    MappedIntEnum,
    MappedValueEnum,
    PastCls,
    PastClsMapped,
    RedirectedDataClass,
    RedirectedEnum,
    SelfMappedEnum,
    ServiceCls,
    ThisCls,
    WrappedDataClass,
    WrappedEnum,
)
from tests.collections.api_deprecated.forwarding import (
    make_class_omitted_target_with_args,
    make_class_omitted_target_with_args_mapping,
    make_class_target_args_remap,
    make_class_target_notify_with_args,
)
from tests.collections.api_deprecated.legacy import ServiceCls as LegacyServiceCls
from tests.collections.api_deprecated.legacy import ThisCls as LegacyThisCls

# Parametrize cases for ServiceCls method tests that exist on BOTH the modern (TargetMode.NOTIFY /
# TargetMode.ARGS_REMAP) and legacy (target=None / target=True) ServiceCls fixtures.
_SERVICE_CLS_CASES = [
    pytest.param(ServiceCls, id="modern"),
    pytest.param(LegacyServiceCls, id="legacy"),
]

# Parametrize cases for ThisCls self-deprecation tests across modern and legacy variants.
_THIS_CLS_CASES = [
    pytest.param(ThisCls, id="modern"),
    pytest.param(LegacyThisCls, id="legacy"),
]

# Parametrize cases: (proxy, expected_name) for each form of deprecated_class()
_ENUM_CASES = [
    pytest.param(WrappedEnum, "OriginalEnum", id="wrapper-form"),
    pytest.param(DecoratedEnum, "DecoratedEnum", id="decorator-form"),
]
_DATACLASS_CASES = [
    pytest.param(WrappedDataClass, "OriginalDataClass", id="wrapper-form"),
    pytest.param(DecoratedDataClass, "DecoratedDataClass", id="decorator-form"),
]


class TestDeprecatedClass:
    """Tests for deprecated classes."""

    @pytest.mark.parametrize(
        ("cls", "args", "kwargs", "expected"),
        [
            pytest.param(PastCls, (2,), {"e": 0.1}, {"my_c": 2, "my_d": "efg", "my_e": 0.1}, id="forward"),
            # the old keyword ``old_c`` is renamed to ``c`` on the way to ``NewCls``
            pytest.param(PastClsMapped, (), {"old_c": 7, "e": 0.3}, {"my_c": 7, "my_e": 0.3}, id="args-mapping"),
        ],
    )
    def test_class_forward(
        self, cls: type, args: tuple[object, ...], kwargs: dict[str, object], expected: dict[str, object]
    ) -> None:
        """A class whose ``__init__`` is deprecated in favor of another class builds the new one and warns."""
        with pytest.warns(
            DeprecationWarning,
            match=f"The `{cls.__name__}` was deprecated since v0.2 in favor of "
            "`tests.collections.api_current.core.NewCls`. It will be removed in v0.4.",
        ):
            past = cls(*args, **kwargs)
        assert {name: getattr(past, name) for name in expected} == expected
        assert isinstance(past, NewCls)
        assert isinstance(past, cls)

    def test_class_forward_once(self) -> None:
        """Check that the warning is raised only on the first call to the wrapped __init__."""
        cast(_DeprecatedCallable, PastCls.__init__)._state.warned_calls = 0
        with pytest.warns(DeprecationWarning, match="It will be removed in v0.4."):
            PastCls(2)
        with assert_no_warnings():
            assert PastCls(c=2, d="", e=0.9999)

    @pytest.mark.parametrize("cls", _THIS_CLS_CASES)
    def test_class_self_new_args(self, cls: type) -> None:
        """Test deprecated class with self-referencing __init__, using new arguments."""
        with assert_no_warnings():
            this = cls(nc=1)
        assert this.my_c == 1
        assert isinstance(this, cls)

    @pytest.mark.parametrize("cls", _THIS_CLS_CASES)
    def test_class_self_deprecated_args(self, cls: type) -> None:
        """Test deprecated class with self-referencing __init__, using deprecated arguments."""
        with pytest.warns(
            DeprecationWarning,
            match=rf"The `{cls.__name__}` uses deprecated arguments: `c` -> `nc`."
            " They were deprecated since v0.3 and will be removed in v0.5.",
        ):
            this = cls(2)
        assert this.my_c == 2
        assert isinstance(this, cls)


class TestDeprecatedEnums:
    """Tests for deprecated Enum wrappers backed by _DeprecatedProxy via @deprecated_class."""

    @pytest.mark.parametrize(
        ("proxy", "args", "kwargs", "member"),
        [
            pytest.param(DeprecatedEnum, ("alpha",), {}, "ALPHA", id="by-string-value"),
            pytest.param(DeprecatedIntEnum, (1,), {}, "ONE", id="by-int-value"),
            # an Enum that only renames its own argument: ``old_value`` -> ``value``
            pytest.param(SelfMappedEnum, (), {"old_value": "alpha"}, "ALPHA", id="self-argument-mapping"),
        ],
    )
    def test_enum_call_returns_own_member(
        self, proxy: _DeprecatedProxy, args: tuple[object, ...], kwargs: dict[str, object], member: str
    ) -> None:
        """Calling a deprecated Enum without a replacement Enum warns and returns its own member."""
        # read from the real class: a member read through the proxy warns too and would hide a silent call
        expected = getattr(proxy.__wrapped__, member)
        with pytest.warns(FutureWarning):
            assert proxy(*args, **kwargs) is expected

    def test_enum_invalid_value_raises_value_error(self) -> None:
        """Test that invalid Enum values still raise ValueError."""
        with pytest.warns(FutureWarning), pytest.raises(ValueError, match="nonexistent"):
            DeprecatedEnum("nonexistent")

    def test_enum_attribute_access_warns(self) -> None:
        """Test that attribute access on a deprecated Enum proxy emits a FutureWarning.

        Unlike the old ``_DeprecatedEnumWrapper``, ``_DeprecatedProxy`` warns on every access (attribute, subscript,
        call) — consistent with deprecating the class as a whole.

        """
        with pytest.warns(FutureWarning):
            assert DeprecatedEnum.ALPHA.value == "alpha"
        with pytest.warns(FutureWarning):
            assert DeprecatedEnum["ALPHA"] is DeprecatedEnum.ALPHA

    @pytest.mark.parametrize(
        ("proxy", "args", "kwargs", "member"),
        [
            pytest.param(RedirectedEnum, ("alpha",), {}, NewEnum.ALPHA, id="redirects-to-replacement"),
            pytest.param(MappedEnum, (), {"old_value": "alpha"}, NewEnum.ALPHA, id="argument-mapping-forwards"),
            pytest.param(MappedEnum, ("alpha",), {}, NewEnum.ALPHA, id="argument-mapping-positional-value"),
            pytest.param(MappedIntEnum, (), {"old_value": 1}, NewIntEnum.ALPHA, id="argument-mapping-int-forwards"),
            pytest.param(
                MappedValueEnum, (), {"old_value": "alpha"}, NewEnum.ALPHA, id="argument-mapping-value-differs"
            ),
        ],
    )
    def test_enum_call_returns_replacement_member(
        self, proxy: _DeprecatedProxy, args: tuple[object, ...], kwargs: dict[str, object], member: object
    ) -> None:
        """Calling a deprecated Enum that forwards to a replacement warns and returns the replacement member.

        Each case is a call a user may still have in old code:

        - a deprecated Enum forwarding to a replacement Enum, called with a positional value;
        - a mapped Enum called with the deprecated ``old_value`` keyword;
        - the same mapped Enum called with a positional value;
        - an int Enum forwarding the ``old_value`` keyword to ``NewIntEnum``;
        - an Enum whose own values differ from those of the new Enum.

        """
        with pytest.warns(FutureWarning):
            assert proxy(*args, **kwargs) is member


class TestDeprecatedDataclasses:
    """Tests for deprecated dataclass wrappers."""

    def test_dataclass_positional_and_keyword_init(self) -> None:
        """Test that deprecated dataclass supports positional and keyword args."""
        with pytest.warns(FutureWarning):
            instance = DeprecatedDataClass("alpha", 2)
        assert instance.label == "alpha"
        assert instance.total == 2
        with pytest.warns(FutureWarning):
            instance = DeprecatedDataClass(label="beta")
        assert instance.label == "beta"
        assert instance.total == 0

    def test_dataclass_forwarding(self) -> None:
        """Test deprecated dataclass forwarding to NewDataClass."""
        with pytest.warns(FutureWarning):
            instance = RedirectedDataClass("alpha", 2)
        assert instance.label == "alpha"
        assert instance.total == 2
        assert isinstance(instance, NewDataClass)


class TestDeprecatedClassMethod:
    """Tests for @deprecated applied to individual class methods (non-__init__)."""

    @pytest.mark.parametrize("service_cls", _SERVICE_CLS_CASES)
    def test_warn_only_method_emits_warning(self, service_cls: type) -> None:
        """A warn-only method warns with its name and versions, then runs its own body.

        A library announces the removal of a method that has no replacement yet: callers still get the same result and
        are told since when it is deprecated and in which release it goes away.
        """
        svc = service_cls()
        with pytest.warns(FutureWarning, match="old_warn_method.*deprecated since v1.0.*removed in v2.0"):
            result = svc.old_warn_method(5)
        assert result == 10

    def test_redirect_method_emits_warning(self) -> None:
        """A method redirected to ``compute`` warns naming both methods and returns what ``compute`` returns."""
        svc = ServiceCls()
        with pytest.warns(FutureWarning, match="old_redirect_method.*compute"):
            result = svc.old_redirect_method(5)
        assert result == svc.compute(5)

    @pytest.mark.parametrize(
        ("args", "kwargs"),
        [
            pytest.param((), {"x": 5}, id="keyword"),
            pytest.param((5,), {}, id="positional"),
        ],
    )
    def test_args_mapping_renames_argument(self, args: tuple[int, ...], kwargs: dict[str, int]) -> None:
        """``args_mapping`` renames ``x`` to ``value`` for ``compute_scaled``, however ``x`` is passed."""
        svc = ServiceCls()
        with pytest.warns(FutureWarning, match="old_mapped_method"):
            result = svc.old_mapped_method(*args, **kwargs)
        assert result == svc.compute_scaled(value=5)

    @pytest.mark.parametrize("service_cls", _SERVICE_CLS_CASES)
    def test_self_rename_with_deprecated_arg_warns(self, service_cls: type) -> None:
        """``target=True`` with args_mapping renames old_x->x within the same method."""
        svc = service_cls()
        with pytest.warns(FutureWarning, match="self_renamed_method.*old_x.*x"):
            result = svc.self_renamed_method(old_x=5)
        assert result == 10

    @pytest.mark.parametrize("service_cls", _SERVICE_CLS_CASES)
    def test_self_rename_with_new_arg_no_warning(self, service_cls: type) -> None:
        """Calling with the new arg name (x) does not trigger a deprecation warning."""
        svc = service_cls()
        with assert_no_warnings():
            result = svc.self_renamed_method(x=3)
        assert result == 6


def test_deprecated_class_attribute_set_at_decoration_time() -> None:
    """Test that __deprecation_config__ attribute is set at decoration time, not call time.

    This verifies that the __deprecation_config__ attribute is available immediately after the decorator is
    applied, without needing to call the class first; and that __deprecated__ is already a rendered message
    string at the same point, not deferred to first warning emission.

    """
    # Verify __deprecation_config__/__deprecated__ are set on __init__ WITHOUT instantiating the class
    assert hasattr(PastCls.__init__, "__deprecation_config__")
    assert hasattr(PastCls.__init__, "__deprecated__")
    assert PastCls.__init__.__deprecation_config__ == DeprecationConfig(
        deprecated_in="0.2", remove_in="0.4", name="__init__", target=NewCls, args_mapping=None
    )
    assert isinstance(PastCls.__init__.__deprecated__, str)
    assert "PastCls" in PastCls.__init__.__deprecated__
    assert "0.2" in PastCls.__init__.__deprecated__


class _ClassFormBase:
    """Shared base for deprecated_class() form-equivalence tests.

    The form proxies (``WrappedEnum``, ``DecoratedEnum``, ``WrappedDataClass``, ``DecoratedDataClass``) live in
    the ``tests.collections.api_deprecated`` modules, so conftest resets their warn budgets before each test.
    """


@pytest.mark.parametrize(("proxy", "name"), _ENUM_CASES)
class TestEnumFormEquivalence(_ClassFormBase):
    """Both decorator and wrapper form of deprecated_class() produce identical behaviour for Enums."""

    def test_emits_warning(self, proxy: _DeprecatedProxy, name: str) -> None:
        """Accessing proxy.ALPHA emits a FutureWarning with class name and version info."""
        with pytest.warns(FutureWarning, match=rf"{name}.*deprecated since v0\.5.*removed in v1\.0"):
            _ = proxy.ALPHA

    def test_attribute_forwarding(self, proxy: _DeprecatedProxy, name: str) -> None:
        """proxy.ALPHA forwards to NewEnum.ALPHA."""
        with pytest.warns(FutureWarning):
            member = proxy.ALPHA
        assert member.value == "alpha"
        assert member is NewEnum.ALPHA

    def test_isinstance_check(self, proxy: _DeprecatedProxy, name: str) -> None:
        """isinstance(NewEnum.ALPHA, proxy) is True via __instancecheck__."""
        assert isinstance(NewEnum.ALPHA, proxy)  # type: ignore[arg-type]

    def test_issubclass_check(self, proxy: _DeprecatedProxy, name: str) -> None:
        """``issubclass(NewEnum, proxy)`` is True via __subclasscheck__."""
        assert issubclass(NewEnum, proxy)  # type: ignore[arg-type]

    def test_deprecated_metadata(self, proxy: _DeprecatedProxy, name: str) -> None:
        """Record equivalent enum metadata for decorator and wrapper forms.

        During the v0.13 metadata migration, both public construction forms must expose the same configuration so
        audit tools do not classify otherwise-equivalent deprecated enums differently.
        """
        dep = object.__getattribute__(proxy, "__deprecation_config__")
        assert isinstance(dep, DeprecationConfig)
        assert dep.deprecated_in == "0.5"
        assert dep.remove_in == "1.0"
        assert dep.target is NewEnum
        assert dep.name == name

    def test_warn_once(self, proxy: _DeprecatedProxy, name: str) -> None:
        """With num_warns=1, two attribute accesses emit exactly one warning."""
        with _captured_warnings() as caught:
            _ = proxy.ALPHA
            _ = proxy.BETA
        assert len(caught) == 1


@pytest.mark.parametrize(("proxy", "name"), _DATACLASS_CASES)
class TestDataclassFormEquivalence(_ClassFormBase):
    """Both decorator and wrapper form of deprecated_class() produce identical behaviour for dataclasses."""

    def test_emits_warning(self, proxy: _DeprecatedProxy, name: str) -> None:
        """Instantiating proxy emits a FutureWarning with class name and version info."""
        with pytest.warns(FutureWarning, match=rf"{name}.*deprecated since v0\.5.*removed in v1\.0"):
            proxy(label="x")

    def test_forwarding(self, proxy: _DeprecatedProxy, name: str) -> None:
        """proxy(label='x') returns a NewDataClass instance with correct fields."""
        with pytest.warns(FutureWarning):
            instance = proxy(label="x")
        assert isinstance(instance, NewDataClass)
        assert instance.label == "x"
        assert instance.total == 0

    def test_deprecated_metadata(self, proxy: _DeprecatedProxy, name: str) -> None:
        """Record equivalent dataclass metadata for decorator and wrapper forms.

        Applications may migrate between the two class APIs without changing their audit expectations, so both
        forms must preserve the same target, versions, and declared name.
        """
        dep = object.__getattribute__(proxy, "__deprecation_config__")
        assert isinstance(dep, DeprecationConfig)
        assert dep.deprecated_in == "0.5"
        assert dep.remove_in == "1.0"
        assert dep.target is NewDataClass
        assert dep.name == name


class TestDeprecatedClassWithTargetMode:
    """@deprecated applied to a class source with TargetMode values."""

    @pytest.mark.parametrize(
        "notice",
        [
            pytest.param("ignores `args_mapping`", id="args-mapping"),
            pytest.param("ignores `args_extra`", id="args-extra"),
        ],
    )
    def test_explicit_notify_warns_misconfig(self, notice: str) -> None:
        """@deprecated(target=TargetMode.NOTIFY, ...) with forwarding arguments on a class warns about each one.

        The front door's default is ``TargetMode.AUTO`` (infer the mode), so a ``NOTIFY`` seen here was
        deliberately typed by the caller. Combining it with ``args_mapping`` is contradictory and pyDeprecate
        cannot judge whether the target or the mapping is the mistake — the explicit choice is flagged, never
        silently rewritten.

        With the explicit ``NOTIFY`` kept (no auto-resolve), ``args_extra`` has no forwarded call to merge
        into — it is a dead knob and must be flagged at decoration time alongside the ignored mapping.

        """
        with _captured_warnings() as caught:
            make_class_target_notify_with_args()

        misconfig_warns = [w for w in caught if notice in str(w.message)]
        assert misconfig_warns

    def test_explicit_notify_with_args_mapping_keeps_mode_and_flags(self) -> None:
        """Explicit NOTIFY + args_mapping keeps ``target=NOTIFY`` and records ``misconfigured=True``.

        The user's explicit configuration is preserved in audit metadata — mode untouched, mapping stored for
        inspection — so CI tooling can surface exactly what the caller wrote instead of a silently promoted
        substitute.

        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            cls = make_class_target_notify_with_args()
        dep = object.__getattribute__(cls, "__deprecation_config__")
        assert dep.target is TargetMode.NOTIFY
        assert dep.misconfigured is True

    @pytest.mark.parametrize(
        "build",
        [
            # no ``target``: the ``TargetMode.AUTO`` default infers the mode from the mapping
            pytest.param(make_class_omitted_target_with_args, id="omitted-target"),
            pytest.param(make_class_omitted_target_with_args_mapping, id="omitted-target-mapping-only"),
            # ``target=TargetMode.ARGS_REMAP`` written out: the class branch must not collapse it
            pytest.param(make_class_target_args_remap, id="explicit-args-remap"),
        ],
    )
    def test_args_remap_mode_recorded(self, build: Callable[[], type]) -> None:
        """A class with ``args_mapping`` records ``ARGS_REMAP`` and the mapping, with no misconfiguration.

        Audit tools read these three fields; neither spelling of per-argument deprecation may be flagged.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            cls = build()
        dep = object.__getattribute__(cls, "__deprecation_config__")
        assert (dep.target, dep.args_mapping, dep.misconfigured) == (
            TargetMode.ARGS_REMAP,
            {"old_key": "new_key"},
            False,
        )

    def test_omitted_target_remap_and_extra_fire_on_old_arg(self) -> None:
        """Calling with the deprecated ``old_key`` name warns, remaps to ``new_key``, and merges ``args_extra``.

        A caller still using the old constructor keyword after a class migrates to
        ``@deprecated(args_mapping=..., args_extra=...)`` (target omitted) must see the auto-resolved
        ARGS_REMAP behaviour end to end: the old keyword is renamed AND the extra injected keyword reaches the
        constructor, exactly as it would for an explicit ``target=TargetMode.ARGS_REMAP`` proxy.

        """
        with _captured_warnings() as caught:
            cls = make_class_omitted_target_with_args()
            instance = cls(old_key=5)

        assert instance.new_key == 5
        assert instance.injected == "x"
        dep_warns = [w for w in caught if issubclass(w.category, FutureWarning)]
        assert dep_warns

    def test_omitted_target_remaps_without_extra(self) -> None:
        """A mapping alone is enough to rename a constructor argument.

        A maintainer renames one constructor keyword and writes only ``@deprecated(args_mapping=...)`` on the class,
        with no ``target`` and nothing to inject. The old keyword must warn and still reach the constructor. With the
        default warning budget only the first such call warns, and later calls keep being renamed silently.

        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            cls = make_class_omitted_target_with_args_mapping()

        with pytest.warns(FutureWarning, match="`old_key` -> `new_key`"):
            first = cls(old_key=3)
        with assert_no_warnings(FutureWarning):
            second = cls(old_key=4)
        assert (first.new_key, second.new_key) == (3, 4)

    @pytest.mark.parametrize(
        "build",
        [
            pytest.param(make_class_omitted_target_with_args, id="with-args-extra"),
            pytest.param(make_class_omitted_target_with_args_mapping, id="mapping-only"),
        ],
    )
    def test_omitted_target_silent_on_new_arg(self, build: Callable[[], type]) -> None:
        """Calling with the new ``new_key`` name directly is silent — ARGS_REMAP only warns on the old name."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            cls = build()

        with assert_no_warnings(FutureWarning):
            instance = cls(new_key=7)
        assert instance.new_key == 7


class TestDeprecatedClassSubclassing:
    """End-to-end subclassing and call behaviour of ``deprecated_class`` aliases."""

    def test_subclass_inherits_from_replacement(self) -> None:
        """A subclass written against a deprecated class alias inherits the real replacement behaviour and warns once.

        When a public base class is renamed mid-migration and its old name wrapped in ``deprecated_class``, existing
        ``class Child(OldName): ...`` code must still produce a working subclass — proven here by calling an inherited
        method — while surfacing exactly one deprecation warning for the subclassing use.
        """
        alias = deprecated_class(deprecated_in="1.0", remove_in="2.0")(SubclassableBase)
        with pytest.warns(FutureWarning, match=r"The `SubclassableBase` was deprecated since v1\.0"):

            class Child(alias):  # type: ignore[misc,valid-type]
                """Downstream subclass of the deprecated alias."""

        assert issubclass(Child, SubclassableBase)
        assert Child().greet() == "hello"

    def test_attrs_remap_instantiation_is_silent(self) -> None:
        """Instantiating an ATTRS_REMAP-deprecated class emits no warning; only the listed attribute access does.

        A class deprecating a single attribute alias (``color`` → ``colour``) must not brand the whole class
        deprecated on construction — plain ``Alias()`` stays silent while ``Alias.color`` still warns.
        """
        alias = deprecated_class(attrs_mapping={"color": "colour"}, deprecated_in="1.0", remove_in="2.0")(Palette)
        with assert_no_warnings():
            _ = alias()
        with pytest.warns(FutureWarning, match="color"):
            _ = alias.color  # type: ignore[attr-defined]


class TestTemplateMgsAliasOnDeprecatedClassEntryPoint:
    """The deprecated ``template_mgs`` alias resolves through the ``deprecated_class`` entry point.

    A maintainer who never migrated off the old, typo'd ``template_mgs`` spelling reaches for the strict
    ``deprecated_class`` factory directly — this must keep working end-to-end, not just through the
    isolated ``_resolve_message_template_alias`` unit test.
    """

    def test_alias_alone_warns_and_resolves(self) -> None:
        """Supplying only ``template_mgs`` warns ``FutureWarning`` and is adopted as ``message_template``."""
        with pytest.warns(FutureWarning, match="`template_mgs` is deprecated"):
            proxy = deprecated_class(
                deprecated_in="1.0", remove_in="2.0", template_mgs="Alias notice for `%(source_name)s`."
            )(Palette)
        dep = object.__getattribute__(proxy, "__deprecation_config__")
        assert dep.message_template == "Alias notice for `%(source_name)s`."

    def test_alias_and_message_template_together_raises(self) -> None:
        """Supplying both ``template_mgs`` and ``message_template`` raises ``TypeError`` — no silent merge."""
        with pytest.raises(TypeError, match="pass only one"):
            deprecated_class(
                deprecated_in="1.0",
                remove_in="2.0",
                message_template="Canonical notice.",
                template_mgs="Legacy notice.",
            )(Palette)
