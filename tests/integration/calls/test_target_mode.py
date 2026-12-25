"""Demo / contract tests for TargetMode enum and misconfiguration guards.

These tests were written BEFORE the implementation to crystallise the API contract.
They define the expected behaviour for:
- TargetMode.NOTIFY  (replaces target=None)
- TargetMode.ARGS_REMAP (replaces target=True)
- Construction-time UserWarning for misconfigurations
- FutureWarning for legacy target=None / target=True sentinels

"""

import warnings
from typing import Callable, Optional, cast

import pytest

from deprecate import TargetMode, deprecated
from deprecate._types import _DeprecatedCallable
from tests._helpers import _captured_warnings
from tests.collections.api_current.core import tracked_identity_calls
from tests.collections.api_deprecated.core import (
    depr_target_mode_args_only_remaps_kwargs,
    depr_target_mode_args_only_silent_when_new_arg_passed,
    depr_target_mode_args_only_warns_on_every_old_arg_call,
    depr_target_mode_args_only_warns_when_old_arg_passed,
    depr_target_mode_args_only_with_args_extra_injects_kwargs,
    depr_target_mode_whole_executes_original_body,
    depr_target_mode_whole_warns_on_every_call,
    make_target_mode_args_only_without_args_mapping_warns,
    make_target_mode_whole_with_args_extra_warns,
    make_target_mode_whole_with_args_mapping_warns,
)
from tests.collections.api_deprecated.forwarding import make_default_target_with_versions
from tests.collections.api_deprecated.legacy import depr_target_mode_args_only_remaps_kwargs as legacy_remaps_kwargs
from tests.collections.api_deprecated.legacy import (
    depr_target_mode_args_only_silent_when_new_arg_passed as legacy_silent_when_new_arg_passed,
)
from tests.collections.api_deprecated.legacy import (
    depr_target_mode_args_only_warns_when_old_arg_passed as legacy_warns_when_old_arg_passed,
)
from tests.collections.api_deprecated.legacy import (
    depr_target_mode_args_only_with_args_extra_injects_kwargs as depr_legacy_args_extra,
)
from tests.collections.api_deprecated.legacy import (
    depr_target_mode_whole_executes_original_body as legacy_executes_original_body,
)
from tests.collections.api_deprecated.legacy import (
    depr_target_mode_whole_warns_on_every_call as legacy_warns_on_every_call,
)
from tests.collections.misconfigured import target_false_deprecation


class TestTargetModeContract:
    """TargetMode enum public contract — membership."""

    def test_members_exist(self) -> None:
        """TargetMode exposes exactly the AUTO, NOTIFY, ARGS_REMAP and ATTRS_REMAP members."""
        assert {mode.name for mode in TargetMode} == {"AUTO", "NOTIFY", "ARGS_REMAP", "ATTRS_REMAP"}


class TestNotifyMode:
    """TargetMode.NOTIFY — warns every call; executes original body."""

    @pytest.mark.parametrize(
        "func",
        [
            pytest.param(depr_target_mode_whole_warns_on_every_call, id="modern"),
            pytest.param(legacy_warns_on_every_call, id="legacy"),
        ],
    )
    def test_warns_on_every_call(self, func: Callable[..., int]) -> None:
        """NOTIFY mode emits a FutureWarning on each of 3 consecutive calls (num_warns=-1)."""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", FutureWarning)
            func(1)
            func(2)
            func(3)

        future_warns = [w for w in caught if issubclass(w.category, FutureWarning)]
        assert len(future_warns) == 3
        assert all("deprecated" in str(w.message).lower() for w in future_warns)

    @pytest.mark.parametrize(
        "func",
        [
            pytest.param(depr_target_mode_whole_executes_original_body, id="modern"),
            pytest.param(legacy_executes_original_body, id="legacy"),
        ],
    )
    def test_executes_original_body(self, func: Callable[..., int]) -> None:
        """NOTIFY mode executes the original function body unchanged."""
        tracked_identity_calls.clear()

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = func(42)

        assert result == 42
        assert tracked_identity_calls == [42]

    @pytest.mark.parametrize(
        ("make_wrapper", "ignored_arg"),
        [
            pytest.param(
                make_target_mode_whole_with_args_mapping_warns,
                "args_mapping",
                id="construction_warns_with_args_mapping",
            ),
            pytest.param(
                make_target_mode_whole_with_args_extra_warns, "args_extra", id="construction_warns_with_args_extra"
            ),
        ],
    )
    def test_construction_warns_on_ignored_argument(
        self, make_wrapper: Callable[[], Callable[[int], int]], ignored_arg: str
    ) -> None:
        """NOTIFY ignores args_mapping and args_extra — passing either should warn at decoration time."""
        with pytest.warns(UserWarning, match=ignored_arg):
            make_wrapper()

    @pytest.mark.parametrize(
        ("make_wrapper", "value"),
        [
            pytest.param(make_target_mode_whole_with_args_mapping_warns, 7, id="args_mapping_is_runtime_noop"),
            pytest.param(make_target_mode_whole_with_args_extra_warns, 3, id="args_extra_is_runtime_noop"),
        ],
    )
    def test_ignored_argument_is_runtime_noop(
        self, make_wrapper: Callable[[], Callable[[int], int]], value: int
    ) -> None:
        """NOTIFY + an ignored argument: function body executes correctly at runtime despite misconfiguration.

        This holds both for NOTIFY + ``args_mapping`` and for NOTIFY + ``args_extra``.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            fn = make_wrapper()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            with pytest.warns(UserWarning, match="invalid deprecation configuration"):
                result = fn(value)  # positional — Callable[[int], int] doesn't expose param name
        assert result == value


class TestArgsRemapMode:
    """TargetMode.ARGS_REMAP — warns only when old arg names passed; remaps kwargs."""

    @pytest.mark.parametrize(
        "func",
        [
            pytest.param(depr_target_mode_args_only_warns_when_old_arg_passed, id="modern"),
            pytest.param(legacy_warns_when_old_arg_passed, id="legacy"),
        ],
    )
    def test_warns_when_old_arg_passed(self, func: Callable[..., int]) -> None:
        """ARGS_REMAP emits FutureWarning only when deprecated arg name is used."""
        with pytest.warns(FutureWarning):
            result = func(old_x=5)

        assert result == 6

    @pytest.mark.parametrize(
        "func",
        [
            pytest.param(depr_target_mode_args_only_silent_when_new_arg_passed, id="modern"),
            pytest.param(legacy_silent_when_new_arg_passed, id="legacy"),
        ],
    )
    def test_silent_when_new_arg_passed(self, func: Callable[..., int]) -> None:
        """ARGS_REMAP does NOT warn when caller uses the new argument name."""
        with warnings.catch_warnings():
            warnings.simplefilter("error")  # any warning would raise
            result = func(x=5)

        assert result == 6

    @pytest.mark.parametrize(
        "func",
        [
            pytest.param(depr_target_mode_args_only_remaps_kwargs, id="modern"),
            pytest.param(legacy_remaps_kwargs, id="legacy"),
        ],
    )
    def test_remaps_kwargs(self, func: Callable[..., float]) -> None:
        """ARGS_REMAP renames old arg to new name before calling the function body."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = func(2.0, coef=3.0)

        assert result == 8.0

    def test_unlimited_budget_warns_on_every_old_arg_call(self) -> None:
        """``num_warns=-1`` repeats the rename warning on every call that uses the old name, and only on those.

        A maintainer wants a renamed argument to stay visible in long-running jobs. Each call with ``old_x`` must warn
        again, while a caller that already moved to ``x`` stays silent in between.

        """
        warned = []
        for kwargs in ({"old_x": 5}, {"x": 5}, {"old_x": 5}):
            with _captured_warnings() as caught:
                assert depr_target_mode_args_only_warns_on_every_old_arg_call(**kwargs) == 10
            warned.append([w.category for w in caught])
        assert warned == [[FutureWarning], [], [FutureWarning]]

    def test_construction_warns_without_args_mapping(self) -> None:
        """ARGS_REMAP without args_mapping has zero effect — should warn at decoration time."""
        with pytest.warns(UserWarning, match="args_mapping"):
            make_target_mode_args_only_without_args_mapping_warns()

    @pytest.mark.parametrize(
        "func",
        [
            pytest.param(depr_target_mode_args_only_remaps_kwargs, id="modern"),
            pytest.param(legacy_remaps_kwargs, id="legacy"),
        ],
    )
    def test_positional_passthrough(self, func: Callable[..., float]) -> None:
        """ARGS_REMAP with all-positional args bypasses mapping and emits no warning."""
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            result = func(2.0, 3.0)
        assert result == 8.0

    @pytest.mark.parametrize(
        "func",
        [
            pytest.param(depr_target_mode_args_only_with_args_extra_injects_kwargs, id="modern"),
            pytest.param(depr_legacy_args_extra, id="legacy"),
        ],
    )
    @pytest.mark.parametrize(("old_x", "expected"), [(5, 15), (0, 10), (-3, 7)])
    def test_args_extra_equivalence_with_legacy(self, func: Callable[..., int], old_x: int, expected: int) -> None:
        """args_extra injects kwargs identically for TargetMode.ARGS_REMAP and legacy target=True."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = func(old_x=old_x)
        assert result == expected

    @pytest.mark.parametrize(
        "kwargs",
        [
            pytest.param({"old_x": 5, "x": 6}, id="old-first"),
            pytest.param({"x": 6, "old_x": 5}, id="new-first"),
        ],
    )
    def test_new_kwarg_wins_when_both_old_and_new_provided(self, kwargs: dict[str, int]) -> None:
        """The new-name value wins when both names are passed, and a UserWarning names the ignored argument.

        ``fn(old_x=5, x=6)`` must execute with ``x=6`` whichever name is listed first; before the precedence fix
        ``fn(x=6, old_x=5)`` returned ``6`` because the ``old_x→x`` rename overwrote the explicit ``x=6``.  The
        ``UserWarning`` prevents silent data loss when a caller accidentally passes both names.
        """
        with (
            pytest.warns(FutureWarning, match="uses deprecated arguments: `old_x` -> `x`"),
            pytest.warns(UserWarning, match=r"Both `old_x` \(deprecated\) and `x`.*`old_x` is ignored"),
        ):
            result = depr_target_mode_args_only_warns_when_old_arg_passed(**kwargs)
        assert result == 7


class TestDefaultTarget:
    """Omitting `target` defaults to TargetMode.NOTIFY — warn-only, no forwarding."""

    def test_resolves_to_notify(self) -> None:
        """Store ``TargetMode.NOTIFY`` when callers omit the target.

        The front door infers warn-only behavior for an otherwise unconfigured deprecation, and audit metadata must
        expose that decision after the v0.13 attribute split.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            fn = make_default_target_with_versions()
        assert cast(_DeprecatedCallable, fn).__deprecation_config__.target is TargetMode.NOTIFY

    def test_no_decoration_time_future_warning(self) -> None:
        """Omitting target emits no FutureWarning at decoration time (unlike target=None)."""
        with _captured_warnings() as caught:
            make_default_target_with_versions()
        future_warns = [w for w in caught if issubclass(w.category, FutureWarning)]
        assert future_warns == []

    def test_warns_on_call(self) -> None:
        """Omitting target still emits FutureWarning when the decorated function is called."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            fn = make_default_target_with_versions()
        with pytest.warns(FutureWarning):
            fn(1)

    def test_executes_body(self) -> None:
        """Omitting target executes the original function body and returns its value."""
        tracked_identity_calls.clear()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            fn = make_default_target_with_versions()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = fn(42)
        assert result == 42
        assert tracked_identity_calls == [42]


class TestLegacySentinels:
    """Backward-compat: legacy sentinels emit FutureWarning at decoration time."""

    @pytest.mark.parametrize(
        ("target", "args_mapping", "category", "match"),
        [
            pytest.param(None, None, FutureWarning, "TargetMode\\.NOTIFY", id="none_emits_future_warning"),
            pytest.param(
                False,
                None,
                UserWarning,
                r"target=False.*is not a valid deprecation mode",
                id="false_emits_user_warning",
            ),
            pytest.param(True, {"old_x": "x"}, FutureWarning, "TargetMode.ARGS_REMAP", id="true_emits_future_warning"),
        ],
    )
    def test_sentinel_warns_at_decoration(
        self,
        target: Optional[bool],
        args_mapping: Optional[dict[str, Optional[str]]],
        category: type[Warning],
        match: str,
    ) -> None:
        """A legacy sentinel warns when the decorator is applied.

        ``target=None`` triggers FutureWarning; use TargetMode.NOTIFY instead. ``target=False`` is not valid at all,
        so it triggers UserWarning. ``target=True`` with a mapping triggers FutureWarning; use TargetMode.ARGS_REMAP.
        """
        with pytest.warns(category, match=match):

            @deprecated(target=target, deprecated_in="0.1", remove_in="0.5", args_mapping=args_mapping)
            def _fn(x: int) -> int:
                return x

    @pytest.mark.parametrize(
        ("wrapper", "mode"),
        [
            pytest.param(legacy_warns_when_old_arg_passed, TargetMode.ARGS_REMAP, id="true_stores_args_remap_enum"),
            pytest.param(legacy_executes_original_body, TargetMode.NOTIFY, id="none_stores_notify_enum"),
            pytest.param(target_false_deprecation, TargetMode.NOTIFY, id="false_stores_notify_enum"),
        ],
    )
    def test_stores_enum_in_deprecated_config(self, wrapper: Callable[..., int], mode: TargetMode) -> None:
        """Normalize legacy ``True``, ``None`` and ``False`` targets to their ``TargetMode`` members in metadata.

        ``target=True`` becomes ``TargetMode.ARGS_REMAP``: legacy argument-remap declarations must retain an
        observable enum result for audit and migration tooling.

        ``target=None`` becomes ``TargetMode.NOTIFY``: mixed-version callers can still pass the legacy null
        sentinel, so the stored configuration must reveal the same warn-only mode as the modern enum spelling.

        ``target=False`` becomes ``TargetMode.NOTIFY``: legacy callers still need the invalid sentinel's observable
        normalized result while migrating to the enum.
        """
        legacy_config = cast(_DeprecatedCallable, wrapper).__deprecation_config__
        assert legacy_config.target is mode


class TestNotifyLegacyMessageParity:
    """NOTIFY mode: modern TargetMode.NOTIFY and legacy target=None emit identical call-time warnings."""

    def test_modern_and_legacy_emit_identical_warning_text(self) -> None:
        """TargetMode.NOTIFY and target=None produce the same FutureWarning text at call time."""
        with warnings.catch_warnings(record=True) as modern_caught:
            warnings.simplefilter("always", FutureWarning)
            depr_target_mode_whole_warns_on_every_call(1)
        with warnings.catch_warnings(record=True) as legacy_caught:
            warnings.simplefilter("always", FutureWarning)
            legacy_warns_on_every_call(1)

        modern_msgs = [str(w.message) for w in modern_caught if issubclass(w.category, FutureWarning)]
        legacy_msgs = [str(w.message) for w in legacy_caught if issubclass(w.category, FutureWarning)]
        assert modern_msgs == legacy_msgs
