"""Unit tests for proxy target resolution and constructor mapping validation."""

import warnings
from collections.abc import Callable
from dataclasses import dataclass as dc_decorator
from typing import Any, Optional

import pytest

from deprecate.proxy import deprecated_class, deprecated_instance
from deprecate.proxy.resolve import _served_source_names
from tests._helpers import _captured_warnings
from tests.collections.api_current.core import AutoExpandDC, PositionalOnlyTarget
from tests.collections.api_deprecated.core import (
    _DEPRS_CASE_STD_ARGS,
    DepAutoExpandDC,
    DepPositionalOnly,
    DepPositionalOnlyDerived,
    DepPositionalOnlyImmutable,
    DepPositionalOnlyMixed,
    DepPositionalOnlyRequired,
)
from tests.collections.api_deprecated.forwarding import (
    DepAutoExpandInitFalseDC,
    DepAutoExpandOverriddenInitDC,
    DepAutoExpandReqDC,
)

# ---------------------------------------------------------------------------
# Dataclass dual-surface auto-expand
# ---------------------------------------------------------------------------


class TestDataclassAutoExpand:
    """attrs_mapping auto-expansion to args_mapping for ``@dataclass`` targets.

    When ``deprecated_class`` is applied to a ``@dataclass`` with only ``attrs_mapping``
    configured, the proxy must automatically expand into ``args_mapping`` so that both the
    attribute-access surface (post-construction ``__getattr__``) and the constructor-call
    surface (``DC(old_field=5)``) emit ``FutureWarning`` from a single decoration call.
    """

    @pytest.mark.parametrize(
        ("proxy", "value"),
        [
            pytest.param(DepAutoExpandDC, 5, id="defaulted_field"),
            pytest.param(DepAutoExpandReqDC, 5, id="required_field"),
            pytest.param(DepAutoExpandOverriddenInitDC, 7, id="overridden_init"),
        ],
    )
    def test_constructor_kwarg_warns_after_auto_expand(self, proxy: Callable[..., Any], value: int) -> None:
        """Calling the proxy with the deprecated kwarg emits FutureWarning and constructs after auto-expand.

        After auto-expand the proxy has ``args_mapping={"old_field": "new_field"}``, so the FutureWarning fires and the
        instance is created with ``new_field`` set to the passed value.

        - ``DepAutoExpandDC``: before the fix, ``attrs_mapping``-only on a dataclass meant calling ``DC(old_field=5)``
          raised ``TypeError``.
        - ``DepAutoExpandReqDC``: ``AutoExpandReqDC`` has a required (no-default) field ``new_field``.  Without
          auto-expand the call would raise ``TypeError`` because ``new_field`` is required and ``old_field`` is not
          recognised by the dataclass constructor.
        - ``DepAutoExpandOverriddenInitDC``: the instance is created by the overridden ``__init__`` which accepts
          ``new_field``.

        """
        with pytest.warns(FutureWarning):
            instance = proxy(old_field=value)
        assert instance.new_field == value

    def test_class_proxy_attribute_access_warns(self) -> None:
        """Accessing the deprecated alias via the class proxy emits FutureWarning.

        ``attrs_mapping`` operates at the class-proxy level: ``DepAutoExpandDC.old_field``
        routes through the proxy's ``__getattr__``, emits FutureWarning, and returns the
        value of the canonical field.  Instance-level attribute access is not proxied —
        instances returned by the callable target are plain dataclass objects.
        """
        with pytest.warns(FutureWarning):
            _ = DepAutoExpandDC.old_field  # type: ignore[attr-defined]  # class-proxy access, not instance attr

    @pytest.mark.parametrize(
        "proxy",
        [
            pytest.param(DepAutoExpandDC, id="generated_init"),
            pytest.param(DepAutoExpandOverriddenInitDC, id="overridden_init_in_range_field"),
            pytest.param(DepAutoExpandInitFalseDC, id="beside_init_false_field"),
        ],
    )
    def test_auto_expanded_keys_recorded_on_deprecated_meta(self, proxy: object) -> None:
        """``args_mapping_auto_expanded`` on ``__deprecation_config__`` lists the auto-copied key.

        Audit tools read ``DeprecationConfig.args_mapping_auto_expanded`` to distinguish
        auto-generated entries from user-supplied ones.

        Fields present in an overridden ``__init__`` signature are auto-expanded too.
        ``AutoExpandOverriddenInitDC`` overrides ``__init__`` to accept only ``new_field``.
        ``old_field`` → ``new_field`` must appear in ``args_mapping_auto_expanded`` because
        ``new_field`` is in ``inspect.signature``.

        A computed field declared with ``init=False`` is never expanded, but it must not keep the key of its neighbour
        ``old_field`` out of the record.
        """
        meta = object.__getattribute__(proxy, "__deprecation_config__")
        assert "old_field" in meta.args_mapping_auto_expanded

    def test_explicit_args_mapping_not_overwritten(self) -> None:
        """Explicit ``args_mapping`` entry for the same key is not overwritten.

        When the user supplies ``args_mapping={"old_field": ...}`` explicitly, the auto-
        expand skips that key so the user-supplied value always wins.
        """
        with pytest.warns(UserWarning, match="has both `args_mapping` and `attrs_mapping` configured"):
            proxy = deprecated_class(
                attrs_mapping={"old_field": "new_field"},
                args_mapping={"old_field": "new_field"},
                **_DEPRS_CASE_STD_ARGS,
            )(AutoExpandDC)
        meta = object.__getattribute__(proxy, "__deprecation_config__")
        assert "old_field" not in meta.args_mapping_auto_expanded

    def test_drop_mapping_entry_not_auto_expanded(self) -> None:
        """attrs_mapping={'field': None} (drop-mapping) is not auto-expanded into args_mapping.

        Drop entries (value=None) signal attribute removal, not renaming to a dataclass field.
        Auto-expansion only applies when the redirect value names a dataclass __init__ parameter.
        A None value has no target field name, so expansion must be skipped for that entry.

        """

        @dc_decorator
        class _Target:
            field: int = 0

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            proxy = deprecated_class(target=_Target, **_DEPRS_CASE_STD_ARGS, attrs_mapping={"field": None})(_Target)
        # Drop-mapping entry must not appear in args_mapping (no auto-expansion for None values)
        dep = object.__getattribute__(proxy, "__deprecation_config__")
        assert dep.args_mapping is None or "field" not in (dep.args_mapping or {})

    def test_req_dc_class_proxy_attribute_access_raises_without_warning(self) -> None:
        """Accessing ``DepAutoExpandReqDC.old_field`` raises AttributeError and emits no FutureWarning.

        ``AutoExpandReqDC`` has a required field ``new_field`` with no class-level default, so the redirected
        class-level read of ``old_field`` → ``new_field`` raises ``AttributeError``. The proxy resolves the mapped
        attribute before warning, so this failed lookup — the same shape as a ``hasattr`` probe — emits nothing and
        leaves the ``old_field`` warn budget unspent.
        """
        with _captured_warnings() as caught, pytest.raises(AttributeError):
            _ = DepAutoExpandReqDC.old_field  # type: ignore[attr-defined]

        assert [w for w in caught if issubclass(w.category, FutureWarning)] == []

    @pytest.mark.parametrize(
        ("proxy", "excluded_key"),
        [
            # ``computed_field`` is ``init=False``: passing it to the constructor raises ``TypeError``
            pytest.param(DepAutoExpandInitFalseDC, "old_computed", id="init-false-field"),
            # ``skipped_field`` is a field that the overridden ``__init__`` does not accept
            pytest.param(DepAutoExpandOverriddenInitDC, "old_skipped", id="absent-from-overridden-init"),
        ],
    )
    def test_field_outside_init_not_auto_expanded(self, proxy: object, excluded_key: str) -> None:
        """A field the constructor does not take never appears in ``args_mapping_auto_expanded``.

        Auto-expansion reads ``inspect.signature`` of the constructor, not ``dataclasses.fields()``, which would
        (incorrectly) include such a field and make the renamed keyword raise ``TypeError``.
        """
        meta = object.__getattribute__(proxy, "__deprecation_config__")
        assert excluded_key not in meta.args_mapping_auto_expanded

    def test_init_false_field_constructor_not_erroring(self) -> None:
        """Calling the proxy with the normal kwarg succeeds; init=False kwarg is not passed.

        Before the fix, ``computed_field`` was included in ``args_mapping``, so passing
        ``old_computed=5`` would remap it to ``computed_field=5`` and pass it to the
        dataclass constructor, raising ``TypeError``.  After the fix the proxy never
        adds ``computed_field`` to ``args_mapping``, so construction via the normal
        param path succeeds.
        """
        with pytest.warns(FutureWarning):
            instance = DepAutoExpandInitFalseDC(old_field=3)  # type: ignore[call-arg]
        assert instance.new_field == 3
        assert instance.computed_field == 0  # default, not touched by constructor

    def test_positional_arg_warns_on_deprecated_class_construction(self) -> None:
        """``DepAutoExpandDC(5)`` warns because the class is deprecated even with no deprecated kwarg.

        The class itself is deprecated; the proxy always emits FutureWarning on construction,
        regardless of whether the caller uses the old or new field names.
        """
        with pytest.warns(FutureWarning):
            instance = DepAutoExpandDC(5)
        assert instance.new_field == 5

    @pytest.mark.parametrize(
        "kwargs",
        [
            pytest.param({"old_field": 5, "new_field": 6}, id="old-first"),
            pytest.param({"new_field": 6, "old_field": 5}, id="new-first"),
        ],
    )
    def test_new_kwarg_wins_when_old_and_new_passed(self, kwargs: dict[str, int]) -> None:
        """The explicit new-name value wins over the remapped old-field value, whichever is listed first.

        Before the precedence fix, ``DepAutoExpandDC(new_field=6, old_field=5)`` produced ``new_field=5`` because the
        dict-comprehension last-write-wins let the ``old_field → new_field`` rename overwrite the explicit value.
        """
        with pytest.warns(FutureWarning), pytest.warns(UserWarning, match=r"`old_field` is ignored"):
            instance = DepAutoExpandDC(**kwargs)  # type: ignore[call-arg]
        assert instance.new_field == 6


# ---------------------------------------------------------------------------
# Positional-only constructor guard + positional forwarding
# ---------------------------------------------------------------------------


class TestPositionalOnlyForwarding:
    """``args_mapping`` on a class with ``POSITIONAL_ONLY`` constructor parameters.

    The proxy must emit ``UserWarning`` at decoration time, record
    ``args_mapping_positional_only`` on ``DeprecationConfig``, and at call time reorder
    the remapped values into positional arguments by target-signature declaration order
    (the decorator's split approach) — forwarding ``new_val=7`` as a keyword would raise
    ``TypeError``, and the historical pop-and-``setattr`` fallback broke required params,
    immutable instances, and constructor-derived state.
    """

    def test_decoration_emits_user_warning(self) -> None:
        """Creating ``deprecated_class`` with ``args_mapping`` to a positional-only param warns.

        The ``UserWarning`` must mention that the target parameter is positional-only and
        that the remapped values are forwarded positionally, so developers understand the
        call shape their users will hit.
        """
        with pytest.warns(UserWarning, match="POSITIONAL_ONLY"):
            deprecated_class(
                args_mapping={"old_val": "new_val"},
                **_DEPRS_CASE_STD_ARGS,
            )(PositionalOnlyTarget)

    def test_incompatible_key_recorded_on_deprecated_meta(self) -> None:
        """``args_mapping_positional_only`` on ``__deprecation_config__`` lists the offending old key.

        The field is populated at decoration time so audit tools can surface it without
        re-inspecting the constructor signature at report time.
        """
        meta = object.__getattribute__(DepPositionalOnly, "__deprecation_config__")
        assert "old_val" in meta.args_mapping_positional_only

    @pytest.mark.parametrize(
        ("proxy", "args", "kwargs", "expected"),
        [
            # remapping ``old_val`` must not produce ``PositionalOnlyTarget(new_val=7)``, which is a ``TypeError``
            pytest.param(DepPositionalOnly, (), {"old_val": 7}, {"new_val": 7}, id="call_with_deprecated_kwarg"),
            # a required positional-only ``new_val``: the ``setattr`` fallback crashed before it ever ran
            pytest.param(
                DepPositionalOnlyRequired, (), {"old_val": 5}, {"new_val": 5}, id="required_positional_only_param"
            ),
            # an immutable target whose ``__setattr__`` raises, as a frozen dataclass does
            pytest.param(DepPositionalOnlyImmutable, (), {"old_val": 3}, {"new_val": 3}, id="immutable_target"),
            # state derived in the constructor: assigning ``new_val`` afterwards left ``double`` at its default
            pytest.param(
                DepPositionalOnlyDerived, (), {"old_val": 7}, {"new_val": 7, "double": 14}, id="constructor_derivation"
            ),
            # ``__init__(self, w, x, /)``: the caller's ``1`` binds ``w`` and ``old_x`` takes the next slot
            pytest.param(
                DepPositionalOnlyMixed, (1,), {"old_x": 5}, {"w": 1, "x": 5}, id="positional_args_and_mapped_kwarg"
            ),
        ],
    )
    def test_deprecated_kwarg_constructs_via_positional_forwarding(
        self,
        proxy: Callable[..., Any],
        args: tuple[int, ...],
        kwargs: dict[str, int],
        expected: dict[str, int],
    ) -> None:
        """Calling the proxy with the old keyword warns and constructs via positional forwarding.

        A library changing a constructor's parameter name can keep its deprecated keyword accepted through the proxy.
        The replacement must receive the value in its positional slot, with its constructor body run.
        """
        with pytest.warns(FutureWarning):
            instance = proxy(*args, **kwargs)
        assert {name: getattr(instance, name) for name in expected} == expected


def _circular_proxy_pair() -> tuple[Any, Any]:
    """Return two instance proxies that wrap each other, a stack no decorator produces (the cycle guard's input)."""
    first = deprecated_instance(object(), name="first", **_DEPRS_CASE_STD_ARGS)
    second = deprecated_instance(first, name="second", **_DEPRS_CASE_STD_ARGS)
    object.__setattr__(object.__getattribute__(first, "_DeprecatedProxy__config"), "obj", second)
    return first, second


class TestAttrsMappingValidation:
    """``attrs_mapping`` redirect targets are validated when the proxy is built, not on first access."""

    def test_missing_redirect_target_raises_value_error(self) -> None:
        """A redirect to an attribute the class lacks fails at decoration with the offending pair in the message.

        Otherwise the first caller touching the deprecated alias would get an ``AttributeError`` instead of a warning.

        """

        class _Config:
            new_attr = 1

        expected = r"redirect targets not found on the active object: \[\"'old_attr' -> 'gone'\"\]"
        with pytest.raises(ValueError, match=expected):
            deprecated_class(attrs_mapping={"old_attr": "gone", "other": "new_attr"}, **_DEPRS_CASE_STD_ARGS)(_Config)


class TestCircularProxyStacks:
    """A circular proxy stack is cut by the cycle guards instead of looping forever."""

    @pytest.mark.parametrize(
        "check",
        [
            pytest.param(lambda proxy: isinstance(1, proxy), id="isinstance"),
            pytest.param(lambda proxy: issubclass(int, proxy), id="issubclass"),
        ],
    )
    def test_type_check_against_circular_stack_is_false(self, check: Callable[[Any], bool]) -> None:
        """A type check against a stack that wraps itself answers ``False`` rather than hanging."""
        first, _ = _circular_proxy_pair()

        assert check(first) is False


_DYNAMIC_SKIP = "a dynamic skip_if may expose additional source members"
_UNKNOWN_FALLBACK = "cannot determine which warn-only attributes fall back to the source"
_UNRESOLVED_TARGET = "an unresolved target may expose source members"


class TestServedSourceNames:
    """The tri-state rule telling which source members a class proxy may still serve."""

    @pytest.mark.parametrize(
        ("replaces", "skip_if", "keys", "lacks", "expected"),
        [
            pytest.param(True, True, {"old"}, {"old"}.__contains__, (None, None), id="always-skipped"),
            pytest.param(False, False, set(), None, (None, None), id="no-replacement"),
            pytest.param(False, None, None, None, (None, None), id="no-replacement-dynamic-skip"),
            pytest.param(True, False, set(), None, (set(), None), id="replacement-without-fallback"),
            pytest.param(
                True, False, {"old", "copy"}, {"old"}.__contains__, ({"old"}, None), id="replacement-lacks-some-keys"
            ),
            pytest.param(None, False, {"old"}, None, (set(), _UNRESOLVED_TARGET), id="unresolved-target"),
            pytest.param(True, False, None, None, (set(), _UNKNOWN_FALLBACK), id="unknown-fallback-keys"),
            pytest.param(True, False, {"old"}, None, (set(), _UNKNOWN_FALLBACK), id="unchecked-replacement"),
            pytest.param(True, None, {"old"}, {"old"}.__contains__, ({"old"}, _DYNAMIC_SKIP), id="dynamic-skip"),
            pytest.param(None, None, None, None, (set(), _DYNAMIC_SKIP), id="dynamic-skip-wins-reason"),
        ],
    )
    def test_serves_members_by_settled_inputs(
        self,
        replaces: Optional[bool],
        skip_if: Optional[bool],
        keys: Optional[set[str]],
        lacks: Optional[Callable[[str], bool]],
        expected: tuple[Optional[set[str]], Optional[str]],
    ) -> None:
        """Answer all, none or some source members, naming why the answer is not settled.

        An import scan and a static read feed the same rule, so a proxy that always skips its replacement or has no
        replacement serves every source member, and a replacement serves only the warn-only keys it lacks.
        """
        assert _served_source_names(replaces=replaces, skip_if=skip_if, fallback_keys=keys, lacks_key=lacks) == expected
