"""Unit tests for call-facts precomputation and the call-plan engine (:mod:`deprecate._dispatch`)."""

import asyncio
import concurrent.futures
import contextvars
import inspect
import sys
import threading
import time
import traceback
import warnings
from collections.abc import Iterator
from dataclasses import replace
from functools import partial, wraps
from typing import Any, Callable, Optional, Union, cast
from unittest import mock

import pytest

from deprecate import DeprecatedError, TargetMode, assert_no_warnings, deprecated, void
from deprecate._dispatch import (
    _build_call_facts,
    _build_call_plan,
    _cycle_detection,
    _CycleEntry,
    _enter_cycle_guard,
    _exit_cycle_guard,
    _forward_receiver_name,
    _ForwardDefaults,
    _merge_source_defaults,
    _precompute_forward_defaults,
    _prepare_target_call,
    _raise_target_signature_error,
    _skips_call_plan,
    _split_positional_only_kwargs,
    _var_positional_source_call,
    _WrapperContext,
)
from deprecate._types import DeprecationConfig, _CallFacts, _CallPlan, _DeprecatedCallable, _WrapperState
from deprecate.messaging import deprecation_warning
from deprecate.utils import _signature_facts
from tests._helpers import _captured_warnings, _Collector
from tests.collections.api_current.core import (
    KeywordCallTarget,
    NewCls,
    SignatureNeedsContextError,
    SignatureNotBuiltError,
    call_signature_source,
    compute_power,
    double_value,
    fn_shared_default_target,
    fn_with_default,
    identity_value,
    nested_partial_target,
    partial_target,
    positional_only_target,
    source_sharing_level_default,
    source_with_forward_defaults,
    var_positional_target,
)
from tests.collections.api_current.forwarding import keyword_overflow_target
from tests.collections.api_deprecated.core import (
    _DEPRS_CASE_STD_ARGS,
    dep_async_cycle_fn_a,
    dep_async_cycle_fn_b,
    dep_async_gen_cycle_fn_a,
    dep_cycle_fn_a,
    dep_cycle_fn_b,
    dep_gen_cycle_fn_a,
    depr_pow_args,
    depr_target_mode_args_only_with_args_extra_injects_kwargs,
    make_depr_args_remap_notify_with_extra,
    make_depr_compute_power_stacked,
    make_depr_notify_callable_stacked,
)
from tests.collections.api_deprecated.forwarding import (
    OldPositionalOnlyClass,
    OldSelfOnlyClass,
    dep_async_non_cycle_old_fn,
    dep_async_sibling_pair_old_fn,
    dep_async_task_cycle_fn,
    dep_fib_callable,
    dep_fib_notify,
    dep_fib_remap,
    dep_fib_silent,
    dep_non_cycle_old_fn,
    deprecated_args_remap_positional_only_source,
    deprecated_async_args_remap_positional_only_source,
    deprecated_async_gapped_positional_only_source,
    deprecated_async_notify_positional_only_source,
    deprecated_async_positional_only_source,
    deprecated_gapped_positional_only_first_source,
    deprecated_gapped_positional_only_full_source,
    deprecated_gapped_positional_only_source,
    deprecated_notify_positional_only_source,
    deprecated_positional_only_source,
    deprecated_positional_only_stream_none,
    deprecated_positional_only_two_params_source,
    deprecated_positional_only_with_args_mapping_source,
    fn_shared_default,
    keyword_overflow_source,
    make_deprecated_positional_only_num_warns_one,
)
from tests.collections.api_deprecated.regressions import depr_scale_partial_every_call
from tests.collections.misconfigured import target_false_deprecation


def test_call_plan_rejects_surplus_positionals() -> None:
    """Passing more positional args than the source has positional params raises the curated TypeError.

    The arity check lives in ``_build_call_plan`` (before any warning or budget is spent) and runs once per call.
    """

    def my_func(a: int, b: int) -> None:
        pass

    cfg = DeprecationConfig(deprecated_in="1.0", remove_in="2.0", name="src", target=TargetMode.NOTIFY)
    ctx = _make_context(my_func, cfg, TargetMode.NOTIFY)

    with pytest.raises(TypeError, match="takes 2 positional"):
        _build_call_plan(ctx, (1, 2, 3), {})


def test_class_target_uses_call_signature_for_validation() -> None:
    """A class target is validated against its metaclass ``__call__``, not its ``__init__``.

    A library's replacement class takes ``value=`` through a metaclass ``__call__`` while ``__init__`` takes ``raw``.
    A forwarded call with ``value=`` must pass the keyword check and build the replacement.

    """
    wrapped = deprecated(target=KeywordCallTarget, stream=None, **_DEPRS_CASE_STD_ARGS)(call_signature_source)

    assert cast(KeywordCallTarget, wrapped(value="red")).raw == "red"


class TestSourceDefaultsMerging:
    """Source defaults fill missing arguments without overwriting caller values."""

    @pytest.mark.parametrize(
        ("source", "kwargs", "expected"),
        [
            # A required parameter has no default to inject.
            pytest.param(lambda required, optional=5: None, {}, {"optional": 5}, id="required-not-included"),
            # Without any default the caller's keywords come back unchanged.
            pytest.param(lambda a, b: None, {"a": 7}, {"a": 7}, id="no-defaults"),
        ],
    )
    def test_only_declared_defaults_are_added(
        self, source: Callable[..., None], kwargs: dict[str, int], expected: dict[str, int]
    ) -> None:
        """Only parameters that declare a default are added to the caller's keywords."""
        assert _merge_source_defaults(_signature_facts(source).defaults, source, kwargs, None) == expected


#: Outer-target value for each stacking kind; ATTRS_REMAP stands for any mode the table calls "other".
#: Existing deprecated wrapper carrying each inner stacking kind.


class TestStackedArgsRemapNotify:
    """Behaviour of the supported ARGS_REMAP-outer + NOTIFY-inner lifecycle stacking.

    Pattern: ``@deprecated(ARGS_REMAP, ...)`` on top, ``@deprecated(NOTIFY, ...)`` below.
    This matches the lifecycle where arguments are renamed in an earlier release and the
    whole function is deprecated in a later one.  Both warning layers must fire
    independently; the inner NOTIFY must run even when no deprecated argument is present.
    """

    @pytest.mark.parametrize(
        ("args", "kwargs", "expected"),
        [
            # Old argument name: the rename warning and the function-deprecated warning both fire.
            pytest.param((2,), {"factor": 3}, (8.0, 2), id="old-arg"),
            # New argument name: only the function-deprecated (NOTIFY) warning fires.
            pytest.param((2,), {"scale": 3}, (8.0, 1), id="new-arg"),
            # No deprecated argument at all: the NOTIFY warning still fires.
            pytest.param((2,), {}, (2.0, 1), id="no-deprecated-args"),
            # The second positional fills the old argument's slot, so both warnings fire.
            pytest.param((2, 3), {}, (8.0, 2), id="positional-call"),
        ],
    )
    def test_warning_count_follows_call_shape(
        self, args: tuple[int, ...], kwargs: dict[str, int], expected: tuple[float, int]
    ) -> None:
        """Each layer of the stack warns only for what the call actually uses.

        A caller of a function whose argument was renamed, and which was later deprecated as a whole, gets the
        correct result and one warning per deprecation the call touches.

        """
        fn = make_depr_compute_power_stacked()
        with _captured_warnings() as record:
            result = fn(*args, **kwargs)
        assert (result, len(record)) == expected
        assert all(w.category is FutureWarning for w in record)
        assert "`compute_power` was deprecated" in str(record[-1].message)
        if expected[1] == 2:
            assert "`factor` -> `scale`" in str(record[0].message)

    def test_counter_exhausted_fires_no_warnings_on_repeat(self) -> None:
        """Second call after counter exhaustion emits no FutureWarning."""
        fn = make_depr_compute_power_stacked()
        with pytest.warns(FutureWarning):
            fn(2, factor=3)  # exhausts both layer counters
        with _captured_warnings() as caught:
            fn(2, factor=3)
        assert not [w for w in caught if issubclass(w.category, FutureWarning)]

    def test_args_extra_flows_through_notify_layer(self) -> None:
        """args_extra on the outer ARGS_REMAP layer reaches the target via the inner NOTIFY layer.

        Verifies that ``args_extra`` set on the outer ``ARGS_REMAP`` decorator is injected before
        the call is handed off to the inner ``NOTIFY`` wrapper, so the final function receives the
        extra kwargs correctly.
        """
        fn = make_depr_args_remap_notify_with_extra()
        with pytest.warns(FutureWarning) as record:
            result = fn(factor=3.0)
        assert result == 8.0
        assert len(record) == 2


class TestStackedNotifyCallable:
    """Call-time behaviour of the supported NOTIFY-outer + callable-target-inner stacking.

    Pattern: ``@deprecated(TargetMode.NOTIFY, ...)`` on top, ``@deprecated(target=<fn>, ...)``
    below.  The outer NOTIFY warns callers the function is going away; the inner callable-target
    layer warns and forwards to the final function.  Both ``FutureWarning`` instances must fire
    independently on every call until their counters are exhausted.
    """

    def test_call_fires_two_warnings(self) -> None:
        """Calling the stacked wrapper emits both the NOTIFY and callable-target FutureWarnings."""
        fn = make_depr_notify_callable_stacked()
        with pytest.warns(FutureWarning) as record:
            result = fn(2.0, scale=3.0)
        assert result == 8.0
        assert len(record) == 2

    def test_counter_exhausted_fires_no_warnings_on_repeat(self) -> None:
        """Second call after counter exhaustion emits no FutureWarning."""
        fn = make_depr_notify_callable_stacked()
        with pytest.warns(FutureWarning):
            fn(2.0, scale=3.0)  # exhausts both layer counters
        with _captured_warnings() as caught:
            fn(2.0, scale=3.0)
        assert not [w for w in caught if issubclass(w.category, FutureWarning)]


class TestPositionalOnlyTarget:
    """``@deprecated`` with a callable target that declares POSITIONAL_ONLY parameters.

    When a target function declares ``def fn(x, /): ...``, the wrapper must not
    blindly call ``target(**kwargs)`` — Python raises ``TypeError`` because ``x``
    cannot be passed as a keyword argument.  The decorator should detect this at
    decoration time (``UserWarning``) and split the dispatch at call time so
    positional-only params are forwarded positionally and remaining params as kwargs.
    """

    @pytest.mark.parametrize(
        ("func", "call_args", "call_kwargs", "expected"),
        [
            pytest.param(deprecated_positional_only_source, (5,), {}, 5, id="positional-arg"),
            pytest.param(deprecated_positional_only_source, (), {"x": 5}, 5, id="keyword-arg"),
            pytest.param(deprecated_positional_only_source, (3,), {"y": 4}, 7, id="both-args"),
            # Two positional-only params; the order itself is pinned by the gapped full-prefix case below.
            pytest.param(deprecated_positional_only_two_params_source, (10, 3), {}, 13, id="two-positional-only"),
            # ``old_x`` must be renamed to ``x`` before ``x`` is split off and passed positionally.
            pytest.param(
                deprecated_positional_only_with_args_mapping_source,
                (),
                {"old_x": 5},
                5,
                id="args-mapping-before-split",
            ),
        ],
    )
    def test_call_shape_forwards_correctly(
        self, func: Callable[..., int], call_args: tuple, call_kwargs: dict, expected: int
    ) -> None:
        """Every call shape on a POSITIONAL_ONLY target warns and forwards without ``TypeError``.

        A caller of a deprecated function whose replacement declares ``/`` passes values by position, by keyword,
        mixed, or under an old name. The positional split must not suppress the ``FutureWarning`` or lose a value.

        """
        with pytest.warns(FutureWarning, match=r"deprecated_positional_only"):
            result = func(*call_args, **call_kwargs)
        assert result == expected

    @pytest.mark.asyncio
    async def test_async_dispatch_forwards_positional_correctly(self) -> None:
        """The async dispatch path forwards POSITIONAL_ONLY params without TypeError.

        An async deprecated wrapper targeting an async function with a positional-only
        parameter must not call ``await target_func(**resolved_kwargs)`` — that raises
        ``TypeError``.  The split-dispatch path must fire in ``async_wrapped_fn`` so the
        async call succeeds and returns the correct value.
        """
        with pytest.warns(FutureWarning):
            result = await deprecated_async_positional_only_source(7)
        assert result == 7

    def test_stream_none_suppresses_warnings_but_call_still_forwards(self) -> None:
        """stream=None suppresses all warnings but split dispatch still forwards correctly.

        A library silences the notice with ``stream=None``. The call must emit no warning and still pass ``x`` to
        ``positional_only_target`` positionally, returning the correct value.

        """
        with assert_no_warnings():
            result = deprecated_positional_only_stream_none(5)
        assert result == 5

    def test_call_succeeds_after_warning_quota_exhausted(self) -> None:
        """Split dispatch still forwards correctly after the FutureWarning quota is exhausted.

        With ``num_warns=1``, the first call emits ``FutureWarning``; the second call is silent and must still
        forward ``x`` positionally, so the split dispatch is not gated on the warning being emitted.

        """
        quota_fn = make_deprecated_positional_only_num_warns_one()
        with pytest.warns(FutureWarning):
            result1 = quota_fn(5)
        assert result1 == 5

        with assert_no_warnings():
            result2 = quota_fn(10)
        assert result2 == 10

    def test_constructor_forwarding_positional_only_succeeds(self) -> None:
        """Constructor-forwarding path sets attribute correctly when target __init__ has a POSITIONAL_ONLY param.

        When ``@deprecated`` is applied to ``OldPositionalOnlyClass.__init__`` with
        ``target=PositionalOnlyTarget``, ``_normalize_target`` maps the class target to
        ``PositionalOnlyTarget.__init__`` (unbound).  The dispatch must include ``self`` in
        ``pos_args`` before ``new_val`` so that the unbound call
        ``PositionalOnlyTarget.__init__(instance, 5)`` succeeds — without the fix, ``5`` lands
        in the ``self`` slot positionally and ``self`` is also passed as a kwarg, raising
        ``TypeError: positional-only arguments passed as keyword arguments: 'self'``.
        """
        with pytest.warns(FutureWarning):
            obj = OldPositionalOnlyClass(5)
        assert obj.new_val == 5

    def test_self_only_positional_only_constructor_succeeds(self) -> None:
        """Constructor does not raise when self is the only POSITIONAL_ONLY target param.

        When ``@deprecated`` is applied to ``OldSelfOnlyClass.__init__`` with
        ``target=SelfOnlyPositionalOnlyTarget``, the target's only POSITIONAL_ONLY param
        is ``self``.  Before the fix, ``target_positional_only`` excluded ``self`` and was
        therefore an empty frozenset — the split-dispatch gate never fired, so the dispatcher
        called ``target_func(**{'self': instance})``, raising ``TypeError: positional-only
        arguments passed as keyword arguments: 'self'``.  The fix includes ``self``/``cls``
        in the stored set so the gate fires and the instance is forwarded positionally.
        """
        with pytest.warns(FutureWarning):
            obj = OldSelfOnlyClass()
        assert isinstance(obj, OldSelfOnlyClass)


class TestPositionalOnlySource:
    """``@deprecated`` on a *source* whose own signature declares POSITIONAL_ONLY parameters.

    NOTIFY (default) and ARGS_REMAP modes execute the source body.  The wrapper converts
    positional args to kwargs internally, so the dispatcher must split the source's
    positional-only params back out before calling ``source`` — otherwise every call in
    the default mode raises ``TypeError: got some positional-only arguments passed as
    keyword arguments``.
    """

    @pytest.mark.parametrize(
        ("func", "kwargs", "expected", "match"),
        [
            # A plain notice added to a function with ``/`` must keep executing its own body.
            pytest.param(
                deprecated_notify_positional_only_source,
                {},
                3,
                r"deprecated_notify_positional_only_source",
                id="notify-positional-call",
            ),
            # Keywords after the ``/`` still reach the source alongside the positional split.
            pytest.param(
                deprecated_notify_positional_only_source,
                {"b": 10},
                11,
                r"deprecated_notify_positional_only_source",
                id="notify-keyword-tail",
            ),
            # The renamed keyword must not swallow the positional-only ``a``.
            pytest.param(
                deprecated_args_remap_positional_only_source, {"old_flag": 5}, 6, r"old_flag", id="args-remap-old-name"
            ),
        ],
    )
    def test_deprecated_call_executes_source(
        self, func: Callable[..., int], kwargs: dict[str, int], expected: int, match: str
    ) -> None:
        """Warn-only and argument-rename modes execute a source with ``/`` in its signature.

        A library author deprecates a function, or one of its arguments, while it declares positional-only
        parameters. Callers must get the warning and the source's result, not a ``TypeError``.

        """
        with pytest.warns(FutureWarning, match=match):
            result = func(1, **kwargs)
        assert result == expected

    def test_args_remap_migrated_caller_short_circuits(self) -> None:
        """A migrated caller using the new kwarg name gets no warning and a working call.

        The migrated-caller fast path (short-circuit) also calls ``source(**kwargs)``
        internally, so it needs the same positional-only split as the warning path.
        """
        with assert_no_warnings(FutureWarning):
            result = deprecated_args_remap_positional_only_source(1, new_flag=5)
        assert result == 6

    @pytest.mark.parametrize(
        ("func", "kwargs", "expected", "match"),
        [
            pytest.param(
                deprecated_async_notify_positional_only_source,
                {"b": 10},
                11,
                r"deprecated_async_notify_positional_only_source",
                id="notify-positional-call",
            ),
            pytest.param(
                deprecated_async_args_remap_positional_only_source,
                {"old_flag": 5},
                6,
                r"old_flag",
                id="args-remap-old-name",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_async_deprecated_call_executes_source(
        self, func: Callable[..., Any], kwargs: dict[str, int], expected: int, match: str
    ) -> None:
        """The async dispatch twin executes an async source with a POSITIONAL_ONLY param.

        An async API deprecated as a whole, or with a renamed argument, must keep serving awaited calls, splitting
        the positional-only params exactly like the sync path.

        """
        with pytest.warns(FutureWarning, match=match):
            result = await func(1, **kwargs)
        assert result == expected


class TestGappedPositionalOnlyForwarding:
    """Forwarding to a target whose POSITIONAL_ONLY params are only partially supplied.

    ``gapped_positional_only_target(a=1, b=2, /, c=3)`` has defaulted positional-only
    params.  A source that supplies ``b`` but not ``a`` leaves a gap: positional binding
    would silently slide ``b``'s value into ``a``'s slot.  The split dispatch must raise
    ``TypeError`` instead of misbinding.
    """

    def test_gap_with_later_value_raises_type_error(self) -> None:
        """Supplying a later positional-only param while an earlier one is absent raises.

        A migration wrapper forwards only ``b`` to a target where ``a`` (also positional-only)
        precedes it.  Before the fix, ``b``'s value was silently bound to ``a`` — wrong data
        on every call.  The wrapper must now fail loudly at the call site.
        """
        with pytest.warns(FutureWarning), pytest.raises(TypeError, match=r"`a` was not supplied"):
            deprecated_gapped_positional_only_source()

    @pytest.mark.parametrize(
        ("func", "args", "expected"),
        [
            # Every positional-only param is supplied and each value lands in its own slot.
            pytest.param(
                deprecated_gapped_positional_only_full_source, (9, 8), {"a": 9, "b": 8, "c": 3}, id="full-prefix"
            ),
            # Only ``a`` is supplied: the gap at ``b`` is trailing, so ``b`` and ``c`` keep the target defaults.
            pytest.param(
                deprecated_gapped_positional_only_first_source, (4,), {"a": 4, "b": 2, "c": 3}, id="trailing-gap"
            ),
        ],
    )
    def test_safe_prefix_forwards_in_order(
        self, func: Callable[..., dict[str, int]], args: tuple[int, ...], expected: dict[str, int]
    ) -> None:
        """A gap-free leading run of positional-only values forwards to the matching target slots."""
        with pytest.warns(FutureWarning):
            result = func(*args)
        assert result == expected

    @pytest.mark.asyncio
    async def test_async_gap_with_later_value_raises_type_error(self) -> None:
        """The async dispatch twin raises the same TypeError on a positional-only gap."""
        with pytest.warns(FutureWarning), pytest.raises(TypeError, match=r"`a` was not supplied"):
            await deprecated_async_gapped_positional_only_source()


class TestCycleDetection:
    """Lazy runtime cycle detection — RuntimeError before RecursionError."""

    @pytest.mark.parametrize(
        ("entry", "entry_name"),
        [
            pytest.param(dep_cycle_fn_a, "dep_cycle_fn_a", id="entry_via_a"),
            pytest.param(dep_cycle_fn_b, "dep_cycle_fn_b", id="entry_via_b"),
        ],
    )
    def test_cycle_raises(self, entry: Callable[[int], Any], entry_name: str) -> None:
        """Calling either node of a two-node cycle raises RuntimeError naming the re-entered wrapper.

        dep_cycle_fn_a forwards to dep_cycle_fn_b which forwards back to dep_cycle_fn_a,
        forming a two-node cycle. The lazy cycle detector intercepts the re-entry of
        the entry wrapper and raises RuntimeError instead of letting Python hit RecursionError.
        The guard fires only on that re-entry, so the first entry of each node still emits its FutureWarning.

        A maintainer renames a second deprecated symbol to point at the same cycle. When
        the entry point is dep_cycle_fn_b instead of dep_cycle_fn_a, the guard must fire
        at dep_cycle_fn_b's re-entry and name dep_cycle_fn_b in the error message, proving
        the detector is symmetric and reports the correct wrapper regardless of entry order.
        """
        with (
            pytest.warns(FutureWarning, match="dep_cycle_fn_"),
            pytest.raises(RuntimeError, match=rf"Circular deprecation cycle detected.*{entry_name}"),
        ):
            entry(1)

    def test_non_cycle_callable_target_unaffected(self) -> None:
        """A deprecated wrapper with a non-cycling callable target is unaffected by cycle detection.

        When a deprecated wrapper's target is a plain (non-deprecated) function, the cycle
        detection set is populated then cleaned up via the finally-block without raising.
        Repeated calls must not accumulate stale id entries, so the second call succeeds
        identically to the first.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            assert dep_non_cycle_old_fn(3) == 6
            assert dep_non_cycle_old_fn(3) == 6  # second call — no stale id in active set

    @pytest.mark.parametrize(
        ("entry", "entry_name"),
        [
            pytest.param(dep_async_cycle_fn_a, "dep_async_cycle_fn_a", id="entry_via_a"),
            pytest.param(dep_async_cycle_fn_b, "dep_async_cycle_fn_b", id="entry_via_b"),
        ],
    )
    @pytest.mark.asyncio
    async def test_async_cycle_raises(self, entry: Callable[[int], Any], entry_name: str) -> None:
        """Awaiting either node of an async two-node cycle raises RuntimeError naming the re-entered wrapper.

        An async deprecated wrapper (routed through async_wrapped_fn) that forms a
        two-node cycle with dep_async_cycle_fn_b must raise RuntimeError on re-entry,
        proving the cycle guard in the async code path fires correctly.

        The async cycle is symmetric, so entering from dep_async_cycle_fn_b must also trigger
        the guard. The error message must name dep_async_cycle_fn_b as the re-entered wrapper.
        """
        with (
            pytest.warns(FutureWarning, match="dep_async_cycle_fn_"),
            pytest.raises(RuntimeError, match=rf"Circular deprecation cycle detected.*{entry_name}"),
        ):
            await entry(1)

    def test_generator_cycle_raises_on_first_step(self) -> None:
        """A cycle of generator wrappers raises the cycle RuntimeError on the first next(), not RecursionError.

        A generator wrapper runs its call plan on the first step and delegates to the generator the target returns.
        When two deprecated generators forward to each other, each first step creates the next wrapper's generator and
        steps it while the cycle guard is held, so the loop re-enters dep_gen_cycle_fn_a and the curated error fires
        instead of generators nesting until the recursion limit.
        """
        with (
            pytest.warns(FutureWarning, match="dep_gen_cycle_fn_"),
            pytest.raises(RuntimeError, match=r"Circular deprecation cycle detected.*dep_gen_cycle_fn_a"),
        ):
            next(dep_gen_cycle_fn_a(1))

    @pytest.mark.asyncio
    async def test_async_generator_cycle_raises_on_first_step(self) -> None:
        """A cycle of async generator wrappers raises the cycle RuntimeError on the first step, not RecursionError.

        The async twin of the generator cycle: the first ``async for`` step of dep_async_gen_cycle_fn_a creates and
        steps dep_async_gen_cycle_fn_b's generator under the cycle guard, which steps A again, so the guard catches the
        re-entry of A.
        """
        with (
            pytest.warns(FutureWarning, match="dep_async_gen_cycle_fn_"),
            pytest.raises(RuntimeError, match=r"Circular deprecation cycle detected.*dep_async_gen_cycle_fn_a"),
        ):
            await dep_async_gen_cycle_fn_a(1).__anext__()

    @pytest.mark.asyncio
    async def test_concurrent_async_calls_no_false_positive(self) -> None:
        """Concurrent asyncio.gather calls to the same async deprecated wrapper must all succeed.

        A production service may fan out several concurrent requests to a single deprecated
        async endpoint (e.g. via asyncio.gather). Before the ContextVar fix, threading.local
        caused every overlapping call beyond the first to raise a spurious RuntimeError because
        all coroutines on the same event-loop thread shared one active-id set. With ContextVar,
        each asyncio.Task gets its own copy, so concurrent calls are fully independent.
        """
        with pytest.warns(FutureWarning, match="dep_async_non_cycle_old_fn"):
            results = await asyncio.gather(
                dep_async_non_cycle_old_fn(1), dep_async_non_cycle_old_fn(2), dep_async_non_cycle_old_fn(3)
            )
        assert results == [2, 4, 6]

    @pytest.mark.asyncio
    async def test_sibling_tasks_spawned_inside_guarded_call_are_independent(self) -> None:
        """Sibling tasks gathered inside a guarded call never see each other's entries as a cycle.

        A deprecated endpoint forwards to a handler that fans out two concurrent calls of another deprecated
        coroutine, both of which stay in flight across a task switch.  The tasks copy the outer call's context; if they
        also shared its mutable active set, the second sibling would find the first one's entry there and raise a
        spurious "Circular deprecation cycle" although the call chain never loops.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = await dep_async_sibling_pair_old_fn(1)

        assert result == [2, 4]

    @pytest.mark.asyncio
    async def test_reentry_from_spawned_task_still_raises(self) -> None:
        """A wrapper called again from a task spawned inside its own in-flight call is still a cycle.

        The task copies the context of the call that is still running, so it inherits that call's entry: a target
        chain that loops back through a new task is as circular as one that loops back directly, and must raise
        instead of recursing until the event loop is exhausted.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            with pytest.raises(RuntimeError, match=r"Circular deprecation cycle detected.*dep_async_task_cycle_fn"):
                await dep_async_task_cycle_fn(1)


class TestRecursiveDeprecation:
    """Deprecated wrappers on recursive functions — warning fires once, recursion converges."""

    @pytest.mark.parametrize(
        "call",
        [
            pytest.param(partial(dep_fib_notify, 6), id="notify"),
            # Every level passes the deprecated ``n``, which the wrapper remaps to ``x``.
            pytest.param(partial(dep_fib_remap, n=6), id="args-remap"),
        ],
    )
    def test_recursive_call_returns_result(self, call: Callable[[], int]) -> None:
        """A recursive deprecated function computes the correct result.

        A real Fibonacci function decorated with ``@deprecated`` calls itself through the wrapper for each
        sub-problem. The decorator must not interfere with the recursion.

        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            assert call() == 8

    @pytest.mark.parametrize(
        "call",
        [
            pytest.param(partial(dep_fib_notify, 6), id="notify"),
            pytest.param(partial(dep_fib_remap, n=6), id="args-remap"),
        ],
    )
    def test_recursive_call_warns_exactly_once(self, call: Callable[[], int]) -> None:
        """A recursive deprecated function emits exactly one warning for the whole recursion.

        The wrapper is re-entered 25 times for ``fib(6)``; the default ``num_warns=1`` budget is shared state, so
        only the first entry emits a ``FutureWarning``.

        """
        with _captured_warnings() as caught:
            call()
        assert len(caught) == 1
        assert caught[0].category is FutureWarning

    def test_notify_recursive_num_warns_zero_suppresses_all(self) -> None:
        """``num_warns=0`` suppresses all warnings even for a deeply recursive deprecated function.

        When the deprecation wrapper is configured with ``num_warns=0``, no warning must fire
        regardless of how many recursive re-entries occur.
        """
        with assert_no_warnings(FutureWarning):
            result = dep_fib_silent(6)
        assert result == 8

    @pytest.mark.parametrize(
        ("n", "expected"),
        [
            pytest.param(0, 0, id="base-zero"),
            pytest.param(1, 1, id="base-one"),
            pytest.param(6, 8, id="fib-six"),
        ],
    )
    def test_callable_target_self_recursive_warns_once_returns_correct_result(self, n: int, expected: int) -> None:
        """A deprecated wrapper whose target is a self-recursive function warns once and returns correctly.

        ``dep_fib_callable`` forwards to ``fib_recursive``, which recurses on itself directly
        without re-entering the deprecated wrapper. Cycle detection does not false-positive:
        ``id(source)`` is added to ``_active`` once and removed in the ``finally`` block; only
        one ``FutureWarning`` fires.
        """
        with _captured_warnings() as caught:
            result = dep_fib_callable(n)
        assert result == expected
        assert len(caught) == 1
        assert caught[0].category is FutureWarning

    def test_callable_target_repeated_calls_no_stale_state(self) -> None:
        """A second independent call succeeds with no stale ``id(source)`` entries and no new warning.

        After the first call cleans up via the ``finally`` block, the cycle-detection set must be
        empty so a second call succeeds identically.  Since ``num_warns=1`` is already satisfied
        after the first call, the second call emits no additional ``FutureWarning`` instances.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            assert dep_fib_callable(5) == 5
        with _captured_warnings() as caught:
            assert dep_fib_callable(5) == 5
        assert len(caught) == 0


class TestSharedNameDefaultForwarding:
    """A non-renamed shared parameter forwards the source's own default (the migrated-from contract).

    The *target*'s default winning here was assessed as a
    misdiagnosis — forwarding the source default is the intended, documented behaviour (``decorated_sum`` /
    ``test_functions.py::test_default`` enforce the same contract).  These tests pin it against regression.
    """

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            # Only ``x`` supplied: the source's ``level=1`` is forwarded, not the target's 99.
            pytest.param({}, 1, id="neither-supplied"),
            # A caller-supplied ``level`` overrides both source and target defaults.
            pytest.param({"level": 3}, 3, id="explicit-value"),
        ],
    )
    def test_forwarded_level(self, kwargs: dict[str, int], expected: int) -> None:
        """The caller's ``level`` wins; without one the source default reaches the target.

        ``fn_shared_default`` forwards to ``fn_shared_default_target``; both declare ``level`` with diverging
        defaults (source 1, target 99). The source signature is the contract the caller knows. Only the *renamed*
        path drops stale defaults.

        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = fn_shared_default(5, **kwargs)
        assert result == expected


class TestTargetFactsPrecompute:
    """Decoration-time-cached target signature facts feed the call-time kwarg validation."""

    def test_config_caches_target_signature_facts(self) -> None:
        """A callable-target wrapper stores the target's param names and var-arg flags.

        These facts previously came from an uncached ``inspect.getfullargspec`` on every forwarded call;
        caching them on the frozen config removes that per-call cost.
        """
        cfg = cast(_DeprecatedCallable, fn_shared_default).__deprecation_config__
        assert cfg.target_all_param_names == frozenset({"x", "level"})
        assert cfg.target_accepts_var_positional is False
        assert cfg.target_accepts_var_keyword is False

    def test_repr_excludes_cache_fields(self) -> None:
        """The precomputed cache fields stay out of ``repr`` so audit output and doc examples remain stable."""
        text = repr(cast(_DeprecatedCallable, fn_shared_default).__deprecation_config__)
        assert "target_all_param_names" not in text
        assert "target_accepts_var_keyword" not in text

    def test_cache_fields_excluded_from_equality(self) -> None:
        """Two configs differing only in cached target facts compare equal — caches are not identity.

        The cache fields carry ``compare=False`` so stored-config equality assertions (and audit comparisons) are
        unaffected by the perf machinery.
        """
        plain = DeprecationConfig(deprecated_in="1.0", remove_in="2.0", name="x")
        with_cache = DeprecationConfig(
            deprecated_in="1.0",
            remove_in="2.0",
            name="x",
            target_all_param_names=frozenset({"a"}),
            target_accepts_var_keyword=True,
        )
        assert plain == with_cache

    def test_prepare_target_call_uses_supplied_facts(self) -> None:
        """`_prepare_target_call` validates against supplied facts and raises the curated TypeError on a bad kwarg.

        The call-plan engine precomputes the target's parameter names and ``*args``/``**kwargs`` flags once and
        passes them in as facts.  A caller forwards the keyword ``c`` to a target that accepts only ``a`` and ``b``
        while the facts say the same: the call must fail with the library's own ``TypeError`` ("not accepted by
        target") rather than a raw error from calling the target.

        """

        def _tgt(a: int, b: int) -> None:
            """Two-parameter target that does not accept ``c``."""

        with pytest.raises(TypeError, match="not accepted by target"):
            _prepare_target_call(
                _tgt,
                {"c": 1},
                target_arg_names=frozenset({"a", "b"}),
                accepts_var_positional=False,
                accepts_var_keyword=False,
            )


def _raise_signature_errors(facts: _CallFacts, times: int) -> list[BaseException]:
    """Run the forwarded-call signature error ``times`` times and return each error that reached the caller."""
    raised: list[BaseException] = []
    for _ in range(times):
        with pytest.raises((TypeError, ValueError)) as caught:
            _raise_target_signature_error(facts)
        raised.append(caught.value)
    return raised


def _traceback_depth(error: BaseException) -> int:
    """Return the number of frames recorded in the traceback of ``error``."""
    return len(list(traceback.walk_tb(error.__traceback__)))


_SIGNATURE_ERROR_CASES = [
    pytest.param(ValueError, ("no signature found",), ValueError, id="copyable"),
    pytest.param(SignatureNotBuiltError, ("lazy", "not built yet"), SignatureNotBuiltError, id="rebuilt-without-init"),
    pytest.param(SignatureNeedsContextError, ("lazy", "not built yet"), ValueError, id="base-type-fallback"),
]


class TestRaiseTargetSignatureError:
    """A forwarded call raises a fresh copy of the signature error stored at decoration, never the stored object."""

    @pytest.mark.parametrize(("error_type", "error_args", "expected_type"), _SIGNATURE_ERROR_CASES)
    def test_stored_error_is_never_raised(
        self, error_type: type[Exception], error_args: tuple[str, ...], expected_type: type[Exception]
    ) -> None:
        """Every forwarded call raises a new object and the stored error is left without a traceback.

        A library whose signature error cannot be rebuilt from its ``args`` used to be raised as stored: the one
        wrapper-lifetime object collected a longer traceback on every call and had its ``__context__`` overwritten
        by whichever thread raised it last.  Whatever way the copy is made, the stored object stays untouched.
        """
        stored = error_type(*error_args)
        raised = _raise_signature_errors(_CallFacts(target_signature_error=stored), 3)

        assert (
            [error is stored for error in raised],
            stored.__traceback__,
            len({id(error) for error in raised}),
        ) == ([False, False, False], None, 3)

    @pytest.mark.parametrize(("error_type", "error_args", "expected_type"), _SIGNATURE_ERROR_CASES)
    def test_traceback_length_stays_constant(
        self, error_type: type[Exception], error_args: tuple[str, ...], expected_type: type[Exception]
    ) -> None:
        """Repeated forwarded calls raise errors whose tracebacks are equally long.

        A service keeps calling a deprecated function whose target signature is unreadable and catches the error
        each time.  A traceback that grows by the frames of every call leaks memory for the life of the wrapper.
        """
        raised = _raise_signature_errors(_CallFacts(target_signature_error=error_type(*error_args)), 4)

        assert len({_traceback_depth(error) for error in raised}) == 1

    @pytest.mark.parametrize(("error_type", "error_args", "expected_type"), _SIGNATURE_ERROR_CASES)
    def test_raised_error_keeps_type_and_message(
        self, error_type: type[Exception], error_args: tuple[str, ...], expected_type: type[Exception]
    ) -> None:
        """The raised error has the stored type, or the base type it derives from, and the stored message.

        Callers catch the documented base type (``TypeError`` or ``ValueError``); a framework's own subclass is kept
        whenever it can be rebuilt, and degrades to that base type with its message when it cannot.
        """
        stored = error_type(*error_args)
        raised = _raise_signature_errors(_CallFacts(target_signature_error=stored), 1)[0]

        assert (type(raised), str(raised)) == (expected_type, str(stored))

    def test_rebuilt_error_keeps_its_attributes(self) -> None:
        """An error rebuilt without calling its constructor still carries the attributes it was created with.

        A framework error that records why the signature is missing in an attribute must expose it on the forwarded
        call exactly as on the error read at decoration.
        """
        stored = SignatureNotBuiltError("lazy", "not built yet")

        raised = _raise_signature_errors(_CallFacts(target_signature_error=stored), 1)[0]

        assert getattr(raised, "reason", None) == "not built yet"


def _make_context(
    source: Callable[..., Any],
    cfg: DeprecationConfig,
    target: Union[Callable[..., Any], TargetMode],
    *,
    is_stacked: bool = False,
    facts: Optional[_CallFacts] = None,
    raw_target: Optional[classmethod] = None,
) -> _WrapperContext:
    """Return the decoration-time context a ``@deprecated`` wrapper over ``source`` would build, without a stream.

    The facts come from the real :func:`_build_call_facts` unless ``facts`` passes hand-built ones, and the state is
    fresh; ``stream=None`` keeps :func:`_build_call_plan` from emitting warnings, so a test only reads the plan and
    ``ctx.state``.  ``raw_target`` passes the ``classmethod`` descriptor ``target`` was unwrapped from; by default the
    raw target is ``target`` itself.

    """
    return _WrapperContext(
        source=source,
        raw_target=target if raw_target is None else raw_target,
        target=target,
        cfg=cfg,
        facts=_build_call_facts(source, target, None) if facts is None else facts,
        state=_WrapperState(),
        stream=None,
        num_warns=1,
        skip_if=False,
        is_stacked=is_stacked,
    )


@pytest.mark.parametrize("seed", [pytest.param([], id="empty"), pytest.param(["prior"], id="prefilled")])
@pytest.mark.parametrize(("budget", "count"), [pytest.param(1, 1, id="once"), pytest.param(-1, 2, id="unlimited")])
def test_collector_receives_budgeted_messages(seed: list[str], budget: int, count: int) -> None:
    """A callable container receives warnings even when empty.

    An application accumulates notices in a list for later display. Existing entries must have no bearing on the
    wrapper's warning budget.
    """
    collector = _Collector(seed)
    wrapped = deprecated(target=TargetMode.NOTIFY, stream=collector, num_warns=budget, **_DEPRS_CASE_STD_ARGS)(
        double_value
    )
    assert (wrapped(3), wrapped(4)) == (6, 8)
    assert len(collector) == len(seed) + count
    assert "`double_value` was deprecated" in collector[-1]


def test_empty_collector_keeps_fatal_mode() -> None:
    """A fatal call raises without consuming the stream.

    A user may opt into errors while a warning collector is still empty. Fatal mode bypasses normal warning delivery.
    """
    collector = _Collector()
    wrapped = deprecated(stream=collector, as_exception=True, **_DEPRS_CASE_STD_ARGS)(double_value)
    with pytest.raises(DeprecatedError, match="double_value"):
        wrapped(4)
    assert collector == []


def test_empty_collector_keeps_collision_notice() -> None:
    """Report a collision even after the deprecation budget is exhausted.

    Applications may clear the collector between calls. A collision still needs its separate user warning when the
    per-argument notice has already been sent.
    """
    collector = _Collector()
    wrapped = deprecated(
        target=TargetMode.ARGS_REMAP, args_mapping={"factor": "scale"}, stream=collector, **_DEPRS_CASE_STD_ARGS
    )(compute_power)
    assert wrapped(2, factor=3) == 8
    collector.clear()
    with pytest.warns(UserWarning, match="`factor` is ignored"):
        assert wrapped(2, factor=3, scale=4) == 16
    assert collector == []


def test_empty_collector_keeps_misconfiguration_notice() -> None:
    """Deliver the one-time configuration notice with an empty warning stream.

    An invalid wrapper can have a spent deprecation budget before the first call. Its separate user warning is
    still due and must fire only once.
    """
    cfg = DeprecationConfig(target=TargetMode.NOTIFY, misconfigured=True, **_DEPRS_CASE_STD_ARGS)
    ctx = replace(_make_context(double_value, cfg, TargetMode.NOTIFY), stream=_Collector(), num_warns=0)
    assert not _skips_call_plan(ctx=ctx, args=(3,), kwargs={})
    with _captured_warnings() as caught:
        _build_call_plan(ctx=ctx, args=(3,), kwargs={})
        _build_call_plan(ctx=ctx, args=(3,), kwargs={})
    assert [record.category for record in caught] == [UserWarning]
    assert "invalid deprecation configuration" in str(caught[0].message)
    assert _skips_call_plan(ctx=ctx, args=(3,), kwargs={})


#: ``@deprecated`` arguments renaming the legacy ``factor`` to ``scale`` in place, shared by the duplicate cases.
_REMAP_FACTOR_ARGS: dict[str, Any] = {
    "target": TargetMode.ARGS_REMAP,
    "args_mapping": {"factor": "scale"},
    **_DEPRS_CASE_STD_ARGS,
}


def _remap_function(calls: list[str], stream: Callable[[str], None]) -> Callable[..., Any]:
    """Wrap a plain function renaming ``factor`` to ``scale`` in place; ``calls`` records each run of its body."""

    @deprecated(stream=stream, **_REMAP_FACTOR_ARGS)
    def power(base: float, factor: float = 1, scale: float = 1) -> float:
        calls.append("power")
        return base**scale

    return power


def _forward_function(calls: list[str], stream: Callable[[str], None]) -> Callable[..., Any]:
    """Wrap a stub forwarding to a replacement that takes ``scale``; ``calls`` records each run of the replacement."""

    def new_power(base: float, scale: float = 1) -> float:
        calls.append("new_power")
        return base**scale

    @deprecated(target=new_power, args_mapping={"factor": "scale"}, stream=stream, **_DEPRS_CASE_STD_ARGS)
    def power(base: float, factor: float = 1, scale: float = 1) -> float:
        return void(base, factor, scale)

    return power


def _remap_method(calls: list[str], stream: Callable[[str], None]) -> Callable[..., Any]:
    """Wrap a method renaming ``factor`` in place and return it bound, so the receiver fills the first slot."""

    class _Meter:
        @deprecated(stream=stream, **_REMAP_FACTOR_ARGS)
        def power(self, base: float, factor: float = 1, scale: float = 1) -> float:
            calls.append("power")
            return base**scale

    return _Meter().power


def _remap_coroutine(calls: list[str], stream: Callable[[str], None]) -> Callable[..., Any]:
    """Wrap a coroutine function renaming ``factor`` in place; the call plan runs when the coroutine is awaited."""

    @deprecated(stream=stream, **_REMAP_FACTOR_ARGS)
    async def power(base: float, factor: float = 1, scale: float = 1) -> float:
        calls.append("power")
        return base**scale

    return power


def _remap_generator(calls: list[str], stream: Callable[[str], None]) -> Callable[..., Any]:
    """Wrap a generator function renaming ``factor`` in place; the call plan runs on the first ``next()``."""

    @deprecated(stream=stream, **_REMAP_FACTOR_ARGS)
    def power(base: float, factor: float = 1, scale: float = 1) -> Iterator[float]:
        calls.append("power")
        yield base**scale

    return power


def _call(wrapped: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:  # noqa: ANN401
    """Call ``wrapped`` and return its result."""
    return wrapped(*args, **kwargs)


def _await(wrapped: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:  # noqa: ANN401
    """Call ``wrapped`` and run the returned coroutine to completion."""
    return asyncio.run(wrapped(*args, **kwargs))


def _first_item(wrapped: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:  # noqa: ANN401
    """Call ``wrapped`` and return the first item of the returned generator."""
    return next(wrapped(*args, **kwargs))


@pytest.mark.parametrize(
    ("build", "drive", "args", "kwargs", "duplicate"),
    [
        pytest.param(_remap_function, _call, (2,), {"base": 3, "factor": 4}, "base", id="remap-keyword"),
        pytest.param(_forward_function, _call, (2,), {"base": 3, "factor": 4}, "base", id="forward-keyword"),
        pytest.param(_remap_function, _call, (2, 3), {"factor": 4}, "factor", id="remap-old-name-positional"),
        pytest.param(_remap_method, _call, (2,), {"base": 3, "factor": 4}, "base", id="method-receiver"),
        pytest.param(_remap_coroutine, _await, (2,), {"base": 3, "factor": 4}, "base", id="async"),
        pytest.param(_remap_generator, _first_item, (2,), {"base": 3, "factor": 4}, "base", id="generator"),
    ],
)
def test_duplicate_binding_prevents_invocation(
    build: Callable[[list[str], Callable[[str], None]], Callable[..., Any]],
    drive: Callable[[Callable[..., Any], tuple[Any, ...], dict[str, Any]], Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    duplicate: str,
) -> None:
    """Reject a repeated argument before any warning, budget or body runs, then serve the next valid call.

    A caller passes a value positionally and again by keyword in an options dictionary, next to the deprecated
    ``factor`` or as ``factor`` itself. The wrapper must raise Python's own ``TypeError``, naming the function, before
    it warns, spends the single warning or runs the source or the replacement, whatever the form of the function or
    the slot the duplicate hits; the corrected call then still gets its one warning.
    """
    calls: list[str] = []
    collector = _Collector()
    wrapped = build(calls, collector)
    with pytest.raises(TypeError, match=rf"^power\(\) got multiple values for argument '{duplicate}'$"):
        drive(wrapped, args, kwargs)
    state = wrapped._state  # type: ignore[attr-defined]
    assert (calls, collector, state.warned_calls, state.warned_args) == ([], [], 0, {})
    assert drive(wrapped, (2,), {"factor": 3}) == 8
    assert (len(calls), len(collector)) == (1, 1)


def test_keyword_overflow_clash_names_source() -> None:
    """A renamed keyword landing on a name the caller also passed raises a ``TypeError`` naming the source.

    The legacy function keeps a positional-only ``x`` and takes extra options, so a caller's ``x=`` stays an option,
    while the deprecated ``a`` is renamed to the replacement's ``x``. Two values for ``x`` must raise the way
    Python does, with the called function named in the message.
    """
    wrapped = deprecated(target=keyword_overflow_target, args_mapping={"a": "x"}, stream=None, **_DEPRS_CASE_STD_ARGS)(
        keyword_overflow_source
    )
    with pytest.raises(TypeError, match=r"^keyword_overflow_source\(\) got multiple values for keyword argument 'x'$"):
        wrapped(a=1, x=99)


@pytest.mark.parametrize(
    ("extra", "expected"), [pytest.param({}, 7, id="renamed"), pytest.param({"new": 5}, 5, id="injected")]
)
def test_rename_to_positional_only_slot(extra: dict[str, int], expected: int) -> None:
    """Restore defaults before a positional-only destination and preserve same-named keyword overflow.

    An old option moves to the second positional-only slot. The first slot must revert to its default and a
    keyword named like the second slot must stay in the extra options.
    """

    def options(
        old: int = 1, new: int = 2, /, *items: int, **kwargs: int
    ) -> tuple[int, int, tuple[int, ...], dict[str, int]]:
        return old, new, items, kwargs

    wrapped = deprecated(
        target=TargetMode.ARGS_REMAP, args_mapping={"old": "new"}, args_extra=extra, stream=None, **_DEPRS_CASE_STD_ARGS
    )(options)
    assert wrapped(7, old=10, new=11) == (1, expected, (), {"old": 10, "new": 11})


def test_remapping_rejects_positional_only_keyword() -> None:
    """Reject a caller keyword masquerading as a positional-only value.

    A legacy option triggers a rewrite of a variadic function. That rewrite must not allow an unrelated
    positional-only keyword to reach the body when the function accepts no extra keywords.
    """
    calls: list[int] = []

    def options(x: int = 1, /, *items: int, old: int = 0, new: int = 0) -> None:
        calls.append(x)

    wrapped = deprecated(
        target=TargetMode.ARGS_REMAP, args_mapping={"old": "new"}, stream=None, **_DEPRS_CASE_STD_ARGS
    )(options)
    with pytest.raises(TypeError, match="positional-only arguments passed as keyword"):
        wrapped(**{"x": 99, "old": 3})
    assert calls == []


@pytest.mark.parametrize("tail", [pytest.param((), id="defaults"), pytest.param((1, 2), id="surplus")])
def test_keyword_overflow_preserves_option_order(tail: tuple[int, ...]) -> None:
    """Preserve the order of options surrounding a positional-only name.

    A function uses keyword order as the order of transformations. Renaming a flag must not move an option
    whose name also belongs to the positional prefix behind options the caller supplied later.
    """

    def options(
        a: int = 0, /, *items: int, new: int = 0, **kwargs: int
    ) -> tuple[int, tuple[int, ...], int, tuple[tuple[str, int], ...]]:
        return a, items, new, tuple(kwargs.items())

    wrapped = deprecated(
        target=TargetMode.ARGS_REMAP, args_mapping={"old": "new"}, stream=None, **_DEPRS_CASE_STD_ARGS
    )(options)
    assert wrapped(*tail, first=1, a=42, old=3, last=2) == options(*tail, first=1, a=42, new=3, last=2)


@pytest.mark.parametrize(
    "mapping",
    [
        pytest.param({"gone": None, "old": "gone"}, id="dropped-first"),
        pytest.param({"old": "gone", "gone": None}, id="renamed-first"),
    ],
)
def test_dropped_keyword_holds_no_place(mapping: dict[str, Optional[str]]) -> None:
    """Keep a renamed option at its own position when it takes over the name of a dropped one.

    A pipeline applies its options in keyword order. One option is retired and a second one is renamed to the free
    name, so the renamed option must run where the caller wrote it, not where the retired one stood.
    """

    def options(a: int = 0, /, *items: int, **kwargs: int) -> tuple[int, tuple[tuple[str, int], ...]]:
        return a, tuple(kwargs.items())

    wrapped = deprecated(target=TargetMode.ARGS_REMAP, args_mapping=mapping, stream=None, **_DEPRS_CASE_STD_ARGS)(
        options
    )
    assert wrapped(a=42, gone=10, middle=20, old=30) == options(a=42, middle=20, gone=30)


@pytest.mark.parametrize(
    ("mapping", "args", "kwargs", "expected"),
    [
        pytest.param({"keep": ""}, (1,), {"keep": 10, "a": 2, "last": 3}, (1, 0, ("keep", "a", "last")), id="order"),
        pytest.param({"a": ""}, (), {"a": 7, "last": 3}, (0, 0, ("a", "last")), id="positional-only-name"),
        pytest.param({"a": "", "old": "b"}, (), {"a": 7, "old": 5}, (0, 5, ("a",)), id="beside-rename"),
        pytest.param({"a": "b", "b": ""}, (5,), {}, (0, 5, ()), id="positional-value-under-kept-name"),
        pytest.param({"a": "", "old": "a"}, (), {"old": 5, "last": 1, "a": 7}, (5, 0, ("last", "a")), id="both-names"),
        pytest.param(
            {"old": "a", "keep": ""}, (), {"old": 5, "keep": 7, "a": 9}, (5, 0, ("keep", "a")), id="after-used-rename"
        ),
    ],
)
def test_kept_keyword_stays_where_the_caller_wrote_it(
    mapping: dict[str, Optional[str]], args: tuple[int, ...], kwargs: dict[str, int], expected: tuple[object, ...]
) -> None:
    """Leave a keyword mapped to an empty string among the extra options, at its own position.

    A library announces that an option will go without renaming it yet, so the mapping keeps its name. Its options run
    in keyword order, and one of them shares the name of a positional-only parameter, which a keyword never fills.
    """

    def options(a: int = 0, b: int = 0, /, *items: int, **kwargs: int) -> tuple[object, ...]:
        return a, b, tuple(kwargs)

    wrapped = deprecated(target=TargetMode.ARGS_REMAP, args_mapping=mapping, stream=None, **_DEPRS_CASE_STD_ARGS)(
        options
    )
    assert wrapped(*args, **kwargs) == expected


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [
        pytest.param((), {"a": 7}, id="keyword"),
        pytest.param((1,), {"a": 7}, id="position-and-keyword"),
        pytest.param((), {"first": 1, "a": 7, "last": 3}, id="between-options"),
    ],
)
def test_kept_keyword_never_fills_slot_without_var_positional(args: tuple[int, ...], kwargs: dict[str, int]) -> None:
    """Leave a kept keyword to the extra options of a function that takes no ``*args`` either.

    A library announces that the option ``a`` will go and keeps its name for now. The function also has a
    positional-only parameter called ``a``, so the wrapped call must bind exactly as the undecorated one and still warn
    once.
    """

    def options(a: int = 0, /, **kwargs: int) -> tuple[int, list[tuple[str, int]]]:
        return a, list(kwargs.items())

    wrapped = deprecated(target=TargetMode.ARGS_REMAP, args_mapping={"a": ""}, **_DEPRS_CASE_STD_ARGS)(options)
    with _captured_warnings() as caught:
        assert wrapped(*args, **kwargs) == options(*args, **kwargs)
    assert [item.category for item in caught] == [FutureWarning]


def _remap(mapping: dict[str, Optional[str]], *, skip_if: bool = False) -> Callable[..., Any]:
    """Build a silent same-function remap, the one decorator the stacked cases below repeat."""
    return deprecated(
        target=TargetMode.ARGS_REMAP, args_mapping=mapping, stream=None, skip_if=skip_if, **_DEPRS_CASE_STD_ARGS
    )


class TestStackedRemapKeepsPositions:
    """A remap over another remap hands positional arguments on unchanged, so no restored default looks supplied."""

    @staticmethod
    def _options(x: int = 0, *items: int, old: int = 0, new: int = 0) -> tuple[int, tuple[int, ...], int, int]:
        return x, items, old, new

    @pytest.mark.parametrize("opaque", [pytest.param(False, id="adjacent"), pytest.param(True, id="foreign-decorator")])
    @pytest.mark.parametrize(
        ("args", "expected"),
        [pytest.param((5,), (5, (), 0, 0), id="alone"), pytest.param((5, 8), (5, (8,), 0, 0), id="tail")],
    )
    def test_positional_value_stays(self, opaque: bool, args: tuple[int, ...], expected: tuple[object, ...]) -> None:
        """Call a function whose options were renamed in two releases, passing the first one by position.

        The inner release renamed ``old`` to ``x`` and the outer one ``x`` to ``new``. A caller still passes ``x`` by
        position and ``old`` by name. A decorator of the application may sit between the two releases.
        """
        source: Any = _remap({"old": "x"})(self._options)
        if opaque:
            inner = source

            @wraps(inner, updated=())
            def source(*values: Any, **named: Any) -> Any:  # noqa: ANN401
                return inner(*values, **named)

        assert _remap({"x": "new"})(source)(*args, old=7) == expected

    def test_skipped_inner_remap_changes_nothing(self) -> None:
        """Keep a positional value over an inner deprecation that is switched off.

        The flag stops the inner rename, so ``old`` stays ``old``. The two decorators are still a stack, in which an
        outer rename moves only keywords, so the value passed by position keeps its place as well.
        """
        source = _remap({"old": "x"}, skip_if=True)(self._options)
        assert _remap({"x": None})(source)(5, 9, old=7) == (5, (9,), 7, 0)

    def test_three_releases_never_lose_a_value(self) -> None:
        """Refuse a keyword rename onto a positional-only slot instead of dropping another value.

        Three releases renamed one option after the other. Filling the slot would need the default of the slot before
        it, which the inner releases would read as a supplied value, so Python's own error must surface.
        """

        def resize(
            size: int = 100, width: int = 2, /, *items: int, legacy: int = 0, old: int = 0, mid: int = 0
        ) -> tuple[int, int]:
            return size, width

        wrapped = _remap({"legacy": "width"})(_remap({"old": "mid"})(_remap({"mid": "size"})(resize)))
        with pytest.raises(TypeError, match="positional-only"):
            wrapped(legacy=9, old=7)
        assert wrapped(3, 4, old=7) == (3, 4)


def _pick_plain(p: int = 0, q: int = 0, z: int = 0) -> int:
    """Return ``z``, the option that ``p`` and ``q`` were merged into."""
    return z


def _pick_open(x: int = 0, /, p: int = 0, q: int = 0, z: int = 0, **options: int) -> int:
    """Return ``z`` of a function that keeps a keyword named ``x`` among its extra options."""
    return z


@pytest.mark.parametrize(
    ("source", "args", "kwargs"),
    [
        pytest.param(_pick_plain, (), {"q": 3, "p": 2}, id="keywords"),
        pytest.param(_pick_plain, (2,), {"q": 3}, id="position"),
        pytest.param(_pick_open, (), {"q": 3, "p": 2, "x": 9}, id="beside-split-off-keyword"),
    ],
)
def test_ignored_alias_does_not_change_stacked_choice(
    source: Callable[..., int], args: tuple[int, ...], kwargs: dict[str, int]
) -> None:
    """Serve the same value as without an old keyword that is ignored anyway.

    One release merged ``p`` and ``q`` into ``z``, and a later one renamed ``old`` to ``p``. A caller passes ``old``
    beside the current ``p``. The wrapper ignores ``old``, so the function must settle on the value it picks when the
    caller leaves ``old`` out.
    """
    inner = _remap({"p": "z", "q": "z"})(source)
    assert _remap({"old": "p"})(inner)(*args, old=1, **kwargs) == inner(*args, **kwargs) == 2


class _AsyncPartial(partial):
    """A partial that adds an awaited step around the sync function it wraps."""

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return super().__call__(*args, **kwargs)


class _SyncPartial(partial):
    """Run the wrapped coroutine to completion for synchronous clients."""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        """Return the result to the synchronous caller."""
        return asyncio.run(super().__call__(*args, **kwargs))


def test_async_partial_subclass_is_awaited() -> None:
    """Await a replacement whose own ``__call__`` is async although the function it binds is not.

    A service subclasses ``functools.partial`` to add an awaited step to a sync helper. An async deprecated function
    must return the value, and a sync one must be refused, since it could only hand out a coroutine nobody awaits.
    """

    async def old_async(x: int) -> int:
        return x

    def old_sync(x: int) -> int:
        return x

    forward = deprecated(target=_AsyncPartial(double_value), stream=None, **_DEPRS_CASE_STD_ARGS)
    assert asyncio.run(forward(old_async)(4)) == 8
    with pytest.raises(TypeError, match="cannot be invoked from a sync wrapper"):
        forward(old_sync)

    inner = _AsyncPartial(double_value)
    # An instance attribute prevents CPython from flattening the nested partial.
    setattr(inner, "label", "worker")
    adapter = _SyncPartial(inner)
    assert deprecated(target=adapter, stream=None, **_DEPRS_CASE_STD_ARGS)(old_sync)(4) == 8


def test_passing_partial_subclass_keeps_async_target() -> None:
    """Await a coroutine function behind a partial whose own ``__call__`` only passes the call on.

    A service counts calls in a ``functools.partial`` subclass over an async replacement. The awaited deprecated
    function must return the value, not the coroutine.
    """

    class _Counting(partial):
        def __call__(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            return super().__call__(*args, **kwargs)

    async def fetch(x: int) -> int:
        return x * 2

    async def old_async(x: int) -> int:
        return x

    forward = deprecated(target=_Counting(fetch), stream=None, **_DEPRS_CASE_STD_ARGS)
    assert asyncio.run(forward(old_async)(4)) == 8


@pytest.mark.parametrize(
    ("variadic", "args", "kwargs", "expected"),
    [
        pytest.param(True, (5,), {"alias": 7}, (7, ()), id="var-positional-position-and-keyword"),
        pytest.param(False, (5,), {"alias": 7}, (5, ()), id="plain-position-and-keyword"),
        pytest.param(True, (5, 8), {"alias": 7}, (7, (8,)), id="var-positional-with-tail"),
        pytest.param(True, (), {"old": 5, "alias": 7}, (7, ()), id="var-positional-keywords"),
        pytest.param(False, (), {"old": 5, "alias": 7}, (7, ()), id="plain-keywords"),
        pytest.param(True, (5,), {"alias": 7, "new": 9}, (9, ()), id="var-positional-new-name-wins"),
        pytest.param(False, (5,), {"alias": 7, "new": 9}, (9, ()), id="plain-new-name-wins"),
    ],
)
def test_two_old_names_keep_value_per_signature(
    variadic: bool, args: tuple[int, ...], kwargs: dict[str, int], expected: tuple[object, ...]
) -> None:
    """Pick between two old names of one new name as each signature shape did in v0.16.

    Two old options were merged into one and a caller passes both. With ``*args`` the later keyword wins, also over the
    first old name passed by position. Without ``*args`` the value passed by position is kept.
    """

    def var_positional(old: int = 0, *items: int, alias: int = 0, new: int = 0) -> tuple[int, tuple[int, ...]]:
        return new, items

    def plain(old: int = 0, alias: int = 0, new: int = 0) -> tuple[int, tuple[int, ...]]:
        return new, ()

    source = var_positional if variadic else plain
    assert _remap({"old": "new", "alias": "new"})(source)(*args, **kwargs) == expected


def test_chained_rename_reaches_stacked_target() -> None:
    """Fill the middle name of two renames when the replacement is deprecated and forwards to a function that needs it.

    The first replacement collects any option, so its own signature does not show that the function behind it still
    requires ``mid``. A caller passes both old names and the call must arrive complete.
    """

    def resize(mid: int, new: int) -> tuple[int, int]:
        return mid, new

    def stage(**options: int) -> None: ...

    def legacy(**options: int) -> None: ...

    inner = deprecated(resize, stream=None, **_DEPRS_CASE_STD_ARGS)(stage)
    outer = deprecated(inner, args_mapping={"old": "mid", "mid": "new"}, stream=None, **_DEPRS_CASE_STD_ARGS)(legacy)
    assert outer(old=5, mid=7) == (7, 7)


@pytest.mark.parametrize(
    ("args", "kwargs", "expected"),
    [
        pytest.param((5, 7), {}, (7, 7, ()), id="positions"),
        pytest.param((5, 7, 9), {}, (7, 7, (9,)), id="tail"),
        pytest.param((5, 7, 9, 10), {}, (7, 7, (9, 10)), id="longer-tail"),
        pytest.param((), {"old": 5, "mid": 7}, (7, 7, ()), id="keywords"),
    ],
)
@pytest.mark.parametrize("positional_only", [pytest.param(False, id="plain"), pytest.param(True, id="positional-only")])
def test_chained_rename_fills_declared_middle_name(
    positional_only: bool, args: tuple[int, ...], kwargs: dict[str, int], expected: tuple[object, ...]
) -> None:
    """Keep the middle name of two renames filled when the replacement still declares it.

    The replacement takes ``mid`` for older callers next to ``new``, and needs a value for both. Leaving ``mid`` out
    would make the call fail, or move the values after it into the wrong parameters.
    """

    def plain(mid: int, new: int, *items: int) -> tuple[int, int, tuple[int, ...]]:
        return mid, new, items

    def strict(mid: int, new: int, /, *items: int) -> tuple[int, int, tuple[int, ...]]:
        return mid, new, items

    def resize(old: int, mid: int, *items: int) -> None: ...

    target = strict if positional_only else plain
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # the positional-only notice of the decoration is tested elsewhere
        wrapped = deprecated(target, args_mapping={"old": "mid", "mid": "new"}, stream=None, **_DEPRS_CASE_STD_ARGS)(
            resize
        )
    assert wrapped(*args, **kwargs) == expected


@pytest.mark.parametrize(
    ("args", "kwargs", "expected"),
    [
        pytest.param((), {"alias": 5}, {"new": 5}, id="omitted-default"),
        pytest.param((3,), {"alias": 5}, {"new": 5}, id="position-then-alias"),
        pytest.param((), {"z": 1, "alias": 5}, {"new": 5, "z": 1}, id="other-option"),
    ],
)
@pytest.mark.parametrize("variadic", [pytest.param(False, id="plain"), pytest.param(True, id="var-positional")])
def test_forwarded_default_never_beats_caller_alias(
    variadic: bool, args: tuple[int, ...], kwargs: dict[str, int], expected: dict[str, int]
) -> None:
    """Forward to a replacement that renames its own options without losing the value the caller passed.

    The replacement merged two old options into one and settles for the later keyword. The wrapper fills in the default
    of the option that the caller left out, which must stay ahead of everything the caller wrote.
    """

    @_remap({"old": "new", "alias": "new"})
    def configure(**options: int) -> dict[str, int]:
        return options

    def plain(old: int = 0, **options: int) -> None: ...

    def var_positional(old: int = 0, *items: int, **options: int) -> None: ...

    source = var_positional if variadic else plain
    assert deprecated(configure, stream=None, **_DEPRS_CASE_STD_ARGS)(source)(*args, **kwargs) == expected


@pytest.mark.parametrize("variadic", [pytest.param(False, id="plain"), pytest.param(True, id="var-positional")])
def test_forwarded_default_stays_ahead_of_split_off_keyword(variadic: bool) -> None:
    """Keep the caller's value when a keyword shares its name with a positional-only parameter.

    The extra ``size`` keyword travels apart from the parameter of that name, so the keywords are put back in order
    before the call. The default of the omitted option must still not replace the value passed under its other name.
    """

    @_remap({"old": "new", "alias": "new"})
    def configure(size: int = 0, /, **options: int) -> tuple[int, dict[str, int]]:
        return size, options

    def plain(size: int = 0, /, old: int = 0, **options: int) -> None: ...

    def var_positional(size: int = 0, /, old: int = 0, *items: int, **options: int) -> None: ...

    source = var_positional if variadic else plain
    wrapped = deprecated(configure, stream=None, **_DEPRS_CASE_STD_ARGS)(source)
    assert wrapped(3, alias=5, size=9) == (3, {"new": 5, "size": 9})


@pytest.mark.parametrize("variadic", [pytest.param(False, id="plain"), pytest.param(True, id="var-positional")])
def test_ignored_old_name_stays_behind_declared_option(variadic: bool) -> None:
    """Keep a declared option ahead of a renamed one in a forwarded call that has an ignored old name.

    A caller passes an option under both names, the old one first. The replacement receives the options the source
    declares first, in their declared order, with and without ``*args``.
    """

    def apply(**options: int) -> list[str]:
        return list(options)

    def plain(first: int = 0, **options: int) -> None: ...

    def var_positional(*items: int, first: int = 0, **options: int) -> None: ...

    source = var_positional if variadic else plain
    wrapped = deprecated(apply, args_mapping={"old": "new"}, stream=None, **_DEPRS_CASE_STD_ARGS)(source)
    assert wrapped(old=5, first=1, new=7) == ["first", "new"]


@pytest.mark.parametrize("variadic", [pytest.param(False, id="plain"), pytest.param(True, id="var-positional")])
@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        pytest.param({"first": 1, "new": 5, "last": 3}, ["first", "new", "last"], id="new-name-wins"),
        pytest.param({"first": 1, "alias": 5, "last": 3}, ["first", "new", "last"], id="second-old-name"),
        pytest.param({"first": 1, "last": 3}, ["first", "last", "new"], id="position-only"),
    ],
)
def test_positional_alias_keeps_keyword_order(variadic: bool, kwargs: dict[str, int], expected: list[str]) -> None:
    """Hand keywords on in the caller's order when an old option is also passed by position.

    A pipeline applies its options in the order they were written. The old option arrives by position, so it has no
    place among the keywords and must not move any of them, whether or not the function also takes ``*args``.
    """

    def plain(old: int = 0, **options: int) -> list[str]:
        return list(options)

    def var_positional(old: int = 0, *items: int, **options: int) -> list[str]:
        return list(options)

    source = var_positional if variadic else plain
    assert _remap({"old": "new", "alias": "new"})(source)(7, **kwargs) == expected


@pytest.mark.parametrize(
    ("source", "mapping", "args", "kwargs", "expected"),
    [
        pytest.param(
            lambda old, *items, new=0: (old, items, new), {"old": "new"}, (7, 9), {}, (7, (9,), 0), id="with-tail"
        ),
        pytest.param(lambda old, *items, new=0: (old, items, new), {"old": "new"}, (7,), {}, (7, (), 0), id="alone"),
        pytest.param(
            lambda old, *items, new=0: (old, items, new), {"old": "new"}, (7,), {"new": 3}, (7, (), 3), id="new-name"
        ),
        pytest.param(
            lambda old, *items, **extra: (old, items, extra), {"old": "new"}, (7, 9), {}, (7, (9,), {}), id="open"
        ),
        pytest.param(lambda old, *items: (old, items), {"old": None}, (7, 9), {}, (7, (9,)), id="dropped"),
        pytest.param(
            lambda keep, old, *items, new=0: (keep, old, items, new),
            {"old": "new"},
            (1, 7, 9),
            {},
            (1, 7, (9,), 0),
            id="after-kept-name",
        ),
        pytest.param(
            lambda a, b, *items, x=0, y=0: (a, b, items, x, y),
            {"a": "x", "b": "y"},
            (1, 2, 9),
            {},
            (1, 2, (9,), 0, 0),
            id="two-renames",
        ),
    ],
)
def test_required_renamed_slot_keeps_positional_value(
    source: Callable[..., object],
    mapping: dict[str, Optional[str]],
    args: tuple[int, ...],
    kwargs: dict[str, int],
    expected: tuple[object, ...],
) -> None:
    """Serve a caller who still passes a required old parameter by position.

    A library announces a new name for a leading parameter and leaves the old one required for now. No default could
    fill the emptied slot, so the value stays there: the extra items never slide into it, the function never sees the
    value twice, and the caller still learns about the rename.
    """
    wrapped = deprecated(target=TargetMode.ARGS_REMAP, args_mapping=mapping, **_DEPRS_CASE_STD_ARGS)(source)
    # A caller who also passes the new name gets the usual second notice about the pair.
    with _captured_warnings() as caught:
        assert wrapped(*args, **kwargs) == expected
    assert [item.category for item in caught] == [FutureWarning, *([UserWarning] if kwargs else [])]


@pytest.mark.parametrize(
    "mapping",
    [
        pytest.param({}, id="unmapped"),
        pytest.param({"cls": ""}, id="empty-keeps-name"),
    ],
)
def test_receiver_keyword_collision_preserves_warning_budget(mapping: dict[str, Optional[str]]) -> None:
    """Reject a caller's receiver keyword before warning, even when mapped to an empty string.

    A classmethod forwards from a receiver named ``klass`` to one named ``cls`` while accepting arbitrary options.
    An empty-string mapping leaves an option named ``cls`` in place, so the invalid call must not spend the single
    warning reserved for the next valid call.
    """

    class Factory:
        """Forward a deprecated factory call while preserving its class receiver."""

        @classmethod
        def make(cls, **options: object) -> tuple[type, dict[str, object]]:
            """Return the receiving class and forwarded options."""
            return cls, options

        @classmethod
        @deprecated(target=make, deprecated_in="1.0", remove_in="2.0", args_mapping=mapping, num_warns=1)
        def old(klass: type, **options: object) -> tuple[type, dict[str, object]]:  # noqa: N804
            """Provide a source receiver whose name differs from the target's."""
            return void(klass, options)

    with _captured_warnings() as caught, pytest.raises(TypeError, match="receiver"):
        Factory.old(cls=123)
    assert caught == []
    with pytest.warns(FutureWarning, match="old"):
        assert Factory.old() == (Factory, {})
    with assert_no_warnings():
        assert Factory.old() == (Factory, {})


@pytest.mark.parametrize(
    ("mapping", "expected_options"),
    [
        pytest.param({"cls": None}, {}, id="drop-receiver-keyword"),
        pytest.param({"cls": "kind"}, {"kind": 123}, id="rename-receiver-keyword"),
    ],
)
def test_receiver_keyword_can_be_dropped_or_renamed(
    mapping: dict[str, Optional[str]], expected_options: dict[str, object]
) -> None:
    """Allow a receiver-named option when remapping moves it out of the receiver slot.

    A classmethod accepts an old option named ``cls`` through ``**options``. Dropping that option or renaming it to
    ``kind`` must preserve the actual receiving class while forwarding the remaining options.
    """

    class Factory:
        """Forward a deprecated factory call while preserving its class receiver."""

        @classmethod
        def make(cls, **options: object) -> tuple[type, dict[str, object]]:
            """Return the receiving class and forwarded options."""
            return cls, options

        @classmethod
        @deprecated(target=make, deprecated_in="1.0", remove_in="2.0", args_mapping=mapping, num_warns=1)
        def old(klass: type, **options: object) -> tuple[type, dict[str, object]]:  # noqa: N804
            """Provide a source receiver whose name differs from the target's."""
            return void(klass, options)

    with pytest.warns(FutureWarning, match="old"):
        assert Factory.old(cls=123) == (Factory, expected_options)


def test_forward_receiver_name_raises_when_target_receiver_is_taken() -> None:
    """The class is never put under a target receiver name the forwarded keywords already hold.

    A deprecated classmethod names its receiver ``klass`` and forwards to a replacement whose receiver is ``cls``.  The
    decoration guard and the call-time receiver check keep ``args_extra``, ``args_mapping`` and caller keywords off
    ``cls``, so this is a safety net: were a ``cls`` keyword to reach the forward step anyway, putting the class there
    would silently replace one of the two values, so the step raises instead.

    """

    def _make(cls: type, value: int) -> int:
        return value

    def _old(klass: type, value: int) -> int:
        return value

    cfg = DeprecationConfig(deprecated_in="1.0", remove_in="2.0", name="_old", target=_make)
    ctx = _make_context(_old, cfg, _make, raw_target=classmethod(_make))
    with pytest.raises(TypeError, match="receiver `cls` would receive both the class"):
        _forward_receiver_name(ctx, {"cls": int, "value": 1}, dict)


# ---------------------------------------------------------------------------
# Short-circuit branch — caller using the new name with no extras
# ---------------------------------------------------------------------------


def test_args_remap_migrated_caller_short_circuits() -> None:
    """When the caller passes only the new arg name and no extras are configured the plan short-circuits.

    The short-circuit branch is the documented "migrated caller using the new arg name" fast path:
    no warning fires, no remap runs, no target lookup happens.  The wrapper then invokes the source
    directly with ``resolved_kwargs``.

    """
    cfg = DeprecationConfig(
        deprecated_in="1.0", remove_in="2.0", name="src", target=TargetMode.ARGS_REMAP, args_mapping={"old_x": "x"}
    )
    ctx = _make_context(identity_value, cfg, TargetMode.ARGS_REMAP)
    ctx = replace(ctx, stream=deprecation_warning)
    with _captured_warnings() as caught:
        plan = _build_call_plan(ctx, (), {"x": 7})  # caller already migrated — uses new name
    assert caught == []

    assert plan.short_circuit is True
    assert plan.target_func is None
    assert plan.resolved_kwargs == {"x": 7}


# ---------------------------------------------------------------------------
# Misconfigured wrappers — ``warned_misconfigured`` is sticky after first emit
# ---------------------------------------------------------------------------


def test_misconfigured_warning_fires_exactly_once() -> None:
    """A misconfigured wrapper emits its ``UserWarning`` only on the first call.

    The misconfiguration ``UserWarning`` is gated by ``state.warned_misconfigured`` in
    :func:`deprecate._dispatch._warn_misconfigured_once` (called from
    :func:`deprecate._dispatch._build_call_plan`).  The flag is **never** reset by
    :mod:`tests.conftest` — it implements an intentional once-per-wrapper-lifetime contract
    so noisy misconfig warnings do not flood test output.

    This test exercises ``target_false_deprecation`` from
    :mod:`tests.collections.misconfigured`, which sets ``misconfigured=True`` via the
    legacy ``target=False`` sentinel.  We bypass the FutureWarning by filtering only the
    ``UserWarning`` instances at the call site (and we explicitly reset
    ``warned_misconfigured`` here so the test is independent of import order).

    """
    # Pre-reset the sticky flag so the test is order-independent: a prior import or test
    # may have already exhausted the one-time slot.  ``conftest._reset_api_deprecated_state``
    # intentionally does not touch ``warned_misconfigured`` (see its docstring).
    target_false_deprecation._state.warned_misconfigured = False  # type: ignore[attr-defined]
    target_false_deprecation._state.warned_calls = 0  # type: ignore[attr-defined]

    with _captured_warnings() as call1:
        target_false_deprecation(x=1)

    with _captured_warnings() as call2:
        target_false_deprecation(x=2)

    misconfig_call1 = [w for w in call1 if w.category is UserWarning and "invalid deprecation config" in str(w.message)]
    misconfig_call2 = [w for w in call2 if w.category is UserWarning and "invalid deprecation config" in str(w.message)]
    assert len(misconfig_call1) == 1, "Misconfigured UserWarning must fire on the first call"
    assert misconfig_call2 == [], "Misconfigured UserWarning must NOT fire on subsequent calls (sticky flag)"


# ---------------------------------------------------------------------------
# ``args_extra`` injection — ARGS_REMAP path must merge extras into kwargs
# ---------------------------------------------------------------------------


def test_args_extra_injection_reaches_target() -> None:
    """``args_extra`` configured on an ARGS_REMAP wrapper is injected into the call kwargs.

    The fixture ``depr_target_mode_args_only_with_args_extra_injects_kwargs`` is configured
    with ``args_mapping={"old_x": "x"}`` and ``args_extra={"y": 10}``.  The source body returns
    ``add_values(x, y)``.  Calling with ``old_x=5`` (only) must:

    * remap ``old_x`` → ``x=5``,
    * inject ``y=10`` from ``args_extra``,
    * and return ``add_values(5, 10) == 15``.

    """
    with pytest.warns(FutureWarning, match="uses deprecated arguments"):
        result = depr_target_mode_args_only_with_args_extra_injects_kwargs(old_x=5)
    assert result == 15, "args_extra must inject y=10 alongside the remapped old_x→x=5"


# ---------------------------------------------------------------------------
# ``num_warns`` exhaustion — second call must not re-fire after budget spent
# ---------------------------------------------------------------------------


def test_num_warns_one_exhausts_after_first_call() -> None:
    """A wrapper with ``num_warns=1`` (default) fires its ``FutureWarning`` once.

    The conftest autouse fixture resets ``warned_calls`` per test, so we can call the same
    module-level wrapper twice inside a single test and observe exhaustion on the second call.
    ``depr_pow_args`` uses the default ``num_warns=1`` (no override in its decorator config).

    """
    with _captured_warnings() as call1:
        depr_pow_args(2.0, 3.0)

    with _captured_warnings() as call2:
        depr_pow_args(2.0, 3.0)

    future_call1 = [w for w in call1 if w.category is FutureWarning]
    future_call2 = [w for w in call2 if w.category is FutureWarning]
    assert len(future_call1) == 1, "FutureWarning must fire on the first call when num_warns=1"
    assert future_call2 == [], "FutureWarning must NOT fire on the second call after num_warns budget is exhausted"


# ---------------------------------------------------------------------------
# ``source_is_stacked=True`` — bypasses the migrated-caller short-circuit
# ---------------------------------------------------------------------------


def test_stacked_source_never_short_circuits() -> None:
    """A wrapper over an already-``@deprecated`` source never takes the migrated-caller short-circuit.

    A caller who already uses the new argument name calls an ``ARGS_REMAP``-outer + ``NOTIFY``-inner stack. The outer
    layer has no reason of its own to act, but it must still build a full plan because its source is a wrapper. The
    plan assertion is the only check of that rule; the end-to-end call confirms the inner warning and result.
    :func:`test_args_remap_migrated_caller_short_circuits` pins the inverse for a plain source.

    """
    cfg = DeprecationConfig(
        deprecated_in="1.0", remove_in="2.0", name="src", target=TargetMode.ARGS_REMAP, args_mapping={"factor": "scale"}
    )
    # ``is_stacked=True``: the source itself carries @deprecated meta.
    ctx = _make_context(compute_power, cfg, TargetMode.ARGS_REMAP, is_stacked=True)
    plan = _build_call_plan(ctx, (), {"base": 2.0, "scale": 3.0})  # caller already migrated — uses new name

    assert plan.short_circuit is False, "source_is_stacked=True must bypass the migrated-caller short-circuit"
    assert plan.target_func is None, "ARGS_REMAP never resolves a callable target_func"

    # End-to-end check: the real ARGS_REMAP-outer + NOTIFY-inner stack must still emit the
    # inner NOTIFY warning and return the correct value when the caller migrates to ``scale=``.
    fn = make_depr_compute_power_stacked()
    with pytest.warns(FutureWarning, match="compute_power"):
        result = fn(2.0, scale=3.0)
    assert result == 8.0, "Stacked wrapper must compute compute_power(2.0, scale=3.0) == 8.0"


def test_forward_defaults_recovers_after_transient_signature_error() -> None:
    """Preserve call-time recovery when the separate target signature reads disagree.

    A callable exposes a dynamic signature that is readable for call facts, fails for forward-default precomputation,
    and recovers before the first call. No signature error was stored in the facts, so the defaults merge must still
    derive its facts at call time and retain the source's shared default.
    """

    class ChangingSignatureTarget:
        __name__ = "target"

        def __init__(self) -> None:
            self.reads = 0

        @property
        def __signature__(self) -> inspect.Signature:
            self.reads += 1
            if self.reads == 2:
                raise ValueError("temporarily unreadable")
            return inspect.signature(fn_shared_default_target)

        def __call__(self, x: int, level: int = 2) -> int:
            return x * level

    target = ChangingSignatureTarget()
    wrapper = deprecated(target=target, deprecated_in="1.0", remove_in="2.0", stream=None, args_mapping={"old_x": "x"})(
        source_sharing_level_default
    )

    assert target.reads == 2
    assert wrapper(x=3) == 3
    assert target.reads == 3


def test_var_positional_source_gets_caller_args_on_short_circuit() -> None:
    """A short-circuit plan hands a ``*args`` source the caller's own positionals and keywords.

    ``_build_call_plan`` marks every short-circuit plan verbatim, so the wrapper returns before this helper runs; the
    guard keeps a hand-built short-circuit plan that is not verbatim from rewriting the call.  The caller's tuple and
    original keywords pass through, and the converted ``resolved_kwargs`` are ignored, so ``a`` is not bound twice.

    """
    cfg = DeprecationConfig(
        deprecated_in="1.0", remove_in="2.0", name="src", target=TargetMode.ARGS_REMAP, args_mapping={"old_x": "x"}
    )
    ctx = _make_context(var_positional_target, cfg, TargetMode.ARGS_REMAP)
    plan = _CallPlan(short_circuit=True, original_kwargs={}, resolved_kwargs={"a": 1})

    pos_args, kw_args = _var_positional_source_call(ctx, plan, (1, 2, 3))

    assert (pos_args, kw_args) == ([1, 2, 3], {})


# ---------------------------------------------------------------------------
# Forward-default facts — precomputed once per wrapper instead of on every forwarded call
# ---------------------------------------------------------------------------


class TestForwardDefaultsPrecompute:
    """Per-wrapper facts that decide which source defaults a forwarded call must not send to the target."""

    @pytest.mark.parametrize(
        ("target", "mapping", "stale_renamed", "partial_bound"),
        [
            pytest.param(
                fn_with_default,
                {"old_arg": "new_arg"},
                {"old_arg", "new_arg"},
                set(),
                id="rename-onto-target-default",
            ),
            pytest.param(partial_target, None, set(), {"y"}, id="partial-bound-keyword"),
            pytest.param(nested_partial_target, None, set(), {"y"}, id="nested-partial-inner-layer"),
            pytest.param(double_value, None, set(), set(), id="plain-callable-without-mapping"),
            pytest.param(
                TargetMode.ARGS_REMAP, {"old_arg": "new_arg"}, set(), set(), id="target-mode-forwards-nothing"
            ),
        ],
    )
    def test_collects_names_a_forwarded_call_must_not_resend(
        self,
        target: Union[Callable[..., Any], TargetMode],
        mapping: Optional[dict[str, Optional[str]]],
        stale_renamed: set[str],
        partial_bound: set[str],
    ) -> None:
        """The facts name the source defaults a rename makes stale and the keywords a partial target binds.

        A library maintainer renames ``old_arg`` to ``new_arg`` where the replacement already defaults
        ``new_arg``, or forwards to ``partial(new_scale, y=5)``. Both inputs are fixed once the function is
        decorated, so the dispatcher derives the names one time and every later call reuses them.
        """
        facts = _precompute_forward_defaults(target, mapping)

        assert facts == _ForwardDefaults(frozenset(stale_renamed), frozenset(partial_bound))

    def test_unreadable_target_signature_yields_no_facts(self) -> None:
        """A target whose signature cannot be read gives ``None`` so decoration still succeeds.

        A C-level callable can refuse ``inspect.signature``. Today the failure surfaces on the first forwarded call
        that carries an ``args_mapping``; computing the facts when the function is decorated must not move that
        failure to import time, so the call-time path stays responsible for it.
        """

        class _OpaqueTarget:
            @property
            def __signature__(self) -> inspect.Signature:
                raise ValueError("no signature found")

            def __call__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
                """Accept anything; only the unreadable signature matters here."""

        assert _precompute_forward_defaults(_OpaqueTarget(), {"old_arg": "new_arg"}) is None

    @mock.patch("deprecate._dispatch._derive_forward_defaults")
    def test_decorated_call_reuses_decoration_time_facts(self, derive: mock.MagicMock) -> None:
        """A forwarded call through a decorated function never re-derives the facts.

        ``depr_scale_partial_every_call`` forwards to ``partial(new_scale, y=5)`` on every call. The decorator computed
        its facts when it wrapped the function, so a hot loop of calls must not walk the target signature or the
        partial chain again; the call still drops the stale source default and lets the partial's ``y=5`` win.
        """
        with pytest.warns(FutureWarning):
            result = depr_scale_partial_every_call(3)

        assert (derive.call_count, result) == (0, 15)

    @pytest.mark.parametrize(
        ("target", "mapping", "kwargs", "expected"),
        [
            pytest.param(
                fn_with_default, {"old_arg": "new_arg"}, {}, {"x": 0, "y": 0}, id="stale-renamed-default-dropped"
            ),
            pytest.param(partial_target, None, {}, {"x": 0, "old_arg": 1}, id="partial-bound-default-dropped"),
            pytest.param(partial_target, None, {"y": 7}, {"x": 0, "old_arg": 1, "y": 7}, id="caller-value-kept"),
            pytest.param(double_value, None, {}, {"x": 0, "old_arg": 1, "y": 0}, id="no-reason-keeps-every-default"),
        ],
    )
    def test_merge_gives_same_result_with_or_without_supplied_facts(
        self,
        target: Callable[..., Any],
        mapping: Optional[dict[str, Optional[str]]],
        kwargs: dict[str, Any],
        expected: dict[str, Any],
    ) -> None:
        """Passing the precomputed facts changes the speed of the merge, never its result.

        The decorator hands the facts it computed at decoration time to every call, while direct callers pass nothing
        and get them derived on the spot; both routes have to drop the same stale and partial-bound defaults.
        """
        facts = _precompute_forward_defaults(target, mapping)

        on_the_spot = _merge_source_defaults(
            _signature_facts(source_with_forward_defaults).defaults, target, dict(kwargs), mapping
        )
        precomputed = _merge_source_defaults(
            _signature_facts(source_with_forward_defaults).defaults, target, dict(kwargs), mapping, facts
        )

        assert (on_the_spot, precomputed) == (expected, expected)


# ---------------------------------------------------------------------------
# Decoration-time call facts, wrapper context and cycle guard
# ---------------------------------------------------------------------------


def _guarded_reentry_error(ctx: _WrapperContext) -> str:
    """Enter the cycle guard of ``ctx`` twice in one call stack and return the message of the second entry's error."""
    handle = _enter_cycle_guard(ctx)
    with pytest.raises(RuntimeError) as err:
        _enter_cycle_guard(ctx)
    _exit_cycle_guard(handle)
    return str(err.value)


def _guard_value_after_exit(ctx: _WrapperContext) -> Optional[tuple[_CycleEntry, ...]]:
    """Enter and exit the cycle guard of ``ctx`` once, then return what the guard's context variable holds."""
    _exit_cycle_guard(_enter_cycle_guard(ctx))
    return _cycle_detection.get()


def _context_copied_inside_guard(ctx: _WrapperContext) -> contextvars.Context:
    """Enter the cycle guard of ``ctx``, copy the current context while the call is in flight, then exit."""
    handle = _enter_cycle_guard(ctx)
    copied = contextvars.copy_context()
    _exit_cycle_guard(handle)
    return copied


def _chain_with_inner_inside_outer(outer: _WrapperContext, inner: _WrapperContext) -> tuple[int, ...]:
    """Enter the cycle guard of ``outer``, then of ``inner``, and return the source ids on the chain at that point."""
    outer_handle = _enter_cycle_guard(outer)
    inner_handle = _enter_cycle_guard(inner)
    chain = tuple(entry.source_id for entry in cast(tuple[_CycleEntry, ...], _cycle_detection.get()))
    _exit_cycle_guard(inner_handle)
    _exit_cycle_guard(outer_handle)
    return chain


async def _hold_guard_across_task_switch(ctx: _WrapperContext) -> set[int]:
    """Enter the cycle guard, yield to the event loop, and return the ids this task's chain holds before exiting."""
    handle = _enter_cycle_guard(ctx)
    await asyncio.sleep(0)
    active = {entry.source_id for entry in cast(tuple[_CycleEntry, ...], _cycle_detection.get())}
    _exit_cycle_guard(handle)
    return active


async def _gather_guarded_tasks(ctx: _WrapperContext) -> list[set[int]]:
    """Run two guarded tasks for the same wrapper concurrently and return each task's active set."""
    return list(await asyncio.gather(_hold_guard_across_task_switch(ctx), _hold_guard_across_task_switch(ctx)))


_FACTS_CFG = DeprecationConfig(deprecated_in="1.0", remove_in="2.0")


class TestBuildCallFacts:
    """Signature facts a wrapper derives once at decoration time so no call inspects a signature again."""

    @pytest.mark.parametrize(
        ("source", "target", "expected"),
        [
            pytest.param(
                positional_only_target,
                TargetMode.NOTIFY,
                _CallFacts(
                    source_positional_names=("x", "y"),
                    source_positional_only=frozenset({"x"}),
                    source_positional_only_order=("x", "y"),
                    target_all_param_names=frozenset(),
                    target_positional_names=(),
                ),
                id="positional-only-source",
            ),
            pytest.param(
                identity_value,
                positional_only_target,
                _CallFacts(
                    source_positional_names=("x",),
                    target_all_param_names=frozenset({"x", "y"}),
                    target_positional_only=frozenset({"x"}),
                    target_positional_only_order=("x", "y"),
                    target_positional_names=("x", "y"),
                ),
                id="positional-only-target",
            ),
            pytest.param(
                var_positional_target,
                double_value,
                _CallFacts(
                    source_positional_names=("a",),
                    source_has_var_positional=True,
                    source_var_positional_prefix=1,
                    target_all_param_names=frozenset({"x"}),
                    target_positional_names=("x",),
                ),
                id="var-positional-source",
            ),
            pytest.param(
                double_value,
                NewCls,
                _CallFacts(
                    source_positional_names=("x",),
                    target_all_param_names=frozenset({"c", "d", "kwargs"}),
                    target_accepts_var_keyword=True,
                    target_positional_names=("c", "d"),
                ),
                id="class-target-with-var-keyword",
            ),
            pytest.param(
                double_value,
                partial_target,
                _CallFacts(
                    source_positional_names=("x",),
                    target_all_param_names=frozenset({"x", "y"}),
                    target_positional_names=("x",),
                ),
                id="partial-target-binds-keyword",
            ),
        ],
    )
    def test_derives_source_and_target_facts(
        self, source: Callable[..., Any], target: Union[Callable[..., Any], TargetMode], expected: _CallFacts
    ) -> None:
        """Every source and target signature shape maps to the facts the call path reads.

        A deprecated function may declare ``/`` or ``*args`` and forward to a class whose ``__init__`` takes
        ``**kwargs`` or to a ``functools.partial`` that turns a bound argument keyword-only.  The decorator reads
        both signatures once; a wrong fact would silently misroute positionals on every later call.
        """
        assert _build_call_facts(source, target, None) == expected

    @pytest.mark.parametrize(
        ("source", "limit"),
        [
            pytest.param(positional_only_target, 2, id="fixed-positionals"),
            pytest.param(var_positional_target, None, id="var-positional-accepts-any"),
        ],
    )
    def test_limit_follows_the_source_signature(self, source: Callable[..., Any], limit: Optional[int]) -> None:
        """A source with ``*args`` has no limit; any other source accepts as many positionals as it names.

        Both the surplus-positional check and the call-plan fast path read this one value, so a source declaring
        ``*args`` is never rejected and a fixed-arity source is rejected on exactly one argument too many.
        """
        assert _build_call_facts(source, TargetMode.NOTIFY, None).source_positional_limit == limit


class TestWrapperContext:
    """The per-wrapper context the call path reads instead of re-deriving flags on every call."""

    @pytest.mark.parametrize(
        ("target", "remap_active", "cycle_guarded"),
        [
            pytest.param(TargetMode.NOTIFY, False, False, id="notify"),
            pytest.param(TargetMode.ARGS_REMAP, True, False, id="args-remap"),
            pytest.param(double_value, True, True, id="callable-target"),
        ],
    )
    def test_derives_flags_from_target(
        self, target: Union[Callable[..., Any], TargetMode], remap_active: bool, cycle_guarded: bool
    ) -> None:
        """``remap_active`` and ``cycle_guarded`` follow from the normalised target alone.

        ``args_mapping`` and ``args_extra`` apply to a self-rename and to a forwarding target but never to a warn-only
        wrapper, and only a forwarding target can lead back into itself, so only it runs under the cycle guard.
        """
        ctx = _make_context(identity_value, _FACTS_CFG, target)

        assert (ctx.remap_active, ctx.cycle_guarded) == (remap_active, cycle_guarded)


class TestCycleGuard:
    """Target-chain cycle detection, scoped per call stack and per asyncio task."""

    def test_reentry_in_same_call_stack_raises(self) -> None:
        """A wrapper entered again while it is still running in the same call stack raises ``RuntimeError``.

        A deprecated function whose target chain leads back to itself would recurse until Python's recursion limit;
        the guard names the wrapper instead.  The scenario runs in a fresh ``contextvars.Context`` so no guard state
        can leak into other tests.
        """
        ctx = _make_context(double_value, _FACTS_CFG, double_value)

        message = contextvars.Context().run(_guarded_reentry_error, ctx)

        assert message == (
            "Circular deprecation cycle detected: `double_value` re-entered via its own target chain."
            " Point to a non-deprecated final implementation."
        )

    def test_exit_restores_outer_value(self) -> None:
        """Leaving the outermost guarded call resets the context variable to its value before the call.

        The first guarded call in a call stack installs a chain holding its own entry; once it returns, a later
        unrelated call must start from an empty state again rather than inherit a stale chain.
        """
        ctx = _make_context(double_value, _FACTS_CFG, double_value)

        assert contextvars.Context().run(_guard_value_after_exit, ctx) is None

    def test_gathered_tasks_keep_separate_sets(self) -> None:
        """Two ``asyncio.gather`` tasks running the same wrapper concurrently never see each other's active set.

        An async service awaits the same deprecated coroutine from two tasks at once.  That is concurrency, not a
        cycle: each task holds the guard across a task switch, and neither may observe the other's entry.
        """
        ctx = _make_context(double_value, _FACTS_CFG, double_value)

        assert asyncio.run(_gather_guarded_tasks(ctx)) == [{id(double_value)}, {id(double_value)}]

    def test_copied_context_releases_finished_call(self) -> None:
        """A context copied while a guarded call was in flight does not report that call once it has finished.

        A target may snapshot its context to schedule later work, for example ``loop.call_soon`` with an explicit
        context.  When that work calls the same wrapper after the first call returned, it is a new call and not a
        re-entry, so the copy must not keep the finished call's entry alive.
        """
        ctx = _make_context(double_value, _FACTS_CFG, double_value)
        copied = contextvars.Context().run(_context_copied_inside_guard, ctx)

        message = copied.run(_guarded_reentry_error, ctx)

        assert message.startswith("Circular deprecation cycle detected: `double_value` re-entered")

    def test_unrelated_wrapper_in_copied_context_is_not_a_cycle(self) -> None:
        """A copied context that still holds an in-flight call lets a different wrapper run.

        While the first call is in flight, a thread or task started from its context calls another deprecated
        function.  Only a repeat of a wrapper already in flight is a cycle; the other wrapper just joins the chain.
        """
        outer = _make_context(double_value, _FACTS_CFG, double_value)
        inner = _make_context(identity_value, _FACTS_CFG, identity_value)

        assert contextvars.Context().run(_chain_with_inner_inside_outer, outer, inner) == (
            id(double_value),
            id(identity_value),
        )


# ---------------------------------------------------------------------------
# _split_positional_only_kwargs — slot-safe positional extraction
# ---------------------------------------------------------------------------


class TestSplitPositionalOnlyKwargs:
    """Unit contract of :func:`deprecate._dispatch._split_positional_only_kwargs`.

    The helper extracts positional-only values from a resolved kwargs dict in declaration
    order.  Positional binding at the call site is by *slot*, not by name, so a value
    supplied for a later positional-only parameter must never slide into the slot of an
    earlier, absent one — that case must raise ``TypeError``.
    """

    def test_consumed_offset_skips_caller_filled_slots(self) -> None:
        """``consumed`` leading slots already filled by caller positionals are not treated as gaps.

        The proxy call path passes ``consumed=len(args)`` so a caller mixing positional args
        with a remapped kwarg (e.g. ``Alias(1, old_x=5)``) does not trip the gap guard on the
        slots its positional args already cover.
        """
        pos_args, kw_args = _split_positional_only_kwargs(("w", "x"), {"x": 5}, frozenset({"w", "x"}), consumed=1)
        assert pos_args == [5]
        assert kw_args == {}

    def test_leading_receiver_extracted_without_positional_only_flag(self) -> None:
        """A leading ``self`` receiver is extracted positionally even when not flagged positional-only."""
        instance = object()
        pos_args, kw_args = _split_positional_only_kwargs(("self", "x"), {"self": instance, "x": 5}, frozenset({"x"}))
        assert pos_args == [instance, 5]
        assert kw_args == {}


class TestWarnQuotaThreadSafety:
    """The warn quota holds under concurrency.

    ``_emit_call_warning`` (called from ``_build_call_plan``) reads the warn counter, decides whether to emit, and
    increments — a check-then-act sequence.  Without synchronisation, concurrent first calls all read
    ``warned_calls == 0``, all pass the ``num_warns`` gate, and each emit a warning.  The state lock makes the
    check-and-increment atomic so exactly ``num_warns`` emissions happen regardless of thread interleaving.
    """

    @pytest.fixture
    def _aggressive_thread_switching(self) -> Iterator[None]:
        """Force frequent GIL hand-offs so the check-then-act window is actually exercised, then restore it."""
        previous = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        yield
        sys.setswitchinterval(previous)

    @pytest.mark.usefixtures("_aggressive_thread_switching")
    def test_num_warns_one_emits_once_across_threads(self) -> None:
        """16 threads released together into a ``num_warns=1`` wrapper produce exactly one warning emission.

        A barrier releases all workers simultaneously so they contend on the quota at once; the counting stream
        sleeps briefly to widen the check-then-act window.  Before the lock this asserted 2-16 emissions; with the
        lock the count is a deterministic 1.
        """
        emissions: list[int] = []
        emit_lock = threading.Lock()

        def _counting_stream(message: str, *args: object, **kwargs: object) -> None:
            """Record every emission; the tiny sleep is a yield point that exposes the race when unsynchronised."""
            time.sleep(0.001)
            with emit_lock:
                emissions.append(1)

        @deprecated(target=double_value, deprecated_in="1.0", remove_in="2.0", num_warns=1, stream=_counting_stream)
        def racy(x: int) -> int:
            return void(x)

        n_threads = 16
        barrier = threading.Barrier(n_threads)

        def _worker(_ignored: int) -> None:
            """Block until every thread has arrived, then hit the deprecated wrapper simultaneously."""
            barrier.wait()
            racy(1)

        with concurrent.futures.ThreadPoolExecutor(max_workers=n_threads) as pool:
            list(pool.map(_worker, range(n_threads)))
        assert len(emissions) == 1


class TestUserFacingTypeErrors:
    """Calls the dispatcher cannot forward fail with a curated ``TypeError`` that names the deprecated wrapper."""

    def test_keyword_missing_from_var_positional_only_target_names_the_limitation(self) -> None:
        """A target taking only ``*args`` rejects an unmapped keyword and the message says ``*args`` cannot take it.

        The plain "arguments not accepted" text would send the author hunting for a missing parameter name; here the
        target does accept extra positionals, just never keywords, and the message must say so.

        """

        def _tgt(*args: int) -> int:
            """Target that accepts positionals only."""
            return sum(args)

        def _src(a: int) -> int:
            return a

        expected = r"`_src`, arguments not accepted by target \(target accepts \*args but these keyword"
        with pytest.raises(TypeError, match=expected):
            _prepare_target_call(
                _src,
                {"c": 1},
                target_arg_names=frozenset(),
                accepts_var_positional=True,
                accepts_var_keyword=False,
            )
