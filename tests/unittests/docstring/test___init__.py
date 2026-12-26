"""Smoke tests for the optional docs-build extensions of :mod:`deprecate.docstring`."""

import importlib
import importlib.util


class TestDocstringSubpackageImports:
    """Smoke tests: docstring sub-modules are importable and expose expected symbols."""

    def test_sphinx_ext_importable(self) -> None:
        """deprecate.docstring.sphinx_ext imports without error and exposes setup()."""
        mod = importlib.import_module("deprecate.docstring.sphinx_ext")
        assert callable(mod.setup)
