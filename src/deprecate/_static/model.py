"""The values the static reader builds and passes around: wrappers, per-module facts and one read setting."""

import ast
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, Optional, Union

from deprecate._gaps import _INNER_DEPRECATION
from deprecate._static.consts import _DEPRECATE_MODULES, _TYPE_CHECKING_FLAGS, _Factory
from deprecate._static.scope import (
    _direct_bindings,
    _dotted,
    _globals_rebinds,
    _NameBinding,
    _scope_events,
    _single,
)
from deprecate._types import DeprecationConfig
from deprecate.audit import DeprecationWrapperInfo
from deprecate.audit._version import _absolute_import


@dataclass(frozen=True)
class _StaticWrapperInfo(DeprecationWrapperInfo):
    """A wrapper read from source; ``unresolved`` maps each setting the source does not settle to its gap detail."""

    unresolved: Mapping[str, str] = field(default_factory=dict)
    #: The ``id`` of every configuration this row answers for: the wrapper's own and those of its inner layers. An
    #: alias in a class body is another wrapper object that shares the configuration.
    covers: frozenset[int] = field(default=frozenset(), repr=False, compare=False)


class _StaticTarget:
    """A replacement target named in source but never evaluated: callable, and named by its source text.

    Being callable, it counts as a forwarding target for the ``message-required`` rule, as the real callable would; its
    ``__qualname__`` and empty ``__module__`` make a report name it by what the source wrote.

    Examples:
        >>> target = _StaticTarget("new_func")
        >>> callable(target), target.__qualname__
        (True, 'new_func')

    """

    def __init__(self, text: str) -> None:
        self.__qualname__ = text
        self.__name__ = text
        self.__module__ = ""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        """Refuse to run: the replacement was only read, never imported."""
        raise TypeError(f"`{self.__qualname__}` was read from source by `--static` and cannot be called")


class _StaticDataTarget:
    """A replacement object named in source but never evaluated: plain data, so never callable.

    A ``deprecated_instance`` target that is not callable is served under the old name, but the built-in warning cannot
    name it, so ``message-required`` counts only an ``attrs_mapping`` or a custom message as guidance, as at runtime.

    Examples:
        >>> target = _StaticDataTarget("{'a': 1}")
        >>> callable(target), target.__qualname__
        (False, "{'a': 1}")

    """

    def __init__(self, text: str) -> None:
        self.__qualname__ = text
        self.__name__ = text
        self.__module__ = ""


#: Expressions that build a plain data object (a literal, a display, a comprehension): never callable.
_DATA_DISPLAYS = (
    ast.Constant,
    ast.Dict,
    ast.List,
    ast.Set,
    ast.Tuple,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.JoinedStr,
)


def _may_be_callable_class(node: ast.ClassDef) -> bool:
    """Tell whether instances of a same-file class could be called.

    That holds when the class defines ``__call__`` or has bases that may define it.

    Examples:
        >>> _may_be_callable_class(ast.parse("class C: __call__ = lambda self: None").body[0])
        True
        >>> _may_be_callable_class(ast.parse("class C: pass").body[0])
        False

    """
    # any base other than plain ``object`` (or a metaclass keyword) may bring a ``__call__`` along
    if node.keywords or any(not (isinstance(base, ast.Name) and base.id == "object") for base in node.bases):
        return True
    stack: list[ast.AST] = list(node.body)
    while stack:
        stmt = stack.pop()
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if stmt.name == "__call__":
                return True
            continue  # bindings inside a nested scope do not belong to this class
        # ``__call__ = ...`` in the class body defines it just as a ``def`` does
        if isinstance(stmt, ast.Name) and stmt.id == "__call__" and isinstance(stmt.ctx, ast.Store):
            return True
        # ``from m import f as __call__`` also binds the name inside the class body
        if isinstance(stmt, (ast.Import, ast.ImportFrom)) and any(
            (alias.asname or alias.name.split(".")[0]) == "__call__" for alias in stmt.names
        ):
            return True
        if not isinstance(stmt, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            stack.extend(ast.iter_child_nodes(stmt))
    return False


@dataclass(eq=False)
class _SourceWrapper:
    """One wrapper object the source builds; bound to every name an assignment or import gives it."""

    module: str
    #: Whether the wrapper is a proxy (``None``: built from an imported object whose kind the source does not show).
    proxy: Optional[bool]
    api_type: str
    config: DeprecationConfig
    unresolved: dict[str, str] = field(default_factory=dict)
    #: The ``__name__`` the import scan reads off the wrapper: the name of the decorated ``def``; ``None`` where the
    #: source does not settle it, so such a wrapper never owns a canonical binding.
    own_name: Optional[str] = None
    #: Absolute path of the file that defines the deprecated object, as the import scan records it; ``None`` where the
    #: source does not show the definition (an instance, an object imported from another module).
    source_file: Optional[str] = None
    #: First line of that definition, its first decorator included; ``None`` with no ``source_file`` and for a module.
    source_line: Optional[int] = None
    policy_api_types: tuple[str, ...] = ()
    #: Retain the binding at decoration time. Further assignments can replace the original name.
    wrapped: "_Value" = None
    stacked: bool = False
    #: The class statement's name, for a proxy a decorator built over a class nested in another class body.
    nested_name: Optional[str] = None
    unresolved_input: Optional[str] = None
    #: Proxy routing facts. None means the source does not settle the corresponding choice.
    skip_if: Optional[bool] = False
    target_binding: "_Value" = None
    target_type: Optional[type] = None
    fallback_attrs: Optional[set[str]] = field(default_factory=set)


class _InnerLayers(NamedTuple):
    """The schedules below a wrapper's own, and what the source leaves open about them."""

    schedules: tuple[DeprecationConfig, ...]
    #: Why a layer may be missing, which every rule has to know.
    reason: Optional[str]
    #: Why the start of a listed schedule is unknown, each distinct reason once; it matters to the grace window alone.
    start_reason: Optional[str]
    #: The ``id`` of every configuration below the outer one, also of one whose schedule the source does not settle.
    configs: frozenset[int] = frozenset()


def _inner_layers(wrapper: _SourceWrapper, resolve: Callable[["_Value"], tuple["_Value", bool]]) -> _InnerLayers:
    """Return the readable inner deadlines and the reasons any schedule remains incomplete.

    A computed start leaves grace unknown, but expiry still needs the literal deadline.
    A decorator may drop a link entirely, and the innermost layer may wrap an object the source does not settle.
    *resolve* follows in-tree import references.

    Examples:
        >>> outer = _SourceWrapper("pkg", False, "callable", DeprecationConfig(remove_in="4"))
        >>> outer.wrapped = _SourceWrapper("pkg", False, "callable", DeprecationConfig(remove_in="2"))
        >>> layers = _inner_layers(outer, resolve=lambda value: (value, False))
        >>> [config.remove_in for config in layers.schedules], layers.reason, layers.start_reason
        (['2'], None, None)
        >>> outer.wrapped.unresolved_input = "_old if flag else new"
        >>> _inner_layers(outer, resolve=lambda value: (value, False)).reason
        'factory input `_old if flag else new` is not resolved'

    """
    layers: list[DeprecationConfig] = []
    reason = _INNER_DEPRECATION if wrapper.stacked else None
    start_reasons: dict[str, None] = {}
    seen = {id(wrapper)}
    configs: set[int] = set()
    innermost = wrapper
    value, _ = resolve(wrapper.wrapped)
    while isinstance(value, _SourceWrapper) and id(value) not in seen:
        seen.add(id(value))
        configs.add(id(value.config))
        innermost = value
        if value.stacked or "remove_in" in value.unresolved:
            reason = _INNER_DEPRECATION
        elif "deprecated_in" in value.unresolved:
            found = f"inner deprecation: {value.unresolved['deprecated_in']}"
            start_reasons[found] = None
        if "remove_in" not in value.unresolved:
            layers.append(value.config)
        value, _ = resolve(value.wrapped)
    if reason is None and value is None and innermost.unresolved_input:
        reason = f"factory input `{innermost.unresolved_input}` is not resolved"
    return _InnerLayers(
        schedules=tuple(layers),
        reason=reason,
        start_reason="; ".join(start_reasons) or None,
        configs=frozenset(configs),
    )


#: A definition the source shows and the import scan places a wrapper at.
_Definition = Union[ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda]


def _first_line(node: _Definition) -> int:
    r"""Return the line the import scan places a definition at: its first decorator, else the definition itself.

    That is ``co_firstlineno`` of a function and ``__firstlineno__`` of a class (Python 3.13+), both of which count
    the decorators.

    Examples:
        >>> _first_line(ast.parse("x = 1\n@wrap\n@other\ndef f():\n    pass").body[1])
        2
        >>> _first_line(ast.parse("class C:\n    pass").body[0])
        1

    """
    decorators = [] if isinstance(node, ast.Lambda) else node.decorator_list
    return decorators[0].lineno if decorators else node.lineno


@dataclass(eq=False)
class _PlainClass:
    """A plain class with its bases, nested classes, wrappers, module aliases and other members (``None``)."""

    module: str
    members: dict[str, Union[_SourceWrapper, "_PlainClass", "_ModuleRef", None]]
    bases: list[ast.expr]
    is_dataclass: bool = False
    own_name: str = ""
    #: ``@dataclass(init=False)`` leaves the initializer of a base in place.
    generates_init: bool = False
    #: Bases captured at class definition, including bindings from the enclosing class body.
    local_bases: dict[ast.expr, Union["_PlainClass", str]] = field(default_factory=dict)
    #: Names whose first local assignment might leave an inherited member visible.
    conditional_members: set[str] = field(default_factory=set)
    #: Unadorned methods with no other binding, for narrowing an unread-base gap.
    plain_methods: set[str] = field(default_factory=set)
    #: An unknown class decorator can discard every member, even when another decorator is a dataclass.
    may_be_replaced: bool = False
    #: Field validation needs the original annotations and explicit constructor parameters.
    definition: Optional[ast.ClassDef] = None
    field_names: set[str] = field(default_factory=set)
    field_layers: list[_SourceWrapper] = field(default_factory=list)
    #: A property may have several schedules even though the ordinary scan reports only one.
    properties: dict[str, dict[str, Optional[_SourceWrapper]]] = field(default_factory=dict)
    #: Any metaclass but ``ABCMeta`` can make the class statement build another object.
    metaclass_may_replace: bool = False
    #: Attribute writes after class creation can replace a generated descriptor.
    changed_attrs: set[Optional[str]] = field(default_factory=set)


@dataclass(frozen=True)
class _ImportRef:
    """A name imported from another module of the scanned tree, resolved when rows are built."""

    module: str
    name: str


@dataclass(frozen=True)
class _PlainFunction:
    """Keep the original identity copied by a wrapper even across aliases and star re-exports."""

    module: str
    name: str


@dataclass(frozen=True)
class _PlainValue:
    """Keep the origin of a bound name with no wrapper, distinct from a missing name during import resolution."""

    module: str


@dataclass(frozen=True)
class _ModuleRef:
    """An in-tree module that can supply a qualified factory input after re-export."""

    module: str


_Value = Union[_SourceWrapper, _PlainClass, _PlainFunction, _PlainValue, _ModuleRef, _ImportRef, None]


@dataclass
class _ModuleFacts:
    """What one module binds at module level, its ``deprecated_module`` wrapper and its unrecognized factory uses."""

    bindings: dict[str, _Value]
    module_wrapper: Optional[_SourceWrapper]
    gaps: list[str]
    #: Each in-tree ``from X import *`` as ``(X, statement position)``, in statement order.
    star_sources: list[tuple[str, int]]
    #: A conditional first binding may leave the name absent from an implicit star export.
    possibly_absent: set[str]
    #: Names bound to a configured factory, for importers that apply it as a decorator.
    configured: dict[str, tuple["_Factory", "_FactorySettings"]] = field(default_factory=dict)
    #: The statement position of each name's last module-level binding, so a star import binds in statement order.
    positions: dict[str, int] = field(default_factory=dict)
    #: Every readable value a name was bound to, in statement order; a circular import may have copied any of them.
    history: dict[str, list[_Value]] = field(default_factory=dict)
    #: Names imported from the module's own package whose value at import time the source does not settle.
    uncertain_imports: dict[str, _ImportRef] = field(default_factory=dict)
    #: Each class a module-level statement may publish in a way the reader does not follow, with the line that reads it.
    published: list[tuple[_PlainClass, int]] = field(default_factory=list)


class _ParsedModule(NamedTuple):
    """One source file: its module name, path and syntax tree."""

    name: str
    path: Path
    tree: ast.Module

    @property
    def is_package(self) -> bool:
        """Whether the file is a package's ``__init__.py``."""
        return self.path.name == "__init__.py"


def _qualified_name(parsed: _ParsedModule, scope: Mapping[str, list[_NameBinding]], node: ast.expr) -> Optional[str]:
    r"""Return the dotted name *node* spells in *parsed*, its root resolved through the one import that binds it.

    Lets a decorator or base class be matched by what it really is (``dc.dataclass`` is ``dataclasses.dataclass``)
    whatever alias the module imported it under; ``None`` when *node* is not a plain name or attribute chain.

    Examples:
        >>> tree = ast.parse("import os as o\nfrom x import y")
        >>> parsed = _ParsedModule("pkg.mod", Path("pkg/mod.py"), tree)
        >>> scope = _scope_events(tree.body)
        >>> _qualified_name(parsed, scope, ast.parse("o.path", mode="eval").body)
        'os.path'
        >>> _qualified_name(parsed, scope, ast.parse("y.z", mode="eval").body)
        'x.y.z'
        >>> _qualified_name(parsed, scope, ast.parse("call()", mode="eval").body) is None
        True

    """
    dotted = _dotted(node)
    if dotted is None:
        return None
    root, dot, rest = dotted.partition(".")
    event = _single(scope, root)
    if event is not None and isinstance(event.value, ast.ImportFrom):
        origin = _absolute_import(parsed.name, parsed.is_package, event.value)
        source = next((alias.name for alias in event.value.names if (alias.asname or alias.name) == root), root)
        return f"{origin}.{source}{dot}{rest}"
    if event is not None and isinstance(event.value, ast.Import):  # ``import dataclasses as dc``
        source = next((alias.name for alias in event.value.names if alias.asname == root), root)
        return f"{source}{dot}{rest}"
    return dotted


class _FactoryCallArgs(NamedTuple):
    """The arguments of a factory call by parameter name, and an unresolved splat that may carry any of the others."""

    given: dict[str, ast.expr]
    #: How the unresolved splat reads in source, ``*args`` or ``**kwargs``; ``None`` when every argument is spelled.
    splat: Optional[str]
    duplicate: bool = False


class _SettingValue(NamedTuple):
    """A setting read from source: its value, or the reason the source does not settle it."""

    value: Any
    reason: Optional[str] = None


class _FactorySettings(NamedTuple):
    """The settings of one factory call, read in the module that spells them.

    ``target`` is classified but not normalised: ``("default",)``, ``("const", value)`` or ``("replacement", text,
    kind)``, since how a factory stores it depends on what the configured decorator is later applied to.

    """

    where: str
    deprecated_in: _SettingValue
    remove_in: _SettingValue
    template: _SettingValue
    args_mapping: _SettingValue
    attrs_mapping: _SettingValue
    target: _SettingValue
    target_binding: _Value
    skip_if: Optional[bool]


def _display(path: Path) -> str:
    """Return *path* relative to the working directory when it lies below it, else unchanged, for gap lines."""
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


#: A configured factory an in-tree module binds, or why the reader could not follow the name to one.
_Lookup = Union[tuple[_Factory, _FactorySettings], str, None]


class _ModuleScope(NamedTuple):
    """Every binding of a module's top-level names, and what the source leaves unsettled about them."""

    events: dict[str, list[_NameBinding]]
    #: Whether the module writes its globals under a computed key, so no module-level name is settled.
    unsettled: bool
    #: Whether a star import may bind names the reader cannot list (pyDeprecate's own star imports aside).
    foreign_star: bool
    direct: set[ast.AST]
    #: Ids of the ``if TYPE_CHECKING:`` statements at any depth, whose bodies type checkers read but no import runs.
    dead: frozenset[int]


def _class_shadowed(scope: ast.ClassDef, flags: Mapping[int, str]) -> set[int]:
    """Return the ids of the *flags* blocks in a class body that may read a flag the class bound before them."""
    events = _scope_events(scope.body)
    if events.keys().isdisjoint(flags.values()):
        return set()
    shadowed: set[int] = set()
    # the flag says whether a loop encloses the statement, whose next round sees a binding that follows it
    pending: list[tuple[ast.AST, bool]] = [(stmt, False) for stmt in scope.body]
    while pending:
        node, looped = pending.pop()
        # a method or nested class does not see the names of the class around it
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if (
            isinstance(node, ast.If)
            and id(node) in flags
            and any(
                # only a binding whose position is known to follow the block leaves the import visible
                looped or not isinstance(event.value, (ast.stmt, ast.expr)) or event.value.lineno < node.lineno
                for event in events.get(flags[id(node)], [])
            )
        ):
            shadowed.add(id(node))
        looped = looped or isinstance(node, (ast.For, ast.AsyncFor, ast.While))
        pending += [(child, looped) for child in ast.iter_child_nodes(node)]
    return shadowed


def _type_checking_blocks(parsed: _ParsedModule, events: Mapping[str, list[_NameBinding]]) -> frozenset[int]:
    r"""Return the ids of the ``if TYPE_CHECKING:`` statements that read the flag imported at module level.

    A block counts at any depth. A function that binds the name of the flag itself hides the import from its body, so a
    block in there may run and is left out. A class does so only from the binding on, and never for its methods.

    Examples:
        >>> source = "from typing import TYPE_CHECKING\n{}\n    if TYPE_CHECKING: pass"
        >>> scopes = ("class C:", "def f():", "def f(TYPE_CHECKING):", "class C:\n    TYPE_CHECKING = True")
        >>> modules = [_ParsedModule("m", Path("m.py"), ast.parse(source.format(scope))) for scope in scopes]
        >>> [len(_type_checking_blocks(parsed, _scope_events(parsed.tree.body))) for parsed in modules]
        [1, 1, 0, 0]
        >>> late = "from typing import TYPE_CHECKING\nclass C:\n    if TYPE_CHECKING: pass\n    TYPE_CHECKING = True"
        >>> module = _ParsedModule("m", Path("m.py"), ast.parse(late))
        >>> len(_type_checking_blocks(module, _scope_events(module.tree.body)))
        1

    """
    # Resolve only imported flags. A local object can share the spelling.
    imported = {name for name, bindings in events.items() if len(bindings) == 1 and bindings[0].kind == "import"}
    flags = {
        id(node): root
        for node in ast.walk(parsed.tree)
        if isinstance(node, ast.If)
        and (root := (_dotted(node.test) or "").partition(".")[0]) in imported
        and _qualified_name(parsed, events, node.test) in _TYPE_CHECKING_FLAGS
    }
    for scope in ast.walk(parsed.tree) if flags else ():
        if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(scope, ast.ClassDef):
            shadowed = _class_shadowed(scope, flags)
            flags = {block: root for block, root in flags.items() if block not in shadowed}
            continue
        bound = {node.arg for node in ast.walk(scope.args) if isinstance(node, ast.arg)}.union(
            _scope_events(scope.body)
        )
        if not bound.isdisjoint(flags.values()):
            shadowed = {id(node) for node in ast.walk(scope) if flags.get(id(node)) in bound}
            flags = {block: root for block, root in flags.items() if block not in shadowed}
    return frozenset(flags)


def _module_scope(parsed: _ParsedModule) -> _ModuleScope:
    r"""Return the bindings of *parsed*'s module-level names, rebinding through ``global`` or ``globals()`` included.

    Examples:
        >>> parsed = _ParsedModule("m", Path("m.py"), ast.parse("from foo import *\nglobals()['x'] = 1"))
        >>> scope = _module_scope(parsed)
        >>> scope.unsettled, scope.foreign_star, sorted(scope.events)
        (False, True, ['x'])

    """
    events = _scope_events(parsed.tree.body)
    for node in ast.walk(parsed.tree):  # a function's ``global name`` may rebind it at runtime
        for name in node.names if isinstance(node, ast.Global) else ():
            events.setdefault(name, []).append(_NameBinding("other"))
    dead = _type_checking_blocks(parsed, events)
    rebinds = _globals_rebinds(parsed.tree, dead=dead)
    for name in rebinds or ():  # as may ``globals()["NAME"] = ...``
        events.setdefault(name, []).append(_NameBinding("other"))
    if rebinds:  # such a write can set the flag itself, and its blocks then run
        dead = _type_checking_blocks(parsed, events)
    foreign_star = any(
        isinstance(node, ast.ImportFrom)
        and any(alias.name == "*" for alias in node.names)
        and _absolute_import(parsed.name, parsed.is_package, node) not in _DEPRECATE_MODULES
        for node in parsed.tree.body
    )
    return _ModuleScope(events, rebinds is None, foreign_star, _direct_bindings(parsed.tree.body), dead)
