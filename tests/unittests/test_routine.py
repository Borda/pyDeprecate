"""Unit tests for the packing decorators (:mod:`deprecate.routine`)."""

import asyncio
import inspect
import warnings
from dataclasses import dataclass
from enum import Enum
from functools import partial
from typing import Any, Callable, Union

import pytest
import typing_extensions

from deprecate import DeprecatedError, TargetMode, deprecated, deprecated_callable
from deprecate._dispatch import _build_call_facts
from deprecate.proxy import _DeprecatedProxy
from deprecate.routine import _build_callable_config
from tests._helpers import _captured_warnings
from tests.collections.api_current.core import (
    NewCls,
    Pep702StaticTarget,
    async_non_cycle_double,
    async_target,
    double_value,
    partial_async_target,
    pep702_target,
)
from tests.collections.api_current.forwarding import (
    AsyncCallableObject,
    async_gen_target,
    gen_target,
    generator_based_double,
)
from tests.collections.api_deprecated.forwarding import (
    make_callable_target_no_versions_warns,
    make_default_target_no_versions_warns,
    make_explicit_notify_no_versions_warns,
    make_partial_version_no_guard_warn,
    pep702_stacked,
)

#: Version kwargs shared by the decorations and ``_build_callable_config`` calls below.
_DEPRS_CASE_CONFIG_ARGS: dict[str, Any] = {"deprecated_in": "1.0", "remove_in": "2.0"}

#: Attributes ``functools.wraps`` copies from the source onto the wrapper.
_WRAPS_ATTRIBUTES = ("__module__", "__name__", "__qualname__", "__doc__")


def _decorate_with_custom_templates() -> None:
    """Decorate a forwarding and a renaming function that both carry their own ``message_template``."""
    deprecated(target=double_value, message_template="%(source_name)s is gone.")(async_non_cycle_double)

    @deprecated(
        target=TargetMode.ARGS_REMAP, args_mapping={"a": "b"}, message_template="%(source_name)s arg 'a' renamed."
    )
    def old_fn_remap(a: int = 0, b: int = 0) -> int:
        return b


class TestDeprecatedClassGuard:
    """@deprecated emits UserWarning and delegates to @deprecated_class when applied to a class."""

    _NOTIFY_PARAMS = [
        pytest.param(TargetMode.NOTIFY, id="TargetMode.NOTIFY"),
        pytest.param(None, marks=pytest.mark.filterwarnings("ignore::FutureWarning"), id="legacy-None"),
    ]

    @pytest.mark.parametrize("target_val", _NOTIFY_PARAMS)
    @pytest.mark.parametrize(
        "make_class",
        [
            pytest.param(lambda: type("_MyClass", (), {}), id="plain"),
            pytest.param(lambda: Enum("_MyEnum", {"A": "a"}), id="enum"),
            pytest.param(lambda: dataclass(type("_MyData", (), {"__annotations__": {"x": int}})), id="dataclass"),
        ],
    )
    def test_warns_for_class_source(self, make_class: Callable[[], type], target_val: Union[TargetMode, None]) -> None:
        """Applying @deprecated to a class emits UserWarning and returns a proxy.

        A user reaches for the ``@deprecated`` front door on a plain class, an ``Enum`` or a dataclass, with the
        warn-only mode or the legacy ``target=None``.
        """
        source = make_class()
        with pytest.warns(UserWarning, match="deprecated_class"):
            wrapped = deprecated(target=target_val, **_DEPRS_CASE_CONFIG_ARGS)(source)

        assert isinstance(wrapped, _DeprecatedProxy)

    @pytest.mark.parametrize("target_val", _NOTIFY_PARAMS)
    def test_stream_none_suppresses_meta_warning(self, target_val: Union[TargetMode, None]) -> None:
        """``stream=None`` suppresses the UserWarning when @deprecated is applied to a class.

        Silence is complete for ``TargetMode.NOTIFY``; the legacy ``target=None`` still reports only its own spelling.
        """
        with _captured_warnings() as caught:

            @deprecated(target=target_val, stream=None, **_DEPRS_CASE_CONFIG_ARGS)
            class _MyClass:
                pass

        notices = [(w.category, "target=None" in str(w.message)) for w in caught]
        assert notices == ([(FutureWarning, True)] if target_val is None else [])
        assert isinstance(_MyClass, _DeprecatedProxy)

    @pytest.mark.parametrize("target_val", _NOTIFY_PARAMS)
    def test_init_method_warns_and_constructs(self, target_val: Union[TargetMode, None]) -> None:
        """Applying @deprecated to __init__ (not the class itself) warns on construction and builds the instance."""

        class MyClass:
            @deprecated(target=target_val, deprecated_in="1.0", remove_in="2.0")
            def __init__(self) -> None:
                pass

        with pytest.warns(FutureWarning):
            instance = MyClass()
        assert isinstance(instance, MyClass)


class TestEmptyVersionGuard:
    """Decorating without ``deprecated_in`` emits one UserWarning, unless the message does not need the version.

    The inline ``@deprecated`` calls and the factories apply the decorator inside the test, because the guard fires at
    decoration time and a module-level wrapper would warn outside any catch context.
    """

    @pytest.mark.parametrize(
        "decorate",
        [
            pytest.param(make_default_target_no_versions_warns, id="no-arguments"),
            pytest.param(make_callable_target_no_versions_warns, id="callable-target"),
            pytest.param(make_explicit_notify_no_versions_warns, id="explicit-notify"),
            pytest.param(
                lambda: deprecated(target=TargetMode.ARGS_REMAP, args_mapping={"old": "x"})(double_value),
                id="args-remap",
            ),
            pytest.param(lambda: deprecated(target=double_value, remove_in="2.0")(lambda x: x), id="only-remove-in"),
            pytest.param(lambda: deprecated()(type("_OldClass", (), {})), id="class"),
        ],
    )
    def test_warns_once_at_decoration(self, decorate: Callable[[], object]) -> None:
        """Exactly one missing-version notice fires, whatever the target or the kind of source.

        A maintainer who forgets the version must hear about it at import time: for a bare ``@deprecated()``, a
        forwarding or renaming target, an explicit ``TargetMode.NOTIFY``, ``remove_in`` given alone, and a class,
        where the notice must come from the proxy layer only and not twice.
        """
        with _captured_warnings() as caught:
            decorate()

        # a class source also announces its dispatch to ``@deprecated_class``, which is not a version notice
        notices = [
            str(w.message) for w in caught if w.category is UserWarning and "now dispatches to" not in str(w.message)
        ]
        assert len(notices) == 1
        assert "has no `deprecated_in` set" in notices[0]

    @pytest.mark.parametrize(
        "decorate",
        [
            pytest.param(lambda: deprecated(stream=None)(double_value), id="no-arguments-stream-none"),
            pytest.param(
                lambda: deprecated(target=double_value, stream=None)(async_non_cycle_double),
                id="callable-target-stream-none",
            ),
            pytest.param(lambda: deprecated(stream=None)(type("_OldClass", (), {})), id="class-stream-none"),
            pytest.param(_decorate_with_custom_templates, id="custom-template"),
            pytest.param(make_partial_version_no_guard_warn, id="deprecated-in-only"),
        ],
    )
    def test_silent_at_decoration(self, decorate: Callable[[], object]) -> None:
        """Decoration is silent when the stream is off, a custom template is used or ``deprecated_in`` is set.

        A caller that silenced the decorator, or that owns the whole wording through ``message_template``, does not rely
        on ``deprecated_in``; setting ``deprecated_in`` alone is a complete declaration.
        """
        with _captured_warnings() as caught:
            decorate()

        assert [str(w.message) for w in caught] == []

    def test_notice_names_source_and_blames_decoration_site(self) -> None:
        """The notice names the decorated function and points at the file that applied the decorator.

        A maintainer reading the import-time log must be able to go straight to the decoration that lacks the version,
        not to a frame inside the ``deprecate`` package.
        """
        expected = (
            "`@deprecated` on `double_value` has no `deprecated_in` set."
            " Deprecation notices and generated documentation will omit the `deprecated_in` version."
            " Pass `deprecated_in` for a meaningful deprecation notice."
        )
        with _captured_warnings() as caught:
            deprecated(deprecated_in="")(double_value)

        assert [(str(w.message), w.filename) for w in caught] == [(expected, __file__)]


class TestPEP702StackingRegression:
    """Stacking ``typing_extensions.deprecated`` outside ``@deprecated`` no longer crashes (B1a).

    PEP 702 ``typing_extensions.deprecated`` overwrites the inner wrapper's ``__deprecated__`` attribute with its
    own message string (and does not touch ``__deprecation_config__``). Before the fix predating this attribute
    split, ``wrapped_fn`` re-read the (then config-typed) ``__deprecated__`` at call time and crashed with
    ``AttributeError: 'str' object has no attribute 'misconfigured'``. The fix captures the ``DeprecationConfig``
    instance in a closure variable so the call path survives arbitrary outer decorators rewriting ``__deprecated__``.

    """

    def test_pep702_stacked_call_does_not_crash(self) -> None:
        """Stacked PEP 702 + pyDeprecate wrapper forwards the call and returns the target's result."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            result = pep702_stacked(1)
        assert result == 2

    def test_pep702_stacked_emits_pep702_deprecation_warning(self) -> None:
        """Both layers warn: the outer PEP 702 ``DeprecationWarning`` and the inner ``FutureWarning`` naming target."""
        with (
            pytest.warns(DeprecationWarning, match="use `pep702_target`"),
            pytest.warns(FutureWarning, match="pep702_target"),
        ):
            pep702_stacked(2)

    def test_pep702_stacked_emits_pydeprecate_warning_on_first_call(self) -> None:
        """Inner ``@deprecated`` still emits its FutureWarning naming the target.

        Uses a freshly-built wrapper so the pyDeprecate ``_state.warned_calls`` counter is zero — the module-level
        ``pep702_stacked`` fixture may already have warned in earlier tests under ``num_warns=1``.

        """
        inner = deprecated(target=pep702_target, deprecated_in="0.8", remove_in="1.0")(lambda x: x)
        stacked = typing_extensions.deprecated("use `pep702_target`")(inner)

        with _captured_warnings() as caught:
            result = stacked(3)

        future_warnings = [w for w in caught if issubclass(w.category, FutureWarning)]
        assert future_warnings, "expected at least one FutureWarning from pyDeprecate"
        assert any("pep702_target" in str(w.message) for w in future_warnings)
        assert result == 6


class TestArgsMappingDefensiveCopy:
    """The frozen config must not alias the caller's mutable ``args_mapping`` and ``args_extra`` dicts."""

    def test_post_decoration_mutation_ignored(self) -> None:
        """Mutating the caller's dicts after decoration does not change forwarding behavior.

        Mutating the ``args_mapping`` dict after decoration used to change forwarding behavior because the
        frozen ``DeprecationConfig`` stored the caller's dict by reference. A defensive copy makes the wrapper
        immune to later mutation of the caller-owned dicts, ``args_extra`` included.
        """

        def new(**kwargs: int) -> dict[str, int]:
            return kwargs

        mapping: dict[str, Any] = {"old_a": "new_a"}
        extra: dict[str, Any] = {"flag": 1}

        @deprecated(target=new, deprecated_in="1.0", remove_in="2.0", args_mapping=mapping, args_extra=extra)
        def old(old_a: int = 1) -> dict[str, int]:
            return {"old_a": old_a}

        mapping["old_a"] = "hijacked"  # would redirect to a bogus name if the dict were aliased
        extra["flag"] = 0
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = old(old_a=5)
        assert result == {"new_a": 5, "flag": 1}


class TestDecorationGuards:
    """Decoration refuses a source and target pairing that the wrapper could not run, and accepts the ones it can."""

    def test_rejects_cross_class_method_target(self) -> None:
        """A method forwarding to a method of another class raises the cross-class ``TypeError``.

        Forwarding ``Pep702StaticTarget.doubled`` to ``NewCls.__init__`` would hand the wrong ``self`` type to the
        target, so decoration must fail before any call is made.
        """
        with pytest.raises(TypeError, match="cross-class method forwarding is not supported"):
            deprecated(target=NewCls.__init__, **_DEPRS_CASE_CONFIG_ARGS)(Pep702StaticTarget.doubled)

    @pytest.mark.parametrize(
        "target",
        [
            pytest.param(async_target, id="async-def"),
            pytest.param(AsyncCallableObject(), id="async-call-object"),
            pytest.param(partial(AsyncCallableObject()), id="partial-async-call-object"),
            pytest.param(partial_async_target, id="partial-async"),
            pytest.param(classmethod(async_target), id="classmethod-async"),  # type: ignore[arg-type]
        ],
    )
    def test_rejects_async_target_on_sync_source(self, target: Any) -> None:  # noqa: ANN401
        """A plain function forwarding to an awaitable target fails at decoration and names both fixes.

        A team forwards a legacy sync helper to a new coroutine function. The sync wrapper cannot await what the target
        returns, so every call would fail; both callables are known when the decorator runs, so the error is raised at
        import time instead of on the first call in production.
        """
        with pytest.raises(TypeError, match=r"Async target `.+` cannot be invoked from a sync wrapper") as err:
            deprecated(target=target, stream=None, **_DEPRS_CASE_CONFIG_ARGS)(double_value)
        assert "Declare `double_value` as `async def`, or replace the target with a sync callable" in str(err.value)

    def test_rejects_async_target_on_generator_source(self) -> None:
        """A generator function forwarding to a coroutine function fails at decoration with generator advice.

        A generator wrapper yields the items of what its target returns; a coroutine is not iterable, so the advice
        asks for a target that returns an iterable instead of telling the author to make the generator ``async def``.
        """
        with pytest.raises(
            TypeError, match=r"Async target `.*async_target` cannot replace generator `gen_target`.*return an iterable"
        ) as e:
            deprecated(target=async_target, stream=None, **_DEPRS_CASE_CONFIG_ARGS)(gen_target)
        assert "Declare" not in str(e.value)

    @pytest.mark.parametrize(
        "target",
        [
            pytest.param(async_target, id="async-def"),
            pytest.param(AsyncCallableObject(), id="async-call-object"),
        ],
    )
    def test_rejects_coroutine_target_on_async_generator_source(self, target: Any) -> None:  # noqa: ANN401
        """An async generator forwarding to a coroutine-returning target fails at decoration with matching advice.

        The source is already ``async def``, so the advice given to a sync source does not apply; the error must say
        that an async generator's target has to return an async iterable, and it must do so when the module defining
        the wrapper is imported, not on the first step.
        """
        with pytest.raises(
            TypeError, match=r"cannot replace async generator `async_gen_target`.*return an async iterable"
        ) as err:
            deprecated(target=target, stream=None, **_DEPRS_CASE_CONFIG_ARGS)(async_gen_target)
        assert "Declare" not in str(err.value)

    @pytest.mark.parametrize(
        ("source", "target"),
        [
            pytest.param(async_non_cycle_double, async_target, id="coroutine-to-async-def"),
            pytest.param(async_non_cycle_double, AsyncCallableObject(), id="coroutine-to-async-call-object"),
            pytest.param(async_non_cycle_double, double_value, id="coroutine-to-sync"),
            pytest.param(async_gen_target, async_gen_target, id="async-generator-to-async-generator"),
        ],
    )
    def test_accepts_target_the_wrapper_can_run(self, source: Callable[..., Any], target: Any) -> None:  # noqa: ANN401
        """A target whose result the source's wrapper kind can return or await passes the guard.

        An ``async def`` source awaits a coroutine target and returns a sync target's result directly; an async
        generator iterates another async generator.
        """
        deprecated(target=target, stream=None, **_DEPRS_CASE_CONFIG_ARGS)(source)

    @pytest.mark.asyncio
    async def test_sync_source_forwards_to_generator_based_coroutine(self) -> None:
        """A sync source forwarding to a ``@types.coroutine`` target hands back its awaitable.

        The target is a plain generator function that ``await`` accepts, so the guard must not mistake it for an
        ``async def``: the legacy call stays synchronous and awaiting what it returns yields the target's result.
        """
        wrapper = deprecated(target=generator_based_double, stream=None, **_DEPRS_CASE_CONFIG_ARGS)(double_value)
        # typed as the sync source; at run time the target's awaitable comes back
        assert await wrapper(3) == 6  # type: ignore[misc]

    @pytest.mark.parametrize(
        "skip_if",
        [
            pytest.param(True, id="static-skip"),
            pytest.param(lambda: True, id="callback-skip"),
        ],
    )
    def test_async_target_preserves_skipped_sync_source(self, skip_if: Union[bool, Callable[[], bool]]) -> None:
        """A migration can keep serving the synchronous source whenever it skips forwarding.

        A feature flag disables the replacement for some deployments. Decorating the legacy function must succeed
        and a skipped call must still return its original result.
        """
        wrapper = deprecated(target=async_target, skip_if=skip_if, stream=None, **_DEPRS_CASE_CONFIG_ARGS)(double_value)
        assert wrapper(3) == 6

    def test_async_target_is_rejected_when_callable_skip_stops_skipping(self) -> None:
        """An enabled rollout rejects an incompatible target when a call first tries to forward.

        A flag can change after the module imports. Calls that skip the target run the legacy body, while calls
        that enable forwarding fail before creating an unawaited coroutine.
        """
        skip_values = iter((True, False))
        wrapper = deprecated(
            target=async_target, skip_if=lambda: next(skip_values), stream=None, **_DEPRS_CASE_CONFIG_ARGS
        )(double_value)
        assert wrapper(3) == 6
        with pytest.raises(TypeError, match="cannot be invoked from a sync wrapper"):
            wrapper(3)

    def test_constructor_rejects_normalized_async_initializer(self) -> None:
        """Constructor forwarding validates the initializer selected from the replacement class.

        A class supplied as the target of an old initializer is normalized to its initializer before the wrapper
        calls it. An async initializer cannot construct the old instance through that sync wrapper.
        """
        replacement = type("AsyncInitializer", (), {"__init__": async_target})
        with pytest.raises(TypeError, match="cannot be invoked from a sync wrapper"):

            class LegacyInitializer:
                """Legacy constructor that forwards to the replacement initializer."""

                @deprecated(target=replacement, stream=None, **_DEPRS_CASE_CONFIG_ARGS)
                def __init__(self) -> None:
                    """Forward construction to the configured target."""

    def test_fatal_deprecation_raises_before_async_forwarding(self) -> None:
        """A retired sync API configured as fatal still raises DeprecatedError at call time.

        A migration can point users at an async replacement without forwarding their old calls. Fatal mode raises
        before dispatch and must let the legacy wrapper be defined.
        """
        wrapper = deprecated(target=async_target, stream=None, as_exception=True, **_DEPRS_CASE_CONFIG_ARGS)(
            double_value
        )
        with pytest.raises(DeprecatedError, match="async_target"):
            wrapper(3)

    @pytest.mark.asyncio
    async def test_generator_based_coroutine_can_forward_to_async_callable(self) -> None:
        """A caller awaiting a generator-based coroutine can receive the replacement coroutine.

        A migration from types.coroutine to an async callable keeps the existing await at the call site. The
        wrapper must allow the replacement and leave the coroutine for that caller to await.
        """
        wrapper = deprecated(target=AsyncCallableObject(), stream=None, **_DEPRS_CASE_CONFIG_ARGS)(
            generator_based_double
        )
        assert await wrapper(3) == 3

    @pytest.mark.asyncio
    async def test_async_source_preserves_future_from_sync_target(self) -> None:
        """An async factory can return a Future for its caller to manage separately.

        The sync replacement returns a Future, so awaiting the factory must yield that same object. The caller
        can then choose when to await the Future.
        """
        future = asyncio.get_running_loop().create_future()
        future.set_result(42)

        def replacement(x: int) -> asyncio.Future[int]:
            return future

        wrapper = deprecated(target=replacement, stream=None, **_DEPRS_CASE_CONFIG_ARGS)(async_non_cycle_double)
        assert await wrapper(3) is future

    def test_class_check_precedes_template_probe(self) -> None:
        """A class source with a malformed template reports the class, not the template.

        A source that trips several guards must report the same first problem as before the guards moved into one
        helper; the class rejection has always run before the ``message_template`` probe.
        """
        with pytest.raises(TypeError, match="cannot decorate class"):
            deprecated_callable(message_template="%s", **_DEPRS_CASE_CONFIG_ARGS)(NewCls)

    def test_version_notice_precedes_attrs_remap_raise(self) -> None:
        """An ``ATTRS_REMAP`` target without ``deprecated_in`` emits the version notice, then raises.

        The missing-version ``UserWarning`` has always fired before the ``ATTRS_REMAP`` rejection; checking the raw
        target inside the helper must not swap that order.
        """
        with (
            pytest.warns(UserWarning, match="has no `deprecated_in` set"),
            pytest.raises(TypeError, match="proxy-only"),
        ):
            deprecated(target=TargetMode.ATTRS_REMAP)(double_value)


class TestBuildCallableConfig:
    """``_build_callable_config`` derives the per-source ``DeprecationConfig`` fields."""

    @pytest.mark.parametrize(
        ("target", "function_misconfigured", "expected"),
        [
            pytest.param(False, False, True, id="legacy-false"),
            pytest.param(TargetMode.NOTIFY, True, True, id="mode-misconfigured"),
            pytest.param(TargetMode.NOTIFY, False, False, id="clean"),
        ],
    )
    def test_misconfigured_flag(
        self, target: Union[bool, TargetMode], function_misconfigured: bool, expected: bool
    ) -> None:
        """``misconfigured`` is set by legacy ``target=False`` or by a misconfigured explicit mode.

        The flag drives the one-time call-time misconfiguration warning, so both decoration-time sources of it must
        reach the config.
        """
        cfg = _build_callable_config(
            source=double_value,
            target=target,
            facts=_build_call_facts(double_value, TargetMode.NOTIFY, None),
            function_misconfigured=function_misconfigured,
            **_DEPRS_CASE_CONFIG_ARGS,
        )
        assert cfg.misconfigured is expected


class TestWrapperShape:
    """What a caller and its tooling see on the wrapper ``@deprecated`` returns."""

    def test_silenced_async_generator_streams_source_items(self) -> None:
        """A warn-only async generator with ``stream=None`` stays an async generator function and streams the source.

        A library keeps an old streaming API and silences its notice for now; pytest-asyncio and other async frameworks
        run an ``async def`` + ``yield`` callable only when ``inspect.isasyncgenfunction`` holds.
        """
        wrapper = deprecated(stream=None, **_DEPRS_CASE_CONFIG_ARGS)(async_gen_target)

        async def _collect() -> list[int]:
            return [item async for item in wrapper(2)]

        assert inspect.isasyncgenfunction(wrapper)
        assert asyncio.run(_collect()) == [2, 4, 6]

    def test_keeps_source_metadata(self) -> None:
        """The wrapper keeps the name, module and docstring of the source and unwraps back to it.

        API reference generators, debuggers and ``inspect.signature`` follow ``functools.wraps`` metadata, so
        deprecating a function must not rename it or hide the original.
        """
        wrapper = deprecated(**_DEPRS_CASE_CONFIG_ARGS)(double_value)

        assert inspect.unwrap(wrapper) is double_value
        assert {name: getattr(wrapper, name) for name in _WRAPS_ATTRIBUTES} == {
            name: getattr(double_value, name) for name in _WRAPS_ATTRIBUTES
        }
