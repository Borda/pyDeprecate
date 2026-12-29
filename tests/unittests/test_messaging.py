"""Unit tests for warning templates and emitters (:mod:`deprecate.messaging`)."""

from __future__ import annotations

import functools
import gc
import inspect
import logging
import re
import sys
import warnings
import weakref
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest

from deprecate import TargetMode, assert_no_warnings, deprecated
from deprecate._types import DeprecationConfig, _WrapperState
from deprecate.messaging import (
    _STREAM_DECISIONS,
    _callable_display_name,
    _consume_argument_warn_budget,
    _consume_warn_budget,
    _emit,
    _eval_skip_if,
    _raise_warn,
    _raise_warn_arguments,
    _raise_warn_callable,
    _release_warn_budget,
    _render_argument_map,
    _render_static_deprecation_message,
    _resolve_message_template_alias,
    _stream_accepts_stacklevel,
    _validate_stream,
)
from deprecate.proxy import deprecated_class, deprecated_instance
from deprecate.routine import deprecated_callable
from tests._helpers import _captured_warnings
from tests.collections.api_current.core import (
    NewCls,
    NonStringNameCallable,
    base_sum_kwargs,
    callable_adder_target,
    moduleless_function,
    nested_partial_target,
    partial_target,
)
from tests.collections.api_deprecated.core import _DEPRS_CASE_STD_ARGS
from tests.collections.api_deprecated.regressions import make_sum_deprecation_with_stream
from tests.collections.streams import (
    EqualMessageOnlyStream,
    EqualStacklevelStream,
    FlakyTypeErrorStream,
    KeywordTypeErrorStream,
    MessageNamedStacklevelRecordingStream,
    MessageOnlyRecordingStream,
    PassThroughMessageOnlyStream,
    RecordingStream,
    RuntimeSignatureStream,
    SlottedStream,
    UnhashableStream,
    UnintrospectableStream,
    make_stream_cycle,
    stream_keyword_only_stacklevel,
    stream_message_named_stacklevel,
    stream_message_only,
    stream_passthrough_message_only,
    stream_passthrough_of_narrow_wraps,
    stream_passthrough_of_passthrough,
    stream_passthrough_warn,
    stream_passthrough_with_stacklevel,
    stream_positional_only_message,
    stream_positional_only_stacklevel,
    stream_var_keyword,
    stream_var_positional_keyword_only_stacklevel,
    stream_var_positional_named_stacklevel,
    stream_with_stacklevel,
    stream_wraps_logging_warning,
)


class TestWarnBudgetRelease:
    """``_release_warn_budget`` gives back exactly the slot ``_consume_warn_budget`` claimed."""

    @pytest.mark.parametrize(
        ("reason_callable", "reason_argument"),
        [
            pytest.param(True, None, id="callable"),
            pytest.param(False, {"old": None}, id="argument"),
        ],
    )
    def test_released_slot_warns_again(
        self, reason_callable: bool, reason_argument: dict[str, str | None] | None
    ) -> None:
        """A released slot can be claimed again by the next use.

        When the ``stream`` raises (a warning filter set to ``"error"``, a failing logging sink) the caller never
        saw the notice, so the proxy returns the slot and the next access must still warn, for the proxy-wide
        counter and for a per-argument key alike.
        """
        state = _WrapperState()
        with state.lock:
            first = _consume_warn_budget(state, 1, reason_callable=reason_callable, reason_argument=reason_argument)
            _release_warn_budget(state, 1, reason_callable=reason_callable, reason_argument=reason_argument)
            again = _consume_warn_budget(state, 1, reason_callable=reason_callable, reason_argument=reason_argument)
            spent = _consume_warn_budget(state, 1, reason_callable=reason_callable, reason_argument=reason_argument)
        assert (first, again, spent) == (True, True, False)

    def test_unlimited_budget_untouched(self) -> None:
        """With ``num_warns=-1`` there is no slot to return, so the counter keeps its value.

        An unlimited budget never blocks a warning; giving a slot back must not drive the counter below what was
        actually emitted.
        """
        state = _WrapperState()
        with state.lock:
            _consume_warn_budget(state, -1, reason_callable=True)
            _release_warn_budget(state, -1, reason_callable=True)
        assert state.warned_calls == 1


class TestConsumeArgumentWarnBudget:
    """``_consume_argument_warn_budget`` returns and consumes only the arguments still under their own budget."""

    @pytest.mark.parametrize(
        ("warned_args", "num_warns", "expected", "expected_counts"),
        [
            pytest.param({}, 1, {"old_x": "x", "old_y": None}, {"old_x": 1, "old_y": 1}, id="fresh-all-named"),
            pytest.param({"old_x": 1}, 1, {"old_y": None}, {"old_x": 1, "old_y": 1}, id="spent-arg-left-out"),
            pytest.param({"old_x": 1, "old_y": 1}, 1, {}, {"old_x": 1, "old_y": 1}, id="all-spent-empty"),
            pytest.param(
                {"old_x": 5, "old_y": 5}, -1, {"old_x": "x", "old_y": None}, {"old_x": 6, "old_y": 6}, id="unlimited"
            ),
        ],
    )
    def test_returns_arguments_under_budget(
        self,
        warned_args: dict[str, int],
        num_warns: int,
        expected: dict[str, str | None],
        expected_counts: dict[str, int],
    ) -> None:
        """Only arguments under budget are returned, and only their counters move.

        A call passes two deprecated arguments, ``old_x`` (renamed) and ``old_y`` (dropped), after some earlier calls
        already spent part of the budget.  The warning built from the result must name each argument at most
        ``num_warns`` times, keep the original order, and stay empty when nothing is left to report; an unlimited
        budget names every argument and still counts each use.
        """
        state = _WrapperState(warned_args=dict(warned_args))
        with state.lock:
            named = _consume_argument_warn_budget(state, num_warns, {"old_x": "x", "old_y": None})
        assert (named, list(named), state.warned_args) == (expected, list(expected), expected_counts)


class TestCallableDisplayName:
    """``_callable_display_name`` renders ``(name, dotted_path)`` for any target object without raising."""

    @pytest.mark.parametrize(
        ("obj", "expected"),
        [
            pytest.param(
                base_sum_kwargs,
                ("base_sum_kwargs", "tests.collections.api_current.core.base_sum_kwargs"),
                id="function",
            ),
            pytest.param(NewCls.__init__, ("__init__", "tests.collections.api_current.core.__init__"), id="method"),
            pytest.param(NewCls, ("NewCls", "tests.collections.api_current.core.NewCls"), id="class"),
            pytest.param(partial_target, ("new_scale", "tests.collections.api_current.core.new_scale"), id="partial"),
            pytest.param(
                nested_partial_target,
                ("new_scale", "tests.collections.api_current.core.new_scale"),
                id="nested-partial",
            ),
            pytest.param(
                callable_adder_target,
                ("CallableAdder", "tests.collections.api_current.core.CallableAdder"),
                id="callable-instance",
            ),
            pytest.param(
                NonStringNameCallable(),
                ("NonStringNameCallable", "tests.collections.api_current.core.NonStringNameCallable"),
                id="non-string-name",
            ),
            pytest.param(max, ("max", "builtins.max"), id="builtin"),
            pytest.param(moduleless_function, ("moduleless_function", "moduleless_function"), id="module-none"),
            pytest.param(object(), ("object", "builtins.object"), id="plain-object"),
        ],
    )
    def test_renders_name_and_path(self, obj: object, expected: tuple[str, str]) -> None:
        """Each target kind maps to the name and dotted path the deprecation warning shows the caller.

        Functions, classes and builtins keep the ``module.name`` form every earlier release produced; partials are
        unwrapped to the function they wrap, objects without a string ``__name__`` are named by their type, and a
        missing module drops the ``None.`` prefix instead of rendering it.

        """
        assert _callable_display_name(obj) == expected


class TestResolveMessageTemplateAlias:
    """``_resolve_message_template_alias`` folds the deprecated ``template_mgs`` alias into ``message_template``."""

    def test_passthrough_when_alias_absent(self) -> None:
        """With no legacy ``template_mgs`` supplied, the canonical ``message_template`` value passes through silently.

        The common case: callers use the current ``message_template`` name. The resolver must return that value
        unchanged and emit no warning, so the alias machinery is invisible to code already on the new name.

        """
        with assert_no_warnings():
            resolved = _resolve_message_template_alias("keep %(source_name)s", None)
        assert resolved == "keep %(source_name)s"


class TestRaiseWarn:
    """Tests for _raise_warn — low-level helper that formats a template string and calls the stream."""

    @pytest.mark.parametrize(
        ("source", "template", "expected"),
        [
            pytest.param(
                base_sum_kwargs,
                "%(source_name)s deprecated since %(version)s",
                "base_sum_kwargs deprecated since 1.0",
                id="calls_stream_with_formatted_message",
            ),
            pytest.param(NewCls.__init__, "%(source_name)s", "NewCls", id="extracts_class_name_from_init"),
            pytest.param(
                base_sum_kwargs,
                "%(source_path)s",
                "tests.collections.api_current.core.base_sum_kwargs",
                id="source_path_contains_module_and_name",
            ),
        ],
    )
    def test_formats_source_placeholders(self, source: Callable[..., Any], template: str, expected: str) -> None:
        """The stream is called once with the source placeholders substituted.

        A custom template names the deprecated callable by ``%(source_name)s`` or by the dotted
        ``%(source_path)s``. A deprecated ``__init__`` is reported under its class name, which is what callers write.
        """
        stream = MagicMock()
        _raise_warn(stream, source, template, version="1.0")
        stream.assert_called_once()
        assert stream.call_args.args == (expected,)


class TestRaiseWarnCallable:
    """Tests for _raise_warn_callable — warning variant for deprecated callables forwarding to a replacement."""

    @pytest.mark.parametrize(
        ("target", "options", "expected"),
        [
            # A replacement is configured: the message names both callables and both versions.
            pytest.param(
                NewCls,
                {},
                "The `base_sum_kwargs` was deprecated since v1.0 in favor of"
                " `tests.collections.api_current.core.NewCls`. It will be removed in v2.0.",
                id="callable_target_uses_default_template",
            ),
            # No replacement: the no-target template, with nothing to switch to.
            pytest.param(
                None,
                {},
                "The `base_sum_kwargs` was deprecated since v1.0. It will be removed in v2.0.",
                id="none_target_uses_no_target_template",
            ),
            # A custom template overrides the built-in ones and receives the same substitutions.
            pytest.param(
                None,
                {"message_template": "custom: %(source_name)s"},
                "custom: base_sum_kwargs",
                id="custom_template_overrides_default",
            ),
        ],
    )
    def test_renders_message(self, target: Any, options: dict[str, Any], expected: str) -> None:  # noqa: ANN401
        """The message users act on is exact: what was deprecated, what replaces it and when it goes."""
        stream = MagicMock()
        _raise_warn_callable(stream, base_sum_kwargs, target, "1.0", "2.0", **options)
        stream.assert_called_once()
        assert stream.call_args.args == (expected,)


class TestRaiseWarnArguments:
    """Tests for _raise_warn_arguments — warning variant for deprecated argument renames."""

    @pytest.mark.parametrize(
        ("arguments", "options", "expected"),
        [
            # One renamed argument.
            pytest.param(
                {"old_arg": "new_arg"},
                {},
                "The `base_sum_kwargs` uses deprecated arguments: `old_arg` -> `new_arg`."
                " They were deprecated since v1.0 and will be removed in v2.0.",
                id="formats_argument_mapping",
            ),
            # Every renamed pair is listed, in mapping order.
            pytest.param(
                {"a": "x", "b": "y"},
                {},
                "The `base_sum_kwargs` uses deprecated arguments: `a` -> `x`, `b` -> `y`."
                " They were deprecated since v1.0 and will be removed in v2.0.",
                id="multiple_argument_mappings",
            ),
            # A custom template overrides the default argument-rename template.
            pytest.param(
                {"old": "new"},
                {"message_template": "map: %(argument_map)s"},
                "map: `old` -> `new`",
                id="custom_template_overrides_default",
            ),
            # ``args_mapping={"a": ""}`` keeps the old name while still warning: an arrow to an empty name would
            # read like a rename to nothing.
            pytest.param(
                {"a": ""},
                {},
                "The `base_sum_kwargs` uses deprecated arguments: `a` (kept)."
                " They were deprecated since v1.0 and will be removed in v2.0.",
                id="kept_name_renders_as_kept",
            ),
        ],
    )
    def test_renders_message(self, arguments: dict[str, str | None], options: dict[str, Any], expected: str) -> None:
        """The call-time warning lists what happens to each deprecated argument the caller passed."""
        stream = MagicMock()
        _raise_warn_arguments(stream, base_sum_kwargs, arguments, "1.0", "2.0", **options)
        stream.assert_called_once()
        assert stream.call_args.args == (expected,)


class TestRenderArgumentMap:
    """The ``%(argument_map)s`` value renders a kept (``""``-mapped) argument without an arrow to an empty name."""

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            pytest.param({"old": "new"}, "`old` -> `new`", id="rename"),
            pytest.param({"gone": None}, "`gone` -> `None`", id="drop"),
            pytest.param({"same": ""}, "`same` (kept)", id="kept"),
            pytest.param(
                {"old": "new", "gone": None, "same": ""}, "`old` -> `new`, `gone` -> `None`, `same` (kept)", id="mixed"
            ),
            pytest.param({}, "", id="empty"),
        ],
    )
    def test_renders_each_mapping_kind(self, arguments: dict[str, str | None], expected: str) -> None:
        """A rename and a drop keep the arrow form; only a ``""``-mapped argument renders as kept.

        The ``None`` rendering is pinned in the README and the guides, so only the empty-string case changes; a mixed
        mapping keeps the configured order and an empty mapping renders nothing.
        """
        assert _render_argument_map(arguments) == expected

    def test_static_message_renders_kept_name(self) -> None:
        """The PEP 702 ``__deprecated__`` string of an ``ARGS_REMAP`` config renders a ``""``-mapped name as kept.

        Type checkers and IDEs show the decoration-time message without running the code; for an argument that keeps
        its old name it must read the same as the call-time warning, not as an arrow to an empty name.
        """
        config = DeprecationConfig(
            name="old_api",
            target=TargetMode.ARGS_REMAP,
            args_mapping={"old": ""},
            deprecated_in="1.0",
            remove_in="2.0",
        )
        assert _render_static_deprecation_message(config, "old_api", "pkg.old_api") == (
            "The `old_api` uses deprecated arguments: `old` (kept)."
            " They were deprecated since v1.0 and will be removed in v2.0."
        )


class TestTemplateMgsValidation:
    """A malformed ``message_template`` is detected at decoration time, not at first call (B6)."""

    def test_unknown_placeholder_raises_at_decoration(self) -> None:
        """An unknown ``%(...)s`` key raises ``ValueError`` when ``@deprecated`` is applied — before any call."""
        with pytest.raises(ValueError, match="Invalid message_template"):
            deprecated(
                target=base_sum_kwargs, deprecated_in="0.8", remove_in="1.0", message_template="bad %(unknown_key)s"
            )(base_sum_kwargs)

    @pytest.mark.parametrize(
        ("message_template", "expected"),
        [
            # Only documented placeholders: accepted when decorating and rendered on the call.
            pytest.param(
                "`%(source_name)s` -> `%(target_name)s` since v%(deprecated_in)s",
                "`base_sum_kwargs` -> `base_sum_kwargs` since v0.8",
                id="valid_template_accepted_at_decoration",
            ),
            # A literal ``%%`` next to a mapping key is legitimate and must not trip the bare-conversion guard.
            pytest.param("100%% done: %(source_name)s", "100% done: base_sum_kwargs", id="escaped_percent_allowed"),
        ],
    )
    def test_valid_template_renders_on_call(self, message_template: str, expected: str) -> None:
        """A valid custom ``message_template`` reaches the caller as the warning text."""
        wrapper = deprecated(
            target=base_sum_kwargs, deprecated_in="0.8", remove_in="1.0", message_template=message_template
        )(base_sum_kwargs)
        with pytest.warns(FutureWarning) as caught:
            wrapper()
        assert [str(w.message) for w in caught] == [expected]

    @pytest.mark.parametrize(
        ("target", "message_template", "expected"),
        [
            pytest.param(TargetMode.NOTIFY, "%(target_path)s|%(argument_map)s", "|", id="notify"),
            pytest.param(base_sum_kwargs, "%(argument_map)s", "", id="callable"),
            pytest.param(TargetMode.ARGS_REMAP, "%(target_path)s", "", id="args-remap"),
        ],
    )
    def test_every_valid_placeholder_renders_for_each_target_shape(
        self, target: Callable[..., Any] | TargetMode, message_template: str, expected: str
    ) -> None:
        """Render valid placeholders even when the selected target mode cannot populate them.

        Custom templates are validated independently of target mode, so decoration must use empty values for
        inapplicable placeholders instead of accepting the template and then failing with ``KeyError``.
        """
        config = DeprecationConfig(
            name="old_api",
            target=target,
            args_mapping={"old": "new"} if target is TargetMode.ARGS_REMAP else None,
            deprecated_in="1.0",
            remove_in="2.0",
            message_template=message_template,
        )

        assert _render_static_deprecation_message(config, "old_api", "pkg.old_api") == expected


class TestRaiseWarnStacklevel:
    """A pass-through stream is judged by what it forwards to, so delivery through the decorator works."""

    @pytest.mark.parametrize(
        "as_partial",
        [
            pytest.param(False, id="adapter"),
            pytest.param(True, id="partial-of-adapter"),
        ],
    )
    def test_passthrough_stream_delivers_through_decorator(self, as_partial: bool) -> None:
        """A ``functools.wraps``-style pass-through around a message-only sink works as ``@deprecated(stream=...)``.

        A team wraps its message-only logging sink in a bare ``(*args, **kwargs)`` adapter and plugs the adapter in as
        ``stream=``, directly or through a ``functools.partial``. Calling the deprecated function must deliver the
        message once and still forward the call; it must not fail on every call with "unexpected keyword argument
        'stacklevel'" because the adapter's ``**kwargs`` looked as if it accepted the keyword.
        """
        stream = PassThroughMessageOnlyStream()
        deprecated_sum = make_sum_deprecation_with_stream(functools.partial(stream) if as_partial else stream)
        result = deprecated_sum(1, 2)
        actual = (result, stream.calls)
        expected = (
            3,
            [
                "The `original_sum` was deprecated since v1.0 in favor of "
                "`tests.collections.api_current.core.base_sum_kwargs`."
                " It will be removed in v2.0."
            ],
        )
        assert actual == expected


class TestStreamAcceptsStacklevel:
    """``_stream_accepts_stacklevel`` decides once, from the signature, whether a stream gets ``stacklevel=``."""

    @pytest.mark.parametrize(
        ("stream", "expected"),
        [
            pytest.param(warnings.warn, True, id="warnings-warn"),
            pytest.param(functools.partial(warnings.warn, category=FutureWarning), True, id="partial-of-warn"),
            pytest.param(
                functools.partial(functools.partial(warnings.warn, category=FutureWarning), stacklevel=2),
                True,
                id="nested-partial-of-warn",
            ),
            pytest.param(logging.warning, True, id="logging-warning"),
            pytest.param(print, False, id="print"),
            pytest.param(stream_message_only, False, id="message-only"),
            pytest.param(stream_wraps_logging_warning, False, id="wraps-of-logging-warning"),
            pytest.param(stream_with_stacklevel, True, id="stacklevel-param"),
            pytest.param(stream_positional_only_message, True, id="positional-only-message"),
            pytest.param(stream_positional_only_stacklevel, False, id="positional-only-stacklevel"),
            pytest.param(stream_keyword_only_stacklevel, True, id="keyword-only-stacklevel"),
            pytest.param(stream_var_keyword, True, id="var-keyword"),
            pytest.param(stream_var_positional_named_stacklevel, False, id="var-positional-named-stacklevel"),
            pytest.param(stream_message_named_stacklevel, False, id="message-bound-stacklevel-name"),
            pytest.param(
                stream_var_positional_keyword_only_stacklevel, True, id="var-positional-keyword-only-stacklevel"
            ),
            pytest.param(stream_passthrough_message_only, False, id="passthrough-of-message-only"),
            pytest.param(stream_passthrough_with_stacklevel, True, id="passthrough-of-stacklevel-stream"),
            pytest.param(stream_passthrough_of_passthrough, False, id="passthrough-of-passthrough"),
            pytest.param(stream_passthrough_of_narrow_wraps, False, id="passthrough-of-narrow-wraps-logging"),
            pytest.param(stream_passthrough_warn, True, id="passthrough-of-warn"),
            pytest.param(make_stream_cycle(), False, id="wrapped-cycle"),
            pytest.param(functools.partial(stream_with_stacklevel), True, id="partial-of-python-stream"),
            pytest.param(functools.partial(stream_message_only), False, id="partial-of-message-only"),
            pytest.param(
                functools.partial(stream_passthrough_message_only), False, id="partial-of-passthrough-of-message-only"
            ),
            pytest.param(
                functools.partial(stream_passthrough_with_stacklevel), True, id="partial-of-passthrough-of-stacklevel"
            ),
            pytest.param(
                functools.partial(stream_passthrough_with_stacklevel, "fixed"),
                False,
                id="partial-binding-message-of-passthrough",
            ),
            pytest.param(Mock(), True, id="mock"),
            pytest.param(UnintrospectableStream(), False, id="signature-raises"),
        ],
    )
    def test_decision_table(self, stream: Callable[..., Any], expected: bool) -> None:
        """Each supported stream shape is classified by whether it binds ``stream(msg, stacklevel=...)``.

        Users pass ``warnings.warn``, partials of it, ``logging.warning``, ``print``, mocks and hand-written
        callables as ``stream=``. Only a stream whose signature binds the positional message *and* a ``stacklevel``
        keyword may receive ``stacklevel=`` — a lone ``def sink(stacklevel)`` fails the second half, because the
        message already filled that parameter; ``warnings.warn`` and its partials are recognised by identity so the
        answer does not hinge on builtin signature support, and an unintrospectable stream is never sent the keyword.
        A stream decorated with ``functools.wraps`` is judged by its own parameters, not by the ``__wrapped__``
        callable whose metadata it copied, because the stream itself is what gets called — unless those parameters
        are just ``(*args, **kwargs)``: such a pass-through says nothing about what it forwards, so the wrapped
        callable decides (layer by layer, stopping at the first layer that declares parameters of its own). A
        ``__wrapped__`` loop cannot be resolved, so it is treated like unreadable metadata.
        """
        assert _stream_accepts_stacklevel(stream) is expected

    @pytest.mark.parametrize(
        ("stream_cls", "inspections"),
        [
            pytest.param(RecordingStream, 1, id="decision_memoised_per_stream"),
            pytest.param(UnhashableStream, 1, id="unhashable_stream_memoised_by_identity"),
            pytest.param(SlottedStream, 2, id="stream_without_weakref_support_inspected_every_time"),
        ],
    )
    def test_signature_inspection_count(
        self, monkeypatch: pytest.MonkeyPatch, stream_cls: type, inspections: int
    ) -> None:
        """A stream's signature is inspected only on the first emission whenever the decision can be memoised.

        A wrapper that emits repeated warnings can send each one to the same custom stream. A memoized capability
        check lets those calls reuse the result when the stream can be weakly referenced.

        - ``RecordingStream`` (hashable): a wrapper with ``num_warns=-1`` warns on every call, so re-inspecting its
          stream each time would add signature-introspection cost to every deprecated call. The decision is cached per
          stream object.
        - ``UnhashableStream``: a user-written callable class that defines ``__eq__`` without ``__hash__`` cannot be a
          hash-table key. The memo is keyed by identity and never hashes it, so the decision must still be correct and,
          like any other stream's, made only on the first emission.
        - ``SlottedStream``: an instance of a ``__slots__`` class has no ``__weakref__`` slot, so no weak reference can
          anchor a memo entry to it. It is classified correctly, just without memoisation: it must be re-inspected on
          each emission rather than rejected or pinned strongly.
        """
        spy = MagicMock(wraps=inspect.signature)
        monkeypatch.setattr(inspect, "signature", spy)
        stream = stream_cls()
        decisions = (_stream_accepts_stacklevel(stream), _stream_accepts_stacklevel(stream))
        assert decisions == (True, True)
        assert spy.call_count == inspections

    def test_memo_does_not_keep_stream_alive(self) -> None:
        """Dropping the last outside reference to a stream frees it and its memo entry.

        A long-lived process that builds streams dynamically — one handler per request, say — must not accumulate
        them through the decision memo; the entry goes away with the stream it describes.
        """
        stream = RecordingStream()
        _stream_accepts_stacklevel(stream)
        key, ref = id(stream), weakref.ref(stream)
        del stream
        gc.collect()
        assert (ref(), key in _STREAM_DECISIONS) == (None, False)

    def test_recycled_id_does_not_borrow_another_streams_decision(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A memo entry whose weak reference resolves to a different object is ignored and replaced.

        After a stream is garbage-collected its id can be handed to a new object. Simulate the stale entry such a
        collision would leave behind: the new stream must be classified from its own signature, not from the entry
        recorded for the object that used to live at that address.
        """
        stream, impostor = RecordingStream(), MessageOnlyRecordingStream()
        monkeypatch.setitem(_STREAM_DECISIONS, id(stream), (weakref.ref(impostor), False))
        assert _stream_accepts_stacklevel(stream) is True


class TestEmit:
    """``_emit`` writes the message to the stream exactly once and never catches what the stream raises."""

    @pytest.mark.parametrize(
        "stream_cls",
        [
            pytest.param(RecordingStream, id="stacklevel_forwarded_when_accepted"),
            pytest.param(UnhashableStream, id="unhashable_stream"),
        ],
    )
    def test_stream_receives_stacklevel_when_accepted(self, stream_cls: type[RecordingStream]) -> None:
        """A stream with a ``stacklevel`` parameter receives the message and the measured ``stacklevel`` in one call.

        A custom sink that forwards ``stacklevel`` to :func:`warnings.warn` needs the exact value so the warning
        lands on the user's line.  Called straight from this test, ``_emit`` measures ``2``: its own frame, then
        this external test frame.

        An unhashable stream that accepts ``stacklevel`` also receives it in one call. The memo uses object identity
        for weak-referenceable streams, including unhashable ones.
        """
        stream = stream_cls()
        _emit(stream, "old is deprecated")
        assert stream.calls == [("old is deprecated", {"stacklevel": 2})]

    @pytest.mark.parametrize(
        ("stream_cls", "expected_call"),
        [
            pytest.param(MessageOnlyRecordingStream, "old is deprecated", id="message-only"),
            pytest.param(
                MessageNamedStacklevelRecordingStream, "old is deprecated", id="message-bound-stacklevel-name"
            ),
            pytest.param(PassThroughMessageOnlyStream, "old is deprecated", id="passthrough-of-message-only"),
            pytest.param(UnintrospectableStream, ("old is deprecated", {}), id="signature-raises"),
        ],
    )
    def test_message_only_when_stacklevel_not_accepted(self, stream_cls: type, expected_call: object) -> None:
        """A stream that cannot (or cannot be shown to) take ``stacklevel`` receives just the message, once.

        A minimal sink without a ``stacklevel`` parameter, a sink whose only parameter is *named* ``stacklevel`` (the
        message lands in it, so passing the keyword too would raise "multiple values"), or a callable whose
        signature cannot be read, must be called a single time with the message alone — never first with
        ``stacklevel=`` and then again.
        """
        stream = stream_cls()
        _emit(stream, "old is deprecated")
        assert stream.calls == [expected_call]

    def test_equal_streams_each_receive_the_call_they_accept(self) -> None:
        """Equal-by-value streams with different signatures are each delivered to in the form they accept.

        Two sinks of the same value-object style class compare equal, yet one takes only the message and the other
        also takes ``stacklevel``. Emitting to both must reach both exactly once, not raise "unexpected keyword
        argument" because the first sink's classification was reused for the second.
        """
        message_only, with_stacklevel = EqualMessageOnlyStream(), EqualStacklevelStream()
        _emit(message_only, "old is deprecated")
        _emit(with_stacklevel, "old is deprecated")
        assert (message_only.calls, with_stacklevel.calls) == (
            ["old is deprecated"],
            [("old is deprecated", {"stacklevel": 2})],
        )

    def test_print_writes_message_once(self, capsys: pytest.CaptureFixture[str]) -> None:
        """``print`` as a stream prints the message a single time.

        ``print`` rejects ``stacklevel=`` and its signature support differs across Python versions; whichever rule
        classifies it, the outcome must be one printed line.
        """
        _emit(print, "old is deprecated")
        assert capsys.readouterr().out == "old is deprecated\n"

    def test_logging_warning_logs_once(self, caplog: pytest.LogCaptureFixture) -> None:
        """``logging.warning`` as a stream logs the message a single time.

        The recommended CI-friendly stream accepts ``stacklevel`` through ``**kwargs``; it must produce exactly one
        record per warning.
        """
        with caplog.at_level(logging.WARNING):
            _emit(logging.warning, "old is deprecated")
        assert [record.getMessage() for record in caplog.records] == ["old is deprecated"]

    def test_mock_stream_called_once(self) -> None:
        """A ``Mock`` stream is called once with the message as its first argument.

        Test suites commonly pass a ``Mock`` as ``stream=`` and assert on its calls; it must see one call.
        """
        stream = Mock()
        _emit(stream, "old is deprecated")
        assert stream.call_count == 1
        assert stream.call_args.args == ("old is deprecated",)

    @pytest.mark.parametrize(
        "stream",
        [
            pytest.param(warnings.warn, id="warnings-warn"),
            pytest.param(functools.partial(warnings.warn, category=FutureWarning), id="partial-of-warn"),
        ],
    )
    def test_warning_points_at_emit_caller(self, stream: Callable[..., Any]) -> None:
        """``_emit`` measures the level itself, so the warning is attributed to the code that called it.

        Every emitter in the package routes custom streams through ``_emit``, which walks past its own frame and
        any other ``deprecate`` frame; called straight from this test, the warning must land in this file.
        """
        with _captured_warnings() as caught:
            _emit(stream, "old is deprecated")
        assert len(caught) == 1
        assert caught[0].filename.endswith("test_messaging.py")

    @pytest.mark.parametrize(
        ("stream_cls", "message"),
        [
            pytest.param(KeywordTypeErrorStream, "unexpected keyword in handler", id="typeerror-mentions-keyword"),
            pytest.param(FlakyTypeErrorStream, "unsupported operand type", id="unrelated-typeerror"),
        ],
    )
    def test_stream_typeerror_propagates_after_one_call(self, stream_cls: type[RecordingStream], message: str) -> None:
        """A ``TypeError`` raised inside the stream propagates unchanged and the stream is not re-invoked.

        Whether the handler's own error mentions "keyword" or not, ``_emit`` must not interpret it: the decision
        about ``stacklevel`` was already made from the signature, so the only correct reaction is to let it through.
        """
        stream = stream_cls()
        with pytest.raises(TypeError, match=message):
            _emit(stream, "old is deprecated")
        assert len(stream.calls) == 1


class TestTemplateBareConversion:
    """Bare ``%``-conversions in ``message_template`` must be rejected at decoration time."""

    @pytest.mark.parametrize(
        "message_template",
        [
            # ``%s`` would silently render the whole substitution mapping into the warning.
            pytest.param("Deprecated: %s", id="bare_s_rejected"),
            pytest.param("gone %d", id="bare_conversion_raises_on_decoration"),
        ],
    )
    def test_bare_conversion_raises_on_decoration(self, message_template: str) -> None:
        """The bare-conversion guard fires when the decorator is applied, not on first call."""
        with pytest.raises(ValueError, match="bare `%`-conversion"):

            @deprecated(deprecated_in="1.0", remove_in="2.0", message_template=message_template)
            def old() -> int:
                return 1


#: ``stream`` values that are neither ``None`` nor callable; before the ``is not None`` checks the falsy ones silenced
#: warnings, and a truthy one only failed on the first warning.
_NON_CALLABLE_STREAMS = [
    pytest.param(False, id="false"),
    pytest.param(0, id="zero"),
    pytest.param("", id="empty-string"),
    pytest.param([], id="plain-list"),
    pytest.param(True, id="true"),
    pytest.param("stderr", id="stream-name"),
    pytest.param(sys.stderr, id="file-object"),
]


def _falsy_collector() -> MagicMock:
    """Return a callable stream whose truth value is false, like an empty list-based warning collector."""
    collector = MagicMock()
    collector.__bool__.return_value = False
    return collector


class TestValidateStream:
    """A ``stream`` must be ``None`` or callable, checked when the deprecation is declared."""

    @pytest.mark.parametrize(
        "stream",
        [
            pytest.param(None, id="none"),
            pytest.param(print, id="print"),
            pytest.param(_falsy_collector(), id="falsy-callable"),
        ],
    )
    def test_accepts_none_or_callable(self, stream: object) -> None:
        """``None`` and every callable pass the check, even a callable whose truth value is false."""
        _validate_stream(stream)  # no exception raised = accepted

    @pytest.mark.parametrize("stream", _NON_CALLABLE_STREAMS)
    @pytest.mark.parametrize(
        "declare",
        [
            pytest.param(lambda stream: deprecated(stream=stream, **_DEPRS_CASE_STD_ARGS), id="deprecated"),
            pytest.param(
                lambda stream: deprecated_callable(stream=stream, **_DEPRS_CASE_STD_ARGS), id="deprecated_callable"
            ),
            pytest.param(lambda stream: deprecated_class(stream=stream, **_DEPRS_CASE_STD_ARGS), id="deprecated_class"),
            pytest.param(
                lambda stream: deprecated_instance({"level": 1}, stream=stream, **_DEPRS_CASE_STD_ARGS),
                id="deprecated_instance",
            ),
        ],
    )
    def test_factories_reject_before_decorating(self, declare: Callable[[object], object], stream: object) -> None:
        """Every function and proxy factory raises when it is called, before any source is decorated or warned about.

        A library declares a deprecation with an invalid ``stream`` at import time, for example ``stream=False`` to
        silence it. The error must surface there, naming the value and the silencing option, not on the first call or
        attribute access of the deprecated API. The wrong ``stream`` is the only mistake in the declaration, so no
        warning comes before the error.
        """
        named = re.escape(f"{stream!r} ({type(stream).__name__})")
        message = rf"^`stream` must be a callable or None, got {named}\. Pass `stream=None`"
        with _captured_warnings() as caught, pytest.raises(TypeError, match=message):
            declare(stream)
        assert caught == []


class TestFailingStreamMetadata:
    """Metadata failures must not prevent delivery to a usable stream."""

    @pytest.mark.parametrize("fail", [False, True])
    def test_delivers_once_despite_descriptor_error(self, fail: bool) -> None:
        """Fall back to a message-only call while preserving callback failures.

        A user-defined stream may expose dynamic signature metadata that raises even
        though the callback works. Its real callback error must still reach the caller.
        """
        stream = RuntimeSignatureStream(fail=fail)
        if fail:
            with pytest.raises(RuntimeError, match="^callback failed$"):
                _emit(stream, "old is deprecated")
        else:
            _emit(stream, "old is deprecated")
        assert stream.calls == [("old is deprecated", {})]


class TestEvalSkipIf:
    """The one ``skip_if`` evaluation shared by the callable wrappers and the deprecation proxy."""

    @pytest.mark.parametrize(
        ("skip_if", "expected"),
        [
            pytest.param(True, True, id="static-true"),
            pytest.param(False, False, id="static-false"),
            pytest.param(1, True, id="truthy-static-value"),
            pytest.param(lambda: True, True, id="callable-true"),
            pytest.param(lambda: False, False, id="callable-false"),
        ],
    )
    def test_returns_evaluated_condition(self, skip_if: Any, expected: bool) -> None:  # noqa: ANN401
        """A static value is converted with ``bool()`` and a callable is invoked, each giving a strict ``bool``.

        A library gates its deprecation on a feature flag, either fixed at import time or read from configuration on
        every call; both forms must switch the deprecation machinery off exactly when they evaluate truthy.
        """
        assert _eval_skip_if(skip_if) is expected

    def test_non_bool_callable_result_raises(self) -> None:
        """A callable returning anything but a ``bool`` raises ``TypeError`` naming the returned type.

        A flag reader that returns ``1`` or a string by mistake would otherwise be treated as truthy and silently
        disable the warning; the error names the offending type instead.
        """
        with pytest.raises(TypeError, match=r"^User function 'skip_if' shall return bool, but got: <class 'int'>$"):
            _eval_skip_if(lambda: 1)  # type: ignore[arg-type, return-value]
