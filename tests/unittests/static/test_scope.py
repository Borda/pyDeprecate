"""Unit tests for the static reader's scope helpers."""

import ast

import pytest

from deprecate._static.scope import _written_names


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
