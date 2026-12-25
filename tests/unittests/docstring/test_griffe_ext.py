"""Unit tests for the Griffe extension in :mod:`deprecate.docstring.griffe_ext`."""

import importlib
import importlib.util
import sys
import types
import warnings
from typing import cast

import pytest

# Optional dependency: ``griffe`` ships with ``mkdocstrings[python]``. Guard at module level so collection never
# fails; the behavioural tests below are gated by ``_skipif_griffe_missing``.
_GRIFFE_AVAILABLE = importlib.util.find_spec("griffe") is not None
if _GRIFFE_AVAILABLE:
    import griffe

    from deprecate.docstring.griffe_ext import RuntimeDocstrings

_skipif_griffe_missing = pytest.mark.skipif(not _GRIFFE_AVAILABLE, reason="griffe not installed")


def _load_docstrings_module() -> "griffe.Module":
    """Load ``tests.collections.docstrings`` into a fresh Griffe module graph.

    A new :class:`~griffe.GriffeLoader` is created per call so that each test operates on an independent object
    graph — :meth:`RuntimeDocstrings.on_module` mutates docstrings in place, so a shared graph would leak state.

    """
    return griffe.GriffeLoader().load("tests.collections.docstrings")


@_skipif_griffe_missing
class TestRuntimeDocstrings:
    """Behavioural tests for the Griffe extension that mirrors runtime ``__doc__`` into the docs build.

    ``@deprecated(update_docstring=True)`` rewrites ``fn.__doc__`` at decoration time, but Griffe reads docstrings
    from the source AST and never sees that runtime change. :class:`RuntimeDocstrings` bridges the gap by importing
    the module at runtime and copying the live ``__doc__`` over the statically-parsed Griffe docstring — so that a
    ``mkdocstrings`` render shows the injected deprecation notice.

    """

    @pytest.mark.parametrize(
        ("path", "static_doc", "marker"),
        [
            # A deprecated module-level function.
            pytest.param(
                ("old_function",), "An old function that is deprecated.", ".. deprecated:: 0.1", id="function"
            ),
            # ``@deprecated`` on ``OldClass.__init__``: the hook must descend into class members.
            pytest.param(
                ("OldClass", "__init__"), "Initialize the old class.", ".. deprecated:: 0.2", id="class-member"
            ),
        ],
    )
    def test_on_module_injects_runtime_docstring(self, path: tuple[str, ...], static_doc: str, marker: str) -> None:
        """After ``on_module`` the Griffe docstring equals the live ``__doc__`` with its deprecation notice.

        The notice added by ``update_docstring=True`` is absent from the source AST, so before the hook runs Griffe
        only knows the static summary and a rendered API page would not mention the deprecation.

        """
        mod = _load_docstrings_module()
        griffe_obj = mod[".".join(path)]
        assert griffe_obj.docstring.value == static_doc

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            RuntimeDocstrings().on_module(mod=mod, loader=griffe.GriffeLoader())

        # The hook currently imports the module under Griffe's short name, so read the same import.
        runtime_obj = importlib.import_module(mod.name)
        for name in path:
            runtime_obj = getattr(runtime_obj, name)
        assert marker in griffe_obj.docstring.value
        assert griffe_obj.docstring.value == runtime_obj.__doc__

    @pytest.mark.parametrize(
        "runtime_name",
        [
            # Not deprecated, yet its runtime ``__doc__`` differs from the source (another decorator rewrote it).
            pytest.param("", id="non_deprecated_object"),
            # ``old_function_plain`` is deprecated but has no docstring, so its runtime ``__doc__`` is ``None``.
            pytest.param("old_function_plain", id="runtime_doc_is_empty"),
        ],
    )
    def test_replace_docstring_keeps_static_text(self, runtime_name: str) -> None:
        """The static docstring stays unless a deprecated runtime object has a docstring to mirror.

        Another decorator can rewrite an ordinary object's runtime docstring, and a deprecated object can lack
        one entirely. In either case Griffe should keep the text it read from the source.
        """
        mod = _load_docstrings_module()
        module = importlib.import_module("tests.collections.docstrings")
        runtime_obj = getattr(module, runtime_name) if runtime_name else types.SimpleNamespace(__doc__="Rewritten.")

        RuntimeDocstrings._replace_docstring(mod["old_function"], runtime_obj)

        assert mod["old_function"].docstring.value == "An old function that is deprecated."

    def test_replace_docstring_no_op_when_griffe_docstring_missing(self) -> None:
        """When the Griffe object has no docstring to overwrite, a deprecated runtime object is a no-op.

        Simulates a callable whose source had no docstring (Griffe docstring ``None``) yet whose runtime object
        carries the injected notice — the guard at the ``griffe_obj.docstring is None`` branch must return without
        error rather than attempt to assign ``.value`` on ``None``.

        """
        mod = _load_docstrings_module()
        griffe_obj = mod["old_function"]
        griffe_obj.docstring = None  # type: ignore[assignment]
        runtime_old = importlib.import_module("tests.collections.docstrings").old_function

        RuntimeDocstrings._replace_docstring(griffe_obj, runtime_old)

        assert griffe_obj.docstring is None

    @pytest.mark.parametrize(
        ("name", "importable"),
        [
            # A module already importable by name resolves without touching ``sys.path``.
            pytest.param("os", True, id="fast_path_returns_importable_module"),
            # An un-importable name with no ``filepath`` yields ``None`` instead of raising.
            pytest.param("deprecate_no_such_module_xyz", False, id="returns_none_when_unresolvable"),
        ],
    )
    def test_import_module(self, name: str, importable: bool) -> None:
        """The runtime module is resolved by name, and a module that cannot be imported is skipped."""
        fake_mod = types.SimpleNamespace(name=name, filepath=None)
        expected = importlib.import_module(name) if importable else None

        assert RuntimeDocstrings._import_module(cast("griffe.Module", fake_mod)) is expected


class TestWithoutGriffe:
    """The extension module stays importable when ``griffe`` is not installed."""

    def test_import_exposes_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without ``griffe`` the module imports cleanly, defines no extension and exports nothing.

        A project that installs pyDeprecate without the mkdocs docs extras may still import every
        ``deprecate.docstring`` submodule, for example through an API documentation crawler. The import must not fail
        on the missing ``griffe``, and ``RuntimeDocstrings`` must be absent rather than half-defined. The module is
        executed fresh from its spec, so the copy already imported by other tests is left alone.

        """
        monkeypatch.setitem(sys.modules, "griffe", None)
        spec = importlib.util.find_spec("deprecate.docstring.griffe_ext")
        assert spec is not None
        assert spec.loader is not None
        module = importlib.util.module_from_spec(spec)

        spec.loader.exec_module(module)

        assert module.__all__ == []
        assert not hasattr(module, "RuntimeDocstrings")
