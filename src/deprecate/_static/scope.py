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

#: The builtins that only read the namespace they receive.
_READERS = frozenset({"getattr", "hasattr", "dict", "list", "set", "tuple", "frozenset", "sorted", "len"})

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


def _module_level_nodes(tree: ast.Module) -> set[int]:
    """Return the ids of the nodes that run at module level: everything outside function, class and lambda bodies.

    Used to tell an import that always runs at import time from one hidden inside a function (a lazy import), whose
    binding is not settled.

    """
    found: set[int] = set()
    stack: list[ast.AST] = list(tree.body)
    while stack:
        node = stack.pop()
        found.add(id(node))
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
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


def _renames_module(events: Mapping[str, list[_NameBinding]], module: str) -> bool:
    r"""Tell whether module *module* binds ``__name__`` to anything but the literal name it already has.

    Under another name, ``sys.modules[__name__]`` is another module, and so is the ``__module__`` of every later
    definition.

    Examples:
        >>> sources = ["__name__ = 'pkg'", "__name__ = 'other'", "__name__ = NAME", "class C: __name__ = 'other'"]
        >>> [_renames_module(_scope_events(ast.parse(source).body), module="pkg") for source in sources]
        [False, True, True, False]

    """
    return any(
        not isinstance(event.value, ast.Constant) or event.value.value != module for event in events.get("__name__", ())
    )


def _read_parts(node: ast.AST) -> list[ast.expr]:
    """Return the direct parts of *node* that it only reads, so a namespace spelled there stays as it is.

    Examples:
        >>> sources = ["getattr(ns, 'x')", "'x' in ns", "ns['x']", "ns.items", "ns.update", "bump(ns)"]
        >>> [[ast.unparse(part) for part in _read_parts(ast.parse(src, mode="eval").body)] for src in sources]
        [['getattr', 'ns', "'x'"], ['ns'], ['ns'], ['ns'], [], ['bump']]

    """
    if isinstance(node, ast.Call):
        return [node.func, *(node.args if _dotted(node.func) in _READERS else ())]
    if isinstance(node, ast.Compare):
        return node.comparators
    if isinstance(node, (ast.For, ast.comprehension)):
        return [node.iter]
    if isinstance(node, ast.Starred):
        return [node.value]
    if isinstance(node, ast.Subscript):
        # reading an entry; storing one in ``sys.modules`` leaves the table's own module alone too
        reads = isinstance(node.ctx, ast.Load) or _dotted(node.value) == "sys.modules"
        return [node.value] if reads else []
    if isinstance(node, ast.Attribute):
        # a method of the ``sys.modules`` table, such as ``get``, may hand out this module
        reads = isinstance(node.ctx, ast.Load) and node.attr not in _DICT_MUTATORS
        return [node.value] if reads and _dotted(node.value) != "sys.modules" else []
    return []


def _renames_module_table(node: ast.AST) -> bool:
    """Tell whether *node* reaches the ``sys.modules`` table under another name, which no reader here follows.

    Examples:
        >>> sources = ["from sys import modules", "s.modules[__name__].x = 1", "sys.modules[__name__].x = 1"]
        >>> [any(map(_renames_module_table, ast.walk(ast.parse(source)))) for source in sources]
        [True, True, False]

    """
    if isinstance(node, ast.ImportFrom):
        return node.module == "sys" and any(alias.name == "modules" for alias in node.names)
    # this module's own entry of a table kept under another name of ``sys``
    if isinstance(node, ast.Subscript) and _dotted(node.slice) == "__name__":
        table = _dotted(node.value) or ""
        return table != "sys.modules" and table.endswith(".modules")
    return False


def _hands_out_namespace(node: ast.expr, *, module_scope: bool, module: Optional[str]) -> bool:
    """Tell whether *node*, which its parent does not merely read, may let code change the namespace of *module*."""
    if isinstance(node, ast.Name):
        # an alias of a namespace builtin (``ns = globals``)
        return isinstance(node.ctx, ast.Load) and node.id in ("globals", *_LOCALS_CALLS)
    if module_scope and isinstance(node, ast.Attribute) and _dotted(node) == "sys.modules":
        return True
    if not _is_namespace(node, module_scope=module_scope):
        return False
    entry = node.value if isinstance(node, ast.Attribute) else node
    key = entry.slice if isinstance(entry, ast.Subscript) else None
    other = isinstance(key, ast.Constant) and module is not None and key.value != module
    # storing an entry of ``sys.modules`` leaves the namespace of this module alone
    return not other and isinstance(getattr(node, "ctx", None), (ast.Load, type(None)))


def _changes_namespace(nodes: Iterable[tuple[ast.AST, bool, bool]], *, module: Optional[str] = None) -> bool:
    r"""Tell whether *nodes*, parents first, may change the module namespace other than by a plain binding or ``del``.

    Every use of the namespace (``globals()``, module-level ``vars()`` and ``locals()``, ``sys.modules[...]``) counts
    unless its parent only reads it, so an alias, a call that receives it and a write look the same. The literal
    ``sys.modules`` entry of a module other than *module* does not count.

    Examples:
        >>> sources = ["globals().pop('old')", "ns = globals()", "g = vars", "setattr(sys.modules[__name__], 'x', 1)"]
        >>> [_changes_namespace(_executed_nodes(ast.parse(src), deferred=False)) for src in sources]
        [True, True, True, True]
        >>> sources = ["del old", "globals()['x']", "'x' in globals()", "sys.modules['other'].x = 1", "vars(obj)"]
        >>> [_changes_namespace(_executed_nodes(ast.parse(src), deferred=False), module="pkg") for src in sources]
        [False, False, False, False, False]

    """
    read: set[int] = set()  # ids of the expressions whose parent only reads them
    for node, module_scope, _ in nodes:
        read.update(map(id, _read_parts(node)))
        if _renames_module_table(node):
            return True
        if not isinstance(node, ast.expr) or id(node) in read:
            continue
        if _hands_out_namespace(node, module_scope=module_scope, module=module):
            return True
    return False


def _writes_namespace(tree: ast.Module) -> bool:
    r"""Tell whether any code of *tree*, function bodies included, writes a module namespace it spells out.

    Examples:
        >>> sources = ["globals()[k] = 1", "globals().update(x=1)", "setattr(sys.modules[n], k, 1)", "f(globals())"]
        >>> [_writes_namespace(ast.parse(f"def load(k, n):\n    {src}")) for src in sources]
        [True, True, True, False]

    """
    for node in ast.walk(tree):
        written: Optional[ast.expr] = None
        if isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load):
            written = node.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _DICT_MUTATORS:
            written = node.func.value
        elif isinstance(node, ast.Call) and node.args and _dotted(node.func) in ("setattr", "delattr"):
            written = node.args[0]
        if written is not None and _is_namespace(written, module_scope=True):
            return True
    return False


def _executed_nodes(
    tree: ast.AST,
    *,
    deferred: bool,
    include_bodies: bool = False,
    dead: Collection[int] = frozenset(),
    lazy: bool = False,
) -> Iterator[tuple[ast.AST, bool, bool]]:
    r"""Yield nodes with flags for module scope and conditional execution.

    Only the whole-module binding inventory includes function bodies. The statement walk visits
    decorators, defaults and eager annotations in the enclosing scope and class bodies in their own.
    The body of an ``if`` whose ``id`` is in *dead*, such as an ``if TYPE_CHECKING:`` body, never runs, so it is
    skipped. With *lazy*, the body of a generator expression is walked too, as code that may not run.

    Examples:
        >>> tree = ast.parse("@deco\ndef f(a=default):\n    return body")
        >>> sorted(n.id for n, _, _ in _executed_nodes(tree, deferred=False) if isinstance(n, ast.Name))
        ['deco', 'default']
        >>> tree = ast.parse("if TYPE_CHECKING:\n    skipped\nelse:\n    kept")
        >>> walked = _executed_nodes(tree, deferred=False, dead={id(tree.body[0])})
        >>> sorted(n.id for n, _, _ in walked if isinstance(n, ast.Name))
        ['TYPE_CHECKING', 'kept']

    """
    stack = [(tree, True, False)]
    while stack:
        node, module_scope, conditional = stack.pop()
        yield node, module_scope, conditional
        if isinstance(node, ast.GeneratorExp) and not (include_bodies or lazy):
            # Only the outer iterable runs when the generator is constructed.
            stack.append((node.generators[0].iter, module_scope, conditional))
            continue
        # A comprehension may have no item to run for.
        skippable = isinstance(node, (ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp))
        for field_name, value in ast.iter_fields(node):
            if deferred and field_name in ("annotation", "returns"):
                continue
            # a statically dead ``if`` body, such as one read by type checkers only, never runs
            if field_name == "body" and isinstance(node, ast.If) and id(node) in dead:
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


def _written_names(
    stmt: ast.stmt,
    *,
    deferred: bool = False,
    uncertain: Optional[set[str]] = None,
) -> list[str]:
    r"""Return the names *stmt* binds while it runs, assignment expressions included.

    When supplied, *uncertain* collects the targets of assignment expressions that may not run. A function or lambda
    body writes nothing yet, while a decorator, a default, an eager annotation or a class body runs with the definition.

    Examples:
        >>> _written_names(ast.parse("if flag:\n    def hook(): old = None").body[0])
        ['hook']
        >>> _written_names(ast.parse("def hook(arg=(old := None)): pass").body[0])
        ['hook', 'old']

    """
    found = [
        (node, conditional)
        for node, module_scope, conditional in _executed_nodes(stmt, deferred=deferred, lazy=True)
        if module_scope and isinstance(node, ast.NamedExpr)
    ]
    if uncertain is not None:
        uncertain.update(node.target.id for node, conditional in found if conditional)
    return list(dict.fromkeys([*_scope_events(body=[stmt]), *(node.target.id for node, _ in found)]))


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
