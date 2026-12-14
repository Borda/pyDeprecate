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
from deprecate import TargetMode as top_level_TargetMode
from deprecate._types import _DeprecatedCallable
from tests._helpers import captured_warnings
from tests.collections.api_current.core import tracked_identity_calls
from tests.collections.api_deprecated.core import (
    depr_target_mode_args_only_remaps_kwargs,
    depr_target_mode_args_only_silent_when_new_arg_passed,
    depr_target_mode_args_only_warns_when_old_arg_passed,
    depr_target_mode_args_only_with_args_extra_injects_kwargs,
    depr_target_mode_whole_executes_original_body,
    depr_target_mode_whole_warns_on_every_call,
    make_target_mode_args_only_without_args_mapping_warns,
    make_target_mode_whole_with_args_extra_warns,
    make_target_mode_whole_with_args_mapping_warns,
)
from tests.collections.api_deprecated.forwarding import (
    make_callable_target_no_versions_warns,
    make_default_target_no_versions_warns,
    make_default_target_with_versions,
    make_explicit_notify_no_versions_warns,
    make_partial_version_no_guard_warn,
)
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
    """TargetMode enum public contract — membership and importability."""

    def test_members_exist(self) -> None:
        """TargetMode exposes AUTO, NOTIFY, ARGS_REMAP, and ATTRS_REMAP members."""
        assert hasattr(TargetMode, "AUTO")
        assert hasattr(TargetMode, "NOTIFY")
        assert hasattr(TargetMode, "ARGS_REMAP")
        assert hasattr(TargetMode, "ATTRS_REMAP")
        assert len(list(TargetMode)) == 4

    def test_importable_from_top_level(self) -> None:
        """TargetMode is part of the public API surface."""
        assert top_level_TargetMode is TargetMode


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

    def test_with_args_extra_injects_kwargs(self) -> None:
        """ARGS_REMAP with args_extra merges extra kwargs after remapping."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = depr_target_mode_args_only_with_args_extra_injects_kwargs(old_x=5)

        assert result == 15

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

    def test_new_kwarg_wins_when_both_old_and_new_provided_old_first(self) -> None:
        """ARGS_REMAP: explicit new-name value wins when both old and new kwargs passed (old first).

        ``fn(old_x=5, x=6)`` must execute with ``x=6``; the remapped ``old_x→x=5`` must not
        overwrite the explicitly passed ``x=6``.
        """
        with pytest.warns(FutureWarning), pytest.warns(UserWarning, match=r"Both `old_x` \(deprecated\) and `x`"):
            result = depr_target_mode_args_only_warns_when_old_arg_passed(old_x=5, x=6)
        assert result == 7

    def test_new_kwarg_wins_when_both_old_and_new_provided_new_first(self) -> None:
        """ARGS_REMAP: new-name value wins regardless of whether old or new kwarg is listed first.

        Before the precedence fix, ``fn(x=6, old_x=5)`` returned ``6`` (increment of 5) instead
        of ``7`` (increment of 6) because the dict-comprehension last-write-wins caused
        the ``old_x→x`` rename to overwrite the explicit ``x=6`` entry.
        """
        with pytest.warns(FutureWarning), pytest.warns(UserWarning, match=r"Both `old_x` \(deprecated\) and `x`"):
            result = depr_target_mode_args_only_warns_when_old_arg_passed(x=6, old_x=5)
        assert result == 7

    def test_user_warning_emitted_when_both_old_and_new_provided(self) -> None:
        """ARGS_REMAP: UserWarning fires naming the ignored argument when both old and new kwarg are passed.

        Calling ``fn(old_x=5, x=6)`` must emit a ``UserWarning`` whose text identifies ``old_x`` as
        the ignored argument, in addition to the normal ``FutureWarning`` deprecation notice.  This
        prevents silent data loss when a caller accidentally passes both names.

        """
        with (
            pytest.warns(FutureWarning, match="uses deprecated arguments: `old_x` -> `x`"),
            pytest.warns(UserWarning, match=r"`old_x`.*is ignored"),
        ):
            depr_target_mode_args_only_warns_when_old_arg_passed(old_x=5, x=6)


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
        with captured_warnings() as caught:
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

    @pytest.mark.parametrize(
        "decorate",
        [
            pytest.param(make_default_target_no_versions_warns, id="empty_versions"),
            pytest.param(make_callable_target_no_versions_warns, id="callable_target_no_versions"),
            pytest.param(make_explicit_notify_no_versions_warns, id="explicit_notify_no_versions"),
        ],
    )
    def test_no_versions_warns_at_decoration(self, decorate: Callable[[], object]) -> None:
        """Decorating without versions emits UserWarning at decoration time, whatever the target.

        ``@deprecated()`` with no versions warns. The guard applies to all targets: ``@deprecated(target=callable)``
        with empty versions warns, and so must ``@deprecated(target=TargetMode.NOTIFY)``.
        """
        with pytest.warns(UserWarning, match=r"has no `deprecated_in` set"):
            decorate()

    def test_partial_version_does_not_warn_at_decoration(self) -> None:
        """@deprecated(deprecated_in='1.0') with only one version set must not warn."""
        with captured_warnings() as caught:
            make_partial_version_no_guard_warn()
        assert not any(
            issubclass(w.category, UserWarning) and "no `deprecated_in` set" in str(w.message) for w in caught
        )


class TestLegacySentinels:
    """Backward-compat: legacy sentinels emit FutureWarning at decoration time."""

    @pytest.mark.parametrize(
        ("target", "category", "match"),
        [
            pytest.param(None, FutureWarning, "TargetMode\\.NOTIFY", id="none_emits_future_warning"),
            pytest.param(
                False, UserWarning, r"target=False.*is not a valid deprecation mode", id="false_emits_user_warning"
            ),
        ],
    )
    def test_sentinel_without_mapping_warns(self, target: Optional[bool], category: type[Warning], match: str) -> None:
        """A legacy sentinel passed without ``args_mapping`` warns at decoration time.

        ``target=None`` triggers FutureWarning; use TargetMode.NOTIFY instead. ``target=False`` is not valid at all,
        so it triggers UserWarning.
        """
        with pytest.warns(category, match=match):

            @deprecated(target=target, deprecated_in="0.1", remove_in="0.5")
            def _fn(x: int) -> int:
                return x

    def test_true_emits_future_warning(self) -> None:
        """``target=True`` triggers FutureWarning at decoration time; use TargetMode.ARGS_REMAP."""
        with pytest.warns(FutureWarning, match="TargetMode.ARGS_REMAP"):

            @deprecated(target=True, deprecated_in="0.1", remove_in="0.5", args_mapping={"old_x": "x"})
            def _fn(x: int) -> int:
                return x

    def test_false_stores_notify_enum_in_deprecated_config(self) -> None:
        """Normalize ``target=False`` to ``TargetMode.NOTIFY`` in metadata.

        Legacy callers still need the invalid sentinel's observable normalized result while migrating to the enum.
        """
        assert cast(_DeprecatedCallable, target_false_deprecation).__deprecation_config__.target is TargetMode.NOTIFY

    @pytest.mark.parametrize(
        ("wrapper", "mode"),
        [
            pytest.param(
                legacy_warns_when_old_arg_passed,
                TargetMode.ARGS_REMAP,
                id="true_stores_args_remap_enum",
            ),
            pytest.param(legacy_executes_original_body, TargetMode.NOTIFY, id="none_stores_notify_enum"),
        ],
    )
    def test_stores_enum_in_deprecated_config(self, wrapper: Callable[..., int], mode: TargetMode) -> None:
        """Normalize legacy ``target=True`` and ``target=None`` to their ``TargetMode`` members in metadata.

        ``target=True`` becomes ``TargetMode.ARGS_REMAP``: legacy argument-remap declarations must retain an
        observable enum result for audit and migration tooling.

        ``target=None`` becomes ``TargetMode.NOTIFY``: mixed-version callers can still pass the legacy null
        sentinel, so the stored configuration must reveal the same warn-only mode as the modern enum spelling.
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
