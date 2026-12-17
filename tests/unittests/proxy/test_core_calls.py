"""Unit tests for proxy calls, argument forwarding, and descriptor binding."""

import copy
import inspect
import pickle
import re
import warnings
from collections.abc import Callable
from types import MethodType
from typing import Any, cast
from unittest.mock import Mock

import pytest

from deprecate import DeprecatedError, get_deprecation_config
from deprecate._types import TargetMode
from deprecate.proxy import deprecated_class, deprecated_instance
from deprecate.proxy.core import _DeprecatedProxy, _proxy_call_global, _ProxySpec
from tests._helpers import captured_warnings
from tests.collections.api_current.core import (
    AutoExpandDC,
    ColorEnum,
    NewDataClass,
    SomeTargetClass,
    WithInjected,
    base_sum_kwargs,
)
from tests.collections.api_current.forwarding import keyword_overflow_target
from tests.collections.api_deprecated.core import (
    _DEPRS_CASE_STD_ARGS,
    MappedColorEnum,
    MappedDataClass,
    MappedDropArgDataClass,
)
from tests.collections.api_deprecated.forwarding import (
    ProxyArgsMappedToEmpty,
    ProxyArgsRemapAuto,
    ProxyArgsRemapForArgWarnMessage,
    ProxyCallableWithArgsMapping,
    ProxyClassWithArgsExtra,
    keyword_overflow_source,
)
from tests.collections.api_deprecated.regressions import (
    make_deprecated_class_attrs_skip_if_true,
    make_deprecated_class_skip_if_flag,
    make_deprecated_class_skip_if_non_bool,
    make_deprecated_class_skip_if_true,
    make_deprecated_data_host,
    make_deprecated_instance_skip_if_true_read_only,
    make_deprecated_method_host,
    make_deprecated_partial_host,
    make_read_only_settings_proxy,
)
from tests.unittests.proxy._helpers import _future_warning_count


def _positional_default_echo(x: int = 1, /, **kwargs: object) -> tuple[int, dict[str, object]]:
    """Return the positional-only ``x`` and the extra keywords, showing which slot a caller's keyword reached."""
    return x, kwargs


def _positional_pair(a: int = 0, b: int = 0, /) -> tuple[int, int]:
    """Return both positional-only parameters, showing which value reached ``a``."""
    return a, b


class TestMappedCallReconstruction:
    """Source keyword binding survives copying and serialization of mapped proxies."""

    @pytest.mark.parametrize(
        "duplicate",
        [
            pytest.param(lambda obj: obj, id="original"),
            pytest.param(copy.copy, id="copy"),
            pytest.param(copy.deepcopy, id="deepcopy"),
            pytest.param(lambda obj: pickle.loads(pickle.dumps(obj)), id="pickle"),  # noqa: S301
        ],
    )
    def test_keyword_overflow_collision_raises(self, duplicate: Callable[[Any], Any]) -> None:
        """Reject a renamed argument colliding with a source keyword after a round trip.

        A legacy callable accepts a positional-only name inside arbitrary options. A mapped alias sends a second
        argument to that name on the replacement; serialization must preserve the duplicate-keyword error, which names
        the proxy the way its warnings do.
        """
        proxy = deprecated_instance(
            keyword_overflow_source,
            target=keyword_overflow_target,
            args_mapping={"a": "x"},
            deprecated_in="0.1",
            remove_in="0.5",
            stream=None,
        )
        config = get_deprecation_config(proxy)
        assert config is not None
        restored = duplicate(proxy)

        message = rf"^{re.escape(config.name)}\(\) got multiple values for keyword argument 'x'$"
        with pytest.raises(TypeError, match=message):
            restored(a=1, x=99)


class _PositionalDefaultRecord(tuple):
    """Tuple of the positional-only ``x`` and the extra keywords its constructor received."""

    def __new__(cls, x: int = 1, /, **kwargs: object) -> "_PositionalDefaultRecord":
        """Record ``x`` and the extra keywords as a ``(x, kwargs)`` pair."""
        return super().__new__(cls, (x, kwargs))


class TestProxyCallGlobal:
    """Direct coverage of globally warned call forwarding."""

    @pytest.mark.parametrize(
        ("target", "expected_injected"),
        [
            pytest.param(None, "configured", id="source-merges-extras"),
            pytest.param(TargetMode.NOTIFY, "caller", id="notify-ignores-extras"),
            pytest.param(WithInjected, "configured", id="target-merges-extras"),
        ],
    )
    def test_forwarding(self, target: object, expected_injected: str) -> None:
        """Forward positional and keyword values according to the configured target.

        A legacy constructor injects a fixed keyword except in NOTIFY mode, which must preserve caller kwargs.
        Each direct helper call spends only the shared callable warning budget and leaves the caller dict intact.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            proxy = _DeprecatedProxy(
                obj=WithInjected,
                spec=_ProxySpec(
                    name="WithInjected",
                    target=target,
                    **_DEPRS_CASE_STD_ARGS,
                    args_extra={"injected": "configured"},
                ),
            )
        kwargs = {"injected": "caller"}
        with pytest.warns(FutureWarning, match="WithInjected.*deprecated") as caught:
            result = _proxy_call_global(proxy, proxy._dep, (7,), kwargs)
        assert len(caught) == 1
        assert caught[0].filename == __file__
        assert type(result) is WithInjected
        assert result.new_key == 7
        assert result.injected == expected_injected
        assert kwargs == {"injected": "caller"}
        with captured_warnings() as repeated:
            _proxy_call_global(proxy, proxy._dep, (8,), kwargs)
        assert not repeated

    def test_warning_failure_precedes_invocation(self) -> None:
        """Deliver a fatal warning before entering the source callable.

        Calling an iterator's next method would consume its first item, so warning failure must leave that item
        available for a later retry. This exercises a real side effect without mocking the call machinery.
        """
        source = iter([11, 22])
        proxy = _DeprecatedProxy(obj=source.__next__, spec=_ProxySpec(name="legacy_next", **_DEPRS_CASE_STD_ARGS))
        with warnings.catch_warnings():
            warnings.simplefilter("error", FutureWarning)
            with pytest.raises(FutureWarning):
                _proxy_call_global(proxy, proxy._dep, (), {})
        assert next(source) == 11
        assert proxy._cfg.state.warned_calls == 0

    def test_call_error_follows_warning(self) -> None:
        """Spend the warning budget before a failing call.

        A deprecated function receiving an unknown keyword must still warn before its normal TypeError, matching
        the original call path's warning-before-invocation policy.
        """
        proxy = _DeprecatedProxy(obj=base_sum_kwargs, spec=_ProxySpec(name="legacy_sum", **_DEPRS_CASE_STD_ARGS))
        with pytest.warns(FutureWarning), pytest.raises(TypeError, match="unexpected keyword argument 'unknown'"):
            _proxy_call_global(proxy, proxy._dep, (), {"unknown": 1})
        assert proxy._cfg.state.warned_calls == 1


class TestArgsMapping:
    """args_mapping remaps or drops kwargs when the proxy is called."""

    @pytest.mark.parametrize(
        ("kwargs", "expected_label", "expected_total"),
        [
            pytest.param({"name": "hello", "total": 7}, "hello", 7, id="new-total-kept"),
            pytest.param({"name": "world", "count": 3}, "world", 3, id="old-count-remapped"),
        ],
    )
    def test_remap_kwargs(self, kwargs: dict[str, object], expected_label: str, expected_total: int) -> None:
        """DeprecationProxy dataclass calls should remap renamed kwargs and preserve explicit non-remapped kwargs.

        A class with a replacement warns once per call that the class was deprecated in favor of the replacement, as
        ``@deprecated`` does for a callable target, however many old keyword names the caller passes.

        """
        with pytest.warns(
            FutureWarning, match=r"`MappedDataClass` was deprecated since v1\.0 in favor of `.*NewDataClass`"
        ) as caught:
            result = MappedDataClass(**kwargs)  # type: ignore[arg-type]
        assert len(caught) == 1
        assert isinstance(result, NewDataClass)
        assert result.label == expected_label
        assert result.total == expected_total

    def test_drop_kwarg(self) -> None:
        """Args mapped to None should be dropped before forwarding, while mapped kwargs still reach target.

        Both old kwarg names (``name`` and the dropped ``legacy_flag``) produce one call-level deprecation message;
        ``legacy_flag`` is dropped before forwarding.

        """
        with pytest.warns(
            FutureWarning, match=r"`MappedDropArgDataClass` was deprecated since v1\.0 in favor of `.*NewDataClass`"
        ) as caught:
            result = MappedDropArgDataClass(name="x", legacy_flag=True)  # type: ignore[call-arg]
        assert len(caught) == 1
        assert isinstance(result, NewDataClass)
        assert result.label == "x"

    def test_auto_expanded_dataclass_keeps_legacy_keyword_warning_budget(self) -> None:
        """A canonical dataclass call leaves the legacy keyword's warning budget available.

        A dataclass field migration synthesizes a self-target so construction and class attribute reads both
        support the old name. A caller switching between canonical and old keywords must still see the specific
        migration warning on their first use of the old keyword.

        """
        proxy = deprecated_class(attrs_mapping={"old_field": "new_field"}, **_DEPRS_CASE_STD_ARGS)(AutoExpandDC)
        with pytest.warns(FutureWarning, match=r"`AutoExpandDC` was deprecated"):
            canonical = proxy(new_field=1)
        with pytest.warns(FutureWarning, match=r"`old_field` -> `new_field`") as caught:
            legacy = proxy(old_field=2)  # type: ignore[call-arg]
        with captured_warnings() as repeated:
            again = proxy(old_field=3)  # type: ignore[call-arg]

        assert (canonical.new_field, legacy.new_field, again.new_field) == (1, 2, 3)
        assert len(caught) == 1
        assert not repeated

    @pytest.mark.parametrize(
        ("num_warns", "expected"),
        [
            pytest.param(1, 1, id="limited"),
            pytest.param(-1, 2, id="unlimited"),
        ],
    )
    def test_replacement_shares_call_warning_budget(self, num_warns: int, expected: int) -> None:
        """A distinct replacement uses one call budget for both the old and canonical names.

        Calling through a replaced dataclass with a canonical keyword first still deprecates the class. Supplying
        an old keyword on a later call uses the same call-level budget and message.

        """
        proxy = deprecated_class(
            target=NewDataClass, args_mapping={"old_label": "label"}, num_warns=num_warns, **_DEPRS_CASE_STD_ARGS
        )(AutoExpandDC)
        with captured_warnings() as caught:
            canonical = proxy(label="canonical")  # type: ignore[call-arg]
            legacy = proxy(old_label="legacy")  # type: ignore[call-arg]

        assert (canonical.label, legacy.label) == ("canonical", "legacy")
        assert _future_warning_count(caught) == expected
        assert all("in favor of" in str(item.message) and "old_label" not in str(item.message) for item in caught)

    def test_stored_in_proxy(self) -> None:
        """Proxy should retain args_mapping so audit and introspection can verify remapping behavior."""
        mapping = object.__getattribute__(MappedDataClass, "__deprecation_config__").args_mapping
        assert mapping == {"name": "label", "count": "total"}

    def test_enum_remap_kwarg(self) -> None:
        """Enum wrappers should apply args_mapping so old constructor kwargs still resolve target members.

        Passing the old kwarg name (``val``) triggers the call-level warning that names the replacement enum, matching a
        callable target of ``@deprecated``.

        """
        with pytest.warns(
            FutureWarning, match=r"`MappedColorEnum` was deprecated since v1\.0 in favor of `.*ColorEnum`"
        ):
            result = MappedColorEnum(val=1)  # type: ignore[call-arg]
        assert result is ColorEnum.RED

    def test_target_mode_args_remap_emits_per_argument_warning(self) -> None:
        """TargetMode.ARGS_REMAP path emits old -> new arg names in the warning message."""
        with captured_warnings() as caught:
            ProxyArgsRemapForArgWarnMessage(old_key=5)  # type: ignore[call-arg]
        assert len(caught) >= 1
        msg = str(caught[0].message)
        assert "old_key" in msg
        assert "new_key" in msg
        assert "->" in msg

    def test_args_remap_new_key_wins_when_both_old_and_new_provided_old_first(self) -> None:
        """ARGS_REMAP proxy: explicit new-name value wins when both old and new kwargs passed (old first).

        ``proxy(old_key=5, new_key=6)`` must construct with ``new_key=6``; the remapped
        ``old_key→new_key=5`` must not overwrite the explicitly passed ``new_key=6``.
        """
        with pytest.warns(FutureWarning), pytest.warns(UserWarning, match=r"`old_key` is ignored"):
            instance = ProxyArgsRemapForArgWarnMessage(old_key=5, new_key=6)  # type: ignore[call-arg]
        assert instance.new_key == 6

    def test_args_remap_new_key_wins_when_both_old_and_new_provided_new_first(self) -> None:
        """ARGS_REMAP proxy: new-name value wins regardless of whether old or new kwarg is listed first.

        Before the precedence fix, ``proxy(new_key=6, old_key=5)`` produced ``new_key=5``
        because the dict-comprehension last-write-wins in the proxy's ``args_mapping`` rename (now
        ``deprecate.utils._remap_kwargs``) caused the ``old_key→new_key`` rename to overwrite the explicit
        ``new_key=6`` entry.
        This path exercises ``_proxy_call_mapped`` in ARGS_REMAP mode without a callable target.
        """
        with pytest.warns(FutureWarning), pytest.warns(UserWarning, match=r"`old_key` is ignored"):
            instance = ProxyArgsRemapForArgWarnMessage(new_key=6, old_key=5)  # type: ignore[call-arg]
        assert instance.new_key == 6

    def test_args_remap_user_warning_emitted_when_both_old_and_new_provided(self) -> None:
        """ARGS_REMAP proxy: UserWarning fires naming the ignored argument when both old and new kwargs are passed.

        Calling ``ProxyArgsRemapForArgWarnMessage(old_key=5, new_key=6)`` must emit a ``UserWarning`` whose
        message identifies ``old_key`` as the ignored argument, in addition to the normal ``FutureWarning``.
        This test verifies parity between the ``@deprecated`` decorator path (which already emitted ``UserWarning``)
        and the ``deprecated_class`` proxy path after the proxy-path collision guard was added.

        """
        with pytest.warns(FutureWarning), pytest.warns(UserWarning, match=r"`old_key`.*is ignored"):
            ProxyArgsRemapForArgWarnMessage(old_key=5, new_key=6)  # type: ignore[call-arg]


class TestChainedRename:
    """One proxy lists two renames of the same option, ``old`` to ``mid`` and ``mid`` to ``new``."""

    @staticmethod
    def _wrap(target: Any, as_class: bool) -> Any:  # noqa: ANN401
        options: dict[str, Any] = {
            "target": target,
            "args_mapping": {"old": "mid", "mid": "new"},
            "stream": None,
            **_DEPRS_CASE_STD_ARGS,
        }
        if as_class:
            return deprecated_class(**options)(type("Legacy", (), {}))
        return deprecated_instance(target, **options)

    @pytest.mark.parametrize("as_class", [pytest.param(True, id="class"), pytest.param(False, id="instance")])
    def test_declared_middle_name_keeps_value(self, as_class: bool) -> None:
        """Fill both names when the replacement still requires the middle one.

        The replacement takes ``mid`` next to ``new`` and has a default for neither. A caller passes both old names, so
        a removed ``mid`` would make the call fail.
        """

        class Window:
            def __init__(self, mid: int, new: int) -> None:
                self.size = (mid, new)

        assert self._wrap(Window, as_class)(old=5, mid=7).size == (7, 7)

    @pytest.mark.parametrize("as_class", [pytest.param(True, id="class"), pytest.param(False, id="instance")])
    def test_middle_name_reaches_stacked_target(self, as_class: bool) -> None:
        """Fill the middle name when the replacement is itself deprecated and forwards to a class that requires it.

        The first replacement collects any option, so its own signature does not show that the class behind it still
        needs ``mid``. A caller passes both old names and the call must arrive complete.
        """

        class Stage:
            def __init__(self, **options: int) -> None:
                self.size = options

        class Window:
            def __init__(self, mid: int, new: int) -> None:
                self.size = (mid, new)

        stage = deprecated_class(target=Window, stream=None, **_DEPRS_CASE_STD_ARGS)(Stage)
        assert self._wrap(stage, as_class)(old=5, mid=7).size == (7, 7)

    def test_replacement_condition_is_asked_once(self) -> None:
        """Ask the ``skip_if`` of a deprecated replacement only for the call itself.

        The condition of the replacement counts its questions and skips the first one. Looking at the replacement before
        the call must not use up that answer, or the call would build the wrong class.
        """

        class Stage:
            def __init__(self, **options: int) -> None: ...

        class Window(Stage): ...

        skip = Mock(return_value=False)
        stage = deprecated_class(target=Window, skip_if=skip, stream=None, **_DEPRS_CASE_STD_ARGS)(Stage)
        legacy = self._wrap(stage, as_class=True)
        skip.reset_mock()
        skip.side_effect = [True, *[False] * 10]
        assert type(legacy(old=5, mid=7)) is Stage
        assert skip.call_count == 1


class TestArgsRemapUntouchedCall:
    """An ``args_mapping`` proxy forwards a call that uses no deprecated keyword exactly as the caller made it."""

    @pytest.mark.parametrize(
        "build_alias",
        [
            pytest.param(
                lambda: deprecated_instance(
                    _positional_default_echo, args_mapping={"old_flag": "flag"}, **_DEPRS_CASE_STD_ARGS
                ),
                id="function",
            ),
            pytest.param(
                lambda: deprecated_class(args_mapping={"old_flag": "flag"}, **_DEPRS_CASE_STD_ARGS)(
                    _PositionalDefaultRecord
                ),
                id="class",
            ),
        ],
    )
    def test_keyword_named_like_positional_only_param_stays_keyword(
        self, build_alias: Callable[[], Callable[..., Any]]
    ) -> None:
        """A keyword the mapping never touches reaches ``**kwargs``, not the positional-only slot of the same name.

        The wrapped callable takes a positional-only ``x`` with a default plus ``**kwargs``, and only ``old_flag`` is
        renamed. Calling it directly as ``f(x=99)`` puts ``x`` into ``kwargs`` and leaves the default ``1`` in place;
        the deprecated alias must give the same result and stay silent, as ``@deprecated`` does for a call that uses
        no deprecated argument, instead of moving the caller's ``x`` into the positional slot.

        """
        alias = build_alias()
        with captured_warnings() as caught:
            result = alias(x=99)
        assert (tuple(result), caught) == ((1, {"x": 99}), [])

    @pytest.mark.parametrize(
        "build_alias",
        [
            pytest.param(
                lambda: deprecated_instance(
                    _positional_default_echo, args_mapping={"old_flag": "flag"}, **_DEPRS_CASE_STD_ARGS
                ),
                id="function",
            ),
            pytest.param(
                lambda: deprecated_class(args_mapping={"old_flag": "flag"}, **_DEPRS_CASE_STD_ARGS)(
                    _PositionalDefaultRecord
                ),
                id="class",
            ),
        ],
    )
    def test_renamed_call_keeps_positional_only_named_keyword_in_kwargs(
        self, build_alias: Callable[[], Callable[..., Any]]
    ) -> None:
        """``alias(old_flag=1, x=99)`` gives ``(1, {"flag": 1, "x": 99})``, the result of the direct renamed call.

        Here the caller does use the deprecated ``old_flag``, so the proxy rewrites the call to pass ``flag``. Calling
        the wrapped callable directly as ``f(flag=1, x=99)`` keeps the default ``x=1`` and puts the caller's ``x`` into
        ``kwargs``; the rename must not change that by moving ``x=99`` into the positional-only slot, as the shared
        ``@deprecated`` dispatcher does not either.

        """
        alias = build_alias()
        with pytest.warns(FutureWarning, match="`old_flag` -> `flag`"):
            result = alias(old_flag=1, x=99)
        assert tuple(result) == (1, {"flag": 1, "x": 99})


class TestCallableTargetPositionalOnlyBridge:
    """A callable-target ``args_mapping`` proxy bridges old keyword calls onto positional-only replacement params."""

    def test_keyword_reaches_positional_only_slot(self) -> None:
        """``alias(a=5)`` returns ``(5, 0)`` although the replacement takes ``a`` positional-only.

        The old callable accepted ``a`` by keyword and its replacement declares ``a`` positional-only, so calling the
        replacement directly as ``f(a=5)`` raises ``TypeError``. The alias exists to keep old call sites working: it
        forwards the keyword into the positional slot, the same bridge ``@deprecated(target=...)`` applies to a call
        that uses no deprecated argument, and still warns that the old callable is deprecated.

        """
        with pytest.warns(UserWarning, match=r"remaps \['old_a'\] to POSITIONAL_ONLY"):
            alias = deprecated_instance(
                _positional_default_echo, target=_positional_pair, args_mapping={"old_a": "a"}, **_DEPRS_CASE_STD_ARGS
            )
        with pytest.warns(FutureWarning):
            result = alias(a=5)
        assert result == (5, 0)


class TestKeywordOverflowRestoration:
    """Preserve positional-only keyword names across replacement calls and serialization."""

    def test_callable_target_keeps_keyword(self) -> None:
        """A replacement accepting **kwargs receives the caller's positional-only-named keyword unchanged.

        A migration renames another argument while the caller supplies a keyword named like a positional-only default.
        The replacement must retain its default and receive the keyword in its extra keyword dictionary.
        """
        alias = deprecated_instance(
            _positional_default_echo,
            target=_positional_default_echo,
            args_mapping={"old_flag": "flag"},
            **_DEPRS_CASE_STD_ARGS,
        )
        with pytest.warns(FutureWarning):
            result = alias(old_flag=1, x=99)
        assert result == (1, {"flag": 1, "x": 99})
        # the one call-level warning is spent, as for ``@deprecated``; the call still forwards unchanged
        with captured_warnings() as caught:
            unchanged = alias(x=99)
        assert not caught
        assert unchanged == (1, {"x": 99})

    def test_callable_target_preserves_keyword_bridge(self) -> None:
        """A source keyword still bridges to a replacement's positional-only parameter.

        A replacement may also accept extra keywords; that must not change binding of a keyword accepted by the source.
        """

        def source(x: int = 1, **kwargs: object) -> tuple[int, dict[str, object]]:
            return x, kwargs

        alias = deprecated_instance(
            source, target=_positional_default_echo, args_mapping={"old_flag": "flag"}, **_DEPRS_CASE_STD_ARGS
        )
        with pytest.warns(FutureWarning):
            result = alias(x=99)
        assert result == (99, {})

    def test_pickle_keeps_keyword(self) -> None:
        """A restored remapping proxy keeps the same keyword semantics as its original.

        A serialized alias must not move a caller keyword into the positional-only default after loading.
        """
        alias = deprecated_instance(_positional_default_echo, args_mapping={"old_flag": "flag"}, **_DEPRS_CASE_STD_ARGS)
        restored = pickle.loads(pickle.dumps(alias))  # noqa: S301 - payload created in this test
        with pytest.warns(FutureWarning):
            result = restored(old_flag=1, x=99)
        assert result == (1, {"flag": 1, "x": 99})


class TestArgsMappingPositionalDuplicate:
    """A positional argument wins over a deprecated keyword renamed onto the same positional-only parameter."""

    @pytest.mark.parametrize(
        "mapping_config",
        [
            pytest.param({}, id="wrapped-callable"),
            pytest.param({"target": _positional_pair}, id="callable-target"),
        ],
    )
    def test_positional_value_wins_with_collision_warning(self, mapping_config: dict[str, Any]) -> None:
        """``alias(9, old_a=1)`` returns ``(9, 0)`` and names ``old_a`` as ignored, as ``@deprecated`` does.

        The called function takes ``a`` positional-only, and ``old_a`` was renamed to ``a``. A caller passing ``a``
        positionally and the old keyword as well supplies the value twice; forwarding the renamed keyword would make
        Python reject ``a`` as a positional-only argument passed by keyword. The decorator resolves the same call by
        keeping the positional value and warning that the old keyword is ignored, and the proxy must do the same,
        whether it calls the wrapped function or a callable replacement.

        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            alias = deprecated_instance(
                _positional_pair, args_mapping={"old_a": "a"}, **mapping_config, **_DEPRS_CASE_STD_ARGS
            )
        with pytest.warns(FutureWarning), pytest.warns(UserWarning, match=r"`old_a` \(deprecated\) and `a`.*ignored"):
            result = alias(9, old_a=1)
        assert result == (9, 0)


class TestArgsMappingKeyNamedLikeBoundParameter:
    """A mapping key spelled like a positionally bound parameter never overwrites a caller's keyword."""

    @pytest.mark.parametrize(
        "mapping_config",
        [
            pytest.param({}, id="wrapped-callable"),
            pytest.param({"target": _positional_pair}, id="callable-target"),
        ],
    )
    def test_caller_keyword_reaches_renamed_slot(self, mapping_config: dict[str, Any]) -> None:
        """``alias(9, old_b=2)`` returns ``(9, 2)`` although the mapping also lists the bound name ``a``.

        The called function takes ``a`` and ``b`` positional-only, and the mapping renames both ``a`` and ``old_b`` to
        ``b``. The caller fills ``a`` positionally and passes only ``old_b`` by keyword, so the entry for ``a`` has no
        keyword to rename. The positional-binding marker the proxy adds for ``a`` must not take part in that rename,
        or it would replace the caller's ``old_b`` value and the call would return ``(9, 0)``.

        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            alias = deprecated_instance(
                _positional_pair, args_mapping={"a": "b", "old_b": "b"}, **mapping_config, **_DEPRS_CASE_STD_ARGS
            )
        with pytest.warns(FutureWarning):
            result = alias(9, old_b=2)
        assert result == (9, 2)


class TestArgsExtra:
    """args_extra injects additional kwargs into deprecated_class() and deprecated_instance() forwarded calls."""

    def test_deprecated_class_accepts_args_extra_kwarg(self) -> None:
        """deprecated_class accepts args_extra without raising TypeError."""
        assert isinstance(ProxyClassWithArgsExtra, _DeprecatedProxy)

    def test_values_appear_in_forwarded_constructor_call(self) -> None:
        """Kwargs from args_extra are merged into the forwarded constructor call."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            instance = ProxyClassWithArgsExtra(new_key=7)
        assert instance.new_key == 7
        assert instance.injected == "from-extra"  # type: ignore[attr-defined]

    def test_merged_after_args_mapping_rename(self) -> None:
        """args_extra is applied after args_mapping renames kwargs.

        A deprecated class is configured both to rename the keyword ``old_key`` to ``new_key`` and to inject an extra
        keyword ``injected`` into every call.  A caller still using the old keyword must end up with an instance
        built from the renamed argument and the injected extra together, so the two options combine instead of
        one overriding the other.

        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            proxy = deprecated_class(
                target=WithInjected,
                deprecated_in="1.2",
                remove_in="2.0",
                args_mapping={"old_key": "new_key"},
                args_extra={"injected": "extra"},
                num_warns=-1,
            )(WithInjected)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            instance = proxy(old_key=11)  # type: ignore[call-arg]
        assert instance.new_key == 11
        assert instance.injected == "extra"

    def test_deprecated_instance_accepts_args_extra_and_forwards(self) -> None:
        """deprecated_instance also accepts args_extra and merges it into forwarded calls."""
        proxy = deprecated_instance(
            WithInjected,
            name="LegacyTarget",
            deprecated_in="1.2",
            remove_in="2.0",
            args_extra={"injected": "via-instance"},
            stream=None,
        )
        instance = proxy(new_key=3)
        assert instance.new_key == 3
        assert instance.injected == "via-instance"


class TestProxyArgsMappingBehavior:
    """Conditional warning behavior when args_mapping is provided on a proxy."""

    @pytest.mark.parametrize(
        "proxy",
        [
            pytest.param(ProxyArgsRemapAuto, id="auto_args_remap"),
            pytest.param(ProxyCallableWithArgsMapping, id="callable_target_with_args_mapping"),
        ],
    )
    def test_warns_on_old_arg(self, proxy: Callable[..., object]) -> None:
        """A proxy with ``args_mapping`` warns when the caller supplies the old keyword.

        This holds for a proxy with no explicit target, and for a proxy forwarding to a callable target.

        """
        with pytest.warns(FutureWarning):
            proxy(old_key=1)

    def test_auto_args_remap_silent_on_new_arg(self) -> None:
        """Proxy with args_mapping and no explicit target does NOT warn when new arg name is used."""
        with captured_warnings() as caught:
            ProxyArgsRemapAuto(new_key=1)
        assert not caught

    def test_empty_string_mapping_keeps_old_name_and_warns(self) -> None:
        """A proxy with ``args_mapping={"new_key": ""}`` forwards ``new_key`` unchanged and still warns.

        The caller passes a keyword whose mapping says "keep this name"; the constructor must receive the value under
        the original name (not fall back to its default) while the deprecated class still emits its warning.
        """
        with pytest.warns(FutureWarning):
            instance = ProxyArgsMappedToEmpty(new_key=3)
        assert instance.new_key == 3

    def test_callable_target_with_args_mapping_warns_on_new_arg(self) -> None:
        """Proxy forwarding to callable target always warns (class deprecated) even with new arg name.

        A class is deprecated in favour of a callable target and also maps ``old_key`` to ``new_key``.  Using the
        class itself is the deprecated act, so a caller who has already migrated the argument to ``new_key`` but
        still instantiates the old class must still receive the ``FutureWarning``.

        """
        proxy = _DeprecatedProxy(
            obj=SomeTargetClass,
            spec=_ProxySpec(
                name="SomeTargetClass",
                deprecated_in="1.2",
                remove_in="2.0",
                num_warns=-1,
                target=SomeTargetClass,
                args_mapping={"old_key": "new_key"},
            ),
        )
        with pytest.warns(FutureWarning):
            proxy(new_key=1)

    def test_callable_target_new_kwarg_wins_when_both_old_and_new_provided_old_first(self) -> None:
        """Callable-target proxy: explicit new-name value wins when both old and new kwargs passed (old first).

        A fresh proxy with ``target=SomeTargetClass`` and ``args_mapping={"old_key": "new_key"}`` is
        instantiated with ``old_key=5, new_key=6``; the remapped ``old_key→new_key=5`` must not
        overwrite the explicitly passed ``new_key=6``. Exercises ``_proxy_call_mapped`` with a callable target.
        """
        proxy = _DeprecatedProxy(
            obj=SomeTargetClass,
            spec=_ProxySpec(
                name="SomeTargetClass",
                deprecated_in="1.2",
                remove_in="2.0",
                num_warns=-1,
                target=SomeTargetClass,
                args_mapping={"old_key": "new_key"},
            ),
        )
        with pytest.warns(FutureWarning), pytest.warns(UserWarning, match=r"`old_key` is ignored"):
            instance = proxy(old_key=5, new_key=6)
        assert instance.new_key == 6

    def test_callable_target_new_kwarg_wins_when_both_old_and_new_provided_new_first(self) -> None:
        """Callable-target proxy: new-name value wins regardless of whether old or new kwarg is listed first.

        Before the precedence fix, calling with ``new_key=6, old_key=5`` produced ``new_key=5``
        because the dict-comprehension last-write-wins in the proxy's ``args_mapping`` rename (now
        ``deprecate.utils._remap_kwargs``) caused the ``old_key→new_key`` rename to overwrite the explicit
        ``new_key=6`` entry.
        Exercises ``_proxy_call_mapped`` with a callable target rather than ARGS_REMAP mode.
        """
        proxy = _DeprecatedProxy(
            obj=SomeTargetClass,
            spec=_ProxySpec(
                name="SomeTargetClass",
                deprecated_in="1.2",
                remove_in="2.0",
                num_warns=-1,
                target=SomeTargetClass,
                args_mapping={"old_key": "new_key"},
            ),
        )
        with pytest.warns(FutureWarning), pytest.warns(UserWarning, match=r"`old_key` is ignored"):
            instance = proxy(new_key=6, old_key=5)
        assert instance.new_key == 6

    def test_explicit_notify_with_args_mapping_warns_and_keeps_mode(self) -> None:
        """Explicit ``target=TargetMode.NOTIFY`` + ``args_mapping`` is contradictory — flagged, never overridden.

        Only the omitted default auto-resolves a mapping. When the caller explicitly picked ``NOTIFY``,
        pyDeprecate cannot tell whether the target or the mapping is the mistake, so it must not silently
        rewrite the user's configuration: the mode stays ``NOTIFY``, the mapping is inert, a
        ``UserWarning`` fires at decoration time, and audit metadata records ``misconfigured=True``.

        """
        with pytest.warns(UserWarning, match="ignores `args_mapping`"):

            @deprecated_class(
                deprecated_in="1.2", remove_in="2.0", target=TargetMode.NOTIFY, args_mapping={"old_key": "new_key"}
            )
            class _ProxyNotifyWithArgsMapping:
                pass

        meta = object.__getattribute__(_ProxyNotifyWithArgsMapping, "__deprecation_config__")
        assert meta.target is TargetMode.NOTIFY
        assert meta.misconfigured is True

    def test_omitted_target_with_args_mapping_auto_resolves_to_args_remap(self) -> None:
        """Omitting ``target`` while passing ``args_mapping`` auto-resolves to ``ARGS_REMAP`` — no warning.

        The factory default means "no explicit target", so the presence of the mapping is the activation
        signal: the proxy resolves to per-argument deprecation exactly as if ``TargetMode.ARGS_REMAP`` had
        been spelled out, with no misconfig warning and clean audit metadata.

        """
        with captured_warnings() as caught:

            @deprecated_class(deprecated_in="1.2", remove_in="2.0", args_mapping={"old_key": "new_key"})
            class _ProxyOmittedWithArgsMapping:
                pass

        misconfig_warns = [w for w in caught if "ignores `args_mapping`" in str(w.message)]
        assert not misconfig_warns
        meta = object.__getattribute__(_ProxyOmittedWithArgsMapping, "__deprecation_config__")
        assert meta.target is TargetMode.ARGS_REMAP
        assert meta.args_mapping == {"old_key": "new_key"}

    def test_args_remap_no_mapping_emits_misconfig_warning(self) -> None:
        """ARGS_REMAP without args_mapping on proxy emits UserWarning at decoration time."""
        with pytest.warns(UserWarning, match="args_mapping"):

            @deprecated_class(deprecated_in="1.2", remove_in="2.0", target=TargetMode.ARGS_REMAP)
            class _ProxyArgsRemapNoMapping:
                pass

    def test_num_warns_respected_per_arg(self) -> None:
        """Per-argument warn budget: second call with same old arg does not warn.

        A caller keeps passing the deprecated keyword ``old_key`` in a loop while the proxy allows one warning per
        deprecated argument (``num_warns=1``).  The first call must warn, and the second call with the same old
        argument must stay silent, so the log is not flooded.

        """
        proxy = _DeprecatedProxy(
            obj=dict,
            spec=_ProxySpec(
                name="budget_test",
                deprecated_in="1.0",
                remove_in="2.0",
                num_warns=1,
                target=TargetMode.ARGS_REMAP,
                args_mapping={"old_key": "new_key"},
            ),
        )
        with pytest.warns(FutureWarning):
            proxy(old_key=1)
        with captured_warnings() as caught:
            proxy(old_key=2)
        assert not caught


class TestProxySkipIf:
    """``skip_if`` on proxies — an active skip condition deactivates the whole deprecation machinery."""

    def test_true_serves_source_without_warning(self) -> None:
        """With ``skip_if=True`` attribute reads resolve on the wrapped source, silently.

        A library gates a class deprecation on an environment condition (e.g. a dependency version): while the
        condition holds, callers must see the original class untouched — source attribute values, no
        ``FutureWarning``, no forwarding to the configured target.

        """
        proxy = make_deprecated_class_skip_if_true()

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            value = proxy.colour

        assert value == "source_colour"

    def test_true_call_returns_source_instance(self) -> None:
        """With ``skip_if=True`` instantiation runs the wrapped source class, not the target.

        Parity with ``deprecated_callable(skip_if=True)``, where a skipped call executes the source body: a
        skipped proxy call must construct the source class silently instead of forwarding to the target.

        """
        proxy = make_deprecated_class_skip_if_true()

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            instance = proxy()

        assert type(instance).__name__ == "PaletteOld"

    def test_flag_flip_reactivates_machinery(self) -> None:
        """A callable ``skip_if`` is re-evaluated per access — flipping the flag re-arms warning and forwarding.

        The canonical use case is a runtime feature flag: while it is set the deprecation is dormant; once it
        flips, the very next access must warn and forward to the target with no re-decoration required.

        """
        proxy, flag = make_deprecated_class_skip_if_flag()

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            skipped = proxy.colour
        flag["skip"] = False
        with pytest.warns(FutureWarning):
            active = proxy.colour

        assert skipped == "source_colour"
        assert active == "red"

    def test_true_disables_attrs_redirect(self) -> None:
        """With ``skip_if=True`` a deprecated attribute alias reads the source attribute, no redirect.

        ``attrs_mapping={"color": "colour"}`` normally rewrites ``proxy.color`` to the canonical name; under an
        active skip the alias must behave as plain attribute access on the wrapped source — no rename, no
        warning.

        """
        proxy = make_deprecated_class_attrs_skip_if_true()

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            value = proxy.color

        assert value == "source_red"

    def test_non_bool_return_raises_type_error(self) -> None:
        """A ``skip_if`` callable returning a non-bool raises ``TypeError`` at access time.

        Same strict contract as the callable decorator: a developer accidentally returning ``42`` from the
        condition must get an immediate error naming ``skip_if``, not a silently-truthy skip.

        """
        proxy = make_deprecated_class_skip_if_non_bool()

        with pytest.raises(TypeError, match="User function 'skip_if' shall return bool"):
            proxy()

    def test_instance_skip_bypasses_read_only_guard(self) -> None:
        """``deprecated_instance(skip_if=True, read_only=True)`` serves the object with no mutator guard.

        A read-only deprecated constant whose deprecation window is gated by a flag: while skipped, the proxy
        is fully transparent — standard collection mutators succeed silently instead of raising the read-only
        ``AttributeError``.

        """
        proxy = make_deprecated_instance_skip_if_true_read_only()

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            proxy.append(3)

        assert list(proxy) == [1, 2, 3]

    @pytest.mark.parametrize(
        ("operation", "expected"),
        [
            pytest.param(lambda p: p.__setitem__("threshold", 0.9), {"threshold": 0.9, "enabled": True}, id="setitem"),
            pytest.param(lambda p: p.__delitem__("enabled"), {"threshold": 0.5}, id="delitem"),
        ],
    )
    def test_instance_skip_allows_item_writes(
        self, operation: Callable[[Any], None], expected: dict[str, object]
    ) -> None:
        """With ``skip_if=True`` item writes and deletes reach a read-only source silently, like attribute writes.

        A read-only deprecated settings mapping whose deprecation is gated by a flag: while the flag holds, the proxy
        must be fully transparent, so ``settings["threshold"] = 0.9`` and ``del settings["enabled"]`` mutate the
        wrapped dict instead of raising the read-only ``AttributeError`` — the same rule ``__setattr__`` follows.

        """
        proxy = make_read_only_settings_proxy(skip_if=True)

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            operation(proxy)

        assert proxy.wrapped == expected

    @pytest.mark.parametrize(
        "operation",
        [
            pytest.param(lambda p: p.__setitem__("threshold", 0.9), id="setitem"),
            pytest.param(lambda p: p.__delitem__("enabled"), id="delitem"),
        ],
    )
    def test_inactive_skip_keeps_item_write_guard(self, operation: Callable[[Any], None]) -> None:
        """With ``skip_if=False`` the read-only guard still rejects item writes and deletes.

        Honouring ``skip_if`` must not weaken the default: once the gating flag is off, a write through a read-only
        deprecated mapping raises the read-only ``AttributeError`` and leaves the wrapped dict untouched.

        """
        proxy = make_read_only_settings_proxy(skip_if=False)

        with pytest.raises(AttributeError, match="read-only"):
            operation(proxy)

        assert proxy.wrapped == {"threshold": 0.5, "enabled": True}


class TestProxyDescriptorBinding:
    """A proxy stored as a class attribute binds a wrapped function like a method, via ``__get__``."""

    @pytest.mark.parametrize(
        ("host_factory", "attr", "expected"),
        [
            pytest.param(make_deprecated_method_host, "scale", True, id="function"),
            pytest.param(make_deprecated_data_host, "defaults", False, id="dict"),
            pytest.param(make_deprecated_data_host, "Palette", False, id="class-alias"),
            pytest.param(make_deprecated_partial_host, "double", False, id="partial"),
        ],
    )
    def test_only_bindable_proxies_report_as_routines(
        self, host_factory: Callable[[], type[Any]], attr: str, expected: bool
    ) -> None:
        """``inspect.isroutine`` is ``True`` for a proxy over a function and ``False`` for data and class proxies.

        Documentation and introspection tools (``pydoc``, ``inspect.getmembers(module, inspect.isroutine)``, griffe in
        dynamic mode) sort members by this predicate. Only a proxy that actually binds may carry ``__get__``; a
        deprecated constant or class alias must keep being reported as what it stands in for, not as a function.

        """
        stored = vars(host_factory())[attr]

        assert inspect.isroutine(stored) is expected

    @pytest.mark.parametrize(
        "duplicate",
        [
            pytest.param(copy.copy, id="copy"),
            pytest.param(copy.deepcopy, id="deepcopy"),
            pytest.param(lambda proxy: pickle.loads(pickle.dumps(proxy)), id="pickle"),  # noqa: S301
        ],
    )
    def test_duplicate_keeps_binding(self, duplicate: Callable[[Any], Any]) -> None:
        """A copied, deep-copied or unpickled function proxy is still a binding proxy.

        Caches and worker processes copy class namespaces; the rebuilt proxy must keep ``__get__`` so a method stored
        on a class keeps receiving its instance after the round trip.

        """
        stored = vars(make_deprecated_method_host())["scale"]

        assert type(duplicate(stored)) is type(stored)

    def test_instance_calls_bind_and_share_one_warning(self) -> None:
        """Calls through two instances each receive their own instance and together emit one warning.

        A library replaces ``class Model: scale = legacy_scale`` by ``scale = deprecated_instance(legacy_scale, ...)``:
        ``Model().scale(2)`` must keep passing the instance as the first argument, and the default ``num_warns=1``
        budget belongs to the deprecated object — not to each instance or to each attribute access.

        """
        host_cls = make_deprecated_method_host()
        first, second = host_cls(), host_cls()

        with captured_warnings() as caught:
            results = (first.scale(1), second.scale(2), host_cls.scale(first, 3))

        assert results == ((first, 1), (second, 2), (first, 3))
        assert _future_warning_count(caught) == 1

    def test_instance_access_returns_method_over_proxy(self) -> None:
        """Instance access yields a bound method over the stored proxy, with ``self`` dropped from its signature.

        Pins the binding mechanism: the deprecation config, the PEP 702 marker and the warn budget stay reachable
        through ``__func__``, and introspection (``inspect.signature``, IDE help) shows the signature callers use.

        """
        host_cls = make_deprecated_method_host()
        host = host_cls()
        proxy = host_cls.__dict__["scale"]

        bound = host.scale

        assert isinstance(bound, MethodType)
        assert bound.__func__ is proxy
        assert bound.__self__ is host
        assert list(inspect.signature(bound).parameters) == ["factor"]
        assert cast(Any, bound).__deprecated__ == cast(Any, proxy).__deprecated__

    def test_class_access_returns_stored_proxy(self) -> None:
        """Class access returns the stored proxy itself, so an explicit-instance call works and warns as before.

        Code calling ``Model.scale(model, 2)`` — unbound style, or a subclass delegating to its parent — keeps today's
        behaviour: a plain function read from its class does not bind, so the proxy must not either.

        """
        host_cls = make_deprecated_method_host()
        host = host_cls()

        with pytest.warns(FutureWarning, match="scale"):
            result = host_cls.scale(host, 3)

        assert host_cls.scale is host_cls.__dict__["scale"]
        assert result == (host, 3)

    def test_bound_call_warning_points_at_caller(self) -> None:
        """The warning from a bound call names this test file and the calling line.

        Binding adds no Python frame between the caller and the proxy's ``__call__``, so warning filters keyed on the
        calling module and ``-W error`` tracebacks keep pointing at user code, not into ``deprecate``.

        """
        host = make_deprecated_method_host()()
        frame = inspect.currentframe()
        assert frame is not None

        call_line = frame.f_lineno + 2  # the ``host.scale(4)`` line two lines below
        with pytest.warns(FutureWarning) as record:
            host.scale(4)

        assert record[0].filename == __file__
        assert record[0].lineno == call_line

    def test_unlimited_budget_warns_per_bound_call(self) -> None:
        """With ``num_warns=-1`` every bound call warns, exactly as direct calls on the proxy do.

        A strict migration window that wants every use reported must not be undercut by binding: each call through an
        instance spends from the proxy's own unlimited budget.

        """
        host = make_deprecated_method_host(num_warns=-1)()

        with captured_warnings() as caught:
            results = (host.scale(1), host.scale(2))

        assert results == ((host, 1), (host, 2))
        assert _future_warning_count(caught) == 2

    def test_skip_if_serves_bound_source_silently(self) -> None:
        """With ``skip_if=True`` a bound call runs the wrapped function with the instance, without warning.

        The deprecation is gated off by a flag: the method must behave exactly like the undeprecated function stored
        on the class — bound to the instance, silent.

        """
        host = make_deprecated_method_host(skip_if=True)()

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            result = host.scale(5)

        assert result == (host, 5)

    def test_fatal_bound_call_raises(self) -> None:
        """With ``as_exception=True`` a bound call raises ``DeprecatedError`` instead of running the method.

        Attribute access stays silent (it is how ``hasattr`` and introspection read members); the call is the use of
        the deprecated API, so it is where the fatal deprecation fires.

        """
        host = make_deprecated_method_host(as_exception=True)()
        bound = host.scale

        with pytest.raises(DeprecatedError, match="scale"):
            bound(6)

    @pytest.mark.parametrize("attr", ["defaults", "Palette"])
    def test_non_descriptor_attribute_returns_stored_proxy(self, attr: str) -> None:
        """Instance and class access to a proxy over a non-descriptor return the stored proxy unchanged.

        Deprecated constants and class aliases held on a class (``Config.DEFAULTS``, ``Toolkit.OldWidget``) must not
        be re-wrapped or bound: a ``dict`` instance and a class are not descriptors, so the proxy is served as stored.

        """
        host_cls = make_deprecated_data_host()
        stored = host_cls.__dict__[attr]

        from_instance, from_class = getattr(host_cls(), attr), getattr(host_cls, attr)

        assert from_instance is stored
        assert from_class is stored

    def test_partial_attribute_served_unbound_without_warning(self) -> None:
        """Instance access to a proxy over ``functools.partial`` returns the stored proxy and emits nothing.

        Python 3.13 gives ``functools.partial`` a ``__get__`` that warns ``functools.partial will be a method
        descriptor``, and 3.14 makes it bind. A deprecated partial held on a class must behave the same on every
        version — served as stored, silently — so the access runs under an all-errors filter.
        """
        host_cls = make_deprecated_partial_host()
        host = host_cls()

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            from_instance = host.double

        assert from_instance is host_cls.__dict__["double"]

    def test_partial_call_through_instance_passes_no_instance(self) -> None:
        """Calling a deprecated partial through an instance calls the partial with the caller's arguments only.

        ``host.double(3)`` must reach ``double_value(3)``; binding would prepend the instance and fail with
        ``TypeError``. The call is the use of the deprecated object, so it warns once.
        """
        host = make_deprecated_partial_host()()

        with pytest.warns(FutureWarning, match="double") as record:
            result = host.double(3)

        assert (result, len(record)) == (6, 1)
