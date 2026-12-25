"""Rows, gaps and exit codes of a static read beside the import scan of the same package."""

import json
import sys
import textwrap
import warnings
from pathlib import Path
from typing import Callable

import pytest

from deprecate._cli import cli
from deprecate._cli.static import _static_policy_findings
from deprecate._gaps import _GapKind
from deprecate.audit import find_deprecation_wrappers, find_deprecation_wrappers_static, validate_deprecation_expiry
from deprecate.audit._policy import _build_policy_spec
from deprecate.audit._scan import _collect_skipped_modules
from tests.unittests.cli._helpers import _expiry_ids
from tests.unittests.static._helpers import (
    _DEP,
    _EXPIRED,
    _NAMESPACE,
    _PKG,
    _read_package,
    _rows,
    _write,
    _write_namespace_portion,
)
from tests.unittests.static._helpers import probe_package as probe_package


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        pytest.param(
            {
                "__init__.py": "from .impl import _old as public, _old as second\n",
                "impl.py": _DEP + f"@{_EXPIRED}\ndef _old(): pass\n",
            },
            ["public"],
            id="private-reexport",
        ),
        pytest.param(
            {
                "__init__.py": "from .impl import _old as public\n",
                "impl.py": _DEP + f"@{_EXPIRED}\ndef _old(): pass\nalias = _old\n",
            },
            ["alias"],
            id="defining-alias-wins",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import deprecated_class\n"
                "@deprecated_class(deprecated_in='1', remove_in='4')\nclass Widget:\n"
                f"    @{_EXPIRED}\n    def old(self): pass\nAlias = Widget\n"
            },
            ["Alias", "Alias.old"],
            id="in-place-class-method",
        ),
        pytest.param(
            {
                "__init__.py": "from .impl import Widget\n",
                "impl.py": _DEP + "from deprecate import deprecated_class\n"
                "@deprecated_class(deprecated_in='1', remove_in='4')\nclass Widget:\n"
                f"    @{_EXPIRED}\n    def old(self): pass\n",
            },
            ["Widget", "Widget.old"],
            id="reexported-class",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import deprecated_class\n"
                f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n"
                "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_Widget)\n"
            },
            ["Widget", "Widget.old"],
            id="class-factory",
        ),
        pytest.param(
            {
                "__init__.py": "from .impl import _Widget\nfrom deprecate import deprecated_class\n"
                "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_Widget)\n",
                "impl.py": _DEP + f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n",
            },
            ["Widget", "Widget.old"],
            id="imported-class-factory",
        ),
        pytest.param(
            {
                "__init__.py": "from . import impl\nfrom deprecate import deprecated_class\n"
                "Widget = deprecated_class(deprecated_in='1', remove_in='4')(impl._Widget)\n",
                "impl.py": _DEP + f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n",
            },
            ["Widget", "Widget.old"],
            id="qualified-class-factory",
        ),
        pytest.param(
            {
                "__init__.py": "from . import impl as source\nfrom deprecate import deprecated_class\n"
                "_Alias = source._Widget\nWidget = deprecated_class(deprecated_in='1', remove_in='4')(_Alias)\n",
                "impl.py": _DEP + f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n",
            },
            ["Widget", "Widget.old"],
            id="qualified-class-alias",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from . import impl\n"
                "Widget = deprecated(deprecated_in='1', remove_in='4')(impl._Widget)\n",
                "impl.py": _DEP + f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n",
            },
            ["Widget", "Widget.old"],
            id="qualified-front-door",
        ),
        pytest.param(
            {"__init__.py": _DEP + f"@{_EXPIRED}\ndef old(): pass\ndef __dir__(): return []\n"},
            ["old"],
            id="curated-directory",
        ),
        pytest.param(
            {"__init__.py": _DEP + f"@{_EXPIRED}\ndef old(): pass\ndef __dir__(): raise ImportError('optional')\n"},
            ["old"],
            id="broken-directory",
        ),
        pytest.param(
            {"__init__.py": _DEP + f"@{_EXPIRED}\ndef old(): pass\ndef __dir__(): raise KeyError('optional')\n"},
            ["old"],
            id="directory-missing-setting",
        ),
    ],
)
def test_visible_schedules_survive_discovery(
    probe_package: Callable[..., Path], files: dict[str, str], expected: list[str]
) -> None:
    """Discover each live schedule once under its public binding.

    Packages can expose a private implementation, curate introspection or deprecate a class before its methods expire.
    Both audit modes must still find the method or function with the earlier deadline.
    """
    pkg = probe_package(files)
    static, gaps = _read_package(pkg)
    imported = find_deprecation_wrappers(_PKG)
    assert not gaps
    assert [row.function for row in imported] == [row.function for row in static] == expected
    assert imported[-1].deprecated_info.remove_in == static[-1].deprecated_info.remove_in == "2.0"
    assert imported[-1].source_line == static[-1].source_line


_RENAME_FACTORY = "deprecated(TargetMode.ARGS_REMAP, args_mapping={'before':'after'}, deprecated_in='1', remove_in='4')"
_RENAME_LAYER = f"@{_RENAME_FACTORY}\n"
_WIDGET_CLASS = f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n"
_STAR_WIDGET = _DEP + "__all__ = ['_Widget']\n" + _WIDGET_CLASS
_STAR_FUNCTION = _DEP + f"__all__ = ['_old']\n@{_EXPIRED}\ndef _old(before=None, after=None): pass\n"
_PUBLIC_WIDGET = "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_Widget)\n"


@pytest.mark.parametrize(
    "write",
    [
        pytest.param("globals()['f'] = _Widget", id="literal-key"),
        pytest.param("setattr(sys.modules[__name__], 'f', _Widget)", id="setattr"),
        pytest.param("if True: globals()['f'] = _Widget", id="guarded"),
        pytest.param("globals()['f'] = choose()", id="computed-value"),
    ],
)
def test_factory_input_behind_namespace_write_is_gap(probe_package: Callable[..., Path], write: str) -> None:
    """List both wrappers and one module gap when a namespace write changes what the second one wraps.

    A compatibility module wraps a function, installs a class under the same name through its namespace and wraps it
    again. Only the second wrapper exposes the expired method of the class. The source read does not follow the write,
    so it keeps the rows of both wrappers and must say that the rows of the module may be incomplete.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "import sys\n" + _WIDGET_CLASS + "def choose(): return _Widget\ndef f(): pass\n"
            "Before = deprecated(deprecated_in='1', remove_in='4')(f)\n"
            f"{write}\nAfter = deprecated(deprecated_in='1', remove_in='4')(f)\ndel f\n"
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:{name}" for name in ("After", "After.old", "Before")]
    assert _rows(static) == [f"{_PKG}:After", f"{_PKG}:Before"]
    assert sum(f"{_PKG}: dynamic namespace changes are not fully analysed" in gap.detail for gap in gaps) == 1


def test_indirect_sibling_base(probe_package: Callable[..., Path]) -> None:
    """Avoid resolving an indirectly imported base against a later package attribute.

    A bridge imports the subclass while the initializer still exposes the sibling module, then the initializer binds
    a clean class under that name. Choosing the later binding would hide the sibling's expired method.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "if True: from .bridge import Widget\nclass sub:\n    class _Widget: pass\n",
            "bridge.py": "from .api import Widget\n",
            "api.py": "from . import sub\nclass Widget(sub._Widget): pass\n",
            "sub.py": _DEP + _WIDGET_CLASS,
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}.api:Widget.old"]
    assert static == []
    (gap,) = gaps
    assert gap.kind == _GapKind.STATIC_UNRESOLVED
    assert "Widget: members inherited from `sub._Widget`" in gap.detail


def test_registered_member_export(probe_package: Callable[..., Path]) -> None:
    """Report uncertainty about an exported method on a decorated private class.

    Registration returns the class unchanged at runtime. The static reader cannot assume that
    any registration decorator preserves the method exposed under a public module name.
    """
    pkg = probe_package(
        {"__init__.py": _DEP + "def register(cls): return cls\n@register\n" + _WIDGET_CLASS + "old = _Widget.old\n"}
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:old"]
    assert static == []
    (gap,) = gaps
    assert gap.kind == _GapKind.STATIC_UNRESOLVED
    assert "`_Widget.old`" in gap.detail
    assert "decorator" in gap.detail


@pytest.mark.parametrize(
    "files",
    [
        # the facade loads while a private implementation is bound as a package attribute
        pytest.param(
            {
                "__init__.py": "from .impl import _Widget as sub\nfrom .api import Widget\n",
                "api.py": _DEP + "from . import sub\nWidget = deprecated(deprecated_in='1', remove_in='4')(sub)\n",
                "impl.py": _DEP + _WIDGET_CLASS,
                "sub.py": "",
            },
            id="prefers-package-attribute",
        ),
        # the facade runs before the initializer binds the name, so its proxy keeps the sibling module's class
        pytest.param(
            {
                "__init__.py": "from .api import Widget\nclass sub:\n    class _Widget: pass\n",
                "api.py": "from deprecate import deprecated_class\nfrom . import sub\n"
                "Widget = deprecated_class(deprecated_in='1', remove_in='4')(sub._Widget)\n",
                "sub.py": _DEP + _WIDGET_CLASS,
            },
            id="sibling-before-package-attribute",
        ),
        # the same order, with the name bound through the module namespace
        pytest.param(
            {
                "__init__.py": "from .api import Widget\nclass _New:\n    class _Widget: pass\n"
                "globals()['sub'] = _New\n",
                "api.py": "from deprecate import deprecated_class\nfrom . import sub\n"
                "Widget = deprecated_class(deprecated_in='1', remove_in='4')(sub._Widget)\n",
                "sub.py": _DEP + _WIDGET_CLASS,
            },
            id="sibling-before-namespace-write",
        ),
        # a star import binds the submodule object itself under its own name
        pytest.param(
            {
                "__init__.py": _DEP + "from .bridge import *\n"
                "Widget = deprecated(deprecated_in='1', remove_in='4')(impl._Widget)\n",
                "bridge.py": "from . import impl\n__all__ = ['impl']\n",
                "impl.py": _STAR_WIDGET,
            },
            id="submodule-from-star-import",
        ),
    ],
)
def test_package_name_shared_with_sibling_is_gap(probe_package: Callable[..., Path], files: dict[str, str]) -> None:
    """Report a proxy whose source class is read off a name that a package attribute and a sibling module share.

    A package initializer binds a name that a sibling file also carries, and a facade wraps what it finds there. Which
    object the facade receives depends on whether the binding happened before the facade ran. The source read does not
    work that order out: it lists the proxy and names it in a gap, because the class behind it has an expired method.
    """
    static, gaps = _read_package(probe_package(files))
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
    assert _rows(static) == [f"{_PKG}:Widget"]
    (gap,) = [gap for gap in gaps if gap.subject is not None]
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))
    assert "is not resolved" in gap.detail


def test_star_bound_package_attribute(probe_package: Callable[..., Path]) -> None:
    """Report a sibling import whose package attribute a star import may have installed.

    The initializer star-imports an implementation that exports a holder named like a sibling module, then loads a
    facade. The facade's relative import receives the holder, whose class has an expired method, not the clean sibling.
    """
    pkg = probe_package(
        {
            "__init__.py": "from .impl import *\nfrom .api import *\n",
            "impl.py": _DEP + f"class _Holder:\n    class _Widget:\n        @{_EXPIRED}\n        def old(self): pass\n"
            "sub = _Holder\n__all__ = ['sub']\n",
            "api.py": "from deprecate import deprecated_class\nfrom . import sub\n"
            "Widget = deprecated_class(deprecated_in='1', remove_in='4')(sub._Widget)\n__all__ = ['Widget']\n",
            "sub.py": "class _Widget: pass\n",
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
    assert _rows(static) == [f"{_PKG}:Widget"]
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))
    assert "sub._Widget" in gap.detail


@pytest.mark.parametrize(
    ("served", "sibling", "imported"),
    [
        pytest.param("class _Widget: pass", _WIDGET_CLASS, ["Widget"], id="expired-sibling"),
        pytest.param(_WIDGET_CLASS, "class _Widget: pass\n", ["Widget", "Widget.old"], id="expired-served"),
    ],
)
def test_package_getattr_before_submodule(
    probe_package: Callable[..., Path], served: str, sibling: str, imported: list[str]
) -> None:
    """Report a package name that module ``__getattr__`` may serve instead of a same-named submodule.

    A lazy-loading package answers ``sub`` from its own ``__getattr__``, so ``from pkg import sub`` never loads the
    submodule file. Only one of the two classes has an expired method, so auditing the file fails in either direction.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "class _Impl:\n" + textwrap.indent(served, "    ") + "\n"
            "def __getattr__(name):\n    if name == 'sub':\n        return _Impl\n    raise AttributeError(name)\n",
            "api.py": f"from deprecate import deprecated_class\nfrom {_PKG} import sub\n"
            "Widget = deprecated_class(deprecated_in='1', remove_in='4')(sub._Widget)\n",
            "sub.py": _DEP + sibling,
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}.api:{name}" for name in imported]
    assert _rows(static) == [f"{_PKG}.api:Widget"]
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (f"{_PKG}.api", "Widget"))
    assert "sub._Widget" in gap.detail


@pytest.mark.parametrize(
    "definition",
    [
        pytest.param("@legacy\n" + _WIDGET_CLASS + "Widget = _Widget\n", id="decorator"),
        pytest.param(_WIDGET_CLASS + "Widget = legacy(_Widget)\n", id="call"),
    ],
)
def test_skipped_class_replacement(probe_package: Callable[..., Path], definition: str) -> None:
    """Keep source methods when a class proxy always skips its replacement.

    A configured decorator routes callers to a new class only when enabled. The expired method
    remains available under the public proxy name while the feature is disabled.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "from deprecate import deprecated_class\nclass New: pass\n"
            "legacy = deprecated_class(target=New, deprecated_in='1', remove_in='4', skip_if=True)\n" + definition
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
    assert not gaps


def test_replaced_public_class(probe_package: Callable[..., Path]) -> None:
    """Avoid reporting methods that a public class decorator can discard.

    The registry replaces the decorated class directly, without a second factory call.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "class _New: pass\ndef replace(cls): return _New\n"
            f"@replace\nclass Widget:\n    @{_EXPIRED}\n    def old(self): pass\nAlias = Widget\n"
        }
    )
    static, gaps = _read_package(pkg)
    assert static == find_deprecation_wrappers(_PKG) == []
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))


@pytest.mark.parametrize("decorators", ["@replace", "@replace\n@dataclass"])
@pytest.mark.parametrize("factory", ["deprecated", "deprecated_class", "deprecated_instance"])
def test_replaced_class_input(probe_package: Callable[..., Path], decorators: str, factory: str) -> None:
    """Report one gap for a proxy input whose decorator can discard its methods.

    A registration decorator returns a different class. The original implementation has an expired
    method that cannot be reached through the new public API.
    """
    call = (
        "deprecated_instance(_Widget, deprecated_in='1', remove_in='4')"
        if factory == "deprecated_instance"
        else f"{factory}(deprecated_in='1', remove_in='4')(_Widget)"
    )
    pkg = probe_package(
        {
            "__init__.py": _DEP
            + "from dataclasses import dataclass\nfrom deprecate import deprecated_class, deprecated_instance\n"
            "class _New: pass\ndef replace(cls): return _New\n"
            f"{decorators}\n{_WIDGET_CLASS}Widget = {call}\n"
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget"]
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))
    assert "_Widget" in gap.detail


@pytest.mark.parametrize(
    "definition",
    [
        pytest.param("@legacy\n@register\n" + _WIDGET_CLASS + "Widget = _Widget\n", id="decorator"),
        pytest.param("@register\n" + _WIDGET_CLASS + "Widget = legacy(_Widget)\n", id="call"),
    ],
)
def test_replaced_class_behind_settled_target(probe_package: Callable[..., Path], definition: str) -> None:
    """Report no gap for a registered class whose proxy always serves its replacement.

    The class proxy forwards every attribute to a new class and never skips, so the original methods cannot be reached
    whatever the registration decorator returns. Flagging them would fail a strict run with nothing left to audit.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "from deprecate import deprecated_class\nclass New: pass\n"
            "def register(cls): return cls\n"
            "legacy = deprecated_class(target=New, deprecated_in='1', remove_in='4', skip_if=False)\n" + definition
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget"]
    assert not gaps


@pytest.mark.parametrize(
    "local",
    [
        pytest.param("_Base = tuple", id="builtin"),
        pytest.param("_Base = _Clean", id="module-class"),
    ],
)
def test_class_local_base_shadows_module(probe_package: Callable[..., Path], local: str) -> None:
    """Never inherit members from a module class that a class-body binding shadows.

    The enclosing class rebinds the base name before its nested class is defined, so Python resolves the base in the
    class body. The module-level class of that name has an expired method that the nested class never inherits.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + f"class _Base:\n    @{_EXPIRED}\n    def old(self): pass\nclass _Clean: pass\n"
            f"class Outer:\n    {local}\n    class Item(_Base): pass\n"
        }
    )
    static, gaps = _read_package(pkg)
    assert static == find_deprecation_wrappers(_PKG) == []
    (gap,) = gaps
    assert gap.kind == _GapKind.STATIC_UNRESOLVED
    assert "Outer.Item: members inherited from `_Base`" in gap.detail


def test_star_factory_reexport(probe_package: Callable[..., Path]) -> None:
    """Keep the original class kind through a chain of star imports.

    An intermediate compatibility module publishes a private class over a function of its own. The facade
    uses the general decorator, which must dispatch to the class proxy and keep the original method.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP
            + "from .bridge import *\nWidget = deprecated(deprecated_in='1', remove_in='4')(_Widget)\n",
            "bridge.py": "def _Widget(): pass\nfrom .impl import *\n__all__ = ['_Widget']\n",
            "impl.py": _STAR_WIDGET,
        }
    )
    static, gaps = _read_package(pkg)
    imported = find_deprecation_wrappers(_PKG)
    assert not gaps
    assert _rows(static) == _rows(imported) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
    assert static[0].api_type == imported[0].api_type == "class"


def test_star_without_private_export(tmp_path: Path) -> None:
    """Report one unresolved factory input under its selected public name.

    The implementation forgot to export its private class. A private wrapper and a second public alias must not
    multiply the gap or claim methods that the star import never supplied. The wrapper that the module overwrites at
    its end has a gap of its own, since another module may have imported it before.
    """
    pkg = _write(
        root=tmp_path,
        files={
            "__init__.py": "from deprecate import deprecated_class\nfrom .impl import *\n"
            + _PUBLIC_WIDGET
            + "Second = Widget\n_hidden = "
            + _PUBLIC_WIDGET
            + "Widget = None\n",
            "impl.py": _DEP + f"class _Widget:\n    @{_EXPIRED}\n    def old(self): pass\n",
        },
    )
    rows, gaps = _read_package(pkg)
    assert _rows(rows) == [f"{_PKG}:Second"]
    assert [(gap.kind, gap.subject) for gap in gaps] == [
        (_GapKind.STATIC_UNRESOLVED, (_PKG, name)) for name in ("Second", "Widget")
    ]
    assert "factory input `_Widget`" in gaps[0].detail
    assert "held a deprecation wrapper" in gaps[1].detail


def test_star_factory_cycle(tmp_path: Path) -> None:
    """Preserve usable bindings on the near side of a star import cycle.

    A compatibility module imports the facade while it is being initialized. Report the back edge without
    losing the class that the compatibility module itself defines.
    """
    pkg = _write(
        root=tmp_path,
        files={
            "__init__.py": "from deprecate import deprecated_class\nfrom .impl import *\n" + _PUBLIC_WIDGET,
            "impl.py": "from . import *\n" + _STAR_WIDGET,
        },
    )
    rows, gaps = _read_package(pkg)
    assert _rows(rows) == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
    (gap,) = gaps
    assert gap.kind is _GapKind.STATIC_UNRESOLVED
    assert "import cycle" in gap.detail


@pytest.mark.parametrize("static", [False, True])
@pytest.mark.parametrize(
    ("statement", "implementation", "publish", "expected", "inner"),
    [
        pytest.param(
            "from deprecate import deprecated_instance\nfrom .impl import _Widget\n",
            _STAR_WIDGET,
            "Widget = deprecated_instance(_Widget, deprecated_in='1', remove_in='4')\n",
            [("Widget", "class", "4"), ("Widget.old", "class method", "2.0")],
            False,
            id="instance-class",
        ),
        pytest.param(
            "from deprecate import deprecated_instance\n" + _WIDGET_CLASS,
            "",
            "Widget = deprecated_instance(_Widget, target=TargetMode.ATTRS_REMAP, attrs_mapping={'prior': 'old'}, "
            "deprecated_in='1', remove_in='4')\n",
            [("Widget", "class", "4"), ("Widget.old", "class method", "2.0")],
            False,
            id="instance-remap",
        ),
        pytest.param(
            "from deprecate import deprecated_instance\n" + _WIDGET_CLASS,
            "",
            "Widget = deprecated_instance(_Widget, target={}, deprecated_in='1', remove_in='4')\n",
            [("Widget", "class", "4")],
            False,
            id="instance-replacement",
        ),
        pytest.param(
            "from deprecate import deprecated_instance\n" + _WIDGET_CLASS,
            "",
            "Widget = deprecated_instance(_Widget(), deprecated_in='1', remove_in='4')\n",
            [("Widget", "data", "4")],
            False,
            id="instance-data",
        ),
        pytest.param(
            "from .impl import *\n",
            _STAR_WIDGET,
            _PUBLIC_WIDGET,
            [("Widget", "class", "4"), ("Widget.old", "class method", "2.0")],
            False,
            id="class",
        ),
        pytest.param(
            "from .impl import _Widget\n",
            _STAR_WIDGET,
            _PUBLIC_WIDGET,
            [("Widget", "class", "4"), ("Widget.old", "class method", "2.0")],
            False,
            id="explicit-class",
        ),
        pytest.param(
            "def _Widget(): pass\nfrom .impl import *\n",
            _STAR_WIDGET,
            "Widget = deprecated(deprecated_in='1', remove_in='4')(_Widget)\nclass _Widget: pass\n",
            [("Widget", "class", "4"), ("Widget.old", "class method", "2.0")],
            False,
            id="star-replaces-function",
        ),
        pytest.param(
            "from .impl import *\nclass _Widget: pass\n",
            _STAR_WIDGET,
            _PUBLIC_WIDGET,
            [("Widget", "class", "4")],
            False,
            id="local-replaces-star",
        ),
        pytest.param(
            "from .impl import *\n",
            _STAR_FUNCTION,
            f"public = {_RENAME_FACTORY}(_old)\n",
            [("public", "args", "4")],
            True,
            id="function",
        ),
        pytest.param(
            "from .impl import _old\n",
            _STAR_FUNCTION,
            f"public = {_RENAME_FACTORY}(_old)\n",
            [("public", "args", "4")],
            True,
            id="explicit-function",
        ),
        pytest.param(
            "from .impl import *\n",
            _STAR_FUNCTION,
            f"class Table:\n    _old = {_RENAME_FACTORY}(_old)\n",
            [("Table._old", "class method args", "4")],
            True,
            id="method-rebinds-import",
        ),
    ],
)
def test_factory_input_at_statement(
    probe_package: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    static: bool,
    statement: str,
    implementation: str,
    publish: str,
    expected: list[tuple[str, str, str]],
    inner: bool,
) -> None:
    """Audit the implementation visible when the public wrapper was built.

    A facade imports private code, then gives the public API a later deadline. Strict expiry must still fail
    for an expired method or an inner schedule, unless the facade replaced the implementation before wrapping.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "from deprecate import TargetMode, deprecated_class\n" + statement + publish,
            "impl.py": implementation,
        }
    )
    args = ["pydeprecate", "expiry", str(pkg), "--strict", "--version=3"]
    monkeypatch.setattr(sys, "argv", args + (["--static"] if static else []))
    with pytest.raises(SystemExit) as exited:
        cli()
    assert exited.value.code == int(inner or len(expected) > 1)
    rows, gaps = _read_package(pkg) if static else (find_deprecation_wrappers(_PKG), [])
    assert [(row.module, row.function, row.api_type, row.deprecated_info.remove_in) for row in rows] == [
        (_PKG, *row) for row in expected
    ]
    # the wrapped implementation's own schedule rides on the public row, so no gap is left
    assert [[config.remove_in for config in row._inner_schedules] for row in rows][:1] == [["2.0"] if inner else []]
    assert gaps == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param("class _Child(_Widget): pass\nold = _Child.old", ["old"], id="exported-alias"),
        pytest.param("class _Child(_Widget):\n    def old(self): pass\nold = _Child.old", [], id="override"),
        pytest.param(
            f"import {_PKG}.legacy as _base\nclass Child(_base._Widget): pass\nfrom .clean import *",
            ["Child.old"],
            id="qualified-base-before-star",
        ),
        pytest.param("from .clean import *\nclass Child(_Widget): pass", [], id="earlier-star"),
    ],
)
def test_inherited_deadlines_follow_original_base(
    probe_package: Callable[..., Path], body: str, expected: list[str]
) -> None:
    """Keep the deadline of the base in scope at class creation.

    A facade exposes a private class through a subclass or an alias of its inherited method.
    A wildcard import replaces the private binding without changing existing subclasses.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + _WIDGET_CLASS + body + "\n",
            "clean.py": "__all__ = ['_Widget', '_base']\nclass _Widget: pass\nclass _base:\n    class _Widget: pass\n",
            "legacy.py": _DEP + _WIDGET_CLASS,
        }
    )
    rows, gaps = _read_package(pkg)
    assert gaps == []
    assert [row.function for row in rows] == [row.function for row in find_deprecation_wrappers(_PKG)] == expected
    assert _expiry_ids(rows) == [f"expired:{_PKG}:{name}" for name in expected]


@pytest.mark.parametrize("computed", [pytest.param("deprecated_in", id="start"), pytest.param("remove_in", id="end")])
def test_inner_grace_with_computed_outer_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], computed: str
) -> None:
    """Enforce an inner grace window even when a release function supplies an outer date.

    A package renames a parameter on an already deprecated function. The outer schedule needs a runtime
    value but the inner one gives callers only one minor release to migrate.
    """
    literal = "deprecated_in='1'" if computed == "deprecated_in" else "remove_in='4'"
    outer = _RENAME_LAYER.replace(literal, f"{computed}=date()")
    # Keep the inner schedule literal while varying which outer date needs runtime evaluation.
    source = (
        _DEP
        + "from deprecate import TargetMode\ndef date(): return '3.0'\n"
        + outer
        + "@deprecated(deprecated_in='1.0', remove_in='1.1')\ndef old(before=None, after=None): pass\n"
    )
    pkg = _write(tmp_path, {"__init__.py": source})
    report = tmp_path / "policy.json"
    monkeypatch.setattr(sys, "argv", ["pydeprecate", "policy", str(pkg), "--static", f"--report-json={report}"])
    with pytest.raises(SystemExit) as exited:
        cli()
    assert exited.value.code == 1
    assert "outer schedule not checked" in capsys.readouterr().err
    data = json.loads(report.read_text(encoding="utf-8"))
    (finding,) = data["findings"]
    assert finding["id"] == f"min-grace:{_PKG}:old"
    assert (finding["deprecated_in"], finding["remove_in"]) == ("1.0", "1.1")
    assert computed in data["gaps"][0]["detail"]


def test_star_import_of_unbound_child_module(probe_package: Callable[..., Path]) -> None:
    """Resolve a submodule exported by a package that never explicitly imports it.

    A public facade uses a star import to access a child named in the package export list.
    Only the facade exposes the child's private deprecated function.
    """
    pkg = probe_package(
        {
            "__init__.py": "from .pkg import *\nold = child._old\n",
            "pkg/__init__.py": "__all__ = ['child']\n",
            "pkg/child.py": _DEP + f"@{_EXPIRED}\ndef _old(): pass\n",
        }
    )
    rows, gaps = _read_package(pkg)
    assert gaps == []
    assert _expiry_ids(rows) == _expiry_ids(find_deprecation_wrappers(_PKG)) == [f"expired:{_PKG}:old"]


@pytest.mark.parametrize("shadowed", [pytest.param(True, id="module-first"), pytest.param(False, id="package-first")])
def test_namespace_child_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shadowed: bool) -> None:
    """Only descend into the first regular child on a namespace package's search path.

    A project module shadows a vendor package containing an unscanned namespace grandchild.
    Reversing the path order makes the vendor package visible and its gap relevant again.
    """
    local, vendor = tmp_path / "local", tmp_path / "vendor"
    _write_namespace_portion(local, "child")
    child = vendor / _NAMESPACE / "child"
    (child / "hidden").mkdir(parents=True)
    (child / "__init__.py").touch()
    (child / "hidden" / "api.py").touch()
    for entry in (vendor, local) if shadowed else (local, vendor):
        monkeypatch.syspath_prepend(str(entry))
    scan = find_deprecation_wrappers_static(_NAMESPACE)
    assert [row.function for row in scan.wrappers] == (["old"] if shadowed else [])
    if shadowed:
        assert not scan.gaps
    else:
        (gap,) = scan.gaps
        assert f"{_NAMESPACE}.child.hidden" in gap


def test_conditional_inherited_alias_reports_gap(tmp_path: Path) -> None:
    """Keep uncertainty visible when only the inherited alias is public.

    An application may override a private subclass's method during setup. The exported method
    can still hold the base's deprecation when the condition is false.
    """
    source = _DEP + _WIDGET_CLASS + "class _Child(_Widget):\n    if bool(0): old = None\nold = _Child.old\n"
    rows, gaps = _read_package(_write(tmp_path, {"__init__.py": source}))
    assert rows == []
    (gap,) = gaps
    assert gap.kind is _GapKind.STATIC_UNRESOLVED
    assert "_Child.old" in gap.detail


@pytest.mark.parametrize(
    ("flag", "override", "gapped"),
    [
        pytest.param("False", "", True, id="literal-off"),
        pytest.param("True", "", True, id="literal-on"),
        pytest.param("bool(0)", "", True, id="computed"),
        pytest.param("bool(0)", "        old = None\n", False, id="later-definite"),
    ],
)
def test_strict_flags_conditional_inherited_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str, override: str, gapped: bool
) -> None:
    """Fail a strict audit on an inherited deadline that a feature flag may hide, until the member is settled.

    A nested implementation disables its legacy method only on some installations. The scan does not evaluate the flag,
    even one with a literal value, so the inherited deadline is a gap. An unconditional assignment after it settles the
    member, and the strict run passes.
    """
    source = (
        _DEP
        + f"FLAG = {flag}\nclass Outer:\n"
        + textwrap.indent(_WIDGET_CLASS, "    ")
        + "    class Child(_Widget):\n        if FLAG: old = None\n"
        + override
    )
    pkg = _write(tmp_path, {"__init__.py": source})
    monkeypatch.setattr(sys, "argv", ["pydeprecate", "expiry", str(pkg), "--static", "--strict", "--version=3"])
    with pytest.raises(SystemExit) as exited:
        cli()
    assert exited.value.code == int(gapped)
    rows, gaps = _read_package(pkg)
    assert rows == []
    assert ["conditional override of `old`" in gap.detail for gap in gaps] == [True] * gapped


@pytest.mark.parametrize(
    ("start", "end"),
    [
        pytest.param("version()", "'4'", id="computed-inner-start"),
        pytest.param("'1'", "version()", id="computed-outer-end"),
    ],
)
def test_partial_schedule_keeps_expired_inner_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], start: str, end: str
) -> None:
    """Fail ordinary expiry for a readable inner deadline despite another computed date.

    A package calculates one version at runtime. The expiry check can still enforce the literal
    removal date, while grace calculations require a complete pair on the same layer.
    """
    source = (
        _DEP
        + "from deprecate import TargetMode\ndef version(): return '1'\n"
        + _RENAME_LAYER.replace("remove_in='4'", f"remove_in={end}")
        + f"@deprecated(deprecated_in={start}, remove_in='2')\ndef old(before=None, after=None): pass\n"
    )
    pkg = _write(tmp_path, {"__init__.py": source})
    report = tmp_path / "report.json"
    args = ["pydeprecate", "expiry", str(pkg), "--static", "--version=3", f"--report-json={report}"]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as exited:
        cli()
    data = json.loads(report.read_text(encoding="utf-8"))
    assert exited.value.code == 1
    assert [(item["id"], item["remove_in"]) for item in data["findings"]] == [(f"expired:{_PKG}:old", "2")]
    if end == "version()":
        assert "outer deadline not checked" in capsys.readouterr().err
    scan = find_deprecation_wrappers_static(pkg)
    (gap,) = scan.gaps
    assert ("deprecated_in" if start == "version()" else "remove_in") in gap
    (message,) = validate_deprecation_expiry(scan, current_version="3")
    assert "inner deprecation" in message
    assert _static_policy_findings(list(scan.wrappers), _build_policy_spec("1.0", False)) == []


@pytest.mark.parametrize("static", [False, True])
@pytest.mark.parametrize(
    ("files", "symbol"),
    [
        pytest.param(
            {
                "__init__.py": _DEP
                + "from deprecate import TargetMode\n"
                + _RENAME_LAYER
                + f"@{_EXPIRED}\ndef old(before=None, after=None): pass\n"
            },
            "old",
            id="stacked-schedule",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import TargetMode\nfrom functools import lru_cache\n"
                "@lru_cache\n" + _RENAME_LAYER + f"@{_EXPIRED}\ndef old(before=None, after=None): pass\n"
            },
            "old",
            id="copied-stack",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import TargetMode\n"
                f"@{_EXPIRED}\ndef _old(before=None, after=None): pass\n"
                f"public = {_RENAME_FACTORY}(_old)\n"
            },
            "public",
            id="factory-stack",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from .impl import _old\nfrom deprecate import TargetMode\n"
                f"public = {_RENAME_FACTORY}(_old)\n",
                "impl.py": _DEP + f"@{_EXPIRED}\ndef _old(before=None, after=None): pass\n",
            },
            "public",
            id="imported-factory-stack",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from . import impl\nfrom deprecate import TargetMode\n"
                f"public = {_RENAME_FACTORY}(impl._old)\n",
                "impl.py": _DEP + f"@{_EXPIRED}\ndef _old(before=None, after=None): pass\n",
            },
            "public",
            id="qualified-factory-stack",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import TargetMode\nclass Table:\n"
                f"    @{_EXPIRED}\n    def old(self, before=None, after=None): pass\n"
                f"    old = {_RENAME_FACTORY}(old)\n"
            },
            "Table.old",
            id="method-factory-stack",
        ),
    ],
)
def test_strict_fails_on_expired_inner_schedule(
    probe_package: Callable[..., Path],
    files: dict[str, str],
    symbol: str,
    static: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Fail strict CI on a passed inner deadline behind a wrapper whose own deadline is still ahead.

    A library gives its public API a new deprecation with a later removal, stacked over an older deprecation that is
    already due. Both scan modes must report the older deadline as a finding under the public name, not as a gap.
    """
    pkg = probe_package(files)
    report = tmp_path / "report.json"
    args = ["pydeprecate", "expiry", str(pkg), "--strict", "--version=3", f"--report-json={report}"]
    monkeypatch.setattr(sys, "argv", args + (["--static"] if static else []))
    with pytest.raises(SystemExit) as exited:
        cli()
    data = json.loads(report.read_text(encoding="utf-8"))
    assert exited.value.code == 1
    assert (data["gate"]["reasons"], data["gaps"]) == (["findings"], [])
    assert [(finding["id"], finding["remove_in"]) for finding in data["findings"]] == [
        (f"expired:{_PKG}:{symbol}", "2.0")
    ]


@pytest.mark.parametrize("static", [False, True])
@pytest.mark.parametrize(
    "files",
    [
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import TargetMode\n"
                "def _version(): return '2.0'\n"
                + _RENAME_LAYER
                + "@deprecated(deprecated_in='1.0', remove_in=_version())\ndef old(before=None, after=None): pass\n"
            },
            id="computed-inner-version",
        ),
        pytest.param(
            {
                "__init__.py": _DEP + "from deprecate import TargetMode\nfrom functools import wraps\n"
                "def _traced(func):\n    @wraps(func)\n    def inner(*args, **kwargs):\n"
                "        return func(*args, **kwargs)\n    return inner\n"
                + _RENAME_LAYER
                + f"@_traced\n@{_EXPIRED}\ndef old(before=None, after=None): pass\n"
            },
            id="unknown-decorator-between",
        ),
    ],
)
def test_strict_reports_unreadable_inner_schedule(
    probe_package: Callable[..., Path], files: dict[str, str], static: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail strict CI on a passed inner deadline, or on an inner layer the source alone does not show.

    The inner decorator computes its deadline, or another decorator sits between the two layers. Importing the
    package reads the inner schedule and reports it as a finding; the static reader cannot, so it reports the gap.
    """
    pkg = probe_package(files)
    args = ["pydeprecate", "expiry", str(pkg), "--strict", "--version=3"]
    monkeypatch.setattr(sys, "argv", args + (["--static"] if static else []))
    with pytest.raises(SystemExit) as exited:
        cli()
    assert exited.value.code == 1
    rows, gaps = _read_package(pkg) if static else (find_deprecation_wrappers(_PKG), [])
    assert [(row.function, [config.remove_in for config in row._inner_schedules]) for row in rows] == [
        ("old", [] if static else ["2.0"])
    ]
    assert [(gap.kind, gap.detail) for gap in gaps] == (
        [(_GapKind.STATIC_UNRESOLVED, f"{_PKG}.old: inner deprecation not audited")] if static else []
    )


@pytest.mark.parametrize("static", [False, True])
def test_inner_schedules_match_import_scan(probe_package: Callable[..., Path], static: bool) -> None:
    """Read every inner layer of a three-deep decorator stack the way the import scan reads it.

    A function was deprecated three times over the years, and a cache decorator sits on top. Each layer keeps its own
    deadline; the cache only copies the outer one. Both scan modes must list the same inner schedules, outermost first.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP
            + "from deprecate import TargetMode\nfrom functools import lru_cache\n@lru_cache\n"
            + _RENAME_LAYER
            + "@deprecated(TargetMode.ARGS_REMAP, args_mapping={'after': 'latest'}, deprecated_in='2', remove_in='3')\n"
            f"@{_EXPIRED}\ndef old(before=None, after=None, latest=None): pass\n"
        }
    )
    rows, gaps = _read_package(pkg) if static else (find_deprecation_wrappers(_PKG), [])
    assert [(row.function, [(c.deprecated_in, c.remove_in) for c in row._inner_schedules]) for row in rows] == [
        ("old", [("2", "3"), ("1.0", "2.0")])
    ]
    assert gaps == []


@pytest.mark.parametrize("static", [False, True])
def test_strict_reports_incomplete_discovery(
    probe_package: Callable[..., Path], static: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fail strict CI when a reachable schedule was left out of the scan.

    An empty parent package whose only deprecated code sits in a directory without ``__init__.py`` would otherwise
    look clean to a release job.
    """
    pkg = probe_package({"__init__.py": "", "nested/impl.py": _DEP + f"@{_EXPIRED}\ndef old(): pass\n"})
    report = tmp_path / "report.json"
    args = ["pydeprecate", "expiry", str(pkg), "--strict", "--version=3", f"--report-json={report}"]
    monkeypatch.setattr(sys, "argv", args + (["--static"] if static else []))
    with pytest.raises(SystemExit) as exited:
        cli()
    data = json.loads(report.read_text(encoding="utf-8"))
    assert exited.value.code == 1
    assert data["gate"]["reasons"] == ["gaps"]
    assert len(data["gaps"]) == 1
    assert "nested" in data["gaps"][0]["detail"]
    assert "__init__.py" in data["gaps"][0]["hint"]


def test_discovery_respects_excluded_and_inert_bindings(probe_package: Callable[..., Path]) -> None:
    """Keep resource directories, copied metadata and excluded modules out of gap reporting.

    A package caches a decorated function, ships a resource directory and explicitly omits two internal trees.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "from functools import lru_cache\nfrom .impl import _old as public\n"
            f"@lru_cache\n@{_EXPIRED}\ndef cached(): pass\n"
            "from deprecate import TargetMode\n"
            + _RENAME_LAYER
            + f"@{_EXPIRED}\ndef _private(before=None, after=None): pass\n",
            "impl.py": _DEP + f"@{_EXPIRED}\ndef _old(): pass\n",
            "nested/impl.py": _DEP + f"@{_EXPIRED}\ndef old(): pass\n",
            "data/file.txt": "resource",
        }
    )
    exclude = (f"{_PKG}.impl", f"{_PKG}.nested")
    rows, gaps = _read_package(pkg=pkg, exclude=exclude)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        imported = find_deprecation_wrappers(module=_PKG, exclude=exclude)
    assert not gaps
    assert _rows(rows) == _rows(imported) == [f"{_PKG}:cached"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            f"class Outer:\n    class Widget:\n        @{_EXPIRED}\n        def old(self): pass\n"
            "    Alias = Widget\nOuter.Widget.Parent = Outer\nOuter.Self = Outer\nAlias = Outer\n",
            ["Outer.Widget.old"],
            id="canonical-alias-and-cycle",
        ),
        pytest.param(
            f"class Outer:\n    class Widget:\n        @{_EXPIRED}\n        def old(self): pass\n"
            "    Alias = Widget\n    Widget = None\n",
            ["Outer.Alias.old"],
            id="surviving-alias",
        ),
        pytest.param(
            f"class Outer:\n    class Widget:\n        @{_EXPIRED}\n        def old(self): pass\n"
            "Widget = Outer.Widget\n",
            ["Widget.old"],
            id="module-level-alias",
        ),
        pytest.param(
            "class _Base: pass\nclass Outer:\n"
            f"    class _Base:\n        @{_EXPIRED}\n        def old(self): pass\n"
            "    class Widget(_Base): pass\nclass Child(Outer): pass\nclass Hidden(Outer): Widget = None\n",
            ["Child.Widget.old", "Outer.Widget.old"],
            id="inherited-nested-and-sibling-base",
        ),
        pytest.param(
            "from typing import Generic, TypeVar\nT = TypeVar('T')\nclass _Base: pass\nclass Outer:\n"
            f"    class _Base(Generic[T]):\n        @{_EXPIRED}\n        def old(self): pass\n"
            "    class Widget(_Base[int]): pass\n",
            ["Outer.Widget.old"],
            id="generic-sibling-base",
        ),
        pytest.param(
            f"class Outer:\n    class Widget:\n        @{_EXPIRED}\n        def old(self): pass\n"
            f"        class Deep:\n            @{_EXPIRED}\n            def deeper(self): pass\n"
            f"    class _Private:\n        @{_EXPIRED}\n        def hidden(self): pass\n",
            ["Outer.Widget.old"],
            id="one-public-level",
        ),
        pytest.param(
            f"class Standalone:\n    @{_EXPIRED}\n    def old(self): pass\nclass Outer:\n    Other = Standalone\n",
            ["Standalone.old"],
            id="unrelated-class-keeps-owner",
        ),
    ],
)
def test_nested_member_ownership(probe_package: Callable[..., Path], body: str, expected: list[str]) -> None:
    """Scan owned nested methods once per enclosing class and stop before the next level.

    An API can expose the same nested class under several names, inherit it or attach unrelated classes.
    Only a live public path to an owned nested class adds rows to the enclosing API.
    """
    static, gaps = _read_package(probe_package({"__init__.py": _DEP + body}))
    imported = find_deprecation_wrappers(_PKG)
    assert not gaps
    assert _rows(static) == _rows(imported)
    assert [row.function for row in imported] == expected
    assert [row.deprecated_info.remove_in for row in static] == ["2.0"] * len(expected)
    assert _expiry_ids(static) == _expiry_ids(imported)


@pytest.mark.parametrize("alias", ["", "Product = _Base.Product\n"], ids=["inherited-only", "module-alias"])
def test_foreign_nested_class_alias(probe_package: Callable[..., Path], alias: str) -> None:
    """Keep the inherited nested method when the module also aliases the nested class it did not define.

    A package builds its public class on a private base from another module and exposes the nested class directly too.
    The alias has no scan of its own, because its class belongs to the other module, so it must not hide the method.
    """
    pkg = probe_package(
        {
            "__init__.py": f"from .base import _Base\nclass Catalog(_Base): pass\n{alias}",
            "base.py": _DEP + f"class _Base:\n    class Product:\n        @{_EXPIRED}\n        def old(self): pass\n",
        }
    )
    static, gaps = _read_package(pkg)
    assert not gaps
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Catalog.Product.old"]


@pytest.mark.parametrize(
    "sibling", [pytest.param({"sub.py": ""}, id="sibling-file"), pytest.param({}, id="no-sibling-file")]
)
@pytest.mark.parametrize("later", ["del sub", "from .impl import clean as sub"], ids=["deleted", "replaced"])
def test_wrapper_captured_before_package_rebinds(
    probe_package: Callable[..., Path], sibling: dict[str, str], later: str
) -> None:
    """Report a wrapper a facade captured from the package before the initializer dropped or replaced the name.

    The initializer lends an expired private function to its facade under a temporary name. The facade keeps it under a
    public name, while the finished package no longer shows it. The source read does not trace who took the name in
    between, so it names the initializer's binding in a gap and a strict static gate cannot pass silently.
    """
    pkg = probe_package(
        {
            "__init__.py": f"from .impl import _old as sub\nfrom .api import public\n{later}\n",
            "impl.py": _DEP + f"@{_EXPIRED}\ndef _old(): pass\ndef clean(): pass\n",
            "api.py": "from . import sub as public\n",
            **sibling,
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:public"]
    assert static == []
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "sub"))
    assert "held a deprecation wrapper that the module replaces or deletes later" in gap.detail


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        pytest.param(
            {
                "__init__.py": "from .impl import old as sub\nfrom .api import public\ndel sub\n",
                "impl.py": _DEP + f"@{_EXPIRED}\ndef old(): pass\n",
            },
            [f"{_PKG}.impl:old"],
            id="reported-by-its-own-module",
        ),
        pytest.param(
            {
                "__init__.py": "from .impl import clean as sub\nfrom .api import public\ndel sub\n",
                "impl.py": "def clean(): pass\n",
            },
            [],
            id="no-wrapper-involved",
        ),
    ],
)
def test_captured_name_without_missed_wrapper(
    probe_package: Callable[..., Path], files: dict[str, str], expected: list[str]
) -> None:
    """Stay quiet when a captured name hides no finding.

    The same temporary name is lent to the facade, but either the wrapper has a public name in its own module, which
    the scan reports there, or the function is not deprecated. A gap would fail a strict run for no reason.
    """
    pkg = probe_package({**files, "api.py": "from . import sub as public\n", "sub.py": ""})
    static, gaps = _read_package(pkg)
    assert not gaps
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == expected


@pytest.mark.parametrize("static", [False, True])
@pytest.mark.parametrize("flags", [pytest.param([], id="members"), pytest.param(["--no-include-members"], id="skip")])
def test_nested_member_expiry(
    probe_package: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, static: bool, flags: list[str]
) -> None:
    """Gate an expired nested method only when member discovery is enabled.

    The package re-exports a class deprecated in place. Its nested method expires before the outer class.
    """
    pkg = probe_package(
        {
            "__init__.py": "from .impl import Outer\n",
            "impl.py": _DEP + "@deprecated(deprecated_in='1', remove_in='4')\nclass Outer:\n"
            f"    class Widget:\n        @{_EXPIRED}\n        def old(self): pass\n",
        }
    )
    args = ["pydeprecate", "expiry", str(pkg), "--strict", "--version=3", *flags]
    monkeypatch.setattr(sys, "argv", args + (["--static"] if static else []))
    with pytest.raises(SystemExit) as exited:
        cli()
    assert exited.value.code == int(not flags)
    exclude = (f"{_PKG}.impl",)
    assert (
        _rows(_read_package(pkg=pkg, exclude=exclude)[0])
        == _rows(find_deprecation_wrappers(module=_PKG, exclude=exclude))
        == [f"{_PKG}:Outer"]
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param("class Catalog(_Base):\n    Product = _Base.Product\n", ["Catalog.Product.old"], id="base"),
        pytest.param(
            "class _Middle(_Base): pass\nclass Catalog(_Middle):\n    Product = _Base.Product\n",
            ["Catalog.Product.old"],
            id="distant-base",
        ),
        pytest.param(
            "_Product = _Base.Product\nclass Catalog(_Base):\n    Product = _Product\n",
            ["Catalog.Product.old"],
            id="module-alias",
        ),
        pytest.param("class Catalog:\n    Product = _Base.Product\n", [], id="unrelated-owner"),
        pytest.param(
            "_Product = _Base.Product\nclass Catalog:\n    Product = _Product\n", [], id="unrelated-module-alias"
        ),
    ],
)
def test_republished_nested_class_matches_import_scan(
    probe_package: Callable[..., Path], source: str, expected: list[str]
) -> None:
    """Report a base's nested class under the public subclass that republishes it, as the import scan does.

    A catalog inherits from a private base in a sibling module and spells out the product class it exposes. Its
    expired method has no other public path. A class that only borrows the product class owns none of its members.
    """
    nested = f"class _Base:\n    class Product:\n        @{_EXPIRED}\n        def old(self): pass\n"
    pkg = probe_package({"__init__.py": f"from .base import _Base\n{source}", "base.py": _DEP + nested})
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:{name}" for name in expected]
    assert gaps == []


def test_in_place_proxies_keep_expired_method(tmp_path: Path) -> None:
    """Report the original method once under the public proxy name.

    A library retires a private implementation and later wraps it again for its public facade.
    The method's earlier deadline remains visible through every in-place proxy.
    """
    source = (
        _DEP
        + "from deprecate import deprecated_class\n"
        + _WIDGET_CLASS
        + "_Widget = deprecated_class(deprecated_in='1', remove_in='3')(_Widget)\n"
        + "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_Widget)\n"
    )
    rows, gaps = _read_package(_write(tmp_path, {"__init__.py": source}))
    assert [(row.function, row.deprecated_info.remove_in) for row in rows] == [("Widget", "4"), ("Widget.old", "2.0")]
    assert not gaps


@pytest.mark.parametrize(
    ("outer_keys", "expected"),
    [
        pytest.param({"old": None, "save": None}, ["Widget", "Widget.old"], id="overlap"),
        pytest.param({"save": None}, ["Widget"], id="disjoint"),
    ],
)
def test_stacked_proxies_intersect_fallbacks(tmp_path: Path, outer_keys: dict[str, None], expected: list[str]) -> None:
    """Keep only fallback methods available through every proxy.

    Two replacements preserve different parts of a retired API. A method hidden by either replacement
    cannot be reached through the public name.
    """
    source = (
        _DEP
        + "from deprecate import deprecated_instance\n"
        + _WIDGET_CLASS
        + f"    @{_EXPIRED}\n    def load(self): pass\n    @{_EXPIRED}\n    def save(self): pass\n"
        + "_Widget = deprecated_instance(_Widget, target={}, attrs_mapping={'old': None, 'load': None}, "
        "deprecated_in='1', remove_in='3')\n"
        f"Widget = deprecated_instance(_Widget, target={{}}, attrs_mapping={outer_keys!r}, "
        "deprecated_in='1', remove_in='4')\n"
    )
    rows, gaps = _read_package(_write(tmp_path, {"__init__.py": source}))
    assert [row.function for row in rows] == expected
    assert not gaps


@pytest.mark.parametrize(
    ("body", "gapped"),
    [
        pytest.param(_WIDGET_CLASS, True, id="expired-method"),
        pytest.param("class _Widget: pass\n", False, id="empty-source"),
    ],
)
def test_unsettled_inner_proxy_reports_only_auditable_members(tmp_path: Path, body: str, gapped: bool) -> None:
    """Report an uncertain inner replacement once when it might expose a retired method.

    An outer proxy keeps the inner API intact, but a runtime switch controls whether callers see the
    original methods. A class with no deprecated members needs no warning.
    """
    source = (
        _DEP
        + "from deprecate import deprecated_class\nclass New: pass\n"
        + body
        + "_Widget = deprecated_class(target=New, skip_if=lambda: False, deprecated_in='1', remove_in='3')(_Widget)\n"
        + "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_Widget)\n"
    )
    rows, gaps = _read_package(_write(tmp_path, {"__init__.py": source}))
    assert [row.function for row in rows] == ["Widget"]
    assert [gap.detail for gap in gaps] == (
        [f"{_PKG}.Widget: a dynamic skip_if may expose additional source members"] if gapped else []
    )


@pytest.mark.parametrize(
    ("inner", "outer"),
    [
        pytest.param(", skip_if=lambda: False", "", id="condition-inside"),
        pytest.param("", ", skip_if=lambda: False", id="condition-outside"),
    ],
)
def test_settled_replacement_hides_dynamic_condition(
    probe_package: Callable[..., Path], inner: str, outer: str
) -> None:
    """Report no gap when one layer replaces the class for good, as the import scan does.

    A facade was replaced twice, once behind a runtime switch. The other replacement is unconditional, so no value of
    the switch lets a caller reach the original methods and strict CI has nothing to complain about.
    """
    source = (
        _DEP
        + "from deprecate import deprecated_class\nclass New: pass\n"
        + _WIDGET_CLASS
        + f"_Widget = deprecated_class(target=New{inner}, deprecated_in='1', remove_in='3')(_Widget)\n"
        + f"Widget = deprecated_class(target=New{outer}, deprecated_in='1', remove_in='4')(_Widget)\n"
    )
    static, gaps = _read_package(probe_package({"__init__.py": source}))
    with _collect_skipped_modules() as skipped:
        live = find_deprecation_wrappers(_PKG)
    assert _rows(static) == _rows(live) == [f"{_PKG}:Widget"]
    assert gaps == []
    assert skipped == {}


def test_proxy_import_cycle_reports_gap(tmp_path: Path) -> None:
    """Stop when a proxy's input leads back to the same proxy.

    A facade wraps an implementation imported from a bridge module. The bridge re-exports the facade's own
    binding, leaving no source class whose methods the scanner can audit.
    """
    pkg = _write(
        tmp_path,
        {
            "__init__.py": "from deprecate import deprecated_class\nfrom .bridge import _input\n"
            "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_input)\n",
            "bridge.py": "from . import Widget as _input\n",
        },
    )
    rows, gaps = _read_package(pkg)
    assert [row.function for row in rows] == ["Widget"]
    (gap,) = gaps
    assert (gap.kind, gap.subject) == (_GapKind.STATIC_UNRESOLVED, (_PKG, "Widget"))
    assert "cycle" in gap.detail


def test_proxy_reexport_excludes_implementation_members(probe_package: Callable[..., Path]) -> None:
    """Leave excluded class implementations out of member scans.

    A facade exposes a proxy while the audit deliberately excludes the module defining the class.
    """
    pkg = probe_package(
        {
            "__init__.py": "from .impl import Widget\n",
            "impl.py": _DEP + "from deprecate import deprecated_class\n"
            "@deprecated_class(deprecated_in='1', remove_in='4')\nclass Widget:\n"
            f"    @{_EXPIRED}\n    def old(self): pass\n",
        }
    )
    exclude = (f"{_PKG}.impl",)
    static, gaps = _read_package(pkg=pkg, exclude=exclude)
    imported = find_deprecation_wrappers(module=_PKG, exclude=exclude)
    assert not gaps
    assert _rows(static) == _rows(imported) == [f"{_PKG}:Widget"]
    shallow, gaps = _read_package(pkg=pkg, recursive=False)
    assert not gaps
    assert (
        _rows(shallow)
        == _rows(find_deprecation_wrappers(module=_PKG, recursive=False))
        == [f"{_PKG}:Widget", f"{_PKG}:Widget.old"]
    )


@pytest.mark.parametrize(
    ("source_body", "gapped"),
    [
        pytest.param("    def keep(self): pass\n", False, id="no-deprecated-members"),
        pytest.param(f"    @{_EXPIRED}\n    def old(self): pass\n", True, id="deprecated-member"),
    ],
)
def test_unsettled_proxy_share_needs_members_to_gap(
    probe_package: Callable[..., Path], source_body: str, gapped: bool
) -> None:
    """Report an unsettled warn-only fallback only when the source class has members to audit.

    A package keeps a plain source class behind a proxy whose replacement class is named in the source, so the
    replacement's attributes are not read statically. With nothing deprecated in the source there is nothing the proxy
    could hide, and a strict run must not fail for it.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "from deprecate import deprecated_class\nclass New:\n    x = 1\n"
            f"class _Widget:\n    x = 2\n{source_body}"
            "Widget = deprecated_class(target=New, deprecated_in='1', remove_in='4', attrs_mapping={'x': None})"
            "(_Widget)\n"
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Widget"]
    assert len(gaps) == int(gapped)


def test_proxied_nested_class_bound_at_module_level(probe_package: Callable[..., Path]) -> None:
    """Report a nested class of a proxied source once, under the module-level alias that already owns it.

    A package keeps a retired catalog class behind a proxy and also exposes its nested product class under a name of its
    own. Listing the expired method under both ``Catalog.Product`` and ``Product`` would double every finding.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP + "from deprecate import deprecated_class\n"
            f"class _Catalog:\n    class Product:\n        @{_EXPIRED}\n        def lookup(self): pass\n"
            "Product = _Catalog.Product\n"
            "Catalog = deprecated_class(deprecated_in='1', remove_in='4')(_Catalog)\n"
        }
    )
    static, gaps = _read_package(pkg)
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == [f"{_PKG}:Catalog", f"{_PKG}:Product.lookup"]
    assert not gaps


@pytest.mark.parametrize(
    ("include_members", "exclude", "gaps"),
    [
        pytest.param(True, (), 1, id="members-audited"),
        pytest.param(False, (), 0, id="members-not-requested"),
        pytest.param(True, (f"{_PKG}.impl",), 0, id="source-module-excluded"),
    ],
)
def test_replaced_class_gap_follows_member_scan(
    probe_package: Callable[..., Path], include_members: bool, exclude: tuple[str, ...], gaps: int
) -> None:
    """Report a class a decorator may replace only while its members are audited and its module is not excluded.

    A package registers its retired class through a decorator that may return another class, then re-exports a proxy
    over it. A run that leaves members out, or excludes the module holding the class, asked not to audit them, so a
    strict run must not fail for members the caller excluded.
    """
    pkg = probe_package(
        {
            "__init__.py": "from .impl import Widget\n",
            "impl.py": _DEP
            + "from deprecate import deprecated_class\nclass _New: pass\ndef replace(cls): return _New\n@replace\n"
            + _WIDGET_CLASS
            + "Widget = deprecated_class(deprecated_in='1', remove_in='4')(_Widget)\n",
        }
    )
    _, found = _read_package(pkg, include_members=include_members, exclude=exclude)
    assert len(found) == gaps


@pytest.mark.parametrize("static", [False, True])
@pytest.mark.parametrize(
    ("target", "members"),
    [
        pytest.param("_Widget", True, id="same-class"),
        pytest.param("_Alias", True, id="same-class-alias"),
        pytest.param("_Other", False, id="distinct-class"),
    ],
)
@pytest.mark.parametrize(
    "expression",
    [
        pytest.param("deprecated_class({settings})(_Widget)", id="class"),
        pytest.param("deprecated_instance(_Widget, {settings})", id="instance"),
    ],
)
def test_proxy_target_identity(
    probe_package: Callable[..., Path], expression: str, target: str, members: bool, static: bool
) -> None:
    """Keep expired methods when a proxy still serves the same class.

    A package publishes a private class only through a deprecated alias. The old method remains reachable unless
    the target names a different class, even when two names refer to the private class.
    """
    settings = f"target={target}, deprecated_in='1', remove_in='4'"
    pkg = probe_package(
        {
            "__init__.py": _DEP
            + "from deprecate import deprecated_class, deprecated_instance\n"
            + _WIDGET_CLASS
            + "_Alias = _Widget\nclass _Other: pass\n"
            + f"Widget = {expression.format(settings=settings)}\n"
        }
    )
    rows, gaps = _read_package(pkg) if static else (find_deprecation_wrappers(_PKG), [])
    expected = [("Widget", "4"), ("Widget.old", "2.0")] if members else [("Widget", "4")]
    assert [(row.function, row.deprecated_info.remove_in) for row in rows] == expected
    assert not gaps


@pytest.mark.parametrize(
    ("settings", "members"),
    [
        pytest.param("target={}, skip_if=True", True, id="always-skipped"),
        pytest.param("target=TargetMode.NOTIFY", True, id="no-replacement"),
        pytest.param("target={}", False, id="replacement-without-fallback"),
        pytest.param("target={}, attrs_mapping={'copy': None}", False, id="fallback-the-replacement-has"),
        pytest.param("target={}, attrs_mapping={'old': None}", True, id="fallback-the-replacement-lacks"),
    ],
)
def test_proxy_source_share_matches_import_scan(
    probe_package: Callable[..., Path], settings: str, members: bool
) -> None:
    """Serve the same source members of a proxied class whether the package is imported or read statically.

    A package keeps its retired class behind a proxy that forwards to a literal replacement. Which expired source
    methods stay reachable depends on the skip condition and the warn-only attributes the replacement lacks; both
    scans must apply one rule, or a CI gate would change its verdict with the discovery mode.
    """
    pkg = probe_package(
        {
            "__init__.py": _DEP
            + "from deprecate import TargetMode, deprecated_instance\n"
            + _WIDGET_CLASS
            + f"Widget = deprecated_instance(_Widget, {settings}, deprecated_in='1', remove_in='4')\n"
        }
    )
    static, gaps = _read_package(pkg)
    expected = [f"{_PKG}:Widget", f"{_PKG}:Widget.old"] if members else [f"{_PKG}:Widget"]
    assert _rows(static) == _rows(find_deprecation_wrappers(_PKG)) == expected
    assert not gaps
