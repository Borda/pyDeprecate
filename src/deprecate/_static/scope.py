"""Which names a source binds and how: factory aliases, scope events, and the ways a module rebinds a name."""

import ast
import functools
import importlib
import importlib.util
import os
import sys
import sysconfig
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Callable, NamedTuple, Optional, Union

from deprecate import TargetMode
from deprecate._static.consts import (
    _CONDITIONAL_STATEMENTS,
    _DATACLASS,
    _DEPRECATE_MODULES,
    _DICT_MUTATORS,
    _MEMBERLESS_MODULES,
    _Factory,
    _module_exports,
)

#: The dict methods that remove keys, so one called on a module namespace may delete any global.
_DELETING_METHODS = frozenset({"pop", "popitem", "clear", "__delitem__"})

#: The builtins that return the namespace of the running frame: the globals at module level, a class body's own.
_LOCALS_CALLS = frozenset({"vars", "locals"})


def _dotted(node: ast.expr) -> Optional[str]:
    """Return ``a.b.c`` for a name or attribute chain, else ``None``.

    Examples:
        >>> _dotted(ast.parse("a.b.c", mode="eval").body)
        'a.b.c'
        >>> _dotted(ast.parse("f().x", mode="eval").body) is None
        True

    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base is not None else None
    return None


@dataclass
class _PyDeprecateNames:
    """The names a module binds to recognized pyDeprecate objects, and the pyDeprecate modules it binds.

    ``ambiguous`` holds the names a pyDeprecate import binds that the source does not settle: bound inside a function,
    or bound at module level more than once. What such a name holds depends on runtime, so each use of it is a gap.

    """

    names: dict[str, _Factory] = field(default_factory=dict)
    modules: dict[str, str] = field(default_factory=dict)
    ambiguous: dict[str, Optional[_Factory]] = field(default_factory=dict)

    def merge(self, bound: "_PyDeprecateNames", *, settled: bool, scope: Mapping[str, list], star: bool) -> None:
        """Add what one import statement binds: settled when it is the name's only module-level binding."""
        for name, kind in bound.names.items():
            if settled and len(scope.get(name, [])) == (0 if star else 1):
                self.names[name] = kind
            else:
                self.ambiguous[name] = kind
        for name, module in bound.modules.items():
            # settled when this import is the module's only binding of the name, or every binding is a plain
            # ``import deprecate...`` (they all bind the same package)
            if settled and (len(scope.get(name, [])) == 1 or _binds_package_only(scope.get(name, []), name)):
                self.modules[name] = module
            else:
                self.ambiguous[name] = None

    def settle(self) -> "_PyDeprecateNames":
        """Drop from ``ambiguous`` the names a module-level import settles; a function-local import shadows locally."""
        self.ambiguous = {
            name: kind for name, kind in self.ambiguous.items() if name not in self.names and name not in self.modules
        }
        return self

    def kind(self, node: ast.expr) -> Optional[_Factory]:
        """Return what *node* (``deprecated``, ``d.deprecated``, ``deprecate.proxy.deprecated_class``) refers to."""
        if isinstance(node, ast.Name):
            return self.names.get(node.id)
        dotted = _dotted(node)
        if dotted is None or "." not in dotted:
            return None
        root, _, rest = dotted.partition(".")
        module = self.modules.get(root)
        if module is None:
            return None
        module_path, _, attr = f"{module}.{rest}".rpartition(".")
        return _module_exports(module_path).get(attr)

    def target_mode(self, node: ast.expr) -> Optional[TargetMode]:
        """Return the :class:`~deprecate.TargetMode` member *node* spells (``TargetMode.NOTIFY``), else ``None``."""
        if not isinstance(node, ast.Attribute) or self.kind(node.value) is not _Factory.TARGET_MODE:
            return None
        return TargetMode.__members__.get(node.attr)


def _binds_package_only(events: Sequence["_NameBinding"], name: str) -> bool:
    r"""Tell whether every binding of *name* is a plain ``import deprecate[.sub]``, which all bind the same package.

    Examples:
        >>> tree = ast.parse("import deprecate\nimport deprecate.proxy")
        >>> _binds_package_only(_scope_events(tree.body)["deprecate"], "deprecate")
        True
        >>> tree = ast.parse("import deprecate\ndeprecate = None")
        >>> _binds_package_only(_scope_events(tree.body)["deprecate"], "deprecate")
        False

    """
    return name == "deprecate" and all(
        isinstance(event.value, ast.Import)
        and all(alias.asname is None for alias in event.value.names if alias.name.split(".")[0] == name)
        for event in events
    )


def _module_level_nodes(tree: ast.Module, dead: Collection[int] = frozenset()) -> set[int]:
    """Return the ids of the nodes that run at module level: everything outside function, class and lambda bodies.

    Used to tell an import that always runs at import time from one hidden inside a function (a lazy import), whose
    binding is not settled. The body of an ``if`` whose ``id`` is in *dead* never runs, so it is left out as well.

    """
    found: set[int] = set()
    stack: list[ast.AST] = list(tree.body)
    while stack:
        node = stack.pop()
        found.add(id(node))
        if isinstance(node, ast.If) and id(node) in dead:
            stack.extend([node.test, *node.orelse])
        elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(node))
    return found


def _direct_aliases(tree: ast.Module) -> _PyDeprecateNames:
    """Collect the pyDeprecate names and modules a module's own import statements bind, without following re-exports.

    This is the per-file starting point; the tree reader then adds the names a module re-exports from other modules of
    the scanned tree.

    """
    aliases = _PyDeprecateNames()
    top = _module_level_nodes(tree)
    scope = _scope_events(tree.body)
    for node in ast.walk(tree):
        bound = _PyDeprecateNames()
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] != "deprecate":
                    continue
                # ``import deprecate.proxy`` binds ``deprecate``
                bound.modules[alias.asname or "deprecate"] = alias.name if alias.asname else "deprecate"
        # an absolute ``from <pyDeprecate module> import ...``; relative imports and other packages bind nothing here
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module in _DEPRECATE_MODULES:
            for alias in node.names:
                _bind_from_deprecate(bound, node.module, alias)
        else:
            continue
        star = any(alias.name == "*" for alias in node.names)
        aliases.merge(bound, settled=id(node) in top, scope=scope, star=star)
    return aliases.settle()


def _bind_from_deprecate(aliases: _PyDeprecateNames, module: str, alias: ast.alias) -> None:
    """Record what one ``from <pyDeprecate module> import <alias>`` binds: a factory, a star export or a submodule."""
    if alias.name == "*":
        aliases.names.update(_module_exports(module, star=True))
        return
    local = alias.asname or alias.name
    kind = _module_exports(module).get(alias.name)
    if kind is not None:
        aliases.names[local] = kind
    elif f"{module}.{alias.name}" in _DEPRECATE_MODULES:
        aliases.modules[local] = f"{module}.{alias.name}"


class _NameBinding(NamedTuple):
    """One binding of a name in a scope: how it is bound, and the assigned value for a plain assignment."""

    kind: str  # "assign", "def", "class", "import" or "other"
    value: Optional[ast.AST] = None


def _mangled(name: str, shadow: Mapping[str, list]) -> bool:
    """Tell whether a class body can read a private name under a different spelling."""
    return bool(shadow) and name.startswith("__") and not name.endswith("__")


def _direct_bindings(body: Sequence[ast.stmt]) -> set[ast.AST]:
    """Capture bindings made directly in a body, excluding definitions under conditional statements."""
    return {
        stmt.value if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None else stmt
        for stmt in body
    }


def _node_events(node: ast.AST, events: dict[str, list[_NameBinding]]) -> list[ast.AST]:
    """Record the bindings *node* itself makes in its scope and return the child nodes still to visit.

    A ``def``, ``class`` or lambda opens a scope of its own, so only the parts of a ``def`` or ``class`` that run in
    this scope are visited (see :func:`_definition_parts`), and only the defaults of a lambda, never its body. A plain
    ``name = value`` records its value; a star import binds names the reader cannot list here; any other store or delete
    (loop target, ``with ... as``, walrus, augmented assignment) binds opaquely.

    Examples:
        >>> source = "def f(fn=lambda a=(flag := 1), *, b=(other := 2): (local := a)): pass"
        >>> sorted(_scope_events(ast.parse(source).body))
        ['f', 'flag', 'other']

    """
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        events[node.name].append(_NameBinding("class" if isinstance(node, ast.ClassDef) else "def", node))
        return _definition_parts(node)
    if isinstance(node, ast.Lambda):
        # a lambda's defaults run in this scope when it is built; its body runs later, in its own scope
        return [*node.args.defaults, *(default for default in node.args.kw_defaults if default)]
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        return _assignment_events(node, events)
    if isinstance(node, ast.comprehension):
        # A comprehension's loop variable is local, even when it reuses a deleted module name.
        return [node.iter, *node.ifs]
    # Pattern captures store their names as strings, without a Name(Store) child.
    if sys.version_info >= (3, 10) and isinstance(node, (ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
        captured = node.rest if isinstance(node, ast.MatchMapping) else node.name
        if captured:
            events[captured].append(_NameBinding("other"))
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        _import_events(node, events)
    # a name stored or deleted anywhere else (loop target, ``with ... as``, walrus, ``del``) binds it opaquely
    elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        events[node.id].append(_NameBinding("other"))
    else:
        return list(ast.iter_child_nodes(node))
    return []


def _assignment_events(node: Union[ast.Assign, ast.AnnAssign], events: dict[str, list[_NameBinding]]) -> list[ast.AST]:
    """Record the plain names an assignment binds to its value and return its parts still to visit.

    An annotation counts as well: an eager one runs with the statement, as in :func:`_definition_parts`.

    Examples:
        >>> events = {"x": []}
        >>> [ast.unparse(part) for part in _assignment_events(ast.parse("x: (flag := int) = 1").body[0], events)]
        ['1', '(flag := int)']
        >>> [event.kind for event in events["x"]]
        ['assign']

    """
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    if len(targets) > 1 and isinstance(node.value, ast.Dict):
        # A chained assignment shares a mutable dictionary even without a later read of its first name.
        return [*targets, node.value]
    rest: list[ast.AST] = [node.value] if node.value is not None else []
    if isinstance(node, ast.AnnAssign):
        rest.append(node.annotation)
    for target in targets:
        if not isinstance(target, ast.Name):
            rest.append(target)
        elif node.value is not None:
            events[target.id].append(_NameBinding("assign", node.value))
    return rest


def _definition_parts(node: Union[ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef]) -> list[ast.AST]:
    r"""Return the parts of a definition that run in the enclosing scope, so a walrus there binds a name in it.

    A function's parameter and return annotations count as well: an eager annotation runs with the definition, and a
    postponed one cannot hold a walrus, as the compiler rejects it, so it binds nothing either way.

    Examples:
        >>> parts = _definition_parts(ast.parse("@deco\ndef f(a=(flag := 1), *, b: int = None) -> str: pass").body[0])
        >>> [ast.unparse(part) for part in parts]
        ['deco', '(flag := 1)', 'None', 'int', 'str']

    """
    if isinstance(node, ast.ClassDef):
        return [*node.decorator_list, *node.bases, *(keyword.value for keyword in node.keywords)]
    arguments = node.args
    # every parameter, positional-only, keyword-only and the ``*`` and ``**`` catch-alls included
    parameters = [*arguments.posonlyargs, *arguments.args, arguments.vararg, *arguments.kwonlyargs, arguments.kwarg]
    annotations = [parameter.annotation for parameter in parameters if parameter is not None and parameter.annotation]
    # decorators, then defaults, then parameter and return annotations, the order the definition evaluates them in
    return [
        *node.decorator_list,
        *arguments.defaults,
        *(default for default in arguments.kw_defaults if default),
        *annotations,
        *([node.returns] if node.returns is not None else []),
    ]


def _import_events(node: Union[ast.Import, ast.ImportFrom], events: dict[str, list[_NameBinding]]) -> None:
    """Record what an import binds: ``import a.b`` binds ``a``; ``from x import a as b`` binds ``b``."""
    for alias in node.names:
        if isinstance(node, ast.Import):
            events[alias.asname or alias.name.split(".")[0]].append(_NameBinding("import", node))
        elif alias.name != "*":
            events[alias.asname or alias.name].append(_NameBinding("import", node))


def _scope_events(body: Sequence[ast.stmt]) -> dict[str, list[_NameBinding]]:
    """Return every binding of every name in a module or class body, compound statements included.

    The walk keeps its own stack, so a deeply nested expression (a long generated concatenation) cannot exhaust the
    interpreter's recursion limit.

    """
    events: dict[str, list[_NameBinding]] = defaultdict(list)
    stack: list[ast.AST] = list(body)
    while stack:
        stack.extend(_node_events(stack.pop(), events))
    return dict(events)


def _copied_reads(tree: ast.Module, factory_kind: Callable[[ast.expr], Optional[_Factory]]) -> set[int]:
    """Identify dictionary reads that only supply a copy or a factory setting."""
    copied: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            factory = factory_kind(node.func)
            # Field decorators copy their first positional argument before installing any aliases.
            if factory is _Factory.FIELDS and node.args:
                copied.add(id(node.args[0]))
            copied.update(id(keyword.value) for keyword in node.keywords if keyword.arg is None or factory)
        elif isinstance(node, ast.Dict):
            copied.update(id(value) for key, value in zip(node.keys, node.values) if key is None)
    return copied


def _escaped_names(tree: ast.Module, factory_kind: Callable[[ast.expr], Optional[_Factory]]) -> set[str]:
    r"""Return the names whose object the module hands to code that may change it, so a dict they hold is not settled.

    A dict stays as its literal spells it only while every read of its name copies it — a ``**name`` splat into a call
    or a dict display — or passes it as a factory keyword or a field mapping. Any other read
    may change it: ``name[key] = ...``, ``name.update(...)``, an alias (``other = name``, then ``other[key] = ...``) or
    a helper call (``bump(name)``).

    Examples:
        >>> tree = ast.parse("KW = {}\nprint(**KW)\nCOPY = {**KW}\nM = {}\nALIAS = M")
        >>> sorted(_escaped_names(tree, lambda func: None))
        ['M', 'print']

    """
    copied = _copied_reads(tree, factory_kind)
    return {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and id(node) not in copied
    }


def _deferred_annotations(tree: ast.Module) -> bool:
    """Check whether the interpreter or the module postpones annotation evaluation."""
    # Python 3.14 defers annotations by default. Earlier versions need the future import.
    return sys.version_info >= (3, 14) or any(
        isinstance(stmt, ast.ImportFrom)
        and stmt.module == "__future__"
        and any(alias.name == "annotations" for alias in stmt.names)
        for stmt in tree.body
    )


def _globals_rebinds(tree: ast.Module, dead: Collection[int] = frozenset()) -> Optional[set[str]]:
    r"""Return the names the module rebinds through ``globals()``, ``vars()`` or ``setattr(sys.modules[...], ...)``.

    ``None`` when such a write names no literal key (``globals().update(...)``, ``globals()[key] = ...``), so it may
    rebind any name. Function bodies count here too because a helper may be called later; the body of an ``if`` whose
    ``id`` is in *dead* (``if TYPE_CHECKING:``) never runs, so it does not.

    Examples:
        >>> tree = ast.parse("import sys\nglobals()['A'] = 1\nsetattr(sys.modules[__name__], 'B', 2)")
        >>> sorted(_globals_rebinds(tree))
        ['A', 'B']
        >>> _globals_rebinds(ast.parse("globals().update(a=1)")) is None
        True

    """
    return _namespace_writes(
        _executed_nodes(tree, deferred=_deferred_annotations(tree), include_bodies=True, dead=dead)
    )


def _may_be_empty(clauses: Sequence[ast.comprehension]) -> bool:
    """Tell whether the *clauses* of a comprehension may give no item, so its result expression may never run.

    Examples:
        >>> sources = ("[x for x in (1, 2)]", "[x for x in (1, 2) if x]", "[x for x in items]", "[x for x in (*a,)]")
        >>> [_may_be_empty(ast.parse(source, mode="eval").body.generators) for source in sources]
        [False, True, True, True]

    """
    # A filter can drop every item. Only an explicit element guarantees a literal is nonempty.
    return any(
        clause.ifs
        or not isinstance(clause.iter, (ast.Tuple, ast.List, ast.Set))
        or all(isinstance(item, ast.Starred) for item in clause.iter.elts)
        for clause in clauses
    )


def _executed_nodes(
    tree: ast.AST,
    *,
    deferred: bool,
    include_bodies: bool = False,
    module_scope: bool = True,
    dead: Collection[int] = frozenset(),
) -> Iterator[tuple[ast.AST, bool, bool]]:
    r"""Yield nodes with flags for module scope and conditional execution.

    Only the whole-module binding inventory includes function bodies. The statement walk visits
    decorators, defaults and eager annotations in the enclosing scope and class bodies in their own.
    *module_scope* is the flag of *tree* itself, ``False`` for a statement of a class body. The body of an ``if``
    whose ``id`` is in *dead*, such as an ``if TYPE_CHECKING:`` body, never runs, so it is skipped. A bare annotation
    (``owner.name: int``) evaluates the owner of its target but stores nothing, so the target itself is left out. The
    message of an ``assert`` runs only when the test fails.

    Examples:
        >>> tree = ast.parse("@deco\ndef f(a=default):\n    return body")
        >>> sorted(n.id for n, _, _ in _executed_nodes(tree, deferred=False) if isinstance(n, ast.Name))
        ['deco', 'default']
        >>> tree = ast.parse("if TYPE_CHECKING:\n    skipped\nelse:\n    kept")
        >>> walked = _executed_nodes(tree, deferred=False, dead={id(tree.body[0])})
        >>> sorted(n.id for n, _, _ in walked if isinstance(n, ast.Name))
        ['TYPE_CHECKING', 'kept']
        >>> tree = ast.parse("owner.name: int")
        >>> [ast.unparse(n) for n, _, _ in _executed_nodes(tree, deferred=True) if isinstance(n, ast.expr)]
        ['owner']

    """
    stack = [(tree, module_scope, False)]
    while stack:
        node, module_scope, conditional = stack.pop()
        yield node, module_scope, conditional
        if isinstance(node, ast.AnnAssign) and node.value is None:
            # the statement runs every part of its target but the final store, then its annotation unless deferred
            parts = [part for part in ast.iter_child_nodes(node.target) if isinstance(part, ast.expr)]
            parts += [] if deferred else [node.annotation]
            stack.extend((part, module_scope, conditional) for part in parts)
            continue
        if isinstance(node, ast.GeneratorExp) and not include_bodies:
            # Only the outer iterable runs when the generator is constructed.
            stack.append((node.generators[0].iter, module_scope, conditional))
            continue
        skippable = isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp)) and _may_be_empty(node.generators)
        for field_name, value in ast.iter_fields(node):
            # neither a deferred annotation nor a dead ``if`` body, such as one only type checkers read, ever runs
            if (deferred and field_name in ("annotation", "returns")) or (
                field_name == "body" and isinstance(node, ast.If) and id(node) in dead
            ):
                continue
            child_module_scope = module_scope
            # Defaults and decorators still use the enclosing namespace, even on a nested definition.
            if field_name == "body" and isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
            ):
                if not include_bodies and not isinstance(node, ast.ClassDef):
                    continue
                child_module_scope = False
            # An empty iterable skips the result expression, loop target and filters. The first iterable
            # inherits the enclosing condition, while each later clause depends on a previous iteration.
            guarded = (
                conditional
                or isinstance(node, _CONDITIONAL_STATEMENTS)
                or (isinstance(node, ast.IfExp) and field_name != "test")
                or (isinstance(node, ast.Assert) and field_name == "msg")  # built only for a failing test
                or (skippable and field_name != "generators")
                or (isinstance(node, ast.comprehension) and field_name != "iter")
            )
            children = value if isinstance(value, list) else (value,)
            # Boolean operations and chained comparisons can short-circuit after their first operand.
            short_circuit = isinstance(node, ast.BoolOp) or (
                isinstance(node, ast.Compare) and field_name == "comparators"
            )
            for index, child in enumerate(children):
                if isinstance(child, ast.AST):
                    may_skip = guarded or (index > 0 and (skippable or short_circuit))
                    stack.append((child, child_module_scope, may_skip))


def _namespace_writes(
    nodes: Iterable[tuple[ast.AST, bool, bool]],
    *,
    uncertain: Optional[set[str]] = None,
    module: Optional[str] = None,
    values: Optional[list[tuple[str, ast.expr]]] = None,
) -> Optional[set[str]]:
    """Return literal keys written into the module namespace, or ``None`` for a computed key.

    A ``sys.modules`` entry surely names this module only under ``__name__`` or under *module*, its own name when the
    caller knows it. Another literal name is a different module, whose writes are skipped once *module* is known; any
    other entry may or may not be this module, so its write is uncertain. When supplied, *values* collects each literal
    key a ``setattr`` call writes with the expression it stores there.

    """
    found: set[str] = set()
    for node, module_scope, conditional in nodes:
        # A walrus binds in the enclosing scope, unlike a comprehension's local loop target.
        if module_scope and conditional and uncertain is not None and isinstance(node, ast.NamedExpr):
            uncertain.add(node.target.id)
        # ``globals().update(...)`` and kin change a namespace with no literal key, so any name may be rebound
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _DICT_MUTATORS
            and _is_namespace(node.func.value, module_scope=module_scope)
        ):
            return None
        write = _namespace_write(node, module_scope=module_scope)
        own = _module_entry(owner=write[0], module=module) if write is not None else False
        if write is None or own is False:
            continue  # no namespace write, or one into another module's literal entry
        key = write[1]
        # a key that is not a string literal may name any global
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            return None
        found.add(key.value)
        if (conditional or own is None) and uncertain is not None:
            uncertain.add(key.value)
        # the stored value of ``setattr(<namespace>, key, value)``, which may publish a wrapper under the key
        if values is not None and isinstance(node, ast.Call) and len(node.args) == 3:
            values.append((key.value, node.args[2]))
    return found


def _namespace_write(node: ast.AST, *, module_scope: bool) -> Optional[tuple[ast.expr, ast.expr]]:
    """Return the namespace and key a store, delete, ``setattr`` or ``delattr`` writes into, else ``None``.

    Examples:
        >>> owner, key = _namespace_write(ast.parse("globals()['old'] = 1").body[0].targets[0], module_scope=True)
        >>> ast.unparse(owner), ast.unparse(key)
        ('globals()', "'old'")

    """
    # Treat both sys.modules[__name__].NAME and globals()["NAME"] as writes to the same namespace.
    if (
        isinstance(node, (ast.Subscript, ast.Attribute))
        and isinstance(node.ctx, (ast.Store, ast.Del))
        and _is_namespace(node.value, module_scope=module_scope)
    ):
        return node.value, (node.slice if isinstance(node, ast.Subscript) else ast.Constant(value=node.attr))
    # ``setattr(<namespace>, key, value)`` and ``delattr(<namespace>, key)``: the second argument is the key
    if (
        isinstance(node, ast.Call)
        and _dotted(node.func) in ("setattr", "delattr")
        and len(node.args) >= 2
        and _is_namespace(node.args[0], module_scope=module_scope)
    ):
        return node.args[0], node.args[1]
    return None


def _module_entry(owner: ast.expr, module: Optional[str]) -> Optional[bool]:
    """Tell whether a namespace *owner* is this module (``True``), another one (``False``), or may be either (``None``).

    ``globals()``, ``vars()`` and ``sys.modules[__name__]`` (or its ``__dict__``) are this module, as is the
    ``sys.modules`` entry under its own name *module*; another literal entry is a different module once *module* is
    known.

    Examples:
        >>> [
        ...     _module_entry(owner=ast.parse(source, mode="eval").body, module="pkg")
        ...     for source in ("globals()", "sys.modules['pkg']", "sys.modules['other']", "sys.modules[key]")
        ... ]
        [True, True, False, None]

    """
    # ``sys.modules[...].__dict__`` is the namespace of the same entry
    if isinstance(owner, ast.Attribute) and owner.attr == "__dict__":
        owner = owner.value
    entry = owner.slice if isinstance(owner, ast.Subscript) else None
    if entry is None or _dotted(entry) == "__name__":
        return True
    if module is not None and isinstance(entry, ast.Constant):
        return entry.value == module
    return None


def _written_names(
    stmt: ast.stmt,
    *,
    deferred: bool = False,
    uncertain: Optional[set[str]] = None,
    module: Optional[str] = None,
    walrus: Optional[list[ast.NamedExpr]] = None,
    stored: Optional[list[tuple[str, ast.expr]]] = None,
) -> tuple[list[str], bool]:
    r"""Return the names *stmt* binds, literal namespace keys included, and whether it also writes a computed key.

    When supplied, *uncertain* collects conditional namespace writes and assignment expressions, *walrus* the
    assignment expressions that bind a module name, and *stored* each literal key a ``setattr`` call writes with the
    value it stores. *module* is the module's own name, which tells its ``sys.modules`` entry from another module's
    (see :func:`_namespace_writes`).
    A namespace write under a computed key (``globals()[key] = ...``, ``globals().update(...)``) may bind any module
    name, so the caller treats every name that holds a wrapper as possibly rebound. Only code that runs with *stmt*
    counts: the body of a function or lambda it defines runs when the function is called, so it writes nothing yet,
    while a decorator, a default, an eager annotation or a class body runs with the definition. A generator's body runs
    only when something consumes the generator, so an assignment expression there is uncertain, unless it sits in the
    body of a lambda, whose own scope it binds.

    Examples:
        >>> _written_names(ast.parse("if flag: globals()['old'] = None").body[0])
        (['old'], False)
        >>> _written_names(ast.parse("if flag:\n    def hook(): globals()['old'] = None").body[0])
        (['hook'], False)
        >>> _written_names(ast.parse("for key in keys: globals()[key] = None").body[0])
        (['key'], True)
        >>> _written_names(ast.parse("def hook(arg=(old := None)): pass").body[0])
        (['hook', 'old'], False)

    """
    # only code that runs with the statement counts: an uncalled function body writes nothing yet
    executed = list(_executed_nodes(tree=stmt, deferred=deferred))
    keys = _namespace_writes(executed, uncertain=uncertain, module=module, values=stored)
    # walrus targets the statement's own run reaches, in a default or a decorator too
    reached = [node for node, module_scope, _ in executed if module_scope and isinstance(node, ast.NamedExpr)]
    # every node in the body of a generator the statement builds, which runs only if something consumes it
    generator_body = list(_generator_bodies(executed))
    # walrus targets there bind only on consumption; one in a lambda body there binds in the lambda's own scope
    lazy = [inner for inner, module_scope, _ in generator_body if module_scope and isinstance(inner, ast.NamedExpr)]
    # namespace writes there are conditional as well; the generator's own scope has no ``vars()`` of the module
    lazy_keys = _namespace_writes(
        [(inner, False, True) for inner, _, _ in generator_body], uncertain=uncertain, module=module, values=stored
    )
    keys = None if keys is None or lazy_keys is None else keys | lazy_keys
    if uncertain is not None:
        uncertain.update(node.target.id for node in lazy)
    if walrus is not None:
        walrus.extend([*reached, *lazy])
    # the plain stores first, then walrus targets the scope inventory skips, then each literal namespace key once
    names = dict.fromkeys(
        [*_scope_events(body=[stmt]), *(node.target.id for node in [*reached, *lazy]), *sorted(keys or ())]
    )
    return list(names), keys is None


def _generator_bodies(executed: Iterable[tuple[ast.AST, bool, bool]]) -> Iterator[tuple[ast.AST, bool, bool]]:
    """Yield each node in the lazy body of a generator expression among *executed*, outside lambda bodies.

    The result expression, the first clause's filters and every later clause run only when something consumes the
    generator, so :func:`_executed_nodes` leaves them out. Each node keeps the module-scope flag of its generator.

    Examples:
        >>> tree = ast.parse("list(setattr(ns, 'old', 1) for _ in items)")
        >>> lazy = _generator_bodies(_executed_nodes(tree, deferred=False))
        >>> [ast.unparse(node) for node, _, _ in lazy if isinstance(node, ast.Call)]
        ["setattr(ns, 'old', 1)"]

    """
    for node, module_scope, _ in executed:
        if isinstance(node, ast.GeneratorExp):
            for part in (node.elt, *node.generators[0].ifs, *node.generators[1:]):
                for inner in _outside_lambda_bodies(part):
                    yield inner, module_scope, True


def _comprehension_frames(root: ast.AST) -> set[int]:
    """Return the ids of the nodes below *root* that run in the frame of a comprehension or generator expression.

    ``vars()`` and ``locals()`` there return that frame's own names, not those of an enclosing class body. The iterable
    of the first clause still runs in the enclosing frame.

    Examples:
        >>> tree = ast.parse("[item.pop() for item in first if test for other in second]")
        >>> frames = _comprehension_frames(tree)
        >>> sorted({n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and id(n) in frames})
        ['item', 'other', 'second', 'test']

    """
    found: set[int] = set()
    for node in ast.walk(root):
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            results = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
            first, *later = node.generators
            for part in (*results, first.target, *first.ifs, *later):
                found.update(id(inner) for inner in ast.walk(part))
    return found


def _is_only_indexed(tree: ast.Module, name: str) -> bool:
    r"""Tell whether *tree* reads the container *name* only by key, so nothing in it adds or replaces a value.

    Examples:
        >>> uses = ["f(A['x']['y'])", "A['x'] = 1", "A['x']['y'] = 1", "A.update(x=1)", "A['x'].append(1)", "f(A)"]
        >>> [_is_only_indexed(ast.parse(f"A = {{}}\n{use}"), "A") for use in uses]
        [True, False, False, False, False, False]

    """
    reads = {id(node) for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == name}
    indexed: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            indexed.add(id(node))  # the assignment itself
        if not isinstance(node, (ast.Subscript, ast.Attribute)):
            continue
        base = node.value
        while isinstance(base, ast.Subscript):
            base = base.value
        if id(base) not in reads:
            continue
        # an attribute may be a method that changes the container, as ``update`` is
        if isinstance(node, ast.Attribute) or not isinstance(node.ctx, ast.Load):
            return False
        indexed.add(id(base))
    return reads <= indexed


def _literal_values(value: ast.expr) -> Optional[list[ast.expr]]:
    """List the values a dictionary, list or tuple literal holds at any depth, or ``None`` when it does not show them.

    Constants are left out, and an entry that picks between values lists each of them. An empty container counts as
    unsettled, as one filled later from elsewhere starts out so.

    Examples:
        >>> sources = ["{'a': [1, {'b': old}], 'c': 2}", "[1, 2]", "{}"]
        >>> sources += ["[*others]", "{**others}", "[a or b]", "[a + b]"]
        >>> values = [_literal_values(ast.parse(source, mode="eval").body) for source in sources]
        >>> [part if part is None else [ast.unparse(node) for node in part] for part in values]
        [['old'], [], None, None, None, ['b', 'a'], None]

    """
    if not isinstance(value, (ast.Dict, ast.List, ast.Tuple)):
        return None
    found: list[ast.expr] = []
    pending: list[Optional[ast.expr]] = [value]
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.Dict, ast.List, ast.Tuple)):
            parts = node.values if isinstance(node, ast.Dict) else node.elts
            # ``{**others}`` has no key for the splat
            if (node is value and not parts) or (isinstance(node, ast.Dict) and None in node.keys):
                return None
            pending += parts
        elif isinstance(node, (ast.IfExp, ast.BoolOp, ast.NamedExpr)):
            pending += _selected_values(node)
        elif isinstance(node, (ast.Name, ast.Attribute, ast.Call, ast.Subscript, ast.Lambda)):
            found.append(node)
        elif not isinstance(node, ast.Constant):
            return None  # a splat, or an entry the source computes
    return found


def _selected_values(value: ast.expr) -> list[ast.expr]:
    """List the expressions of which *value* evaluates to exactly one, in source order.

    A conditional expression gives one of its branches, a boolean operation one of its operands and an assignment
    expression its value; any other expression is its own only result.

    Examples:
        >>> source = "_old if flag else (kept := fallback or new)"
        >>> [ast.unparse(part) for part in _selected_values(ast.parse(source, mode="eval").body)]
        ['_old', 'fallback', 'new']

    """
    found: list[ast.expr] = []
    pending = [value]
    while pending:
        node = pending.pop()
        if isinstance(node, ast.IfExp):
            pending += [node.orelse, node.body]
        elif isinstance(node, ast.BoolOp):
            pending += reversed(node.values)
        elif isinstance(node, ast.NamedExpr):
            pending.append(node.value)
        else:
            found.append(node)
    return found


def _dynamic_namespace(
    tree: ast.Module, *, deferred: bool, module: Optional[str] = None, dead: Collection[int] = frozenset()
) -> bool:
    r"""Tell whether the module's own run changes its namespace in a way the statement walk does not follow exactly.

    Only code the import runs counts: module level, class bodies, decorators, defaults and generator bodies, never the
    body of a function that is not called, nor the body of an ``if`` whose ``id`` is in *dead* (``if TYPE_CHECKING:``).
    Five shapes count: a deletion from a module namespace under a key that is not a string literal or through a dict
    method (``del globals()[key]``, ``globals().pop(...)``); a deletion from a module namespace run by a ``def`` or
    ``class`` statement (a decorator, a default or a class body), which the star-export inventory does not place; any
    namespace write or deletion in the body of a generator expression, which runs only if something consumes it; a
    change through a name bound to a namespace (``ns = globals()``, then ``ns.pop(...)``), or reached through another
    name of a namespace builtin or of ``sys`` (``g = globals``, ``import sys as s``); and any use of
    ``sys.modules[__name__]`` in a module that rebinds ``__name__``, which then names another entry. A plain ``del``, a
    literal-key write, ``setattr`` or ``delattr`` statement, a write under a computed key (each name holding a wrapper
    is reported on its own) and a read of ``globals()`` do not count. Once *module*, the module's own name, is known, a
    change through the literal ``sys.modules`` entry of another module does not count either, as it leaves this
    namespace alone.

    Examples:
        >>> sources = ["globals().pop('old')", "del old", "class C: delattr(sys.modules[__name__], 'old')", "globals()"]
        >>> [_dynamic_namespace(ast.parse(source), deferred=False) for source in sources]
        [True, False, True, False]
        >>> sources = [f"def f(a=delattr(sys.modules[{entry}], 'x')): pass" for entry in ("'other'", "key")]
        >>> [_dynamic_namespace(ast.parse(source), deferred=False, module="pkg") for source in sources]
        [False, True]
        >>> sources = ["ns = globals()\nns['old'] = 1", "ns = globals()\nprint(ns)"]
        >>> [_dynamic_namespace(ast.parse(source), deferred=False) for source in sources]
        [True, False]
        >>> _dynamic_namespace(ast.parse("class C:\n    def f(a=vars().pop('x')): pass"), deferred=False)
        False

    """
    executed = list(_executed_nodes(tree, deferred=deferred, dead=dead))
    # a deletion under a computed key or through a dict method, anywhere the import runs
    if any(
        _deletes_namespace_key(node, module_scope=scope, computed_only=True, module=module)
        for node, scope, _ in executed
    ):
        return True
    if _namespace_alias_changed(executed, module=module) or _module_name_rebound(executed):
        return True
    if _namespace_respelled(executed, module=module):
        return True
    # any namespace write or deletion in a generator body other than into another module's literal entry; the
    # generator's own scope has no ``vars()`` of the module
    if any(
        _namespace_writes([(node, False, True)], module=module) != set() for node, _, _ in _generator_bodies(executed)
    ):
        return True
    definitions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    # a deletion from a module namespace that a definition's decorator, default or class body runs; a definition in a
    # class body runs its decorators and defaults in the class namespace, where ``vars()`` is the class's own
    return any(
        _deletes_namespace_key(inner, module_scope=inner_scope, module=module)
        for node, scope, _ in executed
        if isinstance(node, definitions)
        for inner, inner_scope, _ in _executed_nodes(node, deferred=deferred, module_scope=scope, dead=dead)
    )


def _plain_bindings(executed: Iterable[tuple[ast.AST, bool, bool]]) -> Iterator[tuple[str, ast.expr, bool]]:
    r"""Yield each plain name an assignment among *executed* binds, with its value and its module-scope flag.

    Chained targets, annotated assignments and assignment expressions count alike.

    Examples:
        >>> tree = ast.parse("a = b = 1\nc: int = 2\n(d := 3)")
        >>> found = _plain_bindings(_executed_nodes(tree, deferred=False))
        >>> sorted(name for name, _, _ in found)
        ['a', 'b', 'c', 'd']

    """
    for node, scope, _ in executed:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        yield from ((target.id, value, scope) for target in targets if isinstance(target, ast.Name))


def _namespace_respelled(executed: Sequence[tuple[ast.AST, bool, bool]], module: Optional[str] = None) -> bool:
    r"""Tell whether the run among *executed* reaches the module namespace under another spelling.

    A namespace builtin bound to another name and then called (``g = globals``, then ``g()``), and a
    ``sys.modules[__name__]`` read through another name of ``sys`` or ``sys.modules``, are not followed. An entry
    spelled with *module*, the module's own name once it is known, is the same entry.

    Examples:
        >>> sources = ["g = globals\ng()['old'] = 1", "import sys as s\ns.modules[__name__].old = 1", "g = globals"]
        >>> [_namespace_respelled(list(_executed_nodes(ast.parse(src), deferred=False))) for src in sources]
        [True, True, False]
        >>> executed = list(_executed_nodes(ast.parse("import sys as s\ns.modules['pkg'].old = 1"), deferred=False))
        >>> [_namespace_respelled(executed, module=name) for name in ("pkg", "other")]
        [True, False]

    """
    builtins_ = {
        name
        for name, value, _ in _plain_bindings(executed)
        if isinstance(value, ast.Name) and value.id in ("globals", "vars", "locals", "setattr", "delattr")
    }
    tables: set[str] = set()
    for node, _, _ in executed:
        if isinstance(node, ast.Import):
            tables.update(f"{alias.asname}.modules" for alias in node.names if alias.name == "sys" and alias.asname)
        elif isinstance(node, ast.ImportFrom) and node.module == "sys" and not node.level:
            tables.update(alias.asname or alias.name for alias in node.names if alias.name == "modules")
    tables.discard("sys.modules")
    return any(
        (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in builtins_)
        or (
            isinstance(node, ast.Subscript)
            and _dotted(node.value) in tables
            and _module_entry(owner=node, module=module) is True  # ``__name__``, or this module's literal name
        )
        for node, _, _ in executed
    )


def _namespace_alias_changed(executed: Sequence[tuple[ast.AST, bool, bool]], module: Optional[str]) -> bool:
    r"""Tell whether a name bound to a module namespace among *executed* is written, deleted or mutated through.

    An alias of another module's literal ``sys.modules`` entry, once *module*, this module's own name, is known,
    leaves this namespace alone.

    Examples:
        >>> changed = [f"ns = globals()\n{use}" for use in ("ns.pop('old')", "del ns['old']", "x = ns.get('old')")]
        >>> [_namespace_alias_changed(list(_executed_nodes(ast.parse(src), deferred=False)), None) for src in changed]
        [True, True, False]

    """
    bindings = list(_plain_bindings(executed))
    # a plain name bound to ``globals()``, ``sys.modules[...]`` or its ``__dict__``, or module-level ``vars()``,
    # other than another module's literal entry
    aliases = {
        name
        for name, value, scope in bindings
        if _is_namespace(value, module_scope=scope) and _module_entry(owner=value, module=module) is not False
    }
    # an alias copied to another name aliases the namespace too
    while (
        copied := {name for name, value, _ in bindings if isinstance(value, ast.Name) and value.id in aliases} - aliases
    ):
        aliases |= copied
    # the alias itself, or the ``__dict__`` of an alias bound to a module entry
    spellings = aliases | {f"{alias}.__dict__" for alias in aliases}
    for node, _, _ in executed:
        # a store or deletion of an item or attribute of the alias
        if isinstance(node, (ast.Subscript, ast.Attribute)) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if _dotted(node.value) in spellings:
                return True
        elif isinstance(node, ast.Call):
            func = node.func
            # a dict mutator called on the alias, or ``setattr``/``delattr`` on it
            if (
                isinstance(func, ast.Attribute) and func.attr in _DICT_MUTATORS and _dotted(func.value) in spellings
            ) or (_dotted(func) in ("setattr", "delattr") and node.args and _dotted(node.args[0]) in spellings):
                return True
    return False


def _module_name_rebound(executed: Sequence[tuple[ast.AST, bool, bool]]) -> bool:
    r"""Tell whether the run among *executed* rebinds ``__name__`` and also reaches ``sys.modules[__name__]``.

    Examples:
        >>> sources = ["__name__ = 'other'\ndel sys.modules[__name__].old", "del sys.modules[__name__].old"]
        >>> [_module_name_rebound(list(_executed_nodes(ast.parse(src), deferred=False))) for src in sources]
        [True, False]

    """
    # a module-level store, plain or through the namespace; a class body binds a ``__name__`` of its own
    rebound = any(
        scope and isinstance(node, ast.Name) and node.id == "__name__" and isinstance(node.ctx, ast.Store)
        for node, scope, _ in executed
    ) or "__name__" in (_namespace_writes(executed) or ())
    return rebound and any(
        isinstance(node, ast.Subscript) and _dotted(node.value) == "sys.modules" and _dotted(node.slice) == "__name__"
        for node, _, _ in executed
    )


def _deletes_namespace_key(
    node: ast.AST, *, module_scope: bool, computed_only: bool = False, module: Optional[str] = None
) -> bool:
    """Tell whether *node* deletes a key from a module namespace (``del globals()[...]``, ``delattr``, ``pop``).

    With *computed_only*, a deletion under a string-literal key, which names one global, does not count. With *module*,
    the module's own name, a deletion through another module's literal ``sys.modules`` entry does not count.

    Examples:
        >>> sources = ("delattr(globals(), 'old')", "setattr(globals(), 'old', 1)", "vars().pop()")
        >>> [_deletes_namespace_key(ast.parse(source).body[0].value, module_scope=True) for source in sources]
        [True, False, True]
        >>> call = ast.parse("delattr(sys.modules['other'], key)").body[0].value
        >>> [_deletes_namespace_key(call, module_scope=True, module=name) for name in ("pkg", None)]
        [False, True]

    """
    # a dict method that removes keys, called on a module namespace, may delete any global
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _DELETING_METHODS
        and _is_namespace(node.func.value, module_scope=module_scope)
        and _module_entry(owner=node.func.value, module=module) is not False
    ):
        return True
    write = _namespace_write(node, module_scope=module_scope)
    # another module's literal entry, once this module's name is known, deletes nothing here
    if write is not None and _module_entry(owner=write[0], module=module) is False:
        return False
    # a ``del`` of a namespace item or attribute, or a ``delattr`` call on a namespace
    deletion = write is not None and (
        isinstance(getattr(node, "ctx", None), ast.Del)
        or (isinstance(node, ast.Call) and _dotted(node.func) == "delattr")
    )
    if not deletion or not computed_only or write is None:
        return deletion
    return not (isinstance(write[1], ast.Constant) and isinstance(write[1].value, str))


def _outside_lambda_bodies(node: ast.AST) -> Iterator[ast.AST]:
    """Yield *node* and every node below it, except those in a lambda body, which bind in the lambda's own scope.

    A lambda's defaults still run in the enclosing scope, so they are kept.

    Examples:
        >>> tree = ast.parse("(lambda arg=(kept := 1): (skipped := arg))", mode="eval")
        >>> [node.target.id for node in _outside_lambda_bodies(tree) if isinstance(node, ast.NamedExpr)]
        ['kept']

    """
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(
            child
            for child in ast.iter_child_nodes(current)
            if not (isinstance(current, ast.Lambda) and child is current.body)
        )


def _is_namespace(node: ast.expr, *, module_scope: bool = True) -> bool:
    """Tell whether *node* spells a module namespace: ``globals()``, ``vars()``, ``locals()`` or ``sys.modules[...]``.

    At module level ``vars()`` and ``locals()`` return the globals mapping; ``sys.modules[...].__dict__`` is the
    namespace of that entry.

    Examples:
        >>> _is_namespace(ast.parse("globals()", mode="eval").body)
        True
        >>> _is_namespace(ast.parse("sys.modules['m']", mode="eval").body)
        True
        >>> _is_namespace(ast.parse("sys.modules[__name__].__dict__", mode="eval").body)
        True
        >>> [_is_namespace(ast.parse("locals()", mode="eval").body, module_scope=scope) for scope in (True, False)]
        [True, False]
        >>> _is_namespace(ast.parse("namespace", mode="eval").body)
        False

    """
    if isinstance(node, ast.Call):
        # Bare vars() and locals() return the current frame's locals, the class dictionary in a class body.
        name = _dotted(node.func)
        return not node.args and not node.keywords and (name == "globals" or (module_scope and name in _LOCALS_CALLS))
    if isinstance(node, ast.Attribute) and node.attr == "__dict__":
        node = node.value
    return isinstance(node, ast.Subscript) and _dotted(node.value) == "sys.modules"


@functools.cache
def _is_memberless_module(module: str) -> bool:
    """Tell whether classes from *module* (the standard library, or a typing backport) can carry no pyDeprecate member.

    Located without importing anything: :data:`sys.stdlib_module_names` where the interpreter has it, else the
    location :func:`importlib.util.find_spec` reports for the top-level name, which runs finders but no module code.

    """
    top = module.split(".")[0]
    if top in _MEMBERLESS_MODULES or top in sys.builtin_module_names:
        return True
    names = getattr(sys, "stdlib_module_names", None)
    if names is not None:
        return top in names
    try:
        spec = importlib.util.find_spec(top)
    except (ImportError, ValueError):
        return False
    origin = spec.origin if spec is not None else None
    stdlib = os.path.normcase(sysconfig.get_paths()["stdlib"])
    return bool(origin) and os.path.normcase(str(origin)).startswith(stdlib) and "site-packages" not in str(origin)


def _single(events: Mapping[str, list[_NameBinding]], name: str) -> Optional[_NameBinding]:
    r"""Return the binding of *name* when the scope binds it exactly once, else ``None``.

    A name bound twice (or never) holds a value the source does not settle, so callers treat ``None`` as a gap.

    Examples:
        >>> events = _scope_events(ast.parse("a = 1\nb = 1\nb = 2").body)
        >>> _single(events, "a").kind, _single(events, "b"), _single(events, "c")
        ('assign', None, None)

    """
    found = events.get(name, [])
    return found[0] if len(found) == 1 else None


def _dataclass_decorators(node: ast.ClassDef, qualify: Callable[[ast.expr], Optional[str]]) -> list[ast.expr]:
    """List the decorators of a class that *qualify* resolves to a ``dataclass``, called or not."""
    found: list[ast.expr] = []
    for decorator in node.decorator_list:
        name = qualify(decorator.func if isinstance(decorator, ast.Call) else decorator)
        # the stdlib decorator, or a look-alike such as ``pydantic.dataclasses.dataclass``
        if name is not None and (name == _DATACLASS or name.endswith(f".{_DATACLASS}")):
            found.append(decorator)
    return found


def _is_dataclass(node: ast.ClassDef, qualify: Callable[[ast.expr], Optional[str]]) -> bool:
    r"""Tell whether a class definition carries a ``dataclasses.dataclass`` decorator (called or not).

    *qualify* resolves a decorator's name through the imports of the module that defines the class, so an alias (``from
    dataclasses import dataclass as record``) counts, as does a ``dataclasses`` module of another distribution
    (``pydantic.dataclasses.dataclass`` builds a runtime dataclass too), while a local function named ``dataclass`` does
    not.

    Examples:
        >>> node = ast.parse("@record\nclass C: ...").body[0]
        >>> _is_dataclass(node, lambda _: "dataclasses.dataclass"), _is_dataclass(node, lambda _: "mine.dataclass2")
        (True, False)

    """
    return bool(_dataclass_decorators(node=node, qualify=qualify))


def _generates_init(node: ast.ClassDef, qualify: Callable[[ast.expr], Optional[str]]) -> bool:
    r"""Tell whether any dataclass decorator of a class may write an initializer, so not one spelling ``init=False``.

    Examples:
        >>> sources = ["@record", "@record(init=False)", "@record\n@record(init=False)", "@record(init=FLAG)"]
        >>> nodes = [ast.parse(f"{source}\nclass C: ...").body[0] for source in sources]
        >>> [_generates_init(node, lambda _: "dataclasses.dataclass") for node in nodes]
        [True, False, True, True]

    """
    return any(
        not isinstance(decorator, ast.Call)
        or not any(
            keyword.arg == "init" and isinstance(keyword.value, ast.Constant) and keyword.value.value is False
            for keyword in decorator.keywords
        )
        for decorator in _dataclass_decorators(node=node, qualify=qualify)
    )
