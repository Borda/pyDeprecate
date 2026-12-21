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
            pytest.param("def helper(arg=(old := None)): pass", ["helper", "old"], False, id="walrus-in-default-value"),
            pytest.param("items = ((lambda: (old := None))() for _ in (0,))", ["items"], False, id="walrus-in-lambda"),
            pytest.param(
                "items = ((lambda arg=(old := None): arg)() for _ in (0,))",
                ["items", "old"],
                False,
                id="walrus-in-lambda-default",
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
            pytest.param("((old := None) for x in (0,))", True, id="generator-body"),
            pytest.param("(x for x in (old := (0,)))", False, id="generator-first-iterable"),
            pytest.param(f"2 < 1 < {_REBIND_OLD}", True, id="later-comparator"),
            pytest.param(f"1 < {_REBIND_OLD}", False, id="first-comparator"),
            pytest.param(f"{_REBIND_OLD} < 1 < 2", False, id="compared-left-operand"),
            pytest.param("def helper(arg=(old := None)): pass", False, id="walrus-in-default"),
            pytest.param("def helper(arg=flag and (old := None)): pass", True, id="guarded-walrus-in-default"),
        ],
    )
    def test_marks_skippable_writes(self, expression: str, conditional: bool) -> None:
        """Only the first iterable always runs when a comprehension executes, and a short circuit skips later operands.

        A module replaces an old export while collecting items. An empty input skips list and set elements, dict keys
        and values, filters and later iterables. A generator runs its body only when something consumes it. A short
        circuit can skip even the first iterable, and a chained comparison stops at its first false link before
        evaluating the remaining comparators. A walrus in a default value binds when the definition runs.
        """
        uncertain: set[str] = set()
        names, computed = _written_names(ast.parse(expression).body[0], uncertain=uncertain)
        assert "old" in names
        assert not computed
        assert uncertain == ({"old"} if conditional else set())

    @pytest.mark.parametrize(
        ("owner", "written", "conditional"),
        [
            pytest.param("sys.modules[__name__]", True, False, id="current-module"),
            pytest.param("sys.modules['pkg']", True, False, id="own-literal-name"),
            pytest.param("sys.modules['pkg.other']", False, False, id="other-module"),
            pytest.param("sys.modules[name]", True, True, id="computed-entry"),
        ],
    )
    def test_module_entry_owner(self, owner: str, written: bool, conditional: bool) -> None:
        """A ``sys.modules`` entry rebinds this module's name only when the entry is surely this module.

        A package records a flag on a sibling module through ``sys.modules`` while one of its own names keeps a
        deprecation wrapper. The write lands on the sibling, so it must not count as rebinding the package's name; an
        entry the source does not name literally may or may not be the package itself.
        """
        uncertain: set[str] = set()
        stmt = ast.parse(f"setattr({owner}, 'old', None)").body[0]
        names, computed = _written_names(stmt, uncertain=uncertain, module="pkg")
        assert ("old" in names, computed) == (written, False)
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
        # the rebind of ``old`` and the module gap the ``setattr`` call trips
        assert [gap.kind for gap in gaps] == [_GapKind.STATIC_UNRESOLVED] * 2
        assert any("`old` may be rebound" in gap.detail for gap in gaps)
