"""Regression tests for four bug fixes in the ``@deprecated`` call path.

Fix 1: Stale source default for the deprecated argument silently overrode the target callable's own default when the
caller supplied neither name.

Fix 2: ``args_extra`` was not injected for migrated callers using :class:`TargetMode.ARGS_REMAP` because the early-
return short-circuit fired before the merge step.

Fix 3: The class branch of ``@deprecated`` collapsed legacy ``target=None`` and ``target=False`` sentinels to ``None``
before delegating to :func:`deprecate.proxy.deprecated_class`, erasing both the NOTIFY-intent misconfig signal (3a) and
the ``misconfigured=True`` audit flag (3b).

Fix 4: The one-time call-time misconfiguration ``UserWarning`` checked and set its flag outside the state lock, so
concurrent first calls to a misconfigured wrapper could each emit it.

Three-layer rule: the deprecated wrappers and target callables live in ``tests/collections/api_deprecated*.py``,
``tests/collections/misconfigured.py``, and ``tests/collections/api_current.py``. This module only contains assertions.

"""

import concurrent.futures
import sys
import threading
import warnings
from collections.abc import Iterator
from typing import Any, Callable, Optional, cast

import pytest

from deprecate import TargetMode, assert_no_warnings
from deprecate._types import _DeprecatedCallable
from deprecate.audit import validate_deprecation_wrapper
from tests._helpers import _captured_warnings
from tests.collections.api_deprecated.core import decorated_sum
from tests.collections.api_deprecated.forwarding import fn_old_default, fn_remap_with_extra
from tests.collections.api_deprecated.legacy import fn_remap_with_extra as legacy_fn_remap_with_extra
from tests.collections.api_deprecated.regressions import deprecated_callable_double
from tests.collections.misconfigured import (
    make_class_target_false,
    make_class_target_false_with_args_mapping,
    make_class_target_none_with_args_mapping,
    make_notify_mapping_no_budget,
)
from tests.conftest import _iter_wrapper_states

#: Threads released together into one wrapper by the concurrency regression test.
_RACE_THREADS = 8
#: Calls each of those threads makes.
_RACE_CALLS_PER_THREAD = 2000


def test_shared_collection_states_are_discovered() -> None:
    """Shared wrappers across all three collection modules participate in warning-budget resets.

    Tests import wrappers from separate modules and can otherwise inherit a spent warning budget from an earlier test.
    """
    states = _iter_wrapper_states()
    for wrapper in (decorated_sum, fn_old_default, deprecated_callable_double):
        assert any(state is cast(_DeprecatedCallable, wrapper)._state for state in states)


@pytest.fixture
def _rapid_thread_switching() -> Iterator[None]:
    """Hand the GIL over after almost every bytecode so a check-then-set window is hit, then restore the interval."""
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    yield
    sys.setswitchinterval(previous)


def _call_from_threads(func: Callable[[int], int], threads: int, calls: int) -> None:
    """Call *func* ``calls`` times from each of ``threads`` workers released together; re-raise any worker error."""
    barrier = threading.Barrier(threads, timeout=30)

    def _hammer() -> None:
        """Wait for every worker, then call *func* back to back."""
        barrier.wait()
        for value in range(calls):
            func(value)

    with concurrent.futures.ThreadPoolExecutor(max_workers=threads) as executor:
        futures = [executor.submit(_hammer) for _ in range(threads)]
        for future in futures:
            future.result()


class TestFix1StaleSourceDefault:
    """Fix 1 — source default for the deprecated arg must not shadow the target's default."""

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            pytest.param({}, 99, id="no-args-uses-target-default"),
            pytest.param({"old_arg": 5}, 5, id="old-arg-renamed-to-new"),
            pytest.param({"new_arg": 7}, 7, id="new-arg-passed-directly"),
        ],
    )
    def test_target_receives_caller_value_or_own_default(self, kwargs: dict[str, int], expected: int) -> None:
        """The target gets the caller's value under the new name, and its own default when neither name is passed."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = fn_old_default(**kwargs)
        assert result == expected


class TestFix2ArgsExtraOnArgsRemap:
    """Fix 2 — ``args_extra`` must be injected on ARGS_REMAP regardless of caller arg name."""

    @pytest.mark.parametrize(
        "kwargs",
        [
            pytest.param({"old_arg": 5}, id="old-name"),
            pytest.param({"new_arg": 5}, id="new-name"),
        ],
    )
    @pytest.mark.parametrize(
        "func",
        [
            pytest.param(fn_remap_with_extra, id="modern"),
            pytest.param(legacy_fn_remap_with_extra, id="legacy"),
        ],
    )
    def test_merges_args_extra(self, func: Callable[..., int], kwargs: dict[str, int]) -> None:
        """A caller receives ``args_extra`` with the deprecated name and with the new one (the regression case)."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = func(**kwargs)
        assert result == 105


class TestFix3aTargetNoneWithArgsMappingOnClass:
    """Fix 3a — legacy ``target=None`` + ``args_mapping`` on a class auto-promotes to ARGS_REMAP.

    The NOTIFY+mapping auto-resolve behavior (2026-07-20) superseded the original Fix 3a behaviour: the
    legacy ``target=None`` sentinel still normalises to ``TargetMode.NOTIFY`` (unchanged FutureWarning), but
    the class branch no longer
    treats NOTIFY+``args_mapping`` as a misconfiguration to strip — it passes the mapping through so the
    proxy auto-promotes to :class:`TargetMode.ARGS_REMAP`, exactly like ``target=None`` has always done.
    """

    def test_legacy_sentinel_future_warning_still_fires(self) -> None:
        """The legacy ``target=None`` sentinel still emits its own FutureWarning at decoration time (unchanged)."""
        with (
            pytest.warns(FutureWarning, match="TargetMode.NOTIFY"),
            pytest.warns(UserWarning, match="now dispatches to `@deprecated_class`"),
        ):
            make_class_target_none_with_args_mapping()

    def test_construction_does_not_emit_misconfig_warning(self) -> None:
        """NOTIFY+args_mapping no longer emits a misconfig UserWarning (since 2026-07-20).

        The only ``UserWarning`` left is the notice that ``@deprecated`` on a class dispatches to
        ``@deprecated_class``, so no other wording of the old complaint can slip back in.
        """
        with _captured_warnings() as caught:
            make_class_target_none_with_args_mapping()

        assert [str(w.message) for w in caught if w.category is UserWarning] == [
            "`@deprecated` on class `_NoneArgsMappingClass` now dispatches to `@deprecated_class`."
        ]

    @pytest.mark.parametrize(
        ("field", "expected"),
        [
            pytest.param("target", TargetMode.ARGS_REMAP, id="target-auto-promotes-to-args-remap"),
            pytest.param("args_mapping", {"old": "new"}, id="args-mapping-preserved"),
        ],
    )
    def test_proxy_config_after_promotion(self, field: str, expected: Any) -> None:  # noqa: ANN401
        """A legacy null target with a mapping is stored as ``ARGS_REMAP`` and keeps the rename map.

        Existing class declarations combined ``target=None`` with ``args_mapping``; migration must preserve their
        remapping behavior instead of silently reducing the proxy to warn-only mode. The proxy contract requires the
        original rename map at call time and in audit metadata, so normalization cannot discard it.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            cls = make_class_target_none_with_args_mapping()
        dep = object.__getattribute__(cls, "__deprecation_config__")
        assert getattr(dep, field) == expected

    def test_instantiation_with_old_arg_warns_and_remaps(self) -> None:
        """ARGS_REMAP proxy emits FutureWarning and remaps ``old`` -> ``new`` when called with the old keyword."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            cls = make_class_target_none_with_args_mapping()
        with pytest.warns(FutureWarning):
            instance = cls(old=1)
        assert instance.new == 1

    def test_instantiation_with_new_arg_is_silent(self) -> None:
        """ARGS_REMAP proxy does not warn when called with the new keyword directly."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            cls = make_class_target_none_with_args_mapping()
        with assert_no_warnings(FutureWarning):
            instance = cls(new=1)
        assert instance.new == 1


class TestFix3bTargetFalseOnClass:
    """Fix 3b — invalid ``target=False`` must surface as ``misconfigured=True``."""

    @pytest.mark.parametrize(
        ("make_class", "mode"),
        [
            pytest.param(make_class_target_false, None, id="misconfigured_flag_set"),
            pytest.param(
                make_class_target_false_with_args_mapping,
                TargetMode.ARGS_REMAP,
                id="misconfigured_flag_set_with_args_mapping",
            ),
        ],
    )
    def test_keeps_misconfigured_flag(
        self, make_class: Callable[[], Callable[..., object]], mode: Optional[TargetMode]
    ) -> None:
        """``target=False`` on a class counts as an omitted target but keeps ``misconfigured=True``.

        A bare ``target=False`` leaves the mode unset. Together with ``args_mapping`` it selects ``ARGS_REMAP``, so the
        class still renames the old keyword.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            cls = make_class()
        dep = object.__getattribute__(cls, "__deprecation_config__")
        assert (dep.misconfigured, dep.target) == (True, mode)

    @pytest.mark.parametrize(
        "make_class",
        [
            pytest.param(make_class_target_false, id="audit_reports_misconfigured_target"),
            pytest.param(make_class_target_false_with_args_mapping, id="audit_reports_misconfigured_with_args_mapping"),
        ],
    )
    def test_audit_reports_misconfigured_target(self, make_class: Callable[[], Callable[..., object]]) -> None:
        """validate_deprecation_wrapper surfaces the misconfigured_target flag.

        The audit reports it for a bare ``target=False`` and for ``target=False`` + ``args_mapping``.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            cls = make_class()
        info = validate_deprecation_wrapper(cls)
        assert info.misconfigured_target is True


class TestFix4MisconfigNoticeUnderThreads:
    """Fix 4 — the one-time misconfiguration ``UserWarning`` stays one-time when first calls race."""

    @pytest.mark.usefixtures("_rapid_thread_switching")
    def test_concurrent_first_calls_warn_once(self) -> None:
        """Eight threads calling a fresh misconfigured wrapper 2000 times each get exactly one misconfiguration warning.

        A service starts a pool of worker threads that all call the same misconfigured deprecated function at once.
        Every first call sees the notice still due; without the lock each of them emits it, flooding the log with
        copies of a notice documented as one-time. The wrapper has ``num_warns=0``, so the misconfiguration notice is
        the only warning any call can emit. The workers start inside the capture so that, on interpreters where
        warning capture is context-local, every worker reports into it.
        """
        wrapper = make_notify_mapping_no_budget()
        with pytest.warns(UserWarning, match="invalid deprecation configuration") as record:
            _call_from_threads(wrapper, _RACE_THREADS, _RACE_CALLS_PER_THREAD)
        assert len(record) == 1
