"""Unit tests for the docstring injection helpers in :mod:`deprecate.docstring.inject`."""

import sys
from typing import Union, cast
from unittest import mock

import pytest

from deprecate import TargetMode, deprecated
from deprecate._types import DeprecationConfig, _DeprecatedCallable
from deprecate.docstring.inject import (
    _annotate_google_style_arg,
    _annotate_sphinx_style_arg,
    _build_arg_deprecation_note,
    _find_google_arg_line,
    _find_google_args_section,
    _get_google_arg_indents,
    _has_deprecation_block,
    _update_docstring_with_deprecation,
    find_docstring_insertion_index,
    is_numpy_underline,
    normalize_docstring_style,
)


class TestDocstringStyleValidation:
    """Validation for ``docstring_style`` values."""

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param({"update_docstring": True, "remove_in": "2.0"}, id="invalid_style_raises_value_error"),
            pytest.param({}, id="invalid_style_raises_even_without_update_docstring"),
        ],
    )
    def test_invalid_docstring_style_raises(self, options: dict) -> None:
        """Unsupported ``docstring_style`` values fail at decoration time, whether or not the docstring is updated."""
        with pytest.raises(ValueError, match="Invalid `docstring_style` value"):

            @deprecated(
                target=TargetMode.NOTIFY,
                deprecated_in="1.0",
                docstring_style="unsupported-style",  # type: ignore[arg-type, unused-ignore]
                **options,
            )
            def some_func() -> None:
                """A function."""

    @pytest.mark.parametrize(
        ("style", "expected"),
        [
            pytest.param("RST", "rst", id="RST"),
            pytest.param("MKDOCS", "mkdocs", id="MKDOCS"),
            pytest.param("Markdown", "mkdocs", id="Markdown"),
            pytest.param("MkDocs", "mkdocs", id="MkDocs"),
            pytest.param("AUTO", "mkdocs", id="AUTO"),
            pytest.param("Auto", "mkdocs", id="Auto"),
        ],
    )
    @mock.patch.dict("os.environ", {"DEPRECATE_DOCSTRING_STYLE": "mkdocs"})
    def test_case_insensitive_normalization(self, style: str, expected: str) -> None:
        """``docstring_style`` values are matched case-insensitively.

        The environment asks for MkDocs, so ``auto`` resolves to it while an explicit ``RST`` still wins.
        """
        assert normalize_docstring_style(style) == expected

    @mock.patch.object(sys, "argv", ["pytest"])
    def test_auto_style_resolves_to_rst_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``"auto"`` resolves to ``"rst"`` when no env var is set and argv is not mkdocs."""
        monkeypatch.delenv("DEPRECATE_DOCSTRING_STYLE", raising=False)
        monkeypatch.delitem(sys.modules, "mkdocs", raising=False)
        result = normalize_docstring_style("auto")
        assert result == "rst"

    @pytest.mark.parametrize(
        ("env_style", "program"),
        [
            pytest.param("mkdocs", "pytest", id="env_var_mkdocs"),
            pytest.param("rst", "/usr/local/bin/mkdocs", id="env_var_rst"),
        ],
    )
    def test_auto_style_env_var_overrides_detection(
        self, monkeypatch: pytest.MonkeyPatch, env_style: str, program: str
    ) -> None:
        """``DEPRECATE_DOCSTRING_STYLE`` forces the format even when the program name points to the other one."""
        monkeypatch.setenv("DEPRECATE_DOCSTRING_STYLE", env_style)
        monkeypatch.setattr(sys, "argv", [program])
        assert normalize_docstring_style("auto") == env_style

    @mock.patch.object(sys, "argv", ["/usr/local/bin/mkdocs", "build"])
    def test_auto_style_detects_mkdocs_from_argv(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``sys.argv[0]`` containing ``mkdocs`` resolves ``"auto"`` to ``"mkdocs"``."""
        monkeypatch.delenv("DEPRECATE_DOCSTRING_STYLE", raising=False)
        assert normalize_docstring_style("auto") == "mkdocs"

    def test_update_docstring_idempotent(self) -> None:
        """Calling ``_update_docstring_with_deprecation`` twice must not duplicate the notice."""

        @deprecated(target=TargetMode.NOTIFY, deprecated_in="1.0", update_docstring=True, docstring_style="rst")
        def some_func() -> None:
            """A function."""

        original_doc = some_func.__doc__
        assert original_doc is not None
        assert original_doc.count(".. deprecated:: 1.0") == 1
        _update_docstring_with_deprecation(some_func)
        assert some_func.__doc__ == original_doc

    def test_idempotency_guard_no_false_positive_on_version_prefix(self) -> None:
        """Guard must not suppress injection when the docstring mentions a longer version.

        ``deprecated_in="1"`` should inject ``.. deprecated:: 1`` even when the
        existing docstring contains ``.. deprecated:: 1.0`` in prose — the "1"
        string is a substring of "1.0" so a naive ``in`` check would cause a
        false positive.

        """

        @deprecated(target=TargetMode.NOTIFY, deprecated_in="1", update_docstring=True, docstring_style="rst")
        def some_func() -> None:
            """Summary.

            See also .. deprecated:: 1.0 handling.

            """

        assert some_func.__doc__ is not None
        lines = [line.strip() for line in some_func.__doc__.splitlines()]
        assert ".. deprecated:: 1" in lines


class TestNumpyUnderlineDetection:
    """Tests for NumPy section underline detection helper."""

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ("---", True),
            ("----------", True),
            (" -- ", False),
            ("===", False),
            ("abc", False),
            ("--", False),
        ],
    )
    def test_is_numpy_underline(self, line: str, expected: bool) -> None:
        """Underline helper should accept only 3+ dashes."""
        assert is_numpy_underline(line) is expected


class TestDocstringInsertionIndex:
    """Tests for Google/NumPy insertion index detection."""

    @pytest.mark.parametrize(
        ("lines", "expected"),
        [
            # Google headers match case-insensitively with surrounding whitespace.
            pytest.param(["Summary", "", "  ArGs:  ", "    a: value"], 2, id="google_header_whitespace_and_case"),
            # A NumPy header counts only when a dashed underline follows it.
            pytest.param(["Summary", "", "Parameters", "----------", "a : int"], 2, id="numpy_header_with_underline"),
            pytest.param(["Summary", "", "Parameters", "a : int"], 4, id="numpy_header_without_underline"),
            # A header word on the final line must not index past the end.
            pytest.param(["Summary", "Parameters"], 2, id="boundary_header_last_line"),
        ],
    )
    def test_insertion_index(self, lines: list[str], expected: int) -> None:
        """The notice goes before the first section header, or at the end when there is none."""
        assert find_docstring_insertion_index(lines) == expected


class TestDocstringStyleOutput:
    """Verify each docstring style alias produces the correct notice format.

    The inline ``@deprecated`` decorator is parametrize-coupled (``docstring_style=style`` resolves from the parametrize
    fixture), so it cannot be moved to :mod:`tests.collections.api_deprecated.core` without losing the per-case
    configuration. This is one of the CONTRIBUTING three-layer-rule exceptions.
    """

    @pytest.mark.parametrize(
        ("style", "notice"),
        [
            pytest.param("rst", ".. deprecated:: 1.0", id="rst"),
            pytest.param("mkdocs", '!!! warning "Deprecated in 1.0"', id="mkdocs"),
            pytest.param("markdown", '!!! warning "Deprecated in 1.0"', id="markdown"),
        ],
    )
    def test_notice_inserted_before_google_args_for_style(self, style: str, notice: str) -> None:
        """The notice of the chosen style, and only that one, is placed before ``Args:``.

        A project documents a Google-style function and picks one of the supported notice styles: ``rst``, ``mkdocs``
        or its ``markdown`` alias. Readers must see the deprecation before the parameter list, in the format their
        documentation engine renders.

        """

        @deprecated(target=None, deprecated_in="1.0", update_docstring=True, docstring_style=style)  # type: ignore[arg-type, unused-ignore]
        def _fn(x: int) -> None:
            """Summary.

            Args:
                x: A value.

            """

        assert _fn.__doc__ == f"Summary.\n\n{notice}\n\nArgs:\n    x: A value."


class TestBuildArgDeprecationNote:
    """Tests for _build_arg_deprecation_note — builds the inline arg-deprecation string."""

    @pytest.mark.parametrize(
        ("new_arg", "deprecated_in", "remove_in", "expected"),
        [
            pytest.param(
                None, "1.8", "1.9", "Deprecated since v1.8 — no longer used. Will be removed in v1.9.", id="removed_arg"
            ),
            pytest.param(
                "new_arg",
                "1.8",
                "1.9",
                "Deprecated since v1.8 — use `new_arg` instead. Will be removed in v1.9.",
                id="renamed_arg",
            ),
            pytest.param(
                None, "", "2.0", "Deprecated — no longer used. Will be removed in v2.0.", id="no_deprecated_in"
            ),
            pytest.param(None, "1.8", "", "Deprecated since v1.8 — no longer used.", id="no_remove_in"),
        ],
    )
    def test_note_text(self, new_arg: Union[str, None], deprecated_in: str, remove_in: str, expected: str) -> None:
        """The note says what happened to the argument, and an empty version drops only its own clause."""
        assert _build_arg_deprecation_note(new_arg, deprecated_in, remove_in) == expected


class TestHasDeprecationBlock:
    """Tests for _has_deprecation_block — detects already-injected notices."""

    def test_empty_block_lines_returns_false(self) -> None:
        """Empty block_lines triggers fast-return False regardless of doc_lines content."""
        assert not _has_deprecation_block(["some content", "more content"], [])


class TestFindGoogleArgLine:
    """Tests for _find_google_arg_line — locates an arg entry inside a Google-style Args section."""

    def test_prefix_collision_not_matched(self) -> None:
        """'lr' must not match 'lr_decay' — the boundary character check must reject the prefix.

        The longer name is documented first, so a plain prefix match would annotate the wrong argument.
        """
        lines = [
            "    Args:",
            "        lr_decay (float): Decay factor.",
            "        lr (float): Learning rate.",
        ]
        section_start, section_indent = _find_google_args_section(lines)
        arg_indent, _ = _get_google_arg_indents(lines, section_start, section_indent)
        idx = _find_google_arg_line(lines, section_start, section_indent, arg_indent, "lr")
        assert idx == 2
        idx_decay = _find_google_arg_line(lines, section_start, section_indent, arg_indent, "lr_decay")
        assert idx_decay == 1


class TestAnnotateGoogleStyleArg:
    """Tests for _annotate_google_style_arg — injects a note into a Google-style Args: section."""

    @pytest.mark.parametrize(
        ("lines", "arg_name", "found", "inserted_at"),
        [
            pytest.param(
                ["Summary.", "", "    Args:", "        my_arg (int): Description.", "    "],
                "my_arg",
                True,
                4,
                id="found_and_inserts_note",
            ),
            # The note follows the existing continuation lines instead of splitting the description.
            pytest.param(
                ["    Args:", "        my_arg (int): First line.", "            Continuation line.", "    "],
                "my_arg",
                True,
                3,
                id="note_placed_after_continuation_lines",
            ),
            # Only the matched entry is annotated.
            pytest.param(
                ["    Args:", "        alpha (int): First arg.", "        beta (str): Second arg.", "    "],
                "beta",
                True,
                3,
                id="multiple_args_only_target_annotated",
            ),
            # Nothing to annotate: the lines come back unchanged.
            pytest.param(["    Args:", "        other (int): desc.", "    "], "missing", False, None, id="not_found"),
            pytest.param(["Summary.", "", "No args here."], "x", False, None, id="no_args_section"),
        ],
    )
    def test_annotates_matching_entry(
        self, lines: list[str], arg_name: str, found: bool, inserted_at: Union[int, None]
    ) -> None:
        """The note lands on a continuation-indented line at the end of the named argument's entry."""
        expected = list(lines)
        if inserted_at is not None:
            expected.insert(inserted_at, "            Note.")
        assert _annotate_google_style_arg(lines, arg_name, "Note.") == (expected, found)


class TestAnnotateSphinxStyleArg:
    """Tests for _annotate_sphinx_style_arg — injects a note under a Sphinx :param: field."""

    @pytest.mark.parametrize(
        ("lines", "arg_name", "found", "inserted_at"),
        [
            pytest.param(
                ["Summary.", "", ":param my_arg: Description.", ":returns: Result."],
                "my_arg",
                True,
                3,
                id="found_and_inserts_note",
            ),
            # The ``:param SomeType arg_name:`` form.
            pytest.param([":param int my_arg: Description.", ":returns: Result."], "my_arg", True, 1, id="typed_param"),
            # The note follows the existing indented continuation text.
            pytest.param(
                [":param my_arg: First line.", "    Continued here.", ":returns: val."],
                "my_arg",
                True,
                2,
                id="note_placed_after_multiline_param",
            ),
            pytest.param([":param other: desc.", ":returns: val."], "missing", False, None, id="not_found"),
        ],
    )
    def test_annotates_matching_field(
        self, lines: list[str], arg_name: str, found: bool, inserted_at: Union[int, None]
    ) -> None:
        """The note lands as an indented continuation of the named ``:param:`` field."""
        expected = list(lines)
        if inserted_at is not None:
            expected.insert(inserted_at, "    Note.")
        assert _annotate_sphinx_style_arg(lines, arg_name, "Note.") == (expected, found)


class TestUpdateDocstringIdempotent:
    """_update_docstring_with_deprecation called twice must not duplicate the inline note."""

    @pytest.mark.parametrize(
        "docstring",
        [
            pytest.param("Do something.\n\nArgs:\n    old: Old argument.\n", id="google_style"),
            pytest.param("Do something.\n\n:param old: Old argument.\n:returns: Result.\n", id="sphinx_style"),
        ],
    )
    def test_double_call_deduplicates(self, docstring: str) -> None:
        """Two consecutive calls annotate the deprecated argument exactly once.

        Docstring updating may run more than once on the same function. Updating a function whose deprecated argument
        ``old`` is documented twice must leave a single "Deprecated since v1.0" note, so the rendered docs never repeat
        the same warning.

        """

        def my_fn(old: str = "") -> str:
            return old

        my_fn.__doc__ = docstring
        config = DeprecationConfig(
            deprecated_in="1.0", remove_in="2.0", target=TargetMode.ARGS_REMAP, args_mapping={"old": None}
        )
        cast(_DeprecatedCallable, my_fn).__deprecation_config__ = config
        _update_docstring_with_deprecation(my_fn)
        _update_docstring_with_deprecation(my_fn)
        assert my_fn.__doc__ is not None
        assert my_fn.__doc__.count("Deprecated since v1.0") == 1
