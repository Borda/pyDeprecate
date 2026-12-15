"""Unit tests for the static reader's scope helpers."""

import ast
from pathlib import Path

import pytest

from deprecate._gaps import _GapKind
from deprecate._static.scope import _written_names
from tests.unittests.static._helpers import _DEP, _EXPIRED, _read_package, _write

_REBIND_OLD = "setattr(sys.modules[__name__], 'old', None)"


class TestWrittenNames:
    """``_written_names`` reports the names a statement writes when it runs, not those a function body could write."""

    @pytest.mark.parametrize(
        ("source", "names", "computed"),
        [
            pytest.param(
                "try:\n    def helper():\n        globals()['old'] = None\nexcept ImportError:\n    pass\n",
                ["helper"],
                False,
                id="literal-key-in-function-body",
            ),
            pytest.param(
                "try:\n    def helper():\n        globals().update(old=None)\nexcept ImportError:\n    pass\n",
                ["helper"],
                False,
                id="computed-key-in-function-body",
            ),
            pytest.param(
                "try:\n    async def helper():\n        globals()[key] = None\nexcept ImportError:\n    pass\n",
                ["helper"],
                False,
                id="computed-key-in-async-function-body",
            ),
            pytest.param(
                "try:\n    hook = lambda: globals().update(old=None)\nexcept ImportError:\n    pass\n",
                ["hook"],
                False,
                id="computed-key-in-lambda-body",
            ),
            pytest.param(
                "if flag:\n    def helper(arg=globals().update(old=None)): pass\n",
                ["helper"],
                True,
                id="computed-key-in-default-value",
            ),
            pytest.param(
                "if flag:\n    @globals().update(old=None)\n    def helper(): pass\n",
                ["helper"],
                True,
                id="computed-key-in-decorator",
            ),
            pytest.param(
                "if flag:\n    def helper() -> globals().update(old=None): pass\n",
                ["helper"],
                True,
                id="computed-key-in-annotation",
            ),
            pytest.param(
                "if flag:\n    class Helper:\n        globals()['old'] = None\n",
                ["Helper", "old"],
                False,
                id="literal-key-in-class-body",
            ),
            pytest.param(
                "if flag:\n    class Helper:\n        globals().update(old=None)\n",
                ["Helper"],
                True,
                id="computed-key-in-class-body",
            ),
        ],
    )
    def test_executed_writes_only(self, source: str, names: list[str], computed: bool) -> None:
        """A write inside a function body is left out, while one run by the definition itself is kept.

        A module guards a helper definition with a conditional block. The helper's body only runs when somebody calls
        it, whereas its decorators, defaults, annotations and an enclosing class body run when the block does.
        """
        assert _written_names(stmt=ast.parse(source).body[0]) == (names, computed)

    @pytest.mark.parametrize(
        ("expression", "conditional"),
        [
            pytest.param(f"[{_REBIND_OLD} for x in ()]", True, id="list-element"),
            pytest.param(f"{{{_REBIND_OLD} for x in ()}}", True, id="set-element"),
            pytest.param(f"{{{_REBIND_OLD}: x for x in ()}}", True, id="dict-key"),
            pytest.param(f"{{x: {_REBIND_OLD} for x in ()}}", True, id="dict-value"),
            pytest.param(f"[x for x in () if {_REBIND_OLD}]", True, id="filter"),
            pytest.param(f"[y for x in () for y in ({_REBIND_OLD} or ())]", True, id="later-iterable"),
            pytest.param(f"[x for x in ({_REBIND_OLD} or ())]", False, id="first-iterable"),
            pytest.param(f"False and [x for x in ({_REBIND_OLD} or ())]", True, id="guarded-first-iterable"),
        ],
    )
    def test_comprehension_marks_skippable_writes(self, expression: str, conditional: bool) -> None:
        """Only the first iterable always runs when a comprehension executes.

        A module replaces an old export while collecting items. An empty input skips list and set elements, dict keys
        and values, filters and later iterables. A short circuit can skip even the first iterable.
        """
        uncertain: set[str] = set()
        names, computed = _written_names(ast.parse(expression).body[0], uncertain=uncertain)
        assert "old" in names
        assert not computed
        assert uncertain == ({"old"} if conditional else set())

    def test_empty_comprehension_reports_possible_rebind(self, tmp_path: Path) -> None:
        """The static audit reports a gap when a comprehension might leave a deprecated export live.

        A package replaces an old export for each registered plugin while building a default argument. With no
        plugins installed, the default is empty and callers still see the deprecated function.
        """
        source = (
            f"import sys\n{_DEP}@{_EXPIRED}\ndef old(): pass\n"
            f"def configure(plugins=[{_REBIND_OLD} for plugin in ()]): pass\n"
        )
        wrappers, gaps = _read_package(_write(tmp_path, {"__init__.py": source}))
        assert wrappers == []
        assert [gap.kind for gap in gaps] == [_GapKind.STATIC_UNRESOLVED]
        assert "`old` may be rebound" in gaps[0].detail
