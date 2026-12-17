"""Unit tests for proxy operators, context/async protocols, and acquisition cleanup."""

import array
import asyncio
import collections.abc
import contextlib
import copy
import gc
import itertools
import math
import os
import pickle
import threading
import typing
import warnings
import weakref
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from typing import Any
from unittest.mock import patch

import pytest

from deprecate import DeprecationProxy
from deprecate.proxy import _DeprecatedProxy, deprecated_instance
from deprecate.proxy import core as proxy_core
from deprecate.proxy import dunders as proxy_dunders
from tests._helpers import captured_warnings
from tests.collections.api_current.core import ColorEnum, FlakyProtocolBox, GenericBox, TagList, plain_function_target
from tests.collections.api_current.forwarding import (
    AsyncManagedResource,
    CachedStepIterator,
    DeferredFailureAwaitable,
    ManagedResource,
    PendingSnapshotBox,
    RecordingEntryContext,
    legacy_snapshot,
    legacy_tick_stream,
)
from tests.collections.api_deprecated.core import (
    _DEPRS_CASE_STD_ARGS,
    DeprecatedDataClass,
    DeprecatedEnum,
    DeprecatedGenericBox,
    DeprecatedTagList,
    LegacyColorTable,
)
from tests.collections.api_deprecated.regressions import (
    make_flag_switched_proxy,
    make_read_only_inplace_proxy,
    make_silent_proxy_stack,
    make_skip_gated_target_proxy,
    make_switching_entry_proxy,
    make_warn_after_success_proxy,
)
from tests.collections.streams import KeywordTypeErrorStream
from tests.unittests.proxy._helpers import (
    _acquire_anext,
    _acquire_await,
    _await_once,
    _collect,
    _drive_aenter,
    _drive_anext,
    _drive_await,
    _drive_enter,
)


class TestOperatorForwarding:
    """Type-level operator, conversion, and context-manager dunders forward to the active object."""

    @pytest.mark.parametrize("skip", [True, False])
    @pytest.mark.parametrize("stacked", [True, False])
    def test_skip_selects_proxy_operand(self, skip: bool, stacked: bool) -> None:
        """Use a skipped proxy's source as the right-hand operand.

        Adding two deprecated numeric objects must use the same value as adding either to an ordinary integer.
        A silent outer proxy must preserve the inner proxy's current skip decision.
        """
        inner = deprecated_instance(10, target=20, skip_if=skip, **_DEPRS_CASE_STD_ARGS)
        operand = deprecated_instance(inner, skip_if=True, **_DEPRS_CASE_STD_ARGS) if stacked else inner
        left = deprecated_instance(1, **_DEPRS_CASE_STD_ARGS)
        with pytest.warns(FutureWarning, match="was deprecated") as caught:
            result = left + operand  # type: ignore[operator]

        assert result == (11 if skip else 21)
        assert len(caught) == 1

    @pytest.mark.parametrize(
        ("op", "expected"),
        [
            pytest.param(lambda p: p + 2, 5, id="add"),
            pytest.param(lambda p: p - 1, 2, id="sub"),
            pytest.param(lambda p: p * 3, 9, id="mul"),
            pytest.param(lambda p: p // 2, 1, id="floordiv"),
            pytest.param(lambda p: p % 2, 1, id="mod"),
            pytest.param(lambda p: p**2, 9, id="pow"),
            pytest.param(lambda p: p << 1, 6, id="lshift"),
            pytest.param(lambda p: p & 1, 1, id="and"),
            pytest.param(lambda p: 10 + p, 13, id="radd"),
            pytest.param(lambda p: 10 - p, 7, id="rsub"),
            pytest.param(lambda p: -p, -3, id="neg"),
            pytest.param(abs, 3, id="abs"),
            pytest.param(lambda p: ~p, -4, id="invert"),
        ],
    )
    def test_arithmetic_forwards_to_active(self, op: Callable[[Any], Any], expected: Any) -> None:  # noqa: ANN401
        """Arithmetic, reflected, and unary operators compute against the wrapped value.

        A project deprecating a module-level numeric constant wraps it in ``deprecated_instance``; downstream
        expressions such as ``THRESHOLD + 2`` must keep working during the migration window rather than raising
        ``TypeError`` because the operand is a proxy.
        """
        proxy = deprecated_instance(3, name="n", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert op(proxy) == expected

    @pytest.mark.parametrize(
        ("op", "expected"),
        [
            pytest.param(lambda p: p < 5, True, id="lt"),
            pytest.param(lambda p: p <= 3, True, id="le"),
            pytest.param(lambda p: p > 5, False, id="gt"),
            pytest.param(lambda p: p >= 3, True, id="ge"),
        ],
    )
    def test_ordering_forwards_to_active(self, op: Callable[[Any], Any], expected: bool) -> None:
        """Ordering comparisons delegate to the wrapped value so sorting and thresholding stay transparent.

        Code that keeps a proxied legacy value in a sorted container or gates on ``value >= limit`` must observe the
        underlying object's ordering, not a proxy-identity fallback.
        """
        proxy = deprecated_instance(3, name="n", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert op(proxy) is expected

    def test_unsupported_binary_op_raises_type_error(self) -> None:
        """An operator the wrapped object lacks raises the normal ``TypeError`` instead of being masked.

        Because the forwarding dunder returns ``NotImplemented`` when the active type has no implementation, Python's
        own operand-resolution path runs and produces the same ``TypeError`` a user would see without the proxy —
        adding a dict and an int here.
        """
        proxy: Any = deprecated_instance({"a": 1}, name="d", **_DEPRS_CASE_STD_ARGS, stream=None)
        with pytest.raises(TypeError):
            _ = proxy + 1

    def test_unsupported_binary_op_does_not_warn(self) -> None:
        """When the wrapped type has no implementation for an operator the proxy returns ``NotImplemented`` silently.

        A proxy wrapping a ``dict`` has no ``__add__``; Python first tries ``dict.__add__(proxy, 1)`` (the
        forwarding dunder returns ``NotImplemented``), then tries ``int.__radd__(1, proxy)`` (also
        ``NotImplemented``), and finally raises ``TypeError``. The warning must not fire during the
        ``NotImplemented`` phase because the operation did not succeed.
        """
        proxy: Any = deprecated_instance({"a": 1}, name="d", **_DEPRS_CASE_STD_ARGS)
        with captured_warnings() as caught, pytest.raises(TypeError):
            _ = proxy + 1
        assert not [w for w in caught if issubclass(w.category, FutureWarning)]

    def test_three_arg_pow_unwraps_modulus_proxy(self) -> None:
        """``pow(proxy_base, exp, proxy_mod)`` unwraps both proxy operands before calling ``int.__pow__``.

        ``pow(base, exp, mod)`` calls ``__pow__(base, exp, mod)`` with three arguments; when ``mod`` is itself
        a proxy its raw form must reach the underlying ``int.__pow__`` implementation.  Without unwrapping,
        ``int.__pow__`` receives a ``_DeprecatedProxy`` as the modulus and raises ``TypeError``.
        """
        proxy_base: Any = deprecated_instance(7, name="base", **_DEPRS_CASE_STD_ARGS, stream=None)
        proxy_mod: Any = deprecated_instance(3, name="mod", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert pow(proxy_base, 2, proxy_mod) == 1  # 7**2 % 3 == 49 % 3 == 1

    def test_inplace_add_on_immutable_rebinds_to_result(self) -> None:
        """``+=`` on a proxied immutable rebinds the name to the computed result (an int), not a re-wrapped proxy."""
        proxy: Any = deprecated_instance(3, name="n", **_DEPRS_CASE_STD_ARGS, stream=None)
        proxy += 2
        assert (proxy, isinstance(proxy, int)) == (5, True)

    def test_inplace_add_on_mutable_mutates_and_returns_active(self) -> None:
        """``+=`` on a proxied list extends the wrapped list in place and yields the active list result."""
        proxy: Any = deprecated_instance([1, 2], name="lst", **_DEPRS_CASE_STD_ARGS, stream=None)
        proxy += [3]
        assert proxy == [1, 2, 3]

    def test_numeric_and_path_conversions_forward(self) -> None:
        """``int()``, ``float()``, ``__index__`` (via ``bin``) forward to the wrapped number.

        Legacy numeric handles are frequently passed to APIs that coerce with ``int()``/``float()`` or use the value
        as an index; all of these must transparently reach the wrapped object.
        """
        proxy = deprecated_instance(3, name="n", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert (int(proxy), float(proxy), bin(proxy)) == (3, 3.0, "0b11")

    def test_reversed_forwards(self) -> None:
        """``reversed()`` iterates the wrapped sequence in reverse."""
        proxy = deprecated_instance([1, 2, 3], name="lst", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert list(reversed(proxy)) == [3, 2, 1]

    def test_fspath_forwards(self) -> None:
        """``os.fspath()`` returns the wrapped path string so proxies work with filesystem APIs."""
        proxy = deprecated_instance("data/legacy.txt", name="p", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert os.fspath(proxy) == "data/legacy.txt"

    def test_context_manager_protocol_forwards(self) -> None:
        """A proxied context manager forwards ``__enter__``/``__exit__`` so ``with proxy:`` drives the resource.

        Wrapping a legacy resource handle (session, file-like object) in ``deprecated_instance`` must not break
        callers that still use it in a ``with`` block; both transitions reach the underlying resource.
        """
        resource = ManagedResource()
        proxy = deprecated_instance(resource, name="res", **_DEPRS_CASE_STD_ARGS, stream=None)
        with proxy as entered:
            pass
        assert (resource.entered, resource.exited, entered is resource) == (True, True, True)

    def test_arithmetic_warns_once(self) -> None:
        """Using the proxy in an arithmetic expression emits one deprecation warning (a data-producing use)."""
        proxy: Any = deprecated_instance(3, name="n", **_DEPRS_CASE_STD_ARGS)
        with pytest.warns(FutureWarning, match=r"The `n` was deprecated since v1\.0"):
            _ = proxy + 1

    def test_ordering_comparison_is_silent(self) -> None:
        """Ordering comparisons are cheap probes and emit no warning, mirroring ``__eq__`` and ``__len__``."""
        proxy: Any = deprecated_instance(3, name="n", **_DEPRS_CASE_STD_ARGS)
        with captured_warnings() as caught:
            _ = proxy < 5
        assert not [w for w in caught if issubclass(w.category, FutureWarning)]

    def test_context_entry_warns_once_exit_silent(self) -> None:
        """Context entry warns once and exit stays silent, so a ``with`` block yields exactly one warning."""
        resource = ManagedResource()
        proxy = deprecated_instance(resource, name="res", **_DEPRS_CASE_STD_ARGS)
        with captured_warnings() as caught, proxy:
            pass
        assert len([w for w in caught if issubclass(w.category, FutureWarning)]) == 1

    def test_round_no_ndigits_forwards_and_warns(self) -> None:
        """``round(proxy)`` routes through ``__round__`` (branch 1: no ndigits) and emits FutureWarning.

        A project deprecating a legacy float constant must still be usable in ``round(LEGACY_CONST)``
        calls; and the round operation counts as data-producing use, so a warning is expected.
        """
        proxy = deprecated_instance(3.7, name="n", **_DEPRS_CASE_STD_ARGS)
        with pytest.warns(FutureWarning, match=r"The `n` was deprecated since v1\.0"):
            result = round(proxy)
        assert result == 4

    def test_round_with_ndigits_forwards_and_warns(self) -> None:
        """``round(proxy, 2)`` routes through ``__round__`` (branch 2: ndigits given) and emits FutureWarning.

        The two-argument form is the most common rounding call in numerical code; both the forwarding
        and the warning policy must hold for this signature.
        """
        proxy = deprecated_instance(3.789, name="n", **_DEPRS_CASE_STD_ARGS)
        with pytest.warns(FutureWarning, match=r"The `n` was deprecated since v1\.0"):
            result = round(proxy, 2)
        assert result == 3.79

    @pytest.mark.parametrize(
        ("func", "expected"),
        [
            pytest.param(math.trunc, 3, id="trunc"),
            pytest.param(math.floor, 3, id="floor"),
            pytest.param(math.ceil, 4, id="ceil"),
        ],
    )
    def test_math_rounding_functions_forward_and_warn(self, func: Callable[[Any], Any], expected: int) -> None:
        """``math.trunc/floor/ceil`` on a proxy forward to the wrapped value and each emit FutureWarning.

        Libraries and ORMs that coerce legacy float handles via ``math.floor`` or ``math.ceil`` must
        still receive the correct integer result; because these are numeric reads, each is a data-use
        operation that consumes the warn budget.
        """
        proxy = deprecated_instance(3.7, name="n", **_DEPRS_CASE_STD_ARGS)
        with pytest.warns(FutureWarning, match=r"The `n` was deprecated since v1\.0"):
            result = func(proxy)
        assert result == expected

    def test_next_forwards_value_and_warns(self) -> None:
        """``next(proxy)`` on a proxied iterator forwards to the active iterator and emits FutureWarning.

        Wrapping a legacy iterator handle (e.g. a generator or file pointer) in ``deprecated_instance``
        must not break code that advances it with ``next()``; the call is a data-producing read, so the
        warning fires.
        """
        proxy = deprecated_instance(iter([10, 20]), name="it", **_DEPRS_CASE_STD_ARGS)
        with pytest.warns(FutureWarning, match=r"The `it` was deprecated since v1\.0"):
            result = next(proxy)
        assert result == 10


class TestAsyncProtocolForwarding:
    """Async protocol dunders forward to the active object so ``async with`` / ``async for`` / ``await`` keep working.

    The proxy hand-forwards ``__aenter__``/``__aexit__``/``__aiter__``/``__anext__``/``__await__`` to the wrapped
    async resource. These exercise the real asyncio runtime paths, not just structural presence of the
    methods. Warning policy mirrors the sync analogues: data-driving entry/iteration/await warn once; the
    ``__aexit__`` cleanup half stays silent.
    """

    @pytest.mark.asyncio
    async def test_async_context_manager_forwards(self) -> None:
        """A proxied async context manager drives ``async with proxy:`` through to the wrapped resource.

        A migration wraps a legacy async session in ``deprecated_instance``; callers that still write
        ``async with session:`` must reach the underlying ``__aenter__``/``__aexit__`` and receive the real
        resource as the bound value.
        """
        resource = AsyncManagedResource()
        proxy = deprecated_instance(resource, name="res", **_DEPRS_CASE_STD_ARGS, stream=None)
        async with proxy as entered:
            pass
        assert (resource.entered, resource.exited, entered is resource) == (True, True, True)

    @pytest.mark.asyncio
    async def test_async_context_entry_warns_once_exit_silent(self) -> None:
        """Async context entry warns exactly once; the async exit half emits no warning."""
        resource = AsyncManagedResource()
        proxy = deprecated_instance(resource, name="res", **_DEPRS_CASE_STD_ARGS)
        with captured_warnings() as caught:
            async with proxy:
                pass
        assert len([w for w in caught if issubclass(w.category, FutureWarning)]) == 1

    @pytest.mark.asyncio
    async def test_async_iteration_forwards(self) -> None:
        """``async for`` over a proxied async iterator yields every item from the wrapped resource.

        A deprecated async stream handle wrapped in ``deprecated_instance`` must remain iterable so
        ``async for chunk in stream:`` keeps producing the underlying sequence during the migration window.
        """
        resource = AsyncManagedResource([1, 2, 3])
        proxy = deprecated_instance(resource, name="stream", **_DEPRS_CASE_STD_ARGS, stream=None)
        collected = [item async for item in proxy]
        assert collected == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_async_iteration_warns_on_aiter(self) -> None:
        """Entering async iteration emits a deprecation warning (a data-producing use, like sync ``__iter__``)."""
        resource = AsyncManagedResource([1, 2])
        proxy = deprecated_instance(resource, name="stream", **_DEPRS_CASE_STD_ARGS)
        with pytest.warns(FutureWarning, match=r"The `stream` was deprecated since v1\.0"):
            _ = [item async for item in proxy]

    @pytest.mark.asyncio
    async def test_anext_forwards_to_active(self) -> None:
        """Calling ``__anext__`` on the proxy advances the wrapped async iterator directly.

        ``async for`` binds iteration to the object returned by ``__aiter__`` (the resource itself), so the proxy's
        own ``__anext__`` is only reached by an explicit ``await proxy.__anext__()`` — this pins that forwarding path.
        """
        resource = AsyncManagedResource([10, 20])
        proxy = deprecated_instance(resource, name="stream", **_DEPRS_CASE_STD_ARGS, stream=None)
        proxy.__aiter__()
        assert await proxy.__anext__() == 10

    @pytest.mark.asyncio
    async def test_await_forwards_to_active(self) -> None:
        """``await proxy`` awaits the wrapped awaitable and returns its result.

        Wrapping an awaitable handle in ``deprecated_instance`` must keep ``result = await handle`` working, routing
        through the proxy's ``__await__`` to the resource's coroutine.
        """
        resource = AsyncManagedResource()
        proxy = deprecated_instance(resource, name="awaitable", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert await proxy == "awaited"


class TestEntryWarningCleanup:
    """Failed warning delivery must unwind resources acquired by proxy entry."""

    @pytest.mark.parametrize(
        "drive",
        [
            pytest.param(_drive_enter, id="sync"),
            pytest.param(_drive_aenter, id="async"),
        ],
    )
    @pytest.mark.parametrize("suppress", [False, True])
    @pytest.mark.parametrize("raising_stream", [False, True])
    def test_emission_failure_unwinds_acquired_context(
        self, drive: Callable[[Any], object], suppress: bool, raising_stream: bool
    ) -> None:
        """Clean up acquired contexts even if their exit hook would suppress errors.

        Applications treating warnings as errors, or using a failing logging sink,
        never reach the with body. The acquired resource must still receive the exact
        emission exception once and that exception must remain visible to the caller.
        """
        resource = RecordingEntryContext(suppress=suppress)
        stream = KeywordTypeErrorStream()
        proxy = make_warn_after_success_proxy(resource, **({"stream": stream} if raising_stream else {}))
        expected = TypeError if raising_stream else FutureWarning
        with warnings.catch_warnings():
            warnings.simplefilter("error", FutureWarning)
            with pytest.raises(expected) as raised:
                drive(proxy)
        assert resource.entries == 1
        assert len(resource.exits) == 1
        exc_type, exc, traceback = resource.exits[0]
        assert exc_type is expected
        assert exc is raised.value
        assert traceback is not None
        if raising_stream:
            assert len(stream.calls) == 1

    @pytest.mark.parametrize(
        "drive",
        [
            pytest.param(_drive_enter, id="sync"),
            pytest.param(_drive_aenter, id="async"),
        ],
    )
    def test_cleanup_uses_acquired_context_after_skip_changes(self, drive: Callable[[Any], object]) -> None:
        """Unwind the acquired target even if the failing stream changes skip state.

        A logging callback can activate a feature flag before it raises. Cleanup must
        use the context already acquired, although future proxy operations serve source.
        """
        source = RecordingEntryContext()
        target = RecordingEntryContext()
        proxy = make_switching_entry_proxy(source, target)
        with pytest.raises(RuntimeError, match="^delivery failed$") as raised:
            drive(proxy)
        assert (source.entries, source.exits, target.entries) == (0, [], 1)
        assert len(target.exits) == 1
        assert target.exits[0][1] is raised.value

    def test_warning_error_releases_real_lock(self) -> None:
        """Release a real lock when entry fails because a warning becomes an error.

        A subsequent nonblocking acquisition proves the warning path does not leave
        shared application state locked after Python declines to enter the with body.
        """
        lock = threading.Lock()
        proxy = make_warn_after_success_proxy(lock)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", FutureWarning)
                with pytest.raises(FutureWarning):
                    _drive_enter(proxy)
            assert not lock.locked()
            assert lock.acquire(blocking=False)
        finally:
            if lock.locked():
                lock.release()

    @pytest.mark.parametrize(
        "drive",
        [
            pytest.param(_drive_enter, id="sync"),
            pytest.param(_drive_aenter, id="async"),
        ],
    )
    def test_failed_underlying_entry_skips_cleanup(self, drive: Callable[[Any], object]) -> None:
        """Never clean up after a failed entry.

        A context whose own acquisition raises has nothing to unwind, so its error must
        reach the caller without a deprecation warning and without an exit call.
        """
        resource = RecordingEntryContext(fail=True)
        proxy = make_warn_after_success_proxy(resource)
        with captured_warnings() as caught, pytest.raises(RuntimeError, match="^entry failed$"):
            drive(proxy)
        assert not caught
        assert resource.exits == []
        assert resource.entries == 1

    @pytest.mark.parametrize(
        "drive",
        [
            pytest.param(_drive_enter, id="sync"),
            pytest.param(_drive_aenter, id="async"),
        ],
    )
    def test_successful_underlying_entry_cleans_up_once(self, drive: Callable[[Any], object]) -> None:
        """Clean up exactly once after successful entry.

        Normal entry must still warn once, return the acquired resource and exit
        without an error.
        """
        resource = RecordingEntryContext()
        proxy = make_warn_after_success_proxy(resource)
        with pytest.warns(FutureWarning) as caught:
            assert drive(proxy) is resource
        assert len(caught) == 1
        assert resource.exits == [(None, None, None)]
        assert resource.entries == 1


async def _check_overlapping_locks(
    worker: Callable[[int, asyncio.Event, asyncio.Event], typing.Coroutine[Any, Any, None]],
    source: asyncio.Lock,
    target: asyncio.Lock,
) -> None:
    """Start two acquisitions in sequence and finish them in the same order, surfacing worker failures."""

    async def _run(index: int, entered: asyncio.Event) -> None:
        try:
            await worker(index, entered, finish[index])
        finally:
            # Wake the parent even when acquisition failed before signalling readiness.
            entered.set()

    finish = [asyncio.Event(), asyncio.Event()]
    workers: list[asyncio.Task[None]] = []
    try:
        for index in range(2):
            entered = asyncio.Event()
            task = asyncio.create_task(_run(index=index, entered=entered))
            workers.append(task)
            await asyncio.wait_for(entered.wait(), timeout=5)
            if task.done():
                await task
        assert (source.locked(), target.locked()) == (True, True)
        finish[0].set()
        await asyncio.wait_for(workers[0], timeout=5)
        assert (source.locked(), target.locked()) == (True, False)
    finally:
        finish[0].set()
        finish[1].set()
        await asyncio.wait_for(asyncio.gather(*workers, return_exceptions=True), timeout=5)
        for task in workers:
            task.result()
    assert (source.locked(), target.locked()) == (False, False)


class TestContextExitPairing:
    """A block leaves the manager it entered, even when a callable ``skip_if`` changes its answer in between."""

    @pytest.mark.parametrize("skip", [False, True])
    def test_lock_released_after_switch(self, skip: bool) -> None:
        """Release the lock the block acquired although the body switched the flag and then failed.

        A critical section toggles a migration flag and raises. The lock it holds must be free again for the next
        caller, and the other lock, which was never acquired, must not be touched.
        """
        source, target = threading.Lock(), threading.Lock()
        flag = {"skip": skip}
        proxy = make_flag_switched_proxy(source=source, target=target, flag=flag)

        def _critical_section() -> None:
            with proxy:
                assert (source.locked(), target.locked()) == (skip, not skip)
                flag["skip"] = not skip
                raise ValueError("body")

        with pytest.raises(ValueError, match="^body$"):
            _critical_section()
        assert (source.locked(), target.locked()) == (False, False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("skip", [False, True])
    async def test_async_lock_released_after_switch(self, skip: bool) -> None:
        """Release the awaited lock although the flag changed while the coroutine held it.

        A coroutine updates the migration setting inside its own ``async with`` block. Other tasks must be able to
        acquire that same lock once the block ends.
        """
        source, target = asyncio.Lock(), asyncio.Lock()
        flag = {"skip": skip}
        proxy = make_flag_switched_proxy(source=source, target=target, flag=flag)
        async with proxy:
            assert (source.locked(), target.locked()) == (skip, not skip)
            flag["skip"] = not skip
        assert (source.locked(), target.locked()) == (False, False)

    @pytest.mark.parametrize("error", [None, pytest.param(ValueError("body"), id="suppressed")])
    def test_nested_blocks_keep_their_own_handler(self, error: typing.Optional[ValueError]) -> None:
        """Each nested block ends in the manager it entered, which alone decides about the body error.

        The outer block enters the replacement and the inner one the original, which swallows errors. The flag changes
        again before both end, so the outer manager must see a normal exit whether or not the body failed.
        """
        source, target = RecordingEntryContext(suppress=True), RecordingEntryContext()
        flag = {"skip": False}
        proxy = make_flag_switched_proxy(source=source, target=target, flag=flag)

        def _run_body() -> None:
            if error is not None:
                raise error

        with proxy:
            flag["skip"] = True
            with proxy:
                flag["skip"] = False
                _run_body()
        ((exc_type, exc, _),) = source.exits
        assert (exc_type, exc) == ((None, None) if error is None else (ValueError, error))
        assert target.exits == [(None, None, None)]

    @pytest.mark.asyncio
    async def test_overlapping_tasks_release_their_own_lock(self) -> None:
        """Two tasks hold different locks through one proxy and finish in the order they started.

        The flag flips between the two entries, so the first task ends while the proxy serves the second one's lock.
        """
        source, target = asyncio.Lock(), asyncio.Lock()
        flag = {"skip": False}
        proxy = make_flag_switched_proxy(source=source, target=target, flag=flag)

        async def _worker(index: int, entered: asyncio.Event, finish: asyncio.Event) -> None:
            flag["skip"] = bool(index)
            async with proxy:
                entered.set()
                await finish.wait()

        await _check_overlapping_locks(worker=_worker, source=source, target=target)

    @pytest.mark.parametrize("threaded", [pytest.param(False, id="same-thread"), pytest.param(True, id="other-thread")])
    def test_interleaved_generators_release_their_own_lock(self, threaded: bool) -> None:
        """Suspended generators release their own lock whoever closes them and in whatever order.

        A scheduler suspends two requests inside the block with different flag values and closes the older one first,
        possibly from a worker thread that entered nothing itself.
        """
        source, target = threading.Lock(), threading.Lock()
        flag = {"skip": False}
        proxy = make_flag_switched_proxy(source=source, target=target, flag=flag)

        def _request() -> typing.Generator[None, None, None]:
            with proxy:
                yield

        first, second = _request(), _request()
        next(first)
        flag["skip"] = True
        next(second)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(first.close).result() if threaded else first.close()
            assert (source.locked(), target.locked()) == (True, False)
            pool.submit(second.close).result() if threaded else second.close()
        assert (source.locked(), target.locked()) == (False, False)

    @pytest.mark.asyncio
    async def test_async_generator_closed_by_another_task(self) -> None:
        """A stream abandoned inside the block releases its lock when a different task finalizes it.

        The event loop closes an unfinished async generator from its own task, after the flag has changed.
        """
        source, target = asyncio.Lock(), asyncio.Lock()
        flag = {"skip": False}
        proxy = make_flag_switched_proxy(source=source, target=target, flag=flag)

        async def _stream() -> typing.AsyncGenerator[None, None]:
            async with proxy:
                yield

        stream = _stream()
        await stream.__anext__()
        flag["skip"] = True
        await asyncio.create_task(stream.aclose())  # type: ignore[arg-type]  # an ``aclose`` awaitable is a coroutine
        assert (source.locked(), target.locked()) == (False, False)

    @pytest.mark.parametrize("teardown", [pytest.param(False, id="changed"), pytest.param(True, id="removed")])
    def test_helper_driven_exit_releases_entered_lock(self, teardown: bool) -> None:
        """Enter and leave through ``contextlib.ExitStack``, whose two halves run in different functions.

        No ``with`` statement of the caller owns the entry, so it is paired by being the only one still open.
        """
        source, target = threading.Lock(), threading.Lock()
        flag = {"skip": False}
        proxy = make_flag_switched_proxy(source=source, target=target, flag=flag)
        with contextlib.ExitStack() as stack:
            stack.enter_context(proxy)
            assert target.locked()
            # Teardown can remove the setting that the entry predicate requires.
            if teardown:
                flag.clear()
            else:
                flag["skip"] = True
        assert (source.locked(), target.locked()) == (False, False)

    @pytest.mark.asyncio
    async def test_helper_driven_async_halves_follow_a_per_task_flag(self) -> None:
        """Keep a flag that is constant per task working when a helper awaits both halves.

        ``asyncio.wait_for`` runs entry and exit from its own frame. With the flag in a context variable each task
        always serves one lock, so the earlier task must release its own lock while the later one still holds another.
        """
        source, target = asyncio.Lock(), asyncio.Lock()
        skip: ContextVar[bool] = ContextVar("skip", default=False)
        proxy = make_warn_after_success_proxy(obj=source, target=target, skip_if=skip.get, stream=None)

        async def _worker(index: int, entered: asyncio.Event, finish: asyncio.Event) -> None:
            skip.set(bool(index))
            await asyncio.wait_for(proxy.__aenter__(), timeout=5)
            try:
                entered.set()
                await finish.wait()
            finally:
                await asyncio.wait_for(proxy.__aexit__(None, None, None), timeout=5)

        await _check_overlapping_locks(worker=_worker, source=source, target=target)

    def test_stacked_proxy_pairs_inner_entry(self) -> None:
        """A silent outer alias leaves the manager its inner proxy entered.

        Two aliases of one lock are stacked and only the inner one carries the flag. Nested blocks through the outer
        alias must still end in the lock each of them acquired.
        """
        source, target = threading.Lock(), threading.Lock()
        flag = {"skip": False}
        proxy = make_silent_proxy_stack(obj=make_flag_switched_proxy(source=source, target=target, flag=flag), layers=1)
        with proxy:
            flag["skip"] = True
            with proxy:
                flag["skip"] = False
                assert (source.locked(), target.locked()) == (True, True)
            assert (source.locked(), target.locked()) == (False, True)
        assert (source.locked(), target.locked()) == (False, False)

    def test_exit_without_entry_reaches_active_object(self) -> None:
        """A cleanup that is retried, or follows a failed entry, goes to the object the proxy serves now.

        A caller repeats ``__exit__`` after the block already ended. The proxy has no entry left to pair, so it
        forwards like the wrapped object would and leaves the decision to that object.
        """
        source, target = RecordingEntryContext(), RecordingEntryContext()
        flag = {"skip": False}
        proxy = make_flag_switched_proxy(source=source, target=target, flag=flag)
        with proxy:
            pass
        flag["skip"] = True
        proxy.__exit__(None, None, None)
        assert (len(source.exits), len(target.exits)) == (1, 1)

    @pytest.mark.parametrize("drive", [pytest.param(_drive_enter, id="sync"), pytest.param(_drive_aenter, id="async")])
    @pytest.mark.parametrize(
        "link", [pytest.param(lambda inner: inner, id="direct"), pytest.param(weakref.proxy, id="weak-reference")]
    )
    def test_failed_alias_entry_preserves_enclosing_context(
        self, link: Callable[[Any], Any], drive: Callable[[Any], object]
    ) -> None:
        """Roll back only the acquisition made through a failing alias.

        A warning sink restores the migration flag before raising. The replacement still protects an enclosing
        block, so only the original resource should receive the error and the replacement must remain open. The alias
        may hold the inner proxy directly or through a weak reference, which hides that it is a proxy.
        """
        source, target = RecordingEntryContext(), RecordingEntryContext()
        flag = {"skip": False}
        inner = make_flag_switched_proxy(source=source, target=target, flag=flag)

        def _fail(*args: object, **kwargs: object) -> None:
            flag["skip"] = False
            raise RuntimeError("delivery failed")

        outer = make_warn_after_success_proxy(RecordingEntryContext(), target=link(inner), stream=_fail)
        with inner:
            flag["skip"] = True
            with pytest.raises(RuntimeError, match="^delivery failed$") as raised:
                drive(outer)
            assert target.exits == []
            assert len(source.exits) == 1
            assert source.exits[0][1] is raised.value
        assert target.exits == [(None, None, None)]

    def test_failed_delivery_leaves_no_open_entry(self) -> None:
        """An entry undone by a failing warning sink is not paired with a later exit.

        The sink raises after switching the flag. The replacement was already released once, so a later manual cleanup
        must not release it again.
        """
        source, target = RecordingEntryContext(), RecordingEntryContext()
        proxy = make_switching_entry_proxy(source=source, target=target)
        with pytest.raises(RuntimeError, match="^delivery failed$"):
            proxy.__enter__()
        proxy.__exit__(None, None, None)
        assert (len(source.exits), len(target.exits)) == (1, 1)

    @pytest.mark.parametrize(
        "duplicate",
        [
            pytest.param(copy.copy, id="copy"),
            pytest.param(copy.deepcopy, id="deepcopy"),
            pytest.param(lambda proxy: pickle.loads(pickle.dumps(proxy)), id="pickle"),  # noqa: S301 - payload from test
        ],
    )
    def test_copies_carry_no_open_entry(self, duplicate: Callable[[Any], Any]) -> None:
        """A proxy copied or pickled inside a block starts without the block's entry.

        A worker receives a snapshot of a resource that is in use. The snapshot entered nothing, and taking it must
        neither fail nor disturb the block that is still open.
        """
        resource = RecordingEntryContext()
        proxy = make_warn_after_success_proxy(obj=resource, skip_if=bool, stream=None)
        with proxy:
            assert duplicate(proxy)._cfg.entered == []
        assert resource.exits == [(None, None, None)]

    def test_block_opened_during_exit_keeps_its_lock(self) -> None:
        """Release only the lock of the block that ends when another thread opens a block at that moment.

        The migration flag flips while a thread leaves its block, and a second thread enters the same proxy just before
        the first one picks the manager to leave. The second thread still works under its lock.
        """
        retired, replacement = threading.Lock(), threading.Lock()
        flag = [False]
        proxy = deprecated_instance(
            retired, target=replacement, skip_if=lambda: flag[0], stream=None, deprecated_in="1.0", remove_in="2.0"
        )

        def _hold() -> Generator[None, None, None]:
            with proxy:
                yield

        second = _hold()

        class _Entries(list[Any]):
            """Open the second block right before the list of open blocks is read."""

            def __getitem__(self, index: Any) -> Any:  # noqa: ANN401
                if not flag[0]:
                    flag[0] = True
                    next(second)
                return super().__getitem__(index)

        proxy._cfg.entered = _Entries()
        with proxy:
            assert (retired.locked(), replacement.locked()) == (False, True)
        assert (retired.locked(), replacement.locked()) == (True, False)
        second.close()
        assert (retired.locked(), replacement.locked()) == (False, False)


class TestDeniedFrameInspection:
    """A host that forbids frame inspection must never keep a resource the proxy acquired."""

    @pytest.mark.parametrize("dynamic", [pytest.param(False, id="constant"), pytest.param(True, id="callable")])
    @pytest.mark.parametrize("asynchronous", [pytest.param(False, id="with"), pytest.param(True, id="async-with")])
    @pytest.mark.parametrize("denied_inside", [pytest.param(False, id="from-start"), pytest.param(True, id="inside")])
    def test_lock_is_released(self, dynamic: bool, asynchronous: bool, denied_inside: bool) -> None:
        """Run the block and release the lock when ``sys._getframe`` is refused.

        A sandbox installs an audit hook that rejects frame inspection, either before the block or while it runs. The
        frame only helps to pair entry and exit, so the block works without it.
        """
        skip_if = (lambda: False) if dynamic else False
        locked: list[bool] = []
        denied = patch.object(proxy_dunders.sys, "_getframe", side_effect=RuntimeError("frame access disabled"))

        def _guard(lock: Any) -> Any:  # noqa: ANN401
            return deprecated_instance(lock, skip_if=skip_if, stream=None, deprecated_in="1.0", remove_in="2.0")

        async def _enter_async() -> None:
            # Python 3.9 creates an asyncio lock only inside a running loop.
            lock = asyncio.Lock()
            async with _guard(lock):
                locked.append(lock.locked())
                if denied_inside:
                    denied.start()
            locked.append(lock.locked())

        def _enter() -> None:
            lock = threading.Lock()
            with _guard(lock):
                locked.append(lock.locked())
                if denied_inside:
                    denied.start()
            locked.append(lock.locked())

        if not denied_inside:
            denied.start()
        try:
            asyncio.run(_enter_async()) if asynchronous else _enter()
        finally:
            denied.stop()
        assert locked == [True, False]

    def test_only_open_block_is_left_without_inspection(self) -> None:
        """Release the lock of a single open block even when the host stops inspection with a fatal error.

        The audit hook of a sandbox raises an error outside ``Exception``. With one block open there is nothing to tell
        apart, so leaving it must not depend on the frame.
        """

        class _Refused(BaseException):
            """An error that a handler for ``Exception`` does not catch."""

        lock = threading.Lock()
        proxy = deprecated_instance(lock, skip_if=lambda: False, stream=None, deprecated_in="1.0", remove_in="2.0")
        denied = patch.object(proxy_dunders.sys, "_getframe", side_effect=_Refused("frame access disabled"))
        try:
            with proxy:
                denied.start()
        finally:
            denied.stop()
        assert not lock.locked()

    def test_failed_warning_still_unwinds_inner_proxy(self) -> None:
        """Release the inner lock and keep the delivery error when the outer warning fails in such a host."""
        lock = threading.Lock()
        inner = deprecated_instance(lock, skip_if=lambda: False, stream=None, deprecated_in="1.0", remove_in="2.0")
        denied = patch.object(proxy_dunders.sys, "_getframe", side_effect=RuntimeError("frame access disabled"))

        def _broken_stream(message: str) -> None:
            denied.start()
            raise ValueError("stream failed")

        outer = deprecated_instance(inner, stream=_broken_stream, deprecated_in="1.0", remove_in="2.0")
        try:
            with pytest.raises(ValueError, match="stream failed"), outer:
                pass
        finally:
            denied.stop()
        assert not lock.locked()


class TestSkippedInplaceReadOnly:
    """Read-only in-place operators honor the same dynamic skip as other writes."""

    def test_skip_bypasses_guards_then_rearms_without_mutation(self) -> None:
        """Permit skipped mutation and reject the same operation once skip is off.

        A feature flag disables a fatal read-only deprecation during a transition.
        The source list may mutate while skipped, but reactivation must reject the
        in-place operation before it changes the list or emits a warning.
        """
        source = [1, 2]
        flag = {"skip": True}
        proxy = make_read_only_inplace_proxy(source, flag)
        with captured_warnings() as caught:
            result = proxy.__iadd__([3])
            flag["skip"] = False
            with pytest.raises(AttributeError, match="read-only"):
                proxy.__iadd__([4])
        assert result is source
        assert source == [1, 2, 3]
        assert not caught


class TestDeferredAsyncWarningTiming:
    """Acquiring an awaitable spends the budget before deferred execution fails."""

    def test_exhaustion_after_acquisition_spends_budget(self) -> None:
        """Warn before an async iterator reports exhaustion during awaiting.

        An async iterator obtains its coroutine successfully but has no items left.
        The acquisition warning consumes the single notice before StopAsyncIteration.
        """
        source = FlakyProtocolBox(items=())
        proxy = make_warn_after_success_proxy(source)
        with pytest.warns(FutureWarning) as caught:
            pending = proxy.__anext__()
        assert len(caught) == 1
        with pytest.raises(StopAsyncIteration):
            asyncio.run(pending)
        source.items.append(7)
        with captured_warnings() as later:
            assert _drive_anext(proxy) == 7
        assert not later

    def test_await_failure_after_acquisition_spends_budget(self) -> None:
        """Warn before driving an await iterator that subsequently raises.

        A lazy awaitable acquires its iterator normally and fails only when awaited.
        Retrying the await still fails but cannot issue another default-budget notice.
        """
        proxy = make_warn_after_success_proxy(DeferredFailureAwaitable())
        with pytest.warns(FutureWarning) as caught, pytest.raises(RuntimeError, match="^deferred await failed$"):
            _drive_await(proxy)
        assert len(caught) == 1
        with captured_warnings() as later, pytest.raises(RuntimeError, match="^deferred await failed$"):
            _drive_await(proxy)
        assert not later


class TestAsyncAcquisitionCleanup:
    """A failed warning delivery after ``__anext__``/``__await__`` must not abandon what the acquisition created."""

    @pytest.mark.parametrize(
        "acquire",
        [
            pytest.param(_acquire_anext, id="anext"),
            pytest.param(_acquire_await, id="await"),
        ],
    )
    @pytest.mark.parametrize("raising_stream", [False, True])
    def test_failed_delivery_leaves_no_unawaited_coroutine(
        self, acquire: Callable[[Any], object], raising_stream: bool
    ) -> None:
        """Closing the acquired coroutine leaves no ``coroutine ... was never awaited`` warning behind.

        ``async for`` and ``await`` over a deprecated object fail on their first step when ``FutureWarning`` is an
        error or the logging sink raises. The coroutine the wrapped ``__anext__``/``__await__`` created never runs, so
        it must be closed rather than left for the garbage collector to report as a second, misleading warning.
        """
        stream = KeywordTypeErrorStream()
        proxy = make_warn_after_success_proxy(FlakyProtocolBox(), **({"stream": stream} if raising_stream else {}))
        with captured_warnings() as caught:
            warnings.simplefilter("error", FutureWarning)
            with pytest.raises(TypeError if raising_stream else FutureWarning):
                acquire(proxy)
            gc.collect()
        assert [str(record.message) for record in caught if issubclass(record.category, RuntimeWarning)] == []

    def test_failed_delivery_keeps_async_generator_open(self) -> None:
        """A failed ``__anext__`` delivery over an async generator leaves every item for the next iteration.

        The awaitable an async generator hands out is a view of the generator itself; on CPython 3.13+ closing it
        finishes the generator, so a later ``async for`` would end silently with no items. The proxy must not close it.
        """
        source = legacy_tick_stream()
        proxy = make_warn_after_success_proxy(source)
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            warnings.simplefilter("error", FutureWarning)
            with pytest.raises(FutureWarning):
                _acquire_anext(proxy)
            gc.collect()
        assert asyncio.run(_collect(source)) == [1, 2]

    def test_failed_delivery_keeps_wrapped_coroutine_awaitable(self) -> None:
        """A failed ``await`` delivery over a wrapped coroutine object leaves that coroutine usable.

        When the deprecated object is itself a coroutine, its await iterator belongs to it; closing that iterator would
        close the wrapped coroutine, and awaiting it again would raise ``cannot reuse already awaited coroutine``.
        """
        source = legacy_snapshot()
        proxy = make_warn_after_success_proxy(source)
        with warnings.catch_warnings():
            warnings.simplefilter("error", FutureWarning)
            with pytest.raises(FutureWarning):
                _acquire_await(proxy)
        assert asyncio.run(source) == [1, 2]

    def test_failed_delivery_keeps_stored_coroutine_awaitable(self) -> None:
        """A failed ``await`` delivery leaves usable a coroutine that the awaitable stores and reuses.

        A custom awaitable creates its coroutine once and returns that coroutine's await iterator from every
        ``__await__``. The iterator has the same type as one created fresh, but closing it would close the stored
        coroutine, so the caller's retry would raise ``cannot reuse already awaited coroutine``.
        """
        box = PendingSnapshotBox()
        proxy = make_warn_after_success_proxy(box)
        with warnings.catch_warnings():
            warnings.simplefilter("error", FutureWarning)
            with pytest.raises(FutureWarning):
                _acquire_await(proxy)
        assert asyncio.run(_await_once(box)) == [1, 2]

    def test_failed_delivery_keeps_cached_step_awaitable(self) -> None:
        """A failed ``__anext__`` delivery leaves usable a coroutine that the iterator caches for its next step.

        A synchronous ``__anext__`` can return a coroutine the iterator keeps instead of creating one per step. That
        coroutine is a ``coroutine`` like a fresh one, so the proxy must see that the iterator still holds it.
        """
        source = CachedStepIterator()
        proxy = make_warn_after_success_proxy(source)
        with warnings.catch_warnings():
            warnings.simplefilter("error", FutureWarning)
            with pytest.raises(FutureWarning):
                _acquire_anext(proxy)
        assert asyncio.run(_await_once(source.__anext__())) == [1, 2]

    @pytest.mark.parametrize("silent_layers", [1, 2])
    def test_failed_delivery_through_stacked_proxy_keeps_wrapped_coroutine(self, silent_layers: int) -> None:
        """A failed ``await`` delivery on an outer proxy leaves usable the coroutine inner proxies wrap.

        The outer proxy acquires the await iterator from the next proxy down, not from the coroutine, so the owner is a
        proxy. With two inner layers that owner wraps another proxy, so the coroutine sits at the bottom of the stack;
        it is still the wrapped object and must not be closed.
        """
        source = legacy_snapshot()
        inner = make_silent_proxy_stack(source, silent_layers)
        proxy = make_warn_after_success_proxy(inner)
        with warnings.catch_warnings():
            warnings.simplefilter("error", FutureWarning)
            with pytest.raises(FutureWarning):
                _acquire_await(proxy)
        assert asyncio.run(_await_once(source)) == [1, 2]


class _RefusesAddition:
    """Instance whose ``__add__`` declines every operand by returning ``NotImplemented`` (fixture)."""

    def __add__(self, other: object) -> object:
        """Decline the operation so Python tries the reflected operand."""
        return NotImplemented


class _ReflectedAddition:
    """Operand that answers ``something + self`` through ``__radd__`` (fixture)."""

    def __radd__(self, other: object) -> str:
        """Answer the reflected addition."""
        return "reflected"


class TestFormatAndDeclinedOperators:
    """``format()`` and binary operators on a proxy defer to the wrapped object like the object itself would."""

    def test_format_applies_spec_to_wrapped_value_without_warning(self) -> None:
        """``format(proxy, spec)`` and f-string specs format the wrapped value, and formatting never warns.

        Formatting a deprecated constant into a log line is a repr-like probe, not a use of the deprecated API, so a
        warning there would be noise.

        """
        proxy = deprecated_instance(3.14159, name="legacy_pi", **_DEPRS_CASE_STD_ARGS)

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            assert format(proxy, ".2f") == "3.14"
            assert f"{proxy:>8.1f}" == "     3.1"

    def test_operator_declined_by_wrapped_object_raises_type_error(self) -> None:
        """When the wrapped object's operator returns ``NotImplemented``, Python's normal ``TypeError`` surfaces.

        The proxy must not mask an unsupported operand pair by returning a value, and it must not warn for an
        operation that did not happen.

        """
        proxy = deprecated_instance(_RefusesAddition(), name="legacy_obj", **_DEPRS_CASE_STD_ARGS)

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with pytest.raises(TypeError, match=r"unsupported operand type\(s\) for \+"):
                _ = proxy + 1  # type: ignore[operator]

    def test_declined_operator_falls_back_to_reflected_operand(self) -> None:
        """A declined ``proxy + other`` is retried as ``other.__radd__(proxy)``, exactly as for a plain object."""
        proxy = deprecated_instance(_RefusesAddition(), name="legacy_obj", **_DEPRS_CASE_STD_ARGS)

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            assert proxy + _ReflectedAddition() == "reflected"


class _MatmulOnly:
    """Value supporting only ``@``, so its proxy needs a protocol set no other test builds."""

    def __matmul__(self, other: object) -> int:
        return 1


class _IterDisabled:
    """Value that indexes but disables iteration, so ``list()`` must not fall back to ``__getitem__``."""

    __iter__ = None

    def __getitem__(self, index: int) -> int:
        if index > 2:
            raise IndexError(index)
        return index


class _ContainsDisabled:
    """Value that iterates but disables membership, so ``in`` must not fall back to iteration."""

    __contains__ = None

    def __iter__(self) -> typing.Iterator[int]:
        return iter([1, 2])


class _IterOnly:
    """Value that iterates but defines no ``__contains__``, so ``in`` falls back to iteration."""

    def __iter__(self) -> typing.Iterator[int]:
        return iter([1, 2])


class _IndexOnly:
    """Value that indexes but defines no ``__iter__``, so ``iter()`` falls back to ``__getitem__``."""

    def __getitem__(self, index: int) -> int:
        if index > 2:
            raise IndexError(index)
        return index


class _ReversedDisabled:
    """Sized, indexable value that disables ``reversed()`` with ``__reversed__ = None``, as ``Mapping`` does."""

    __reversed__ = None

    def __len__(self) -> int:
        return 3

    def __getitem__(self, index: int) -> int:
        if index > 2:
            raise IndexError(index)
        return index


class _SizedIndexed:
    """Sized, indexable value without ``__reversed__``, so ``reversed()`` uses ``__len__`` and ``__getitem__``."""

    def __len__(self) -> int:
        return 3

    def __getitem__(self, index: int) -> int:
        if index > 2:
            raise IndexError(index)
        return index


class TestProtocolSurface:
    """A proxy carries only the protocol dunders that the wrapped object (or its replacement) supports."""

    @pytest.mark.parametrize(
        ("source", "protocol", "expected"),
        [
            pytest.param({}, collections.abc.Callable, False, id="dict-not-callable"),
            pytest.param({}, collections.abc.Iterator, False, id="dict-not-iterator"),
            pytest.param({}, os.PathLike, False, id="dict-not-pathlike"),
            pytest.param({}, collections.abc.Awaitable, False, id="dict-not-awaitable"),
            pytest.param({}, collections.abc.AsyncIterable, False, id="dict-not-async-iterable"),
            pytest.param({}, collections.abc.Hashable, False, id="dict-not-hashable"),
            pytest.param({}, typing.SupportsInt, False, id="dict-not-supports-int"),
            pytest.param([1], collections.abc.Iterable, True, id="list-iterable"),
            pytest.param([1], collections.abc.Sized, True, id="list-sized"),
            pytest.param([1], collections.abc.Container, True, id="list-container"),
            pytest.param([1], collections.abc.Reversible, True, id="list-reversible"),
            pytest.param([1], collections.abc.Iterator, False, id="list-not-iterator"),
            pytest.param(iter([1]), collections.abc.Iterator, True, id="iterator"),
            pytest.param(3, typing.SupportsIndex, True, id="int-supports-index"),
            pytest.param(2.5, typing.SupportsRound, True, id="float-supports-round"),
            pytest.param("2.5", typing.SupportsRound, False, id="str-not-supports-round"),
            pytest.param(3, collections.abc.Hashable, True, id="int-hashable"),
            pytest.param(3, collections.abc.Iterable, False, id="int-not-iterable"),
            pytest.param(plain_function_target, collections.abc.Callable, True, id="function-callable"),
            pytest.param(threading.Lock(), typing.ContextManager, True, id="lock-context-manager"),
        ],
    )
    def test_structural_check_matches_wrapped_object(self, source: object, protocol: type, expected: bool) -> None:
        """``isinstance(proxy, ABC)`` for a structural ABC gives the answer the wrapped object gives.

        Consumer code dispatches on structural ABCs — ``callable(x)`` to tell a factory from a value,
        ``isinstance(x, Iterator)`` to tell a one-shot stream from a reusable collection, ``os.PathLike`` to accept
        paths. A deprecated config dict that claims all of them is routed down the wrong branch, so the proxy must
        report exactly the protocols of the object it wraps.

        """
        proxy = deprecated_instance(source, name="legacy_value", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert isinstance(proxy, protocol) is expected

    def test_calling_non_callable_proxy_fails_without_warning(self) -> None:
        """Calling a proxy over a dict raises the builtin ``TypeError`` before any deprecation warning.

        Code that probes ``callable(settings)`` and falls back to calling it must see the same answer as for the plain
        dict: not callable, and a call fails as the object itself would, without spending the warn budget.

        """
        proxy = deprecated_instance({}, name="legacy_settings", **_DEPRS_CASE_STD_ARGS)
        with captured_warnings() as caught, pytest.raises(TypeError, match="not callable"):
            proxy()
        assert (callable(proxy), caught) == (False, [])

    def test_unhashable_source_leaves_hash_slot_empty(self) -> None:
        """A proxy over an unhashable dict has ``__hash__ = None`` on its type, as the dict type does.

        ``collections.abc.Hashable`` and ``functools.lru_cache`` key on the type-level hash slot; an identity-hashable
        proxy over a dict would silently cache by object identity.

        """
        proxy = deprecated_instance({}, name="legacy_settings", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert type(proxy).__hash__ is None

    @pytest.mark.parametrize(
        ("source", "convert", "expected"),
        [
            pytest.param("5", int, 5, id="int-from-str"),
            pytest.param(b"7", int, 7, id="int-from-bytes"),
            pytest.param("2.5", float, 2.5, id="float-from-str"),
            pytest.param("1+2j", complex, 1 + 2j, id="complex-from-str"),
            pytest.param("data/legacy.txt", os.fspath, "data/legacy.txt", id="fspath-from-str"),
            pytest.param(b"data", os.fspath, b"data", id="fspath-from-bytes"),
        ],
    )
    def test_text_source_keeps_native_conversions(self, source: object, convert: Callable, expected: object) -> None:
        """Builtins that accept text natively still convert a proxy over a string or bytes value.

        ``int("5")``, ``float("2.5")`` and ``open("path")`` accept text without the type defining ``__int__``,
        ``__float__`` or ``__fspath__``. A deprecated ``PORT = "8080"`` or ``DATA_PATH = "data/x.txt"`` constant keeps
        working with ``int(PORT)`` and ``open(DATA_PATH)`` during the migration window.

        """
        proxy = deprecated_instance(source, name="legacy_text", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert convert(proxy) == expected

    @pytest.mark.parametrize(
        ("source", "convert", "expected"),
        [
            pytest.param(bytearray(b"7"), int, 7, id="int-from-bytearray"),
            pytest.param(memoryview(b"42"), int, 42, id="int-from-memoryview"),
            pytest.param(array.array("b", b"42"), int, 42, id="int-from-array"),
            pytest.param(memoryview(b"2.5"), float, 2.5, id="float-from-memoryview"),
            pytest.param(array.array("b", b"2.5"), float, 2.5, id="float-from-array"),
        ],
    )
    def test_buffer_source_keeps_native_conversions(self, source: object, convert: Callable, expected: object) -> None:
        """``int()`` and ``float()`` still parse a proxy over a bytes-like buffer, as they parse the buffer itself.

        Native numeric parsing accepts anything exposing the buffer protocol, not only ``str`` and ``bytes``:
        ``int(memoryview(b"42"))`` and ``float(array.array("b", b"2.5"))`` work although neither type defines
        ``__int__`` or ``__float__``. A deprecated wire-format constant held as a ``memoryview`` or an ``array`` must
        keep converting during the migration window.

        """
        proxy = deprecated_instance(source, name="legacy_buffer", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert convert(proxy) == expected

    @pytest.mark.parametrize(
        "source",
        [
            pytest.param(memoryview(b"data"), id="memoryview"),
            pytest.param(array.array("b", b"data"), id="array"),
        ],
    )
    def test_buffer_source_is_not_path_like(self, source: object) -> None:
        """A proxy over a bytes-like buffer is no path, as the buffer itself is none.

        ``open()`` and ``os.fspath()`` accept ``str``, ``bytes`` and ``os.PathLike`` only; a ``memoryview`` is rejected
        although it holds the same bytes. The buffer conversions must not leak into ``__fspath__``, or a deprecated
        buffer constant would be accepted as a file name where the plain buffer raises ``TypeError``.

        """
        proxy = deprecated_instance(source, name="legacy_buffer", **_DEPRS_CASE_STD_ARGS, stream=None)
        with pytest.raises(TypeError, match="expected str, bytes or os.PathLike"):
            os.fspath(proxy)

    @pytest.mark.parametrize(
        "source",
        [
            pytest.param("9", id="str"),
            pytest.param(b"9", id="bytes"),
        ],
    )
    def test_text_source_conversion_leaks_to_dunder_readers(self, source: object) -> None:
        """A proxy over a text value is accepted by consumers that read ``__float__`` or ``__int__`` directly.

        ``math.sqrt`` and ``%d`` are not text parsers, yet they accept a deprecated ``"9"`` or ``b"9"`` constant because
        the proxy keeps the text conversions. ``complex()`` of a ``bytes`` proxy works through its ``__float__``
        fallback although ``__complex__`` is kept for ``str`` only. This pins the documented over-reach so dropping
        ``__float__`` (which would break ``float(b"5")``) is a deliberate decision.

        """
        proxy = deprecated_instance(source, name="legacy_text", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert math.sqrt(proxy) == 3.0
        assert "%d" % proxy == "9"  # noqa: UP031  # percent-format reads __int__ directly
        assert complex(proxy) == 9 + 0j

    def test_read_only_value_without_inplace_hook_still_refuses(self) -> None:
        """``+=`` on a read-only proxy over an ``int`` raises instead of rebinding to the sum.

        ``int`` has ``__add__`` but no ``__iadd__``; every proxy carries the in-place forwards, so the
        ``read_only=True`` guard still sees the augmented assignment.

        """
        proxy = deprecated_instance(3, name="legacy_limit", **_DEPRS_CASE_STD_ARGS, read_only=True, stream=None)
        with pytest.raises(AttributeError, match="read-only"):
            proxy += 1  # type: ignore[operator]

    def test_read_only_value_without_arithmetic_refuses_reflected_operand(self) -> None:
        """``+=`` on a read-only proxy over a value with no arithmetic raises before the right operand's ``__radd__``.

        Without the in-place forward Python would fall through to ``other.__radd__(proxy)``, which may act on the
        deprecated object through the proxy and rebind the name, bypassing the ``read_only=True`` contract.

        """
        proxy = deprecated_instance(_MatmulOnly(), name="legacy_obj", **_DEPRS_CASE_STD_ARGS, read_only=True)
        with pytest.raises(AttributeError, match="read-only"):
            proxy += _ReflectedAddition()  # type: ignore[operator]

    @pytest.mark.parametrize(
        ("source", "use"),
        [
            pytest.param(_IterDisabled(), list, id="iter-disabled-no-getitem-fallback"),
            pytest.param(_ContainsDisabled(), lambda value: 1 in value, id="contains-disabled-no-iter-fallback"),
            pytest.param(_ReversedDisabled(), lambda value: list(reversed(value)), id="reversed-disabled-no-fallback"),
        ],
    )
    def test_disabled_protocol_keeps_fallback_off(self, source: object, use: Callable) -> None:
        """A protocol the wrapped type disables with ``None`` stays disabled on the proxy, fallbacks included.

        ``__iter__ = None`` stops Python from iterating through ``__getitem__``, ``__contains__ = None`` stops it from
        testing membership by iteration, and ``__reversed__ = None`` stops ``reversed()`` from using ``__len__`` and
        ``__getitem__`` although the type has both. The proxy must refuse the same operations, not fall back to them.

        """
        proxy = deprecated_instance(source, name="legacy_obj", **_DEPRS_CASE_STD_ARGS, stream=None)
        with pytest.raises(TypeError):
            use(proxy)

    @pytest.mark.parametrize(
        ("source", "target", "use", "expected"),
        [
            pytest.param(
                _ContainsDisabled(), _IterOnly(), lambda value: 1 in value, True, id="membership-by-iteration"
            ),
            pytest.param(_IterDisabled(), _IndexOnly(), list, [0, 1, 2], id="iteration-by-indexing"),
            pytest.param(
                _ReversedDisabled(),
                _SizedIndexed(),
                lambda value: list(reversed(value)),
                [2, 1, 0],
                id="reversal-by-length-and-indexing",
            ),
        ],
    )
    def test_replacement_fallback_survives_disabled_source(
        self, source: object, target: object, use: Callable, expected: object
    ) -> None:
        """A replacement serving ``in``, ``iter()`` or ``reversed()`` by fallback keeps it despite a disabled source.

        The deprecated source sets ``__contains__ = None`` (or ``__iter__ = None``, or ``__reversed__ = None``) while
        its replacement defines no ``__contains__`` (or no ``__iter__``, or no ``__reversed__``) and answers through
        iteration (or indexing, or ``__len__`` plus indexing). With ``skip_if`` false the proxy serves the replacement,
        so the operation must work as on the replacement instead of raising the source's ``TypeError``: the proxy keeps
        the forward rather than copying the source's ``None`` entry.

        """
        proxy = make_skip_gated_target_proxy(source, target, lambda: False)
        with captured_warnings():
            assert use(proxy) == expected

    @pytest.mark.parametrize(
        ("source", "target", "use"),
        [
            pytest.param(_ContainsDisabled(), _IterOnly(), lambda value: 1 in value, id="membership-by-iteration"),
            pytest.param(_IterDisabled(), _IndexOnly(), list, id="iteration-by-indexing"),
            pytest.param(
                _ReversedDisabled(),
                _SizedIndexed(),
                lambda value: list(reversed(value)),
                id="reversal-by-length-and-indexing",
            ),
        ],
    )
    def test_skipped_source_keeps_its_disabled_protocol(self, source: object, target: object, use: Callable) -> None:
        """While ``skip_if`` serves the source, ``in``, ``iter()`` or ``reversed()`` raises ``TypeError`` as on it.

        Same pairing as the replacement case: the source disables the protocol, the replacement answers it through a
        fallback. The forward the proxy keeps for the replacement delegates to whichever object is served, so with
        ``skip_if`` true the source's own refusal must surface instead of the replacement's answer.

        """
        proxy = make_skip_gated_target_proxy(source, target, lambda: True)
        with pytest.raises(TypeError):
            use(proxy)

    def test_enum_alias_keeps_metaclass_protocols(self) -> None:
        """A deprecated Enum class still iterates, sizes and subscripts through the protocols ``EnumMeta`` defines.

        Implicit dunder lookup on a class goes through its metaclass, so the alias must carry ``EnumMeta``'s
        ``__iter__``, ``__len__`` and ``__getitem__`` although ``type`` itself defines none of them.

        """
        with captured_warnings():
            members = [member.name for member in DeprecatedEnum]
            assert (members, len(DeprecatedEnum), DeprecatedEnum["BETA"].value) == (["ALPHA", "BETA"], 2, "beta")

    def test_plain_class_alias_is_callable_but_not_a_container(self) -> None:
        """A deprecated plain class is callable (``type.__call__``) and no longer claims ``Sized`` or ``Iterable``.

        Instantiation is the main use of a class alias, while ``type`` defines no container protocol: a framework that
        treats every ``Iterable`` argument as a collection must not iterate the alias.

        """
        claims = (
            callable(DeprecatedDataClass),
            isinstance(DeprecatedDataClass, collections.abc.Sized),
            isinstance(DeprecatedDataClass, collections.abc.Iterable),
        )
        assert claims == (True, False, False)

    def test_generic_alias_stays_subscriptable(self) -> None:
        """``Alias[int]`` on a deprecated generic class builds the parametrised generic, as on the class itself.

        A class proxy is not a ``type``, so Python never falls back to ``__class_getitem__`` for it; annotations such
        as ``list_of: OldBox[int]`` keep working only because the alias carries a subscript forward.

        """
        assert typing.get_origin(DeprecatedGenericBox[int]) is GenericBox

    @pytest.mark.parametrize(
        "use",
        [
            pytest.param(lambda: iter(DeprecatedGenericBox), id="iter-generic-class"),
            pytest.param(lambda: iter(DeprecatedTagList), id="iter-list-subclass"),
            pytest.param(lambda: TagList.__class_getitem__(0) in DeprecatedTagList, id="membership-list-subclass"),
        ],
    )
    def test_generic_alias_is_not_iterable(self, use: Callable[[], object]) -> None:
        """``iter()`` and ``in`` on a deprecated generic class raise ``TypeError``, as they do on the class itself.

        The subscript forward exists only for ``Alias[int]``; Python must not mistake it for item lookup and iterate
        ``Alias[0]``, ``Alias[1]``, ... — ``list.__class_getitem__`` accepts any index, so ``list(Alias)`` would never
        end and a missing needle would hang ``in``. The membership needle here is ``TagList[0]``, the first item such a
        fallback would produce, so a regression answers ``True`` instead of hanging the suite.

        """
        with pytest.raises(TypeError):
            use()

    @pytest.mark.parametrize(
        "use",
        [
            pytest.param(iter, id="iter-generic-source"),
            pytest.param(lambda proxy: TagList.__class_getitem__(0) in proxy, id="membership-generic-source"),
        ],
    )
    def test_generic_source_beside_indexing_replacement_is_not_iterable(self, use: Callable[[Any], object]) -> None:
        """``iter()`` and ``in`` raise ``TypeError`` while ``skip_if`` serves a generic class, whatever the replacement.

        A deprecated ``TagList`` (a ``list`` subclass, subscriptable only through ``__class_getitem__``) is redirected
        to an object that really indexes but has no ``__iter__``. The proxy carries the replacement's ``__getitem__``,
        so without an ``__iter__`` forward Python would iterate the served class as ``TagList[0]``, ``TagList[1]``, ...
        without end and a missing needle would hang ``in``. The needle here is ``TagList[0]``, the first item such a
        fallback would produce, so a regression answers ``True`` instead of hanging the suite.

        """
        proxy = make_skip_gated_target_proxy(TagList, _IndexOnly(), lambda: True)
        with pytest.raises(TypeError):
            use(proxy)

    @pytest.mark.parametrize(
        ("use", "expected"),
        [
            pytest.param(lambda proxy: list(itertools.islice(iter(proxy), 4)), [0, 1, 2], id="iteration"),
            pytest.param(lambda proxy: 2 in proxy, True, id="membership-hit"),
            pytest.param(lambda proxy: 5 in proxy, False, id="membership-miss"),
        ],
    )
    def test_indexing_replacement_beside_generic_source_stays_iterable(
        self, use: Callable[[Any], object], expected: object
    ) -> None:
        """With ``skip_if`` false the indexing replacement still iterates and answers ``in`` as on its own.

        The ``__iter__`` forward that refuses the generic source must delegate to the active object, not refuse
        outright: while the replacement is served, ``iter()`` and membership run through its ``__getitem__`` until it
        raises ``IndexError``. Iteration is capped at four items so a regression cannot loop forever.

        """
        proxy = make_skip_gated_target_proxy(TagList, _IndexOnly(), lambda: False)
        with captured_warnings():
            assert use(proxy) == expected

    def test_replacement_protocols_join_source_protocols(self) -> None:
        """A plain class redirected to an Enum serves the Enum's iteration and ``len``.

        With a ``target`` the proxy forwards protocol use to the replacement, so its protocol set is the union of the
        source's and the target's: ``list(LegacyColorTable)`` lists the replacement's members.

        """
        served = (list(LegacyColorTable), len(LegacyColorTable))  # type: ignore[call-overload, arg-type]
        assert served == (list(ColorEnum), 2)

    def test_same_protocol_set_shares_one_class(self) -> None:
        """Proxies over two different dicts share one proxy class, so the class cache stays bounded.

        A library deprecating many config dicts must not grow one class per proxy or per value: the cache is keyed by
        the set of carried protocols, which is the same for every dict.

        """
        first = deprecated_instance({}, name="first", **_DEPRS_CASE_STD_ARGS, stream=None)
        second = deprecated_instance({"a": 1}, name="second", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert type(first) is type(second)

    def test_stacked_proxy_mirrors_inner_protocols(self) -> None:
        """A proxy over a proxy carries the inner proxy's protocol set, which is the wrapped object's own.

        Re-deprecating an already deprecated config must not resurrect the protocols the inner proxy dropped.

        """
        inner = deprecated_instance({}, name="inner", **_DEPRS_CASE_STD_ARGS, stream=None)
        outer = deprecated_instance(inner, name="outer", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert (type(outer) is type(inner), callable(outer)) == (True, False)

    @pytest.mark.parametrize(
        "duplicate",
        [
            pytest.param(copy.copy, id="copy"),
            pytest.param(copy.deepcopy, id="deepcopy"),
            pytest.param(lambda proxy: pickle.loads(pickle.dumps(proxy)), id="pickle"),  # noqa: S301
        ],
    )
    def test_copies_rebuild_same_class(self, duplicate: Callable[[Any], Any]) -> None:
        """Copying or pickling a proxy rebuilds it with the same protocol class.

        A copied deprecated config must keep claiming exactly what the original claims; an unpickled one is rebuilt
        from its wrapped object, never from a reference to the generated class.

        """
        proxy = deprecated_instance({"k": 1}, name="legacy_settings", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert type(duplicate(proxy)) is type(proxy)

    @pytest.mark.parametrize(
        "make_proxy",
        [
            pytest.param(lambda: deprecated_instance({}, name="cfg", **_DEPRS_CASE_STD_ARGS, stream=None), id="dict"),
            pytest.param(lambda: DeprecatedDataClass, id="class-alias"),
            pytest.param(
                lambda: deprecated_instance(plain_function_target, name="fn", **_DEPRS_CASE_STD_ARGS, stream=None),
                id="function",
            ),
        ],
    )
    def test_every_proxy_is_a_deprecation_proxy(self, make_proxy: Callable[[], Any]) -> None:
        """``isinstance(proxy, DeprecationProxy)`` holds for every proxy, whatever protocols it carries.

        The public Protocol declares ``__call__`` and ``__getitem__``; a dict or plain-class proxy no longer has both,
        yet audit and user code use the runtime check to recognise any deprecation proxy.

        """
        proxy = make_proxy()
        assert (isinstance(proxy, DeprecationProxy), isinstance(proxy, _DeprecatedProxy)) == (True, True)

    def test_concurrent_first_construction_builds_one_class(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Threads that build the first proxy of a new protocol set at once all get the same class.

        On free-threaded builds two threads can miss the class cache together; creation runs under a lock so they
        cannot each build a class, which would break ``type(a) is type(b)`` for equal shapes. The process-wide class
        cache is swapped for an empty one so the protocol set is genuinely new whatever ran before; the race itself
        stays probabilistic under the GIL, so a pass cannot prove the lock, but a missing lock can make it fail.

        """
        monkeypatch.setattr(proxy_core, "_PROTOCOL_PROXY_TYPES", {})
        barrier = threading.Barrier(8)

        def _build(_: int) -> type:
            barrier.wait()
            return type(deprecated_instance(_MatmulOnly(), name="m", **_DEPRS_CASE_STD_ARGS, stream=None))

        with ThreadPoolExecutor(max_workers=8) as pool:
            kinds = set(pool.map(_build, range(8)))
        assert len(kinds) == 1

    @pytest.mark.parametrize(
        ("source", "target", "use", "error"),
        [
            pytest.param(iter([1]), [1, 2], next, "is not an iterator", id="next-on-list-target"),
            pytest.param(3, object(), lambda proxy: proxy + 1, "unsupported operand", id="add-on-plain-target"),
        ],
    )
    def test_protocol_of_source_only_fails_on_target_without_warning(
        self, source: object, target: object, use: Callable[[Any], Any], error: str
    ) -> None:
        """A protocol the source has but the replacement lacks raises the builtin ``TypeError`` and does not warn.

        The proxy carries the union of the source's and the target's protocols, because ``skip_if`` can switch the
        served object back to the source. While the target is served, ``next()`` on a list replacement or ``+`` on a
        plain replacement must fail exactly as on the replacement itself, without spending the warn budget.

        """
        proxy = make_skip_gated_target_proxy(source, target, lambda: False)
        with captured_warnings() as caught, pytest.raises(TypeError, match=error):
            use(proxy)
        assert caught == []
