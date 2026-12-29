"""Unit tests for private helpers in deprecate.utils."""

import inspect
import warnings
from collections.abc import Callable
from typing import Any, Optional, cast

import pytest

from deprecate import assert_no_warnings
from deprecate.utils import (
    _partial_chain,
    _remap_kwargs,
    _SigFacts,
    _signature_facts,
    _warns_repr,
    get_func_arguments_types_defaults,
    void,
)
from tests._helpers import _captured_warnings
from tests.collections.api_current.core import (
    HostileSignatureCallable,
    RequiredPositionalOnlyTarget,
    every_parameter_kind_target,
)
from tests.collections.conditional import SKIP_CALLS, counted_settings
from tests.collections.streams import UnintrospectableStream

#: Not callable, so ``inspect.signature`` raises ``TypeError`` for it.
_NON_CALLABLE = cast(Callable[..., Any], 42)

#: ``args_mapping`` with one rename and one drop (``None``) entry, shared by the ``_remap_kwargs`` tests.
_RENAME_AND_DROP = {"old": "new", "gone": None}


class TestPartialChain:
    """Unwrapping ``functools.partial`` layers for warning display names."""

    def test_proxy_is_not_a_partial_without_evaluating_skip(self) -> None:
        """Classify a conditional proxy as no partial without running its ``skip_if``.

        A warning that names a proxy target unwraps partial layers first. Asking a proxy whether it is a partial
        through ``isinstance`` would read its ``__class__``, which evaluates the user's condition on every warning.
        """
        SKIP_CALLS.clear()

        layers = _partial_chain(counted_settings)

        assert layers == ()
        assert SKIP_CALLS == []


class TestRemapKwargs:
    """Tests for _remap_kwargs, the one ``args_mapping`` rename shared by the decorator and the proxy."""

    def test_renames_and_drops(self) -> None:
        """A deprecated name is renamed, a ``None``-mapped name is dropped and other keywords pass through.

        This is the everyday migration: the caller still uses the old keyword, the mapping retires another one
        entirely, and unrelated keywords must reach the callee untouched, without any collision warning.
        """
        kwargs = {"old": 1, "gone": 2, "keep": 3}
        with assert_no_warnings():
            result = _remap_kwargs(_RENAME_AND_DROP, kwargs, name="old_func", stream=warnings.warn)
        assert result == {"new": 1, "keep": 3}
        assert kwargs == {"old": 1, "gone": 2, "keep": 3}

    @pytest.mark.parametrize(
        "kwargs",
        [
            pytest.param({"new": 6, "old": 5}, id="new-first"),
            pytest.param({"old": 5, "new": 6}, id="old-first"),
        ],
    )
    def test_explicit_new_name_wins(self, kwargs: dict[str, int]) -> None:
        """When both the old and the new name are passed, the new value wins and one ``UserWarning`` names the pair.

        A half-migrated caller passes both names; the keyword order must not decide the outcome, and the warning
        must point at the line that made the call.
        """
        with _captured_warnings() as caught:
            result = _remap_kwargs(_RENAME_AND_DROP, kwargs, name="old_func", stream=warnings.warn)
        assert result == {"new": 6}
        assert [str(w.message) for w in caught] == [
            "Both `old` (deprecated) and `new` were supplied to `old_func()`; `old` is ignored."
        ]
        assert caught[0].category is UserWarning
        assert caught[0].filename == __file__

    def test_silent_without_stream(self) -> None:
        """``stream=None`` resolves a collision the same way but emits no warning.

        A wrapper silenced with ``stream=None``, or a second rename of keywords whose collision was already
        reported, must not warn again.
        """
        with assert_no_warnings():
            result = _remap_kwargs(_RENAME_AND_DROP, {"old": 5, "new": 6}, name="old_func", stream=None)
        assert result == {"new": 6}

    @pytest.mark.parametrize(
        ("mapping", "kwargs", "expected"),
        [
            # "" alone: the deprecated name stays as it is.
            pytest.param({"kept": ""}, {"kept": 1, "keep": 2}, {"kept": 1, "keep": 2}, id="keep-only"),
            # "" next to a rename and a drop: each entry is resolved on its own.
            pytest.param(
                {"kept": "", "old": "new", "gone": None},
                {"kept": 1, "old": 2, "gone": 3},
                {"kept": 1, "new": 2},
                id="keep-beside-rename-and-drop",
            ),
        ],
    )
    def test_empty_string_keeps_old_name(
        self, mapping: dict[str, Optional[str]], kwargs: dict[str, int], expected: dict[str, int]
    ) -> None:
        """A key mapped to ``""`` keeps its old name instead of being renamed or dropped.

        A library that retires a keyword's deprecation warning but not the keyword itself maps it to ``""``; the
        caller's value must still reach the callee under the original name, without any collision warning.
        """
        with assert_no_warnings():
            result = _remap_kwargs(mapping, kwargs, name="old_func", stream=warnings.warn)
        assert result == expected

    def test_empty_mapping_returns_copy(self) -> None:
        """An empty mapping returns an equal but separate dict.

        Callers merge ``args_extra`` into the result, so it must never alias the keyword dict they passed in.
        """
        kwargs = {"keep": 1}
        result = _remap_kwargs({}, kwargs, name="old_func", stream=warnings.warn)
        assert result == kwargs
        assert result is not kwargs

    def test_name_mapped_to_itself_keeps_position(self) -> None:
        """Keep the caller's keyword order when a mapping names an argument as its own replacement.

        A function builds table columns from its keywords, and its mapping still lists an argument that was never
        renamed. The entry changes nothing, so the columns must stay in the order the caller wrote.
        """
        result = _remap_kwargs({"price": "price"}, {"price": 1, "size": 2}, name="old_func", stream=None)
        assert list(result.items()) == [("price", 1), ("size", 2)]


class TestSignatureFacts:
    """Tests for _signature_facts, the one reader of a callable's signature at decoration time."""

    def test_classifies_every_parameter_kind(self) -> None:
        """One read reports names, kinds, order and defaults of a signature carrying every parameter kind.

        The decorator and the proxy derive all their call-time data (positional splits, ``*args`` forwarding,
        keyword validation) from these facts instead of inspecting the same signature again, so a target that mixes
        positional-only, positional-or-keyword, ``*args``, keyword-only and ``**kwargs`` parameters must come back
        fully and correctly classified.
        """
        actual = _signature_facts(every_parameter_kind_target)
        expected = _SigFacts(
            names=frozenset({"a", "b", "rest", "c", "d", "extra"}),
            positional_names=("a", "b"),
            positional_only=frozenset({"a"}),
            order=("a", "b", "rest", "c", "d", "extra"),
            var_positional=True,
            var_keyword=True,
            defaults={"b": 2, "d": 4},
            var_positional_index=2,
        )
        assert actual == expected

    def test_class_reports_constructor_without_self(self) -> None:
        """A class reports its constructor parameters, ``self`` excluded.

        ``deprecated_class`` reads the constructor of the active class to find positional-only parameters that a
        remapped keyword must be passed to positionally; ``self`` is supplied by Python and must not appear.
        """
        facts = _signature_facts(RequiredPositionalOnlyTarget)
        assert facts.order == ("new_val",)
        assert facts.positional_only == frozenset({"new_val"})
        assert facts.defaults == {}

    @pytest.mark.parametrize(
        ("obj", "error"),
        [
            pytest.param(UnintrospectableStream(), ValueError, id="no-signature"),
            pytest.param(_NON_CALLABLE, TypeError, id="non-callable"),
        ],
    )
    def test_unreadable_signature_raises(self, obj: Callable[..., Any], error: type[Exception]) -> None:
        """An unreadable signature raises the error ``inspect.signature`` raises.

        The decorator rejects a source whose signature it cannot read, so the strict default must surface the
        original ``TypeError`` or ``ValueError`` instead of silently describing a callable with no parameters.
        """
        with pytest.raises(error):
            _signature_facts(obj)

    @pytest.mark.parametrize(
        "obj",
        [
            pytest.param(UnintrospectableStream(), id="no-signature"),
            pytest.param(_NON_CALLABLE, id="non-callable"),
        ],
    )
    def test_empty_on_error_returns_empty_facts(self, obj: Callable[..., Any]) -> None:
        """``empty_on_error=True`` turns an unreadable signature into empty facts.

        A forwarding target or a proxied class constructor that cannot be inspected (a C-level callable, a hostile
        metaclass) must not break decoration: those callers treat it as having no positional-only parameters.
        """
        assert _signature_facts(obj, empty_on_error=True) == _SigFacts()

    def test_empty_on_error_keeps_other_errors(self) -> None:
        """Only ``TypeError`` and ``ValueError`` are swallowed; any other signature error propagates.

        A ``__signature__`` descriptor raising ``RuntimeError`` is a bug in the inspected object, not an
        unsupported signature, so it must reach the caller as it does from ``inspect.signature`` itself.
        """
        with pytest.raises(RuntimeError, match="deliberately unreadable"):
            _signature_facts(HostileSignatureCallable(), empty_on_error=True)


class TestWarnsRepr:
    """Tests for _warns_repr — converts caught WarningMessage records to string representations."""

    def test_preserves_order_for_multiple_warnings(self) -> None:
        """Captured records become their messages, in emission order.

        ``assert_no_warnings`` lists what it caught in its failure message; the list must read in the order the
        warnings fired.
        """
        with _captured_warnings() as caught:
            warnings.warn("first", UserWarning)
            warnings.warn("second", FutureWarning)

        assert [str(message) for message in _warns_repr(caught)] == ["first", "second"]


class TestVoid:
    """Tests for void() — the decorator companion that silences IDE/mypy unused-argument warnings."""

    @pytest.mark.parametrize(
        ("args", "kwargs"),
        [
            pytest.param((), {}, id="no_args"),
            pytest.param((1, "two", 3.0), {}, id="positional_args"),
            pytest.param((), {"x": 1, "label": "hello"}, id="keyword_args"),
            pytest.param((42,), {"key": "value", "flag": True}, id="mixed_args"),
        ],
    )
    def test_returns_none(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        """``void()`` accepts whatever a stub body hands it and returns None."""
        assert void(*args, **kwargs) is None


def _partly_annotated(x: int, y: str = "hello", z=42) -> None:  # type: ignore[no-untyped-def]  # noqa: ANN001
    """Signature with a required, an annotated-with-default and an unannotated parameter."""


def _without_params() -> None:
    """Signature with no parameters."""


def _with_variadics(a: int, b: str = "x", *args: int, **kwargs: int) -> None:
    """Signature whose ``*args`` / ``**kwargs`` must not be listed."""


_EMPTY = inspect.Parameter.empty


class TestGetFuncArgumentsTypesDefaults:
    """Tests for get_func_arguments_types_defaults — extracts (name, annotation, default) triples."""

    @pytest.mark.parametrize(
        ("func", "expected"),
        [
            # A missing default or annotation is reported as ``inspect.Parameter.empty``.
            pytest.param(
                _partly_annotated,
                [("x", int, _EMPTY), ("y", str, "hello"), ("z", _EMPTY, 42)],
                id="extracts_names_types_and_defaults",
            ),
            pytest.param(_without_params, [], id="no_params_returns_empty_list"),
            # The helper backs caller-argument validation: leaking the VAR_POSITIONAL / VAR_KEYWORD names into that
            # check made a forwarded call raise a raw ``TypeError`` instead of the curated message.
            pytest.param(
                _with_variadics,
                [("a", int, _EMPTY), ("b", str, "x")],
                id="excludes_var_positional_and_var_keyword",
            ),
        ],
    )
    def test_lists_named_parameters(self, func: Callable[..., Any], expected: list[tuple[str, Any, Any]]) -> None:
        """Every concrete named parameter is returned in signature order."""
        assert get_func_arguments_types_defaults(func) == expected
