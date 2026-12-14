"""Tests for fatal deprecations — `as_exception` and the global `AS_EXCEPTIONS` switch.

Covers the callable path (`@deprecated` / `deprecated_callable`) plus the shared resolution rules: monotonic
precedence between a wrapper's own flag and the process-wide switch, the warn-budget bypass that makes a fatal
deprecation raise on every call rather than once, and the interaction with `skip_if` and `stream=None`.

"""

import asyncio
import contextvars
import logging
import threading
from collections.abc import Awaitable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from typing import Any, Callable
from unittest.mock import patch

import pytest

import deprecate
from deprecate import (
    AS_EXCEPTIONS,
    DeprecatedError,
    TargetMode,
    as_exceptions,
    assert_no_warnings,
    deprecated,
    find_deprecation_wrappers,
)
from tests.collections import modules
from tests.collections.api_current.core import async_target, base_sum_kwargs, double_value, identity_value
from tests.collections.api_current.forwarding import (
    AsyncCallableObject,
    GeneratorCallableObject,
    SyncCallableObject,
    async_gen_target,
    gen_target,
)
from tests.collections.api_deprecated.core import wrapped_sum
from tests.collections.api_deprecated.regressions import (
    DeprecatedScopedSwitchWidget,
    FatalLegacyWidget,
    FatalLegacyWidgetViaFrontDoor,
    decorated_args_fatal,
    decorated_async_fatal,
    decorated_remap_fatal,
    decorated_sum_fatal,
    decorated_sum_fatal_no_stream,
    decorated_sum_fatal_notify,
    decorated_sum_fatal_opt_out,
    decorated_sum_fatal_skipped,
    depr_scoped_switch_log_stream,
    depr_scoped_switch_settings,
    depr_scoped_switch_warn_only,
    fatal_legacy_settings,
)
from tests.collections.modules import fatal_utils, old_stats

_VERSION_ARGS: dict[str, Any] = {"deprecated_in": "1.0", "remove_in": "2.0"}

#: A strict and an exempt `as_exceptions` scope, as handed to a test that enters and exits them by hand.
_ScopePair = tuple[AbstractContextManager[None], AbstractContextManager[None]]


def _call_outcome(wrapper: Callable[[int], int]) -> str:
    """Call a deferring wrapper once and report whether it raised `DeprecatedError` or returned."""
    try:
        wrapper(1)
    except DeprecatedError:
        return "raised"
    return "returned"


#: Seconds a helper thread waits at a barrier or for a join before the test fails instead of hanging the run.
_THREAD_TIMEOUT = 10


def _run_scoped_and_unscoped_threads(wrapper: Callable[[int], int]) -> dict[str, str]:
    """Call ``wrapper`` from a thread inside a scope and, while that scope is open, from a second thread outside.

    Every barrier wait is bounded and the threads are daemons, so a thread that dies before reaching a barrier
    breaks the test with a clear message rather than leaving its partner blocked forever.
    """
    outcomes: dict[str, str] = {}
    scope_open, unscoped_done = threading.Barrier(2), threading.Barrier(2)

    def scoped() -> None:
        with as_exceptions():
            scope_open.wait(timeout=_THREAD_TIMEOUT)
            unscoped_done.wait(timeout=_THREAD_TIMEOUT)
            outcomes["scoped"] = _call_outcome(wrapper)

    def unscoped() -> None:
        scope_open.wait(timeout=_THREAD_TIMEOUT)
        outcomes["unscoped"] = _call_outcome(wrapper)
        unscoped_done.wait(timeout=_THREAD_TIMEOUT)

    threads = [threading.Thread(target=scoped, daemon=True), threading.Thread(target=unscoped, daemon=True)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=_THREAD_TIMEOUT)
    stuck = [thread for thread in threads if thread.is_alive()]
    assert not stuck, f"helper threads still running after {_THREAD_TIMEOUT}s: {stuck}"
    return outcomes


async def _scoped_task_outcome(wrapper: Callable[[int], int]) -> str:
    """Hold a scope across two event-loop yields, then call ``wrapper`` inside it."""
    with as_exceptions():
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return _call_outcome(wrapper)


async def _unscoped_task_outcome(wrapper: Callable[[int], int]) -> str:
    """Yield once, so the call runs while a sibling task is suspended inside its scope."""
    await asyncio.sleep(0)
    return _call_outcome(wrapper)


async def _shared_scope_outcomes(wrapper: Callable[[int], int]) -> list[str]:
    """Two tasks enter one shared scope object inside different outer scopes and leave it out of order.

    Task ``exempt`` runs under ``as_exceptions(False)``, task ``strict`` under ``as_exceptions(True)``; both enter
    the same ``as_exceptions(True)`` object and hold it across an ``await``. ``exempt`` leaves the shared scope
    first, while ``strict`` is still inside it. Each task then reports its own outer setting.
    """
    shared = as_exceptions()
    exempt_entered, exempt_left = asyncio.Event(), asyncio.Event()

    async def exempt() -> str:
        with as_exceptions(False):
            with shared:
                exempt_entered.set()
                await asyncio.sleep(0)
            exempt_left.set()
            return _call_outcome(wrapper)

    async def strict() -> str:
        with as_exceptions():
            await exempt_entered.wait()
            with shared:
                await exempt_left.wait()
            return _call_outcome(wrapper)

    return list(await asyncio.gather(exempt(), strict()))


async def _created_task_outcome(wrapper: Callable[[int], int]) -> str:
    """Create a task inside a scope, leave the scope before the task first runs, and report the task's outcome."""
    with as_exceptions():
        task = asyncio.create_task(_unscoped_task_outcome(wrapper))
    return await task


async def _to_thread_outcome(wrapper: Callable[[int], int]) -> str:
    """Call ``wrapper`` through :func:`asyncio.to_thread` from inside a scope."""
    with as_exceptions():
        return await asyncio.to_thread(_call_outcome, wrapper)


async def _run_in_executor_outcome(wrapper: Callable[[int], int]) -> str:
    """Call ``wrapper`` through :meth:`asyncio.loop.run_in_executor` from inside a scope.

    The pool's only worker is started before the scope opens, so the result does not depend on whether an
    interpreter lets a freshly created thread inherit the creating context.
    """
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=1) as pool:
        await loop.run_in_executor(pool, int)
        with as_exceptions():
            return await loop.run_in_executor(pool, _call_outcome, wrapper)


def _copied_context_thread_outcome(wrapper: Callable[[int], int]) -> str:
    """Copy the context inside a scope, close the scope, then run ``wrapper`` on a pool thread via ``Context.run``."""
    with as_exceptions():
        context = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(context.run, _call_outcome, wrapper).result(timeout=_THREAD_TIMEOUT)


def _generator_holding_scope() -> Generator[None, None, None]:
    """Hold a strict scope across a ``yield``, as a generator-based resource manager would."""
    with as_exceptions():
        yield


@as_exceptions()
def _reentered_outcomes(depth: int) -> list[str]:
    """Report the outcome of a deferring call after each nested re-entry of this function returns, innermost first."""
    nested = _reentered_outcomes(depth - 1) if depth else []
    return [*nested, _call_outcome(depr_scoped_switch_log_stream)]


async def _inherited_entry_exit_outcomes(wrapper: Callable[[int], int]) -> list[str]:
    """A task created inside an exempt scope closes that scope object; report the task's and the parent's outcome."""
    scope = as_exceptions(False)

    async def closer() -> str:
        scope.__exit__(None, None, None)
        return _call_outcome(wrapper)

    with as_exceptions(), scope:
        child = await asyncio.create_task(closer())
        parent = _call_outcome(wrapper)
    return [child, parent]


class TestFatalCallable:
    """A callable deprecation configured with `as_exception=True`."""

    @pytest.mark.parametrize(
        "wrapper",
        [
            pytest.param(decorated_sum_fatal, id="raises_instead_of_warning"),
            pytest.param(decorated_sum_fatal_no_stream, id="raises_even_when_stream_silenced"),
        ],
    )
    def test_raises_instead_of_warning(self, wrapper: Callable[[int, int], int]) -> None:
        """Calling a fatal deprecated function raises `DeprecatedError` and emits no warning.

        This is the whole point of the feature: an author past the polite-warning stage wants the call to fail
        the build, and a caller who filtered warnings away must not be able to keep using the symbol quietly.

        `stream=None` silences the message but does not disable the gate: `stream=None` means "say nothing",
        while fatal mode is a lifecycle state, not an output channel. Letting the silencer switch off the raise
        would make a strict CI run depend on an unrelated cosmetic setting.
        """
        with assert_no_warnings(), pytest.raises(DeprecatedError):
            wrapper(2, 3)

    def test_message_matches_the_warning_text(self) -> None:
        """The raised message is byte-for-byte the text the warning would have carried.

        Authors write one migration message naming the replacement; a fatal deprecation must not degrade it to
        a bare "deprecated" string, or the caller loses the only pointer to the new API.
        """
        warning_form = deprecated(target=double_value, **_VERSION_ARGS)(identity_value)
        fatal_form = deprecated(target=double_value, **_VERSION_ARGS, as_exception=True)(identity_value)
        with pytest.warns(FutureWarning) as warned:
            warning_form(2)
        with pytest.raises(DeprecatedError) as fatal:
            fatal_form(2)
        assert str(fatal.value) == str(warned[0].message)

    def test_raises_on_every_call_not_just_the_first(self) -> None:
        """A fatal deprecation ignores the warn budget — call 2 and call 3 raise exactly like call 1.

        The budget gate sits ahead of the warning emitter, so a hand-rolled raising `stream` raises once with
        the default `num_warns=1` and then silently forwards forever. A caller that catches `DeprecatedError`
        in a retry loop would otherwise slip straight through the gate on its second attempt.
        """
        for _ in range(3):
            with pytest.raises(DeprecatedError):
                decorated_sum_fatal(2, 3)

    def test_target_is_never_invoked(self) -> None:
        """The replacement target does not run when the deprecation is fatal.

        A fatal deprecation is a closed door, not a warning plus a redirect: if the target still ran, a strict
        CI run would mutate state (write a file, call an API) before failing the build.
        """
        calls: list[tuple] = []

        def _spy(a: int = 0, b: int = 3) -> int:
            calls.append((a, b))
            return a + b

        fatal = deprecated(target=_spy, **_VERSION_ARGS, as_exception=True)(base_sum_kwargs)
        with pytest.raises(DeprecatedError):
            fatal(1, b=2)
        assert calls == []

    def test_notify_mode_does_not_execute_the_source_body(self) -> None:
        """A fatal `TargetMode.NOTIFY` deprecation raises instead of falling through to the body.

        NOTIFY normally warns and then runs the body, which is the mode most likely to surprise: an author
        flipping it to fatal expects the call to stop, not to warn and continue.
        """
        with pytest.raises(DeprecatedError):
            decorated_sum_fatal_notify(2, 3)

    def test_args_remap_does_not_execute_the_source_body(self) -> None:
        """A fatal `TargetMode.ARGS_REMAP` deprecation raises instead of running the remapped body.

        ARGS_REMAP is self-deprecation — source and target are the same function — so raising before the body
        is the only way to stop the call, which a caller relying on the return value must observe.
        """
        with pytest.raises(DeprecatedError):
            decorated_remap_fatal(old_x=4)

    def test_renamed_argument_reason_also_raises(self) -> None:
        """Passing a deprecated *argument* name to a fatal wrapper raises, not only a deprecated callable.

        Argument renames run through a separate emitter with its own per-argument budget; a gate covering only
        the callable reason would let every renamed-kwarg call through untouched.
        """
        with pytest.raises(DeprecatedError):
            decorated_args_fatal(old_a=1)

    def test_skip_if_suppresses_the_raise(self) -> None:
        """`skip_if=True` skips the deprecation entirely, fatal or not, and the body still returns.

        A wrapper skipped by configuration (a feature flag, a compatibility shim) is not a deprecation at that
        moment, so a strict run must not fail on it.
        """
        with assert_no_warnings():
            assert decorated_sum_fatal_skipped(2, 3) == 5

    def test_error_is_an_ordinary_exception_not_a_warning(self) -> None:
        """`DeprecatedError` is caught by `except Exception` and is not a `Warning` subclass.

        Downstream error handling already brackets calls with `except Exception`; a fatal deprecation should
        land there rather than in warning-filter machinery, and a `Warning` subclass would confuse both.
        """
        assert issubclass(DeprecatedError, RuntimeError)
        assert not issubclass(DeprecatedError, Warning)
        with pytest.raises(Exception, match="decorated_sum_fatal"):
            decorated_sum_fatal(2, 3)

    @pytest.mark.asyncio
    async def test_async_source_raises_on_await(self) -> None:
        """An `async def` source with `as_exception=True` raises when awaited.

        The async wrapper shares the call-plan engine with the sync one, so the gate should apply for free —
        but "should apply for free" is exactly the assumption that silently rots, and an unguarded async path
        would let every coroutine-shaped deprecation through a strict run.
        """
        with pytest.raises(DeprecatedError):
            await decorated_async_fatal(3)

    def test_audit_still_discovers_a_fatal_module(self) -> None:
        """`find_deprecation_wrappers` enumerates a fatally deprecated module without triggering it.

        The audit scanner is itself an attribute-walker, so a naive `getattr` walk would make the tool that
        lists deprecations blow up on the very deprecations it is meant to report. It reads `__dict__`, so the
        fatal module is discovered like any other — this locks that in.
        """
        found = {info.module for info in find_deprecation_wrappers(modules, recursive=True)}
        assert "tests.collections.modules.fatal_utils" in found

    def test_non_warnings_stream_still_raises(self) -> None:
        """A wrapper routing through `logging.warning` raises when fatal — no warnings filter can do this.

        This is one of the two capabilities `-W error::FutureWarning` cannot provide: a `logging` stream never
        reaches the warnings machinery, so without `as_exception` such a wrapper has no fail-fast path at all.
        """
        fatal = deprecated(target=TargetMode.NOTIFY, **_VERSION_ARGS, as_exception=True, stream=logging.warning)(
            base_sum_kwargs
        )
        with pytest.raises(DeprecatedError):
            fatal(1)


class TestFatalProxyAndModule:
    """Fatal deprecations on the other three entry points: class, instance, and whole-module wrappers."""

    def test_class_instantiation_raises(self) -> None:
        """Instantiating a fatally deprecated class raises instead of warning and constructing.

        A class alias kept alive only for backwards compatibility is the classic warn/raise/delete candidate:
        the author wants the constructor call to fail before any object exists.
        """
        with assert_no_warnings(), pytest.raises(DeprecatedError):
            FatalLegacyWidget(2)

    def test_front_door_class_source_instantiation_raises(self) -> None:
        """A class decorated via the ``@deprecated`` front door, not ``deprecated_class`` directly, also raises.

        The front door dispatches a class source to ``deprecated_class`` and forwards every shared argument,
        including ``as_exception``. This fixture uses ``@deprecated(...)`` on the class instead of
        ``deprecated_class(...)``, so a regression that drops ``as_exception`` from that forwarding call would
        not be caught by any test that only exercises ``deprecated_class`` directly.
        """
        with pytest.raises(DeprecatedError):
            FatalLegacyWidgetViaFrontDoor(2)

    def test_class_attribute_access_raises_every_time(self) -> None:
        """Reading an attribute off the fatal class proxy raises on each access, not only the first.

        The proxy keeps its own warn counter, separate from the callable path's, so the budget bypass has to be
        proven here too or a second access would silently succeed.
        """
        for _ in range(2):
            with pytest.raises(DeprecatedError):
                _ = FatalLegacyWidget.DEFAULT_SIZE

    def test_instance_item_access_raises(self) -> None:
        """Reading a key from a fatally deprecated instance proxy raises.

        `deprecated_instance` most often wraps a module-level config dict or constant, where the access is a
        subscript rather than a call — that path routes through the proxy's item dunders.
        """
        with assert_no_warnings(), pytest.raises(DeprecatedError):
            _ = fatal_legacy_settings["threshold"]

    def test_structural_probes_stay_silent(self) -> None:
        """`isinstance`, `repr`, and equality never raise on a fatal proxy — they never warned either.

        The proxy deliberately keeps structural probes warning-free so duck-typing, debuggers, and pickling
        stay transparent; promoting those to exceptions would break `repr()` in a debugger session.
        """
        with assert_no_warnings():
            assert repr(FatalLegacyWidget)
            assert not isinstance(object(), FatalLegacyWidget)
            assert fatal_legacy_settings == fatal_legacy_settings

    def test_module_attribute_access_raises(self) -> None:
        """Touching any public attribute of a fatally deprecated module raises.

        Whole-module deprecation is normally `num_warns=-1` (warn on every access); fatal mode turns the same
        surface into a hard stop, which is how an author retires a module before deleting the file.
        """
        with assert_no_warnings(), pytest.raises(DeprecatedError):
            _ = fatal_utils.WIDGET_LIMIT


class TestGlobalSwitch:
    """The process-wide `deprecate.AS_EXCEPTIONS` switch and its precedence against a wrapper's own flag."""

    def test_default_is_off(self) -> None:
        """Out of the box nothing is fatal — the import-time value is `False` with the env var unset.

        Fatal deprecations must be opt-in: a release that silently turned existing warnings into exceptions
        would break every downstream caller on upgrade.
        """
        assert AS_EXCEPTIONS is False
        with pytest.warns(FutureWarning):
            wrapped_sum(2, 3)

    @pytest.mark.parametrize(
        "wrapper",
        [
            pytest.param(wrapped_sum, id="promotes_unconfigured_wrapper"),
            pytest.param(decorated_sum_fatal_opt_out, id="wrapper_false_yields_to_global"),
        ],
    )
    @patch.object(deprecate, "AS_EXCEPTIONS", True)
    def test_global_on_raises(self, wrapper: Callable[[int, int], int]) -> None:
        """With the global on, a wrapper raises whether it never mentions `as_exception` or opts out of it.

        A wrapper that never mentions `as_exception` is the CI use case: a consumer flips one environment
        variable to find every deprecated call in their own code, without patching the library that declared the
        deprecations.

        An explicit `as_exception=False` still raises while the global is on — precedence is monotonic.
        Otherwise a consumer's strict run could be escaped by an upstream author's per-wrapper opt-out, which
        is exactly the deprecation they most need to find.
        """
        with pytest.raises(DeprecatedError):
            wrapper(2, 3)

    def test_wrapper_false_warns_while_the_global_is_off(self) -> None:
        """With the global off, `as_exception=False` behaves exactly like the default — it warns.

        `False` means "not fatal by default", so it must not read as a third state that changes the ordinary
        warning behaviour of a wrapper.
        """
        with pytest.warns(FutureWarning):
            assert decorated_sum_fatal_opt_out(2, 3) == 5

    def test_wrapper_true_raises_while_the_global_is_off(self) -> None:
        """A wrapper's own `as_exception=True` is fatal without any global or environment setting.

        An author promoting one symbol ahead of the rest — the warn/raise/delete lifecycle step — must not need
        their consumers to set an environment variable for it to take effect.
        """
        assert deprecate.AS_EXCEPTIONS is False
        with pytest.raises(DeprecatedError):
            decorated_sum_fatal(2, 3)

    def test_switch_is_read_per_call_not_captured_at_decoration(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Flipping the global after decoration changes the outcome of the next call on the same wrapper.

        Applications enable strict mode during bootstrap and test suites toggle it per case, both of which
        happen long after module import decorated the wrappers.
        """
        warn_only = deprecated(target=double_value, **_VERSION_ARGS, num_warns=-1)(identity_value)
        with pytest.warns(FutureWarning):
            warn_only(2)
        monkeypatch.setattr(deprecate, "AS_EXCEPTIONS", True)
        with pytest.raises(DeprecatedError):
            warn_only(2)


class TestScopedSwitch:
    """The `as_exceptions()` context manager that flips the global switch for one block and restores it."""

    @pytest.fixture
    def global_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Pin the process-wide switch off, so a scope is the only thing that can make a deprecation fatal."""
        monkeypatch.setattr(deprecate, "AS_EXCEPTIONS", False)

    @pytest.fixture
    def warn_only(self, global_off: None) -> Callable[[int], int]:
        """A wrapper that defers to the global and warns on every call, with the global pinned off."""
        return depr_scoped_switch_warn_only

    def test_block_is_fatal_and_warnings_return_after(self, warn_only: Callable[[int], int]) -> None:
        """Inside the block a deferring wrapper raises; after the block it warns again.

        This is the scoped strict section: a test or a bootstrap step wants every deprecation inside one
        stretch of code to fail loudly, then the rest of the run continues on plain warnings.
        """
        with as_exceptions(), pytest.raises(DeprecatedError):
            warn_only(2)
        assert deprecate.AS_EXCEPTIONS is False
        with pytest.warns(FutureWarning):
            assert warn_only(2) == 4

    @patch.object(deprecate, "AS_EXCEPTIONS", True)
    def test_disabled_block_warns_under_a_true_global(self, warn_only: Callable[[int], int]) -> None:
        """`as_exceptions(False)` exempts a block from strict mode and restores `True` afterwards.

        A consumer running with `DEPRECATE_AS_EXCEPTIONS=1` may still need one known-deprecated section — a
        legacy import path during bootstrap — to proceed with warnings instead of failing.
        """
        with as_exceptions(False), pytest.warns(FutureWarning):
            warn_only(2)
        assert deprecate.AS_EXCEPTIONS is True

    def test_restores_previous_value_when_the_block_raises(self, warn_only: Callable[[int], int]) -> None:
        """The previous value comes back even when the block exits with an exception.

        Without a `finally`-style restore, the first `DeprecatedError` escaping the block would leave the whole
        process in strict mode, turning every later warning into a failure far from the cause. The scope never
        writes `deprecate.AS_EXCEPTIONS`, so the proof is behavioural: a deferring call after the block returns.
        """
        with pytest.raises(DeprecatedError), as_exceptions():
            warn_only(2)
        assert _call_outcome(depr_scoped_switch_log_stream) == "returned"

    def test_nested_blocks_restore_in_order(self, global_off: None) -> None:
        """An inner `as_exceptions(False)` inside an outer `as_exceptions()` restores the outer state on exit.

        Helpers that open their own scope get composed inside callers that already opened one; each exit must
        put back exactly what its own entry found, not a hard-coded default.
        """
        with as_exceptions():
            with as_exceptions(False):
                inner = _call_outcome(depr_scoped_switch_log_stream)
            outer = _call_outcome(depr_scoped_switch_log_stream)
        assert (inner, outer, _call_outcome(depr_scoped_switch_log_stream)) == ("returned", "raised", "returned")

    @patch.object(deprecate, "AS_EXCEPTIONS", False)
    def test_explicit_wrapper_true_still_raises_in_a_disabled_block(self) -> None:
        """A wrapper's own `as_exception=True` stays fatal inside `as_exceptions(False)` — precedence is monotonic.

        The scope only moves the global default; it must not become a back door that lets a caller silence a
        symbol its author already promoted to fatal.
        """
        with as_exceptions(False), pytest.raises(DeprecatedError):
            decorated_sum_fatal(2, 3)

    @pytest.mark.parametrize("enabled", ["1", 1, None])
    def test_rejects_a_non_bool_flag(self, enabled: object) -> None:
        """A non-`bool` `enabled` raises `TypeError` instead of being silently ignored.

        The global switch only honours real booleans, so `as_exceptions("1")` copied from the environment
        variable spelling would otherwise open a block that looks strict but changes nothing.
        """
        with pytest.raises(TypeError, match="enabled"), as_exceptions(enabled):  # type: ignore[arg-type]
            pass

    def test_works_as_a_decorator(self, warn_only: Callable[[int], int]) -> None:
        """Decorating a function with `@as_exceptions()` makes each of its calls a strict section.

        Test helpers and entry points are often easier to mark once than to wrap in a `with` block, and the
        scope must reopen on every call rather than only the first.
        """

        @as_exceptions()
        def _strict_call() -> int:
            return warn_only(2)

        for _ in range(2):
            with pytest.raises(DeprecatedError):
                _strict_call()
        assert deprecate.AS_EXCEPTIONS is False

    @pytest.mark.parametrize("enabled", ["1", 1, None])
    def test_decorator_with_a_non_bool_flag_fails_at_decoration(self, enabled: object, global_off: None) -> None:
        """`@as_exceptions("1")` raises when the decorator is built, before the function is ever called.

        A flag copied from the environment-variable spelling would otherwise decorate cleanly and only fail on
        the first call of the decorated function, far from the typo — or never, if that call sits on a rare path.
        """
        with pytest.raises(TypeError, match="enabled"):

            @as_exceptions(enabled)  # type: ignore[arg-type]
            def _never_decorated() -> int:
                return 0

        assert deprecate.AS_EXCEPTIONS is False

    def test_bare_decorator_without_parentheses_fails_at_decoration(self, global_off: None) -> None:
        """`@as_exceptions` with no parentheses is rejected with a pointer to the right spelling.

        Without the guard the function becomes the `enabled` flag and the name is rebound to a scope object, so
        calling it runs nothing at all — a strict test that looks armed but silently executes no body.
        """
        with pytest.raises(TypeError, match="parentheses"):

            @as_exceptions  # type: ignore[arg-type]
            def _forgot_parentheses(x: int) -> int:
                return x

        assert deprecate.AS_EXCEPTIONS is False

    @pytest.mark.parametrize(
        "target",
        [
            pytest.param(async_target, id="coroutine"),
            pytest.param(gen_target, id="generator"),
            pytest.param(async_gen_target, id="async-generator"),
        ],
    )
    def test_decorator_rejects_functions_whose_body_runs_after_the_scope(
        self, target: Callable[..., Any], global_off: None
    ) -> None:
        """Decorating a coroutine, generator or async generator function raises `TypeError` at decoration.

        Calling such a function only builds an object; its body runs later, after the scope has closed. Letting
        it through would make `@as_exceptions()` on a pytest-asyncio test pass green without strict mode.
        """
        with pytest.raises(TypeError, match="with as_exceptions"):
            as_exceptions()(target)
        assert deprecate.AS_EXCEPTIONS is False

    @pytest.mark.parametrize(
        "access",
        [
            pytest.param(lambda: depr_scoped_switch_warn_only(2), id="callable"),
            pytest.param(lambda: DeprecatedScopedSwitchWidget(2), id="class-instantiation"),
            pytest.param(lambda: DeprecatedScopedSwitchWidget.DEFAULT_SIZE, id="class-attribute"),
            pytest.param(lambda: depr_scoped_switch_settings["threshold"], id="instance-item"),
            pytest.param(lambda: old_stats.mean([1.0, 3.0]), id="module-attribute"),
            pytest.param(lambda: depr_scoped_switch_log_stream(2), id="non-warnings-stream"),
        ],
    )
    def test_scope_reaches_every_deprecation_entry_point(self, access: Callable[[], Any], global_off: None) -> None:
        """A scope turns deprecations fatal on every entry point, not only on plain `@deprecated` callables.

        Class proxies, instance proxies, whole-module wrappers and wrappers routed through `logging.warning`
        each resolve the switch on their own emission path; a strict section that only covered callables would
        let the others keep warning inside a block the caller believes is strict.
        """
        with as_exceptions(), pytest.raises(DeprecatedError):
            access()

    def test_scope_does_not_reach_another_thread(self, global_off: None) -> None:
        """A scope open in one thread leaves a concurrent thread on the global setting.

        A test runner or a server opens a strict section in one worker thread while another thread calls the
        same deprecated function. Only the thread inside the scope may raise; the other must keep warning. A
        barrier makes the second thread call while the first thread's scope is still open.
        """
        outcomes = _run_scoped_and_unscoped_threads(depr_scoped_switch_log_stream)
        assert outcomes == {"scoped": "raised", "unscoped": "returned"}

    @pytest.mark.asyncio
    async def test_scope_held_across_await_does_not_reach_a_sibling_task(self, global_off: None) -> None:
        """A scope held across an ``await`` in one task leaves a sibling task on the global setting.

        Async code opens a strict section around an awaited step; while that task is suspended, another task
        scheduled on the same event loop calls the same deprecated function and must keep warning.
        """
        outcomes = await asyncio.gather(
            _scoped_task_outcome(depr_scoped_switch_log_stream), _unscoped_task_outcome(depr_scoped_switch_log_stream)
        )
        assert outcomes == ["raised", "returned"]

    def test_package_attribute_is_unchanged_inside_a_scope(self, global_off: None) -> None:
        """Inside a scope `deprecate.AS_EXCEPTIONS` still reports the global value, not the scope's.

        The scope lives in a context variable so it cannot leak into other threads or tasks; the package
        attribute stays the process-wide default that code outside the block keeps seeing.
        """
        with as_exceptions():
            inside = deprecate.AS_EXCEPTIONS
        assert (inside, deprecate.AS_EXCEPTIONS) == (False, False)

    def test_exit_from_another_context_keeps_the_local_scope(self, global_off: None) -> None:
        """Leaving a scope from a context that never entered it neither raises nor touches the local scopes.

        An async generator that holds ``with as_exceptions(False):`` across a ``yield`` may be closed from another
        task. That exit must not raise over the block's own outcome, and it must not overwrite a scope the closing
        context has open itself: here a strict block stays strict after the foreign exit.
        """
        scope = as_exceptions(False)
        contextvars.copy_context().run(scope.__enter__)
        with as_exceptions():
            scope.__exit__(None, None, None)
            outcome = _call_outcome(depr_scoped_switch_log_stream)
        assert outcome == "raised"

    @pytest.mark.asyncio
    async def test_shared_scope_object_keeps_each_task_setting(self, global_off: None) -> None:
        """A scope object shared by two tasks that leave it out of order keeps each task's own outer setting.

        Helpers keep one ``scope = as_exceptions()`` at module level and enter it from concurrent tasks. When the
        tasks exit in the opposite order of entry, neither may inherit the other's setting: the exempt task must
        keep warning and the strict task must keep raising.
        """
        assert await _shared_scope_outcomes(depr_scoped_switch_log_stream) == ["returned", "raised"]

    @pytest.fixture
    def hand_managed_scopes(self, global_off: None) -> Iterator[_ScopePair]:
        """A strict and an exempt scope the test enters and exits by hand; teardown closes both if the test did not.

        Closing a scope that is not open is a no-op, so a test that fails between its ``__enter__`` and ``__exit__``
        calls cannot leave a scope open in the main thread's context for the tests that follow.
        """
        strict, exempt = as_exceptions(), as_exceptions(False)
        yield strict, exempt
        exempt.__exit__(None, None, None)
        strict.__exit__(None, None, None)

    def test_out_of_order_exit_unwinds_the_right_scope(self, hand_managed_scopes: _ScopePair) -> None:
        """Two scopes in one context that exit in the opposite order of entry leave the remaining scope in force.

        Scopes entered by hand (``__enter__``/``__exit__``, e.g. from setup and teardown hooks) can be closed out
        of order; closing the outer one first must remove that scope only, so the inner exemption still applies,
        and the switch is back to the global setting once both are closed.
        """
        strict, exempt = hand_managed_scopes
        strict.__enter__()
        exempt.__enter__()
        strict.__exit__(None, None, None)
        middle = _call_outcome(depr_scoped_switch_log_stream)
        exempt.__exit__(None, None, None)
        assert (middle, _call_outcome(depr_scoped_switch_log_stream)) == ("returned", "returned")

    def test_one_scope_object_can_be_entered_twice(self, global_off: None) -> None:
        """Re-entering the same scope object unwinds in order and ends on the original setting.

        Helpers that keep `scope = as_exceptions()` at module level and reuse it from nested callers must not
        have the inner exit overwrite the saved value of the outer one.
        """
        scope = as_exceptions()
        with scope:
            with scope:
                inner = _call_outcome(depr_scoped_switch_log_stream)
            outer = _call_outcome(depr_scoped_switch_log_stream)
        assert (inner, outer, _call_outcome(depr_scoped_switch_log_stream)) == ("raised", "raised", "returned")

    @pytest.mark.parametrize("prior", ["strict", None, True])
    def test_scope_leaves_the_attribute_untouched(self, prior: object, monkeypatch: pytest.MonkeyPatch) -> None:
        """Whatever the attribute held before the block — even a non-`bool` — is still there unchanged after it.

        Test suites and bootstrap code assign the attribute directly, sometimes with a value the switch itself
        ignores; the scope must leave exactly that object in place rather than normalising it to a `bool`.
        """
        monkeypatch.setattr(deprecate, "AS_EXCEPTIONS", prior)
        with as_exceptions():
            pass
        assert deprecate.AS_EXCEPTIONS is prior

    def test_deleted_attribute_does_not_break_a_scope(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A scope opened after `deprecate.AS_EXCEPTIONS` was deleted still applies and does not recreate it.

        The attribute is plain module state and `monkeypatch.delattr` or cleanup code can remove it; the scope
        must neither crash on entry nor depend on the attribute to make the block strict.
        """
        monkeypatch.delattr(deprecate, "AS_EXCEPTIONS")
        with as_exceptions():
            outcome = _call_outcome(depr_scoped_switch_log_stream)
        assert (outcome, hasattr(deprecate, "AS_EXCEPTIONS")) == ("raised", False)

    def test_restores_when_the_block_exits_with_a_base_exception(self, global_off: None) -> None:
        """A `KeyboardInterrupt` leaving the block still restores the previous value.

        Ctrl-C during a strict section of a long test run is the realistic non-`Exception` exit; leaving the
        process strict afterwards would turn every later warning in the session into a failure. The proof is
        behavioural: a deferring call after the block returns instead of raising.
        """
        with pytest.raises(KeyboardInterrupt), as_exceptions():
            raise KeyboardInterrupt
        assert _call_outcome(depr_scoped_switch_log_stream) == "returned"

    @patch.object(deprecate, "AS_EXCEPTIONS", True)
    def test_scopes_under_an_already_true_global_end_on_the_global(self) -> None:
        """Nested scopes under a `True` global unwind to strict, then to the global, which is still `True`.

        Library test helpers open a strict scope unconditionally, and may be run under a CI job that already set
        `DEPRECATE_AS_EXCEPTIONS=1`. With the global already strict a leaked strict scope cannot be told from the
        global, so an exempt scope is nested inside: its exit must put strict back, and the outer exit must leave
        the global's `True` in force rather than a hard-coded default.
        """
        with as_exceptions():
            with as_exceptions(False):
                exempt = _call_outcome(depr_scoped_switch_log_stream)
            strict = _call_outcome(depr_scoped_switch_log_stream)
        assert (exempt, strict, _call_outcome(depr_scoped_switch_log_stream)) == ("returned", "raised", "raised")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("run_deferred", "expected"),
        [
            pytest.param(_created_task_outcome, "raised", id="task_created_inside_scope_inherits_it"),
            pytest.param(_to_thread_outcome, "raised", id="to_thread_inherits_scope"),
            pytest.param(_run_in_executor_outcome, "returned", id="run_in_executor_does_not_inherit_scope"),
        ],
    )
    async def test_scope_follows_deferred_work_only_with_context_copy(
        self,
        run_deferred: Callable[[Callable[[int], int]], Awaitable[str]],
        expected: str,
        global_off: None,
    ) -> None:
        """Work deferred from inside a scope stays strict exactly when the mechanism copies the context.

        A task created while a scope is open raises even when the scope has closed before the task first runs:
        a request handler opens a strict section and schedules background work with `asyncio.create_task`; the
        task copies the context at creation, so the strictness travels with it for as long as it runs.

        `asyncio.to_thread` copies the caller's context, so the worker thread raises inside a scope. Async code
        that offloads a blocking call to a thread expects the strict section around the `await` to cover it,
        which `to_thread` guarantees by running the call in a copy of the current context.

        `loop.run_in_executor` does not copy the context, so the pool thread keeps the global setting. Unlike
        `to_thread`, handing a call to an executor leaves the scope behind; a caller who needs the strictness
        there wraps the call in `copy_context().run` or opens a scope inside the worker.
        """
        assert await run_deferred(depr_scoped_switch_log_stream) == expected

    def test_copied_context_carries_a_scope_into_a_thread(self, global_off: None) -> None:
        """Running a thread's target through `copy_context().run` brings the scope along, the documented recipe.

        A plain new thread may or may not inherit the caller's context depending on the interpreter, so the
        documentation tells callers to copy the context explicitly; a copy taken inside the scope stays strict
        after the scope has closed.
        """
        assert _copied_context_thread_outcome(depr_scoped_switch_log_stream) == "raised"

    def test_scope_held_across_a_generator_yield_applies_to_the_consumer(self, global_off: None) -> None:
        """A scope a generator holds across `yield` is in force for its consumer until the generator is closed.

        A generator-based resource manager enters the scope before its `yield`; the consumer shares the
        generator's context, so it is strict while the generator is suspended and back on the global once the
        generator is closed.
        """
        generator = _generator_holding_scope()
        next(generator)
        suspended = _call_outcome(depr_scoped_switch_log_stream)
        generator.close()
        assert (suspended, _call_outcome(depr_scoped_switch_log_stream)) == ("raised", "returned")

    def test_decorated_function_can_be_reentered(self, global_off: None) -> None:
        """A decorated function called recursively stays strict at every depth and ends on the global setting.

        The decorator builds a fresh scope per call, so a recursive call exiting must not unwind the scope of the
        call that is still running.
        """
        outcomes = _reentered_outcomes(2)
        assert (outcomes, _call_outcome(depr_scoped_switch_log_stream)) == (["raised"] * 3, "returned")

    def test_exit_removes_the_closing_contexts_own_activation_of_the_scope(self, global_off: None) -> None:
        """Closing a scope object removes the newest entry for that object in the closing context, even its own.

        A generator that held `scope` in another context is closed from here, where the same object is open as
        an exemption inside a strict block. The exit removes the entry of this context, so the strict setting
        applies immediately, and the later exit of the closer's own `with` finds nothing left and changes nothing.
        """
        scope = as_exceptions(False)
        contextvars.copy_context().run(scope.__enter__)
        with as_exceptions():
            with scope:
                scope.__exit__(None, None, None)
                after_foreign_exit = _call_outcome(depr_scoped_switch_log_stream)
            after_own_exit = _call_outcome(depr_scoped_switch_log_stream)
        assert (after_foreign_exit, after_own_exit) == ("raised", "raised")

    @pytest.mark.asyncio
    async def test_exit_in_a_child_task_removes_only_the_inherited_entry(self, global_off: None) -> None:
        """A task created inside a scope that closes the scope object loses its inherited copy, not the parent's.

        An async generator opened inside a scope may be closed by a task created within it. That task holds a
        copy of the entry, so closing removes the copy from the task's own context while the creating context
        stays inside the scope until its own block ends.
        """
        assert await _inherited_entry_exit_outcomes(depr_scoped_switch_log_stream) == ["raised", "returned"]

    @pytest.mark.parametrize(
        "target",
        [
            pytest.param(AsyncCallableObject(), id="async-call"),
            pytest.param(GeneratorCallableObject(), id="generator-call"),
        ],
    )
    def test_decorator_rejects_instances_whose_call_body_runs_after_the_scope(
        self, target: Callable[..., Any], global_off: None
    ) -> None:
        """Decorating an instance whose `__call__` is a coroutine or generator function raises `TypeError`.

        Calling such an instance only builds a coroutine or generator; its body runs after the scope has closed,
        so accepting it would make `@as_exceptions()` look armed while the body ran with the global setting.
        """
        with pytest.raises(TypeError, match="with as_exceptions"):
            as_exceptions()(target)

    def test_decorator_accepts_the_class_of_an_async_callable(self, global_off: None) -> None:
        """Decorating the class itself stays allowed: calling a class constructs an instance synchronously.

        Only the instance's `__call__` is asynchronous; the class is a plain synchronous callable, so the
        decoration-time guard must not reject it just because its instances are awaitable callables.
        """
        decorated = as_exceptions()(AsyncCallableObject)
        assert isinstance(decorated(), AsyncCallableObject)

    def test_decorator_accepts_an_instance_with_a_synchronous_call(self, global_off: None) -> None:
        """An instance whose `__call__` is an ordinary function can be decorated and still returns its result."""
        decorated = as_exceptions()(SyncCallableObject())
        assert decorated(3) == 3
