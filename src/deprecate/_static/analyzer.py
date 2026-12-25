"""Read the wrappers one module builds: recognize factory calls and decorators in a parsed module body."""

import ast
import builtins
import inspect
import os
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from typing import Callable, Optional, Union

from deprecate._fields import deprecated_fields
from deprecate._static.consts import (
    _ACCESSOR_SLOTS,
    _ACCESSORS,
    _CONDITIONAL_STATEMENTS,
    _DATACLASS,
    _TRANSPARENT_DECORATORS,
    _TYPE_CHECKING_FLAGS,
    _Factory,
    _positional_params,
    _TargetRoute,
)
from deprecate._static.model import (
    _DATA_DISPLAYS,
    _Definition,
    _display,
    _FactoryCallArgs,
    _FactorySettings,
    _first_line,
    _ImportRef,
    _Lookup,
    _ModuleFacts,
    _ModuleRef,
    _ModuleScope,
    _ParsedModule,
    _PlainClass,
    _PlainFunction,
    _PlainValue,
    _qualified_name,
    _SettingValue,
    _SourceWrapper,
    _Value,
)
from deprecate._static.scope import (
    _changes_namespace,
    _deferred_annotations,
    _direct_bindings,
    _dotted,
    _escaped_names,
    _executed_nodes,
    _generates_init,
    _is_dataclass,
    _is_memberless_module,
    _mangled,
    _NameBinding,
    _PyDeprecateNames,
    _renames_module,
    _scope_events,
    _single,
    _written_names,
)
from deprecate._static.targets import (
    _callable_api_type,
    _class_api_type,
    _member_api_type,
    _module_template,
    _store_target,
    _TargetClassifier,
)
from deprecate._types import DeprecationConfig
from deprecate.audit._version import _absolute_import, _module_source_file

#: Class decorators that return the very class they receive, so its members stay readable.
_CLASS_PRESERVING_DECORATORS = frozenset(
    {
        "enum.unique",
        "enum.verify",
        "functools.total_ordering",
        "typing.final",
        "typing.runtime_checkable",
        "typing_extensions.deprecated",
        "typing_extensions.final",
        "typing_extensions.runtime_checkable",
        "warnings.deprecated",
    }
)

#: Calls that write or delete the attribute their second argument names, whatever object their first one gives.
_ATTRIBUTE_WRITERS = frozenset({"setattr", "delattr", "__setattr__", "__delattr__"})

#: Values that are a new object of their own, whatever names they read.
_NEW_CONTAINERS = (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.ListComp, ast.SetComp, ast.DictComp, ast.Lambda)

#: Literal nodes that can never hold a version string: a constant and the list, tuple, set and dict displays.
_NON_STRING_LITERALS = (ast.Constant, ast.List, ast.Tuple, ast.Set, ast.Dict)

#: The one gap a module gets, after its name, when it changes its namespace in a way the reader does not follow exactly.
_DYNAMIC_NAMESPACE_GAP = (
    "dynamic namespace changes are not fully analysed, so its rows and star exports may be incomplete"
)


def _base_expression(base: ast.expr) -> tuple[ast.expr, ast.expr]:
    """Unwrap generic subscripts and find the root name of a base expression.

    Returns the base without its subscripts (``Base[T]`` is ``Base``) and the leftmost name of its attribute chain
    (``pkg.mod.Base`` roots at ``pkg``).

    Examples:
        >>> base, root = _base_expression(base=ast.parse("pkg.Base[int]", mode="eval").body)
        >>> ast.unparse(base), ast.unparse(root)
        ('pkg.Base', 'pkg')

    """
    while isinstance(base, ast.Subscript):  # ``Base[T]`` subclasses ``Base``
        base = base.value
    root = base
    while isinstance(root, ast.Attribute):
        root = root.value
    return base, root


def _local_base(base: ast.expr, members: Mapping[str, _Value]) -> Union[_PlainClass, str]:
    """Return the plain class an enclosing class body binds to a bare base name, else why that binding is not read.

    Examples:
        >>> sibling = _PlainClass("pkg", {}, [])
        >>> _local_base(base=ast.parse("Sibling[int]", mode="eval").body, members={"Sibling": sibling}) is sibling
        True
        >>> _local_base(base=ast.parse("Alias", mode="eval").body, members={"Alias": None})
        'bound in the enclosing class body to no class the source settles'

    """
    name = _base_expression(base=base)[0]
    # only a bare name reads a member directly; an attribute chain on a class-body name stays unread
    sibling = members.get(name.id) if isinstance(name, ast.Name) else None
    if isinstance(sibling, _PlainClass):
        return sibling
    return "bound in the enclosing class body to no class the source settles"


def _written_attributes(nodes: Iterable[ast.AST]) -> set[Optional[str]]:
    r"""Collect the attribute names *nodes*, parents first, write or delete on any object.

    ``None`` stands for a name the source does not settle.

    Examples:
        >>> source = "Parcel.old = 1\nsetattr(Parcel, 'width', 2)\nsetattr(Parcel, key, 3)"
        >>> written = _written_attributes(ast.walk(ast.parse(source)))
        >>> sorted(map(str, written))
        ['None', 'old', 'width']

    """
    found: set[Optional[str]] = set()
    called: set[int] = set()
    for node in nodes:
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            found.add(node.attr)
        elif isinstance(node, ast.Call) and (_dotted(node.func) or "").rpartition(".")[2] in _ATTRIBUTE_WRITERS:
            called.add(id(node.func))
            key = node.args[1] if len(node.args) > 1 else None
            found.add(key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else None)
        # a writer kept under another name (``put = setattr``) may write any attribute
        elif (
            isinstance(node, (ast.Name, ast.Attribute))
            and id(node) not in called
            and (_dotted(node) or "").rpartition(".")[2] in _ATTRIBUTE_WRITERS
        ):
            found.add(None)
    return found


def _stored_mapping(mapping: Optional[Mapping[str, ast.expr]]) -> Optional[dict[str, Optional[str]]]:
    """Return *mapping* with each settled string value, and ``None`` for every other value, never a guess."""
    if not mapping:
        return None
    return {
        # only a string literal names a replacement
        key: node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None
        for key, node in mapping.items()
    }


class _ModuleAnalyzer:
    """Read one module's top-level statements into :class:`_ModuleFacts`, recognizing every wrapper shape."""

    def __init__(
        self,
        parsed: _ParsedModule,
        aliases: _PyDeprecateNames,
        module_scope: _ModuleScope,
        in_tree: Callable[[str], bool],
        known_modules: Mapping[str, Optional[_ModuleFacts]],
        sibling_binding: Callable[[str, str], Optional[_ModuleRef]],
        resolve: Optional[Callable[[_Value], tuple[_Value, bool]]],
        imported_configured: Callable[[str, str], _Lookup],
        imported_target: Callable[[str, str], Optional[_SettingValue]],
        setting_binding: Callable[[ast.Name], Optional[_NameBinding]],
        star_names: Optional[Callable[[str], Union[list[str], str]]],
        class_members: Optional[Callable[[_PlainClass, list[str]], dict[str, Union[_SourceWrapper, _PlainClass]]]],
    ) -> None:
        self.parsed = parsed
        self.deferred = _deferred_annotations(parsed.tree)
        self.aliases = aliases
        self.in_tree = in_tree
        self.known_modules = known_modules
        self.sibling_binding = sibling_binding
        self.resolve = resolve
        self.imported_configured = imported_configured
        self.star_names = star_names
        self.class_members = class_members
        self.scope = module_scope.events
        self._direct_kind_values = module_scope.direct.copy()
        #: Whether the module may change its namespace other than by a plain binding, so none of its names is settled.
        self.globals_unsettled = module_scope.unsettled
        #: Reads outside a copy or known factory setting (``bump(KW)``) make a dictionary unsettled.
        self.escaped = _escaped_names(
            parsed.tree, lambda func: None if (kind := aliases.kind(func)) is _Factory.TARGET_MODE else kind
        )
        #: Whether a star import may bind names the reader cannot list (pyDeprecate's own star imports aside).
        self.foreign_star = module_scope.foreign_star
        self.setting_binding = setting_binding
        #: Only targets follow explicit in-tree imports.
        self.targets = _TargetClassifier(parsed, aliases, module_scope, in_tree, imported_target, setting_binding)
        self.consumed: set[int] = set()
        self.bindings: dict[str, _Value] = {}
        #: Keep ordinary bindings distinct from absent or unsettled names when another module resolves them.
        self.plain = _PlainValue(module=parsed.name)
        #: Explicit imports load their child modules even while the parent package is being analyzed; each module
        #: maps to the position of its import, which a later binding of the attribute in the package overrides.
        self.imported_modules: dict[str, int] = {}
        #: The method names under which a class of another module serves a deprecation wrapper, read once per module.
        self.served_methods: dict[str, set[str]] = {}
        #: Names bound to a configured factory call (``_dep = deprecated(...)``), later applied as ``@_dep``.
        self.configured: dict[str, tuple[_Factory, _FactorySettings]] = {}
        #: Every name the module ever bound to a configured factory, whose unconsumed uses are gaps.
        self.ever_configured: set[str] = set()
        self.lookup_gaps: list[str] = []
        #: Unsettled names a block imports from a module that lists the wrapper, which a read of the name may copy.
        self.block_imports: set[str] = set()
        #: Each class that declares field renames, so one no row covers is reported.
        self.field_classes: list[_PlainClass] = []
        #: Unresolved expressions already reported as gaps, to avoid repeating them at every use.
        self.unfollowed: set[str] = set()
        self.module_wrapper: Optional[_SourceWrapper] = None
        self.star_sources: list[tuple[str, int]] = []
        #: The position of the statement being read, counted over block bodies too, so bindings can be ordered.
        self.position = 0
        self.positions: dict[str, int] = {}
        self.replaced: list[tuple[str, _Value]] = []
        self.where = _display(parsed.path)

    def run(self) -> _ModuleFacts:
        """Walk the module body in order, so the last binding of a name wins as at runtime."""
        for stmt in self.parsed.tree.body:
            self._statement(stmt)
        # the ``if TYPE_CHECKING:`` blocks, whose bodies type checkers read but the import never runs
        dead = {
            id(node)
            for node in ast.walk(self.parsed.tree)
            if isinstance(node, ast.If) and self._qualified(node=node.test) in _TYPE_CHECKING_FLAGS
        }
        # ``vars()`` and ``locals()`` in a class body give the class namespace, which is not followed either
        running = [
            (node, True, conditional)
            for node, _, conditional in _executed_nodes(self.parsed.tree, deferred=self.deferred, dead=dead, lazy=True)
        ]
        # one coarse gap for the whole module when it changes its namespace in a way the walk above does not follow; a
        # function body counts only next to a pyDeprecate name, which it may replace once it is called
        suspect = self.globals_unsettled and bool(self.aliases.names or self.aliases.modules)
        suspect = suspect or _renames_module(self.scope, self.parsed.name)
        if self.star_names is not None and (suspect or _changes_namespace(running, module=self.parsed.name)):
            self.lookup_gaps.append(f"{self.parsed.name}: {_DYNAMIC_NAMESPACE_GAP}")
        unrecognized = self._unrecognized()
        # a private class no running code reads, except to call it, is published under no other name
        called = {id(node.func) for node, _, _ in running if isinstance(node, ast.Call)}
        read = {node.id for node, _, _ in running if isinstance(node, ast.Name) and id(node) not in called}
        return _ModuleFacts(
            bindings=self.bindings,
            module_wrapper=self.module_wrapper,
            gaps=unrecognized,
            star_sources=self.star_sources,
            configured=dict(self.configured),
            positions=self.positions,
            replaced=self.replaced,
            field_classes=[c for c in self.field_classes if not c.own_name.startswith("_") or c.own_name in read],
            written_attrs=_written_attributes(node for node, _, _ in running),
        )

    def _set(self, name: str, value: _Value, *, reported: bool = False) -> None:
        """Bind a module-level name to *value* at the current position, dropping any configured factory it held.

        The value it replaces is kept for the check that a wrapper has a row, unless the caller *reported* it.

        """
        previous = self.bindings.get(name)
        if not (reported or previous is None or isinstance(previous, _PlainValue)):
            self.replaced.append((name, previous))
        self.bindings[name] = value
        self.positions[name] = self.position
        self.configured.pop(name, None)
        self.block_imports.discard(name)

    def _statement(self, stmt: ast.stmt) -> None:
        """Record what one module-level statement binds, dispatching on its kind; others bind their names opaquely."""
        self.position += 1
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            wrapper = self._decorated_def(node=stmt, attr=None, shadow={})
            plain = _PlainFunction(module=self.parsed.name, name=stmt.name) if not stmt.decorator_list else None
            # Capture decorator inputs before applying definition-time writes and publishing the result.
            self._rebind_opaque(stmt)
            self._set(name=stmt.name, value=wrapper or plain)
        elif isinstance(stmt, ast.ClassDef):
            defined = self._class(node=stmt, outer=None, shadow={})
            self._rebind_opaque(stmt)
            self._set(name=stmt.name, value=defined)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            self._assign(stmt)
        # a bare call statement, such as ``deprecated_module(...)`` or ``setattr(...)``, which may act on the module
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            self._call_statement(stmt=stmt, call=stmt.value)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            self._import(stmt)
        elif isinstance(stmt, ast.If) and self._qualified(stmt.test) in _TYPE_CHECKING_FLAGS:
            for inner in stmt.orelse:  # the body is read by type checkers only; its ``else`` always runs
                self._statement(inner)
        elif isinstance(stmt, ast.With):
            self._with_body(stmt)
        else:
            self._rebind_opaque(stmt)

    def _with_body(self, stmt: ast.With) -> None:
        """Read a ``with`` body as module-level code, up to the first statement that may raise.

        The context manager may suppress that error, so whether the statements after it run is not settled. Only
        ``warnings.catch_warnings()`` is known to suppress nothing.

        """
        for name in _scope_events([ast.Expr(item.optional_vars) for item in stmt.items if item.optional_vars]):
            self._set(name, None)
        raising = (ast.Call, ast.Import, ast.ImportFrom, ast.Raise)
        calls = [item.context_expr for item in stmt.items]
        settled = all(isinstance(c, ast.Call) and self._qualified(c.func) == "warnings.catch_warnings" for c in calls)
        for index, inner in enumerate(stmt.body):
            # a wrapper bound before the block stays if the statement that replaces it fails
            for name in () if settled else _written_names(stmt=inner, deferred=self.deferred):
                if self._may_hold_wrapper(name):
                    self.lookup_gaps.append(self._rebound_gap(stmt, name))
            self._statement(inner)
            running = _executed_nodes(inner, deferred=self.deferred)
            if not settled and any(isinstance(node, raising) for node, _, _ in running):
                skipped = ast.With(items=[], body=stmt.body[index + 1 :])
                self._rebind_opaque(ast.copy_location(skipped, stmt))
                break

    def _rebind_opaque(self, stmt: ast.stmt, *, part: Optional[ast.expr] = None) -> None:
        """Bind every name *stmt* assigns to an opaque value, reporting a wrapper it may replace or publish.

        Whether the body of an ``if``, ``try``, loop or ``with`` runs to its end is not settled by the source, so a
        deprecated name it rebinds may still hold its wrapper at runtime, or may not; the wrapper is left out of the
        checks and the line says so. A value it assigns, an in-tree star import in it, a class there that inherits a
        deprecated member, or an import there of a wrapper that has no row in the module it comes from (``from ._fast
        import _old as run``) may also publish a wrapper under a new name, which is the same gap. With *part*, only the
        writes of that expression of *stmt* apply, such as the right-hand side that runs before an assignment binds its
        targets.

        """
        uncertain: set[str] = set()
        written = stmt if part is None else ast.Expr(value=part)
        names = _written_names(stmt=written, deferred=self.deferred, uncertain=uncertain)
        block = part is None and isinstance(stmt, (*_CONDITIONAL_STATEMENTS, ast.With, ast.AsyncWith))
        published: set[str] = set()
        bound: dict[str, bool] = {}  # names an import or a class of a block binds, and whether no module lists them
        for node, own_scope, _ in _executed_nodes(written, deferred=self.deferred, lazy=True):
            if own_scope and (block or isinstance(node, ast.NamedExpr)):
                self._read_block_value(node=node)
            if isinstance(node, ast.ImportFrom) and node.names[0].name == "*" and self.star_names is not None:
                origin = _absolute_import(self.parsed.name, self.parsed.is_package, node)
                copied = self.star_names(origin) if self.in_tree(origin) else []
                if isinstance(copied, str):
                    self.lookup_gaps.append(self._unread_star_gap(origin=origin, reason=copied))
                    copied = [name for name in self.bindings if self._may_hold_wrapper(name=name)]
                uncertain.update(copied)
                published.update(name for name in copied if self._holds_wrapper(_ImportRef(module=origin, name=name)))
            elif block and own_scope:
                bound.update(self._bound_in_block(node=node))
        published.update(name for name, unlisted in bound.items() if unlisted)
        for name in dict.fromkeys([*names, *sorted(uncertain)]):
            lost = ((block or name in uncertain) and self._may_hold_wrapper(name=name)) or name in published
            if lost:
                self.lookup_gaps.append(self._rebound_gap(stmt, name))
            self._set(name, None, reported=lost)
        self.block_imports.update(name for name, unlisted in bound.items() if not unlisted)

    def _bound_in_block(self, node: ast.AST) -> Iterator[tuple[str, bool]]:
        """Yield each name that *node*, an import or class of a block, binds to a wrapper or to a class serving one.

        The flag tells whether no module lists that wrapper: the name takes a private wrapper, a shared decorator, or a
        class that inherits a deprecated member. A public function or an imported class has its rows in the module that
        defines it, so the import hides nothing until something reads the name (``old = Service.old``).

        """
        if isinstance(node, ast.ClassDef):
            if self._inherits_wrapper(node=node, members=None):
                yield node.name, True
            return
        if not isinstance(node, ast.ImportFrom) or self.resolve is None:
            return
        origin = _absolute_import(self.parsed.name, self.parsed.is_package, node)
        for alias in node.names:
            value, _ = self.resolve(_ImportRef(module=origin, name=alias.name))
            if isinstance(value, _SourceWrapper):
                yield alias.asname or alias.name, alias.name.startswith("_") or value.proxy is not False
            elif isinstance(value, _PlainClass) and self._holds_wrapper(value=value):
                yield alias.asname or alias.name, False
            elif self.in_tree(origin) and self.imported_configured(origin, alias.name) is not None:
                yield alias.asname or alias.name, True

    def _inherits_wrapper(self, node: ast.ClassDef, members: Optional[Mapping[str, _Value]]) -> bool:
        """Tell whether a base of the class *node*, read in *members* first, may serve a wrapper."""
        return any(self._holds_wrapper(value=self._factory_input(obj=base, members=members)) for base in node.bases)

    def _read_block_value(self, node: ast.AST, members: Optional[Mapping[str, _Value]] = None) -> None:
        """Report a wrapper that *node*, an assignment or loop in a block, may bind to an unsettled name."""
        values: list[ast.expr] = []
        if isinstance(node, (ast.NamedExpr, ast.Assign, ast.AnnAssign)) and node.value is not None:
            values = [node.value]
        elif isinstance(node, (ast.For, ast.AsyncFor)) and isinstance(node.iter, (ast.List, ast.Tuple, ast.Set)):
            values = node.iter.elts  # the target takes each item in turn
        for value in values:
            self._unread_wrapper(value=value, members=members)

    def _unread_star_gap(self, origin: str, reason: str) -> str:
        """Return the gap line for a star import of *origin* whose names cannot be listed, for *reason*."""
        return f"{self.parsed.name}: `from {origin} import *`: `{origin}` {reason}; its names are not audited"

    def _may_hold_wrapper(self, name: str) -> bool:
        """Check the previous binding, including imported aliases, before a conditional write hides it."""
        return self._holds_wrapper(value=self.bindings.get(name))

    def _holds_wrapper(self, value: _Value) -> bool:
        """Tell whether *value*, followed through an in-tree import, may serve a wrapper.

        An in-tree module counts, since a later read through it (``helper.old``) may reach one. A class counts when it
        has a deprecated member or field, or may inherit or gain one.

        """
        if isinstance(value, _ImportRef) and self.resolve is not None:
            value, cycle = self.resolve(value)
            if cycle:
                return True
        if isinstance(value, _PlainClass):
            unread: list[str] = []
            members = value.members if self.class_members is None else self.class_members(value, unread)
            uncertain = value.may_be_replaced or bool(value.field_layers or unread)
            return uncertain or any(self._holds_wrapper(value=member) for member in members.values())
        return isinstance(value, (_SourceWrapper, _ModuleRef))

    def _unread_wrapper(self, value: ast.expr, members: Optional[Mapping[str, _Value]] = None) -> bool:
        """Report the first wrapper, or class serving one, that *value* may pass on in a way the reader cannot follow.

        A branch, an item of a container and an unknown call may all give an object they receive. A new container, an
        operator result or a lambda is a new object. A pyDeprecate factory keeps its own rules, and a builtin or a
        callee from the standard library builds a new object of the names it receives. An unknown call may also return a
        member of a module it receives and, when it gives the whole value, add a member to a plain class. With
        *members*, a class body's bindings, names are read there first.

        """
        pending: list[ast.AST] = [] if isinstance(value, _NEW_CONTAINERS) else [value]
        handed: dict[int, tuple[type, ...]] = {}  # what counts for an argument of an unknown call beside a wrapper
        while pending:
            node = pending.pop()
            if isinstance(node, (ast.Name, ast.Attribute)):
                bound = self._factory_input(obj=node, members=members)
                served = not isinstance(bound, _ModuleRef) and self._holds_wrapper(value=bound)
                served = served or (isinstance(node, ast.Attribute) and self._reads_block_import(source=node))
                if served or isinstance(bound, handed.get(id(node), ())):
                    self.lookup_gaps.append(
                        f"{self.where}:{node.lineno}: `{ast.unparse(value)}` may give the deprecation wrapper, or a"
                        f" class serving one, that `{ast.unparse(node)}` names; its result is not audited"
                    )
                    return True
            elif isinstance(node, ast.Call):
                arguments = [*node.args, *(keyword.value for keyword in node.keywords)]
                if self._builds_new_object(func=node.func, members=members):
                    arguments = [part for part in arguments if not isinstance(part, (ast.Name, ast.Attribute))]
                else:
                    counted = (_ModuleRef, _PlainClass) if node is value else (_ModuleRef,)
                    handed.update((id(part), counted) for part in arguments)
                pending += arguments
                pending += [node.func] if _dotted(node.func) is None else []
            elif isinstance(node, ast.Subscript):
                # ``[old][0]`` gives an item, while ``Optional[Service]`` and ``Service[int]`` are types
                pending += [] if isinstance(node.value, (ast.Name, ast.Attribute)) else [node.value]
            elif not isinstance(node, (ast.Compare, ast.JoinedStr, ast.BinOp, ast.UnaryOp)):
                children = ast.iter_child_nodes(node)
                pending += [part for part in children if isinstance(part, (ast.expr, ast.comprehension))]
        return False

    def _builds_new_object(self, func: ast.expr, members: Optional[Mapping[str, _Value]]) -> bool:
        """Tell whether *func* is a pyDeprecate factory, a builtin or a callee from the standard library."""
        name = _dotted(node=func)
        if self.aliases.kind(func) is not None:
            return True
        # a class-body binding of the callee's first name hides both the builtin and the module's import of it
        if name is None or name.split(".")[0] in (members or {}):
            return False
        qualified = self._qualified(node=func) or ""
        builtin = hasattr(builtins, name) and name not in self.bindings
        return builtin or ("." in qualified and _is_memberless_module(qualified.rpartition(".")[0]))

    def _rebound_gap(self, stmt: ast.stmt, name: str) -> str:
        """Return the gap line for a deprecated *name* the conditional statement *stmt* may rebind."""
        cause = f"`{type(stmt).__name__.lower()}` statement"
        if isinstance(stmt, ast.ImportFrom):
            cause = f"`{ast.unparse(stmt)}` statement"
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, (ast.ListComp, ast.SetComp, ast.DictComp)):
            cause = "comprehension"
        return (
            f"{self.where}:{stmt.lineno}: `{name}` may be rebound by this {cause}, so"
            " whether it still holds its deprecation wrapper is not settled; it is not audited"
        )

    def _assign(self, stmt: Union[ast.Assign, ast.AnnAssign]) -> None:
        """Bind every target to the same snapshot of the right-hand side."""
        if stmt.value is None:
            self._evaluate_annotation(stmt)
            return
        # the right-hand side runs first, so an assignment expression in it lands before the targets bind
        self._rebind_opaque(stmt, part=stmt.value)
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        value = stmt.value
        configured = self._configured_factory(value)
        result: _Value = None
        if configured is None:
            result = self._assigned_value(value)
        for target in targets:
            if isinstance(target, ast.Name):
                self._set(name=target.id, value=result)
                if configured is not None:
                    self.configured[target.id] = configured
                    self.ever_configured.add(target.id)
                continue
            for node in ast.walk(target):  # unpacking or attribute targets bind no readable value
                # tuple unpacking or an attribute target stores names whose values the source does not show
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    self._set(node.id, None)
        self._evaluate_annotation(stmt)

    def _evaluate_annotation(self, stmt: Union[ast.Assign, ast.AnnAssign]) -> None:
        """Apply the writes of an annotation, which runs after the targets bind unless it is deferred."""
        if isinstance(stmt, ast.AnnAssign) and not self.deferred:
            self._rebind_opaque(stmt, part=stmt.annotation)

    def _configured_factory(self, value: ast.expr) -> Optional[tuple[_Factory, _FactorySettings]]:
        """Recognize a configured deprecation decorator assigned to a name to be applied later."""
        if not isinstance(value, ast.Call):
            return None
        kind = self.aliases.kind(value.func)
        if kind not in (_Factory.DEPRECATED, _Factory.CALLABLE, _Factory.CLASS, _Factory.FIELDS):
            return None
        self.consumed.add(id(value.func))
        return kind, self._factory_settings(call=value, kind=kind, shadow={})

    def _assigned_value(self, value: ast.expr) -> _Value:
        """Return what an assigned value binds: an alias shares the object; ``typing.cast(T, x)`` aliases ``x``."""
        # ``cast(Type, obj)`` is only a type hint: the name is bound to ``obj`` itself
        if isinstance(value, ast.Call) and _dotted(value.func) in ("cast", "typing.cast") and len(value.args) == 2:
            value = value.args[1]
        if isinstance(value, (ast.Name, ast.Attribute)):
            bound = self._binding(node=value)
            # an attribute of an unsettled in-tree import, or of an instance, which looks like any plain value, named
            # like a method a class here deprecates
            if (
                isinstance(value, ast.Attribute)
                and not isinstance(self._factory_input(obj=value.value, members=None), _PlainClass)
                and not isinstance(bound, _ImportRef)
                and not value.attr.startswith("__")  # ``module.__version__`` is data
                and self._unresolved_member(source=value, member=bound)
            ):
                self._unfollowed(node=value, reason="is not resolved, so a deprecation it may copy is not audited")
                return None
            return bound
        wrapper = self._wrapper_expr(value, attr=None, shadow={})
        if wrapper is not None:
            return wrapper
        return None if self._unread_wrapper(value=value) else self.plain

    def _binding(self, node: ast.expr, members: Optional[Mapping[str, _Value]] = None) -> _Value:
        """Read a factory input or alias before assignment, respecting class locals and module imports."""
        if isinstance(node, ast.Name):
            if members is not None and node.id in members:
                return members[node.id]
            return self.bindings.get(node.id)
        if not isinstance(node, ast.Attribute) or not isinstance(node.value, (ast.Name, ast.Attribute)):
            return None
        # Read the owner first so a class or object in a dotted path is never opened as a module.
        owner = self._factory_input(obj=node.value, members=members)
        if isinstance(owner, _ModuleRef):
            # An explicit import can load a submodule before its package has finished initializing.
            child = f"{owner.module}.{node.attr}"
            loaded = [
                at for module, at in self.imported_modules.items() if module == child or module.startswith(f"{child}.")
            ]
            # this package's own binding of the name after the first load replaces the submodule attribute that load
            # set; a later import of the submodule or of a child of it finds it cached and does not set it again
            if loaded and owner.module == self.parsed.name and self.positions.get(node.attr, -1) > min(loaded):
                return self.bindings[node.attr]
            if loaded:
                return _ModuleRef(module=child)
            return _ImportRef(module=owner.module, name=node.attr)
        if isinstance(owner, _PlainClass):
            return self._class_attribute(owner=owner, node=node) or _PlainValue(module=owner.module)
        if isinstance(owner, _PlainValue):
            return owner
        # A known owner or a class local must not fall back to a module with the same spelling.
        if (
            isinstance(node.value, ast.Attribute)
            or node.value.id in self.bindings
            or (members is not None and node.value.id in members)
        ):
            return None
        module, _, name = (self._qualified(node=node) or "").rpartition(".")
        return _ImportRef(module=module, name=name) if self.in_tree(module) else None

    def _class_attribute(self, owner: _PlainClass, node: ast.Attribute) -> _Value:
        """Resolve a class attribute through the same inheritance order used for member discovery."""
        member = owner.members.get(node.attr)
        if owner.may_be_replaced:
            # the replacement class may serve the member even when the original body lacks it
            self._unfollowed(node=node, reason="may be replaced by a class decorator and is not audited")
            return None
        # A conditional local binding may still expose an inherited method through a public alias.
        inherited = node.attr not in owner.members or node.attr in owner.conditional_members
        if owner.bases and inherited and self.class_members is not None:
            unaudited: list[str] = []
            member = self.class_members(owner, unaudited).get(node.attr)
            if unaudited and member is None:
                self._unfollowed(node=node, reason="may inherit a deprecation and is not audited")
        return member

    def _factory_call(
        self, node: ast.expr, kinds: tuple[_Factory, ...], shadow: Mapping[str, list]
    ) -> Optional[tuple[_Factory, _FactorySettings]]:
        """Return the factory and settings of ``factory(...)``, or of a name bound to one here or in-tree."""
        if self._shadowed_factory(node, shadow):
            return None
        configured: _Lookup = None
        if isinstance(node, ast.Name) and node.id in self.configured:
            configured = self.configured[node.id]
        elif isinstance(node, ast.Name):
            configured = self._imported_configured(node.id)
        if isinstance(configured, str):
            self.consumed.add(id(node))
            self._unfollowed(node, configured)
            return None
        # Leave mismatched uses of a configured name unconsumed so the final walk reports them.
        if configured is not None and configured[0] in kinds:
            self.consumed.add(id(node))
            return configured
        if not isinstance(node, ast.Call):
            return None
        kind = self.aliases.kind(node.func)
        if kind not in kinds:
            return None
        self.consumed.add(id(node.func))
        return kind, self._factory_settings(call=node, kind=kind, shadow=shadow)

    def _shadowed_factory(self, node: ast.expr, shadow: Mapping[str, list]) -> bool:
        """Tell whether *node* names a factory through a name the class body rebinds, recording the gap when it does.

        Which binding a class-body decorator or call sees depends on statement order, as for a setting
        (:meth:`_string`), so the factory is left unread rather than taken from the module scope.

        """
        callee = node.func if isinstance(node, ast.Call) else node
        root = callee
        while isinstance(root, ast.Attribute):
            root = root.value
        # not a factory reached through a name the class body rebinds, so the module-level reading stands
        if not (isinstance(root, ast.Name) and root.id in shadow):
            return False
        names_factory = self.aliases.kind(callee) not in (None, _Factory.TARGET_MODE) or (
            isinstance(callee, ast.Name)
            and (callee.id in self.configured or self._imported_configured(callee.id) is not None)
        )
        if names_factory:
            self.consumed.add(id(callee))
            self.lookup_gaps.append(
                f"{self.where}:{node.lineno}: `{root.id}` is rebound in the class body, so the factory"
                f" `{ast.unparse(callee)}` names there is not settled; its wrapper is not audited"
            )
        return names_factory

    def _imported_configured(self, name: str) -> _Lookup:
        """Return the configured factory a name imported from an in-tree module holds, or why it was not followed."""
        binding = self.bindings.get(name)
        return self.imported_configured(binding.module, binding.name) if isinstance(binding, _ImportRef) else None

    def _import_origin(self, name: str) -> Optional[tuple[str, str]]:
        """Return ``(module, name)`` a module-level name is imported from, when one ``from ...

        import`` binds it.

        """
        event = _single(self.scope, name)
        if event is None or not isinstance(event.value, ast.ImportFrom):
            return None
        origin = _absolute_import(self.parsed.name, self.parsed.is_package, event.value)
        source = next((alias.name for alias in event.value.names if (alias.asname or alias.name) == name), name)
        return origin, source

    def _import(self, stmt: Union[ast.Import, ast.ImportFrom]) -> None:
        """Bind names imported from another module of the scanned tree; any other import binds opaque values."""
        origin = ""
        if isinstance(stmt, ast.ImportFrom):
            origin = _absolute_import(self.parsed.name, self.parsed.is_package, stmt)
        for alias in stmt.names:
            if isinstance(stmt, ast.ImportFrom) and alias.name == "*":
                if self.in_tree(origin):
                    self._import_star(origin=origin, stmt=stmt)
                continue
            if isinstance(stmt, ast.Import):
                # only the first load installs the submodule attribute; importing a cached module leaves it alone
                self.imported_modules.setdefault(alias.name, self.position)
            # ``import a.b`` binds ``a``; the name in a ``from`` import holds no dot
            self._set(name=alias.asname or alias.name.split(".")[0], value=self._import_value(stmt=stmt, alias=alias))

    def _import_value(self, stmt: Union[ast.Import, ast.ImportFrom], alias: ast.alias) -> _Value:
        """Return what one name of an import binds, other than a star: an in-tree reference, else an opaque value."""
        if isinstance(stmt, ast.Import):
            module = alias.name if alias.asname else alias.name.split(".")[0]
            return _ModuleRef(module) if self.in_tree(module) else self.plain
        origin = _absolute_import(self.parsed.name, self.parsed.is_package, stmt)
        in_tree = self.in_tree(origin)
        # ``from . import name`` where ``name`` is a module file beside this one in the scanned tree
        sibling = (
            in_tree
            and origin in (self.parsed.name, self.parsed.name.rpartition(".")[0])
            # the source file of a module so named, looked up in this file's own directory
            and _module_source_file(module=alias.name, roots=[self.parsed.path.parent])
        )
        if origin == self.parsed.name:
            # ``from . import sub`` in a package's ``__init__`` takes the attribute already bound here, else the
            # submodule; a reference back to this module would chase itself in a cycle
            fallback = _ModuleRef(module=f"{origin}.{alias.name}") if sibling else None
            return self.bindings.get(alias.name, fallback)
        if sibling:
            return self.sibling_binding(origin, alias.name)
        return _ImportRef(module=origin, name=alias.name) if in_tree else self.plain

    def _import_star(self, origin: str, stmt: ast.ImportFrom) -> None:
        """Expand a star before the next statement, keeping only its position in isolated tables."""
        if self.star_names is None:
            self.star_sources.append((origin, self.position))
            return
        names = self.star_names(origin)
        if isinstance(names, str):
            self.lookup_gaps.append(self._unread_star_gap(origin=origin, reason=names))
            # the list may name anything, so no wrapper bound so far is known to stay
            for name in [name for name in self.bindings if self._may_hold_wrapper(name=name)]:
                self._set(name=name, value=None, reported=True)
            return
        for name in names:
            ref = _ImportRef(module=origin, name=name)
            # a name the origin deletes, or binds to nothing readable, may leave this module's own wrapper, or the
            # factory it applies as ``@_dep``, in place
            absent = self.resolve is not None and self.resolve(ref)[0] is None
            lost = absent and (
                self._may_hold_wrapper(name)
                or (self.imported_configured(origin, name) is None and self._imported_configured(name) is not None)
            )
            if lost:
                self.lookup_gaps.append(self._rebound_gap(stmt, name))
            self._set(name=name, value=ref, reported=lost)

    def _call_statement(self, stmt: ast.Expr, call: ast.Call) -> None:
        """Record what a bare call statement *stmt*, running *call*, binds or deprecates in this module."""
        # the callee and the arguments run before the call acts, so their writes land first
        evaluated = ast.Tuple(elts=[call.func, *call.args, *(kw.value for kw in call.keywords)], ctx=ast.Load())
        self._rebind_opaque(stmt, part=evaluated)
        self._module_call(call)

    def _module_call(self, call: ast.Call) -> None:
        """Record the first deprecation of this module."""
        if self.aliases.kind(call.func) is not _Factory.MODULE:
            return
        args = self._bind(call, _Factory.MODULE, {})
        name = args.given.get("name")
        own = (
            name is None
            or (isinstance(name, ast.Name) and name.id == "__name__")
            or (isinstance(name, ast.Constant) and name.value in (None, self.parsed.name))
        )
        # skip a call naming another module, or one whose ``name`` may hide inside an unresolved splat
        if not own or args.splat is not None and "name" not in args.given:
            return
        self.consumed.add(id(call.func))
        if self.module_wrapper is None:
            settings = self._read_settings(args, call, {})
            self.module_wrapper = self._finish(settings, _TargetRoute.MODULE, lambda _: "module", proxy=False)
            # the import scan places a deprecated module by its file alone, with no line
            self.module_wrapper.source_file = self._source_file

    def _decorated_def(
        self, node: Union[ast.FunctionDef, ast.AsyncFunctionDef], *, attr: Optional[str], shadow: Mapping[str, list]
    ) -> Optional[_SourceWrapper]:
        """Return the wrapper the outermost ``@deprecated``/``@deprecated_callable`` of a ``def`` builds, if any."""
        found: Optional[_SourceWrapper] = None
        # the deepest layer linked so far and its decorator position; ``None`` once an inner layer cannot be followed
        innermost: Optional[_SourceWrapper] = None
        linked_at = 0
        replaced = False
        descriptor = next(
            (name for d in node.decorator_list if (name := _dotted(d)) in ("classmethod", "staticmethod")), None
        )
        for index, decorator in enumerate(node.decorator_list):  # outermost first; the scan reads its configuration
            factory = self._factory_call(decorator, (_Factory.DEPRECATED, _Factory.CALLABLE), shadow)
            # not a factory decorator, or the outermost one already built the wrapper, or an outer decorator replaced it
            if factory is None or replaced:
                continue
            kind, settings = factory
            route = _TargetRoute.CALLABLE if kind is _Factory.DEPRECATED else _TargetRoute.CALLABLE_STRICT
            api_type = _member_api_type(attr, descriptor) if attr is not None else _callable_api_type
            if found is not None:
                # an inner layer stays reachable through ``__wrapped__`` only across decorators known to keep the link
                if innermost is not None and all(map(self._transparent, node.decorator_list[linked_at + 1 : index])):
                    layer = self._finish(settings, route, api_type, proxy=False)
                    innermost.wrapped = layer
                    innermost, linked_at = layer, index
                else:
                    found.stacked = True
                    innermost = None
                continue
            replaced = self._replaced_by_outer(node.decorator_list[:index], decorator)
            if replaced:
                continue
            found = self._finish(settings, route, api_type, proxy=False, at=node)
            found.own_name = node.name
            innermost, linked_at = found, index
        return found

    def _transparent(self, decorator: ast.expr) -> bool:
        """Tell whether *decorator* keeps the object it receives reachable, as the import scan follows it."""
        name = self._qualified(decorator.func if isinstance(decorator, ast.Call) else decorator)
        accessor = name is not None and "." in name and name.rpartition(".")[2] in _ACCESSORS
        return name in _TRANSPARENT_DECORATORS or accessor

    def _replaced_by_outer(self, outer: Sequence[ast.expr], factory: ast.expr) -> bool:
        """Tell whether a decorator stacked over *factory* may replace its wrapper, recording the gap when it may.

        The import scan sees only the object the outermost decorator returns; a decorator outside
        :data:`_TRANSPARENT_DECORATORS` may return something that is no wrapper, so the wrapper is left out of the
        checks rather than reported as a finding the import scan would not make.

        """
        for decorator in outer:
            if self._transparent(decorator):
                continue
            self.lookup_gaps.append(
                f"{self.where}:{factory.lineno}: `@{ast.unparse(decorator)}` is applied over the deprecation wrapper"
                " and may replace it; the wrapper is not audited"
            )
            return True
        return False

    def _qualified(self, node: ast.expr) -> Optional[str]:
        """Return the dotted name *node* spells, its root resolved through this module's imports."""
        return _qualified_name(self.parsed, self.scope, node)

    def _class(
        self, node: ast.ClassDef, *, outer: Optional[_PlainClass], shadow: Mapping[str, list]
    ) -> Union[_SourceWrapper, _PlainClass, None]:
        """Return the proxy a class decorator builds, else the class with its own member bindings."""
        decorators: list[ast.expr] = []
        layers: list[_SourceWrapper] = []
        wrapper = None
        kinds: tuple[_Factory, ...] = (_Factory.DEPRECATED, _Factory.CLASS, _Factory.FIELDS)
        for decorator in node.decorator_list:
            factory = self._factory_call(node=decorator, kinds=kinds, shadow=shadow)
            if factory is None:
                decorators.append(decorator)
                continue
            kind, settings = factory
            # Keep each schedule in source order. The class body still supplies ordinary deprecated methods.
            if kind is _Factory.FIELDS:
                # The callable route resolves a nonempty argument mapping to ARGS_REMAP.
                layer = self._finish(settings, _TargetRoute.CALLABLE, _callable_api_type, proxy=False, at=node)
                layer.config = replace(layer.config, name=node.name)
                layers.append(layer)
                continue
            if layers:
                self.lookup_gaps.append(f"{self.parsed.name}.{node.name}: `@deprecated_fields` cannot decorate a proxy")
                return None
            if self._replaced_by_outer(outer=decorators, factory=decorator):
                return None
            route = _TargetRoute.CLASS_FRONT if kind is _Factory.DEPRECATED else _TargetRoute.CLASS
            is_dataclass = _is_dataclass(node=node, qualify=self._qualified)
            api_type = _class_api_type(is_dataclass=is_dataclass)
            display_type = _member_api_type(attr=node.name, descriptor=None) if outer is not None else api_type
            wrapper = self._finish(settings=settings, route=route, api_type=display_type, proxy=True, at=node)
            wrapper.policy_api_types = (api_type(bool(wrapper.config.args_mapping)),)
            wrapper.nested_name = node.name if outer is not None else None
            # Only the outermost class proxy is visible. Its original class can still expose field schedules.
            kinds = (_Factory.FIELDS,)
            decorators.clear()
        # Leave nested proxy members unconsumed so the existing unsupported-use diagnostics still cover them.
        if wrapper is not None and outer is not None and not layers:
            return wrapper
        info = self._class_body(node=node, decorators=decorators, outer=outer)
        # A known empty mapping installs nothing, even when its deadline is computed.
        info.field_layers = [
            layer for layer in layers if layer.config.args_mapping or "args_mapping" in layer.unresolved
        ]
        if info.field_layers:
            self.field_classes.append(info)
        if wrapper is not None:
            wrapper.wrapped = info
            return wrapper
        return info

    def _class_body(
        self, node: ast.ClassDef, decorators: Sequence[ast.expr], outer: Optional[_PlainClass]
    ) -> _PlainClass:
        """Read members shared by ordinary classes and proxies that retain the original class."""
        info = self._class_header(node=node, decorators=decorators)
        if outer is not None:
            # Base expressions run in the enclosing class before the new name is assigned, so a name that body already
            # binds shadows the module-level one even when it holds no class the source settles.
            info.local_bases.update(
                {
                    base: _local_base(base=base, members=outer.members)
                    for base in node.bases
                    # a base rooted at a name the enclosing body binds, generics unwrapped
                    if isinstance(root := _base_expression(base=base)[1], ast.Name) and root.id in outer.members
                }
            )
        body_scope = _scope_events(node.body)
        self._direct_kind_values.update(_direct_bindings(node.body))
        accessors: dict[str, dict[str, Optional[_SourceWrapper]]] = {}
        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                hint = stmt.annotation.value if isinstance(stmt.annotation, ast.Subscript) else stmt.annotation
                head = self._qualified(hint) or ast.unparse(hint).strip("'\" ").partition("[")[0]
                if head not in ("ClassVar", "typing.ClassVar", "dataclasses.KW_ONLY"):
                    info.field_names.add(stmt.target.id)
            self._class_statement(info, stmt, body_scope, accessors)
        return info

    def _class_header(self, node: ast.ClassDef, decorators: Sequence[ast.expr]) -> _PlainClass:
        """Capture bases and replacement risk before reading the class namespace."""
        # the class record starts empty; the body statements below fill its members
        info = _PlainClass(
            module=self.parsed.name,
            members={},
            bases=list(node.bases),
            is_dataclass=_is_dataclass(node=node, qualify=self._qualified),  # carries a dataclass decorator
            generates_init=_generates_init(node=node, qualify=self._qualified),
            own_name=node.name,
            definition=node,
            # unpacked keywords may hold a metaclass too; any other keyword goes to ``__init_subclass__``
            metaclass_may_replace=any(
                keyword.arg is None or (keyword.arg == "metaclass" and self._qualified(keyword.value) != "abc.ABCMeta")
                for keyword in node.keywords
            ),
        )
        # Later imports can replace a module binding without changing the existing subclass.
        for base in node.bases:
            expression, _ = _base_expression(base=base)
            if isinstance(expression, (ast.Name, ast.Attribute)) and not self.globals_unsettled:
                bound = self._factory_input(obj=expression, members=None)
                if isinstance(bound, _PlainClass):
                    info.local_bases[base] = bound
        for decorator in decorators:
            name = self._qualified(node=decorator.func if isinstance(decorator, ast.Call) else decorator)
            # a stdlib or look-alike dataclass decorator keeps the members, so it does not make the class replaceable
            if name and (name == _DATACLASS or name.endswith(f".{_DATACLASS}")):  # the stdlib name or a look-alike
                continue
            # any decorator but a marker or helper known to return the class it receives may return another object
            if name not in _CLASS_PRESERVING_DECORATORS:
                info.may_be_replaced = True
                break
        return info

    def _class_statement(
        self,
        info: _PlainClass,
        stmt: ast.stmt,
        body_scope: Mapping[str, list],
        accessors: dict[str, dict[str, Optional[_SourceWrapper]]],
    ) -> None:
        """Record what one class-body statement binds as a member; *accessors* holds each property's accessor slots."""
        # an ``if TYPE_CHECKING:`` body is read by type checkers only; its ``else`` always runs
        if isinstance(stmt, ast.If) and self._qualified(stmt.test) in _TYPE_CHECKING_FLAGS:
            for inner in stmt.orelse:
                self._class_statement(info, inner, body_scope, accessors)
            return
        self._class_import(info, stmt)
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            info.conditional_members.discard(stmt.name)
            self._member_def(info, stmt, body_scope, accessors)
            self._opaque_members(info, stmt, published={stmt.name})
            return
        for name in _scope_events([stmt]):
            accessors.pop(name, None)
        if isinstance(stmt, ast.Delete) and all(isinstance(target, ast.Name) for target in stmt.targets):
            # the class's own binding is gone, so an inherited member of that name shows through again
            for name in _scope_events([stmt]):
                info.conditional_members.discard(name)
                info.members.pop(name, None)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
            self._class_assign(info=info, stmt=stmt, body_scope=body_scope)
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            self._opaque_members(info, stmt, published={t.id for t in targets if isinstance(t, ast.Name)})
        elif isinstance(stmt, ast.ClassDef):
            defined = self._class(node=stmt, outer=info, shadow=body_scope)
            self._opaque_members(info, stmt, published={stmt.name})
            info.conditional_members.discard(stmt.name)
            info.members[stmt.name] = defined
        else:
            self._opaque_members(info, stmt)

    def _class_assign(
        self, info: _PlainClass, stmt: Union[ast.Assign, ast.AnnAssign], body_scope: Mapping[str, list]
    ) -> None:
        """Bind the members a class-body assignment names: an alias, a built wrapper, or no wrapper.

        As at module level (:meth:`_assigned_value`), any other value that may give a wrapper it reads is a gap; its
        names are read before any target rebinds one of them, such as ``old = wrap(old)`` over a deprecated member.

        """
        value = stmt.value
        if value is None:
            return  # a bare annotation binds no member
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        names = [target.id for target in targets if isinstance(target, ast.Name)]
        # every target takes the one value, so each is read before the first target rebinds a name it starts from
        bound: list[tuple[str, Union[_SourceWrapper, _PlainClass, _ModuleRef, None]]] = []
        for name in names:
            if isinstance(value, (ast.Name, ast.Attribute)):
                member = self._class_alias(info=info, source=value, target=name)
            else:
                # any other value is a member wrapper only when it builds one, reading class locals first
                member = self._wrapper_expr(value=value, attr=name, shadow=body_scope, members=info.members)
            bound.append((name, member))
        # a factory call builds its wrapper itself, and an alias reports what it cannot follow
        if not isinstance(value, (ast.Name, ast.Attribute)) and not any(member for _, member in bound):
            self._unread_wrapper(value=value, members=info.members)
        for name, member in bound:
            info.conditional_members.discard(name)
            info.members[name] = member

    def _class_import(self, info: _PlainClass, stmt: ast.stmt) -> None:
        """Report a class-body import that may bring in a wrapper; the names it binds are not followed."""
        for node, _, _ in _executed_nodes(stmt, deferred=self.deferred):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            values = [self._import_value(stmt=node, alias=alias) for alias in node.names]
            # a wrapper, a class or a module of the scanned tree, or a name whose module does not settle it
            if any(value is None or self._holds_wrapper(value=value) for value in values):
                self.lookup_gaps.append(
                    f"{self.where}:{node.lineno}: class `{info.own_name}` imports names in its body, which are not"
                    " followed, so its members may be incomplete; they are not audited"
                )

    def _class_alias(
        self, info: _PlainClass, source: Union[ast.Name, ast.Attribute], target: str
    ) -> Union[_SourceWrapper, _PlainClass, _ModuleRef, None]:
        """Resolve a class or module binding and classify it under the exposed member name."""
        # A class local hides the module import even when the class binds it to an opaque value.
        root = _base_expression(base=source)[1]
        if isinstance(root, ast.Name) and root.id in info.members and info.members[root.id] is None:
            return None
        member = self._factory_input(obj=source, members=info.members)
        if isinstance(member, _ModuleRef):
            return member
        # a class local, or the nested class of a base that this class republishes, keeps its own members; an imported
        # class stays the other module's
        if isinstance(member, _PlainClass) and (
            (isinstance(source, ast.Name) and source.id in info.members) or self._is_inherited(info=info, nested=member)
        ):
            return member
        if isinstance(member, _ImportRef) and self.resolve is not None and self.resolve(member)[1]:
            # an import cycle leaves the wrapper unread, and no other line reports it: say that the member is skipped
            self.lookup_gaps.append(
                f"{self.where}:{source.lineno}: `{ast.unparse(source)}` is imported from `{member.module}`"
                f" through an import cycle that is not followed, so member `{target}` is not audited"
            )
        elif self._unresolved_member(source, member):
            # An opaque sibling attribute can be the only public route to a private wrapper.
            self._unfollowed(node=source, reason=f"is not resolved, so member `{target}` is not audited")
        if not isinstance(member, _SourceWrapper):
            return None
        descriptor = (
            "classmethod"
            if member.api_type.startswith("classmethod")
            else "staticmethod"
            if member.api_type.startswith("staticmethod")
            else None
        )
        return replace(
            member,
            api_type=_member_api_type(target, descriptor)(bool(member.config.args_mapping)),
            policy_api_types=member.policy_api_types or (member.api_type,),
        )

    def _unresolved_member(self, source: Union[ast.Name, ast.Attribute], member: _Value) -> bool:
        """Check whether an unread sibling attribute, or a name a block imports, could expose a wrapper as a method."""
        if self._reads_block_import(source=source):
            return True
        if isinstance(source, ast.Name):
            return False
        if member is None:
            return self.in_tree(self._qualified(source.value) or "")
        if not isinstance(member, _PlainValue):
            return isinstance(member, _ImportRef)
        # An instance looks like any other plain value. A matching wrapped method is evidence, not a type inference.
        if member.module == self.parsed.name:
            return source.attr in self._served_methods(bindings=self.bindings)
        facts = self.known_modules.get(member.module)
        # another module's analysis is finished, so what its classes serve is read once
        if facts is not None and member.module not in self.served_methods:
            self.served_methods[member.module] = self._served_methods(bindings=facts.bindings)
        return source.attr in self.served_methods.get(member.module, ())

    def _reads_block_import(self, source: Union[ast.Name, ast.Attribute]) -> bool:
        """Tell whether *source* starts from an unsettled name that a block imports, whose wrapper it may copy."""
        root = _base_expression(base=source)[1]
        return isinstance(root, ast.Name) and root.id in self.block_imports

    def _served_methods(self, bindings: Mapping[str, _Value]) -> set[str]:
        """Return the names under which a class among *bindings*, imported or proxied too, serves a wrapper."""
        served: set[str] = set()
        for value in bindings.values():
            if isinstance(value, _ImportRef) and self.resolve is not None:
                value = self.resolve(value)[0]
            # a class proxy serves the methods of the class it wraps
            if isinstance(value, _SourceWrapper) and isinstance(value.wrapped, _PlainClass):
                value = value.wrapped
            if not isinstance(value, _PlainClass):
                continue
            # an inherited method counts as much as one the class declares
            members = value.members if self.class_members is None else self.class_members(value, [])
            served.update(name for name, member in members.items() if isinstance(member, _SourceWrapper))
        return served

    @staticmethod
    def _is_inherited(info: _PlainClass, nested: _PlainClass) -> bool:
        """Tell whether a direct or distant base captured when *info* was defined holds *nested* as a member."""
        pending, seen = [info], {info}
        while pending:
            for base in pending.pop().local_bases.values():
                # an unread base is kept as text and has no members or bases of its own to follow
                if isinstance(base, _PlainClass) and base not in seen:
                    if any(member is nested for member in base.members.values()):
                        return True
                    seen.add(base)
                    pending.append(base)
        return False

    def _opaque_members(self, info: _PlainClass, stmt: ast.stmt, published: Collection[str] = ()) -> None:
        """Bind each member *stmt* assigns to no wrapper, reporting a deprecated one a write that may not run replaces.

        As for module-level names (:meth:`_rebind_opaque`): the source does not settle whether an ``if``, ``try`` or
        loop body runs, nor whether a ``with`` body reaches a rebinding or an assignment expression in a default or a
        value is evaluated, so a deprecated member rebound there may still hold its wrapper at runtime, and a wrapper
        assigned there may be a member. *published* holds the names the statement itself binds, which the caller
        records.

        """
        # an import, a ``del`` or an unpacking surely runs; any other statement here may skip the write
        walrus = any(isinstance(node, ast.NamedExpr) for node in ast.walk(stmt))
        certain = isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Delete)) or (
            isinstance(stmt, (ast.Assign, ast.AnnAssign)) and not walrus
        )
        derived: set[str] = set()  # classes of a block that inherit a deprecated member
        for node, own_scope, _ in () if certain else _executed_nodes(stmt, deferred=self.deferred, lazy=True):
            if own_scope and (node is not stmt or not published):
                self._read_block_value(node=node, members=info.members)
                if isinstance(node, ast.ClassDef) and self._inherits_wrapper(node=node, members=info.members):
                    derived.add(node.name)
        for name in _scope_events([stmt]):
            if name in published:
                continue
            # a wrapper, or a class or module a later read may reach one through
            if not certain and (name in derived or self._holds_wrapper(value=info.members.get(name))):
                self.lookup_gaps.append(self._rebound_gap(stmt, name))
            elif not certain and info.bases and name not in info.members:
                info.conditional_members.add(name)
            info.members[name] = None

    def _member_def(
        self,
        info: _PlainClass,
        stmt: Union[ast.FunctionDef, ast.AsyncFunctionDef],
        body_scope: Mapping[str, list],
        accessors: dict[str, dict[str, Optional[_SourceWrapper]]],
    ) -> None:
        """Record a method, or one accessor of a property, as the member the import scan reads.

        ``@old.setter`` rebuilds the property with one accessor replaced, and the import scan reports its first
        deprecated accessor in getter, setter, deleter order, whatever order the source declares them in.

        """
        wrapper = self._decorated_def(stmt, attr=stmt.name, shadow=body_scope)
        slot = next(
            (
                _ACCESSOR_SLOTS[d.attr]
                for d in stmt.decorator_list
                if isinstance(d, ast.Attribute) and d.attr in _ACCESSOR_SLOTS and _dotted(d) == f"{stmt.name}.{d.attr}"
            ),
            None,
        )
        if slot is None:
            slots: dict[str, Optional[_SourceWrapper]] = {"fget": wrapper}
        else:
            previous = info.members.get(stmt.name)
            getter = previous if isinstance(previous, _SourceWrapper) else None
            slots = {**accessors.get(stmt.name, {"fget": getter}), slot: wrapper}
        accessors[stmt.name] = slots
        if slot is not None or any(_dotted(d) == "property" for d in stmt.decorator_list):
            info.properties[stmt.name] = slots
        else:
            info.properties.pop(stmt.name, None)
        info.members[stmt.name] = next((slots[s] for s in _ACCESSOR_SLOTS.values() if slots.get(s) is not None), None)

    def _instance_wrapper(
        self,
        value: ast.Call,
        attr: Optional[str],
        shadow: Mapping[str, list],
        members: Optional[Mapping[str, _Value]],
    ) -> _SourceWrapper:
        """Read an instance proxy, retaining its input when it is a class or another deprecation wrapper.

        A class feeds the member rows of the proxy, and a wrapper hides an inner schedule the audit reports.

        """
        self.consumed.add(id(value.func))
        args = self._bind(call=value, factory=_Factory.INSTANCE, shadow=shadow)
        obj = args.given.get("obj")
        binding = self._factory_input(obj=obj, members=members) if obj is not None else None
        api_type, policy_types = self._instance_types(obj=obj, shadow=shadow, binding=binding)
        display_type = _member_api_type(attr=attr, descriptor=None) if attr is not None else api_type
        # the proxy wrapper, typed by its member name in a class body, else by the proxied object
        wrapper = self._finish(
            settings=self._read_settings(args=args, call=value, shadow=shadow),  # the settings this call spells
            route=_TargetRoute.INSTANCE,
            api_type=display_type,
            proxy=True,
        )
        wrapper.policy_api_types = policy_types
        # a class, or a wrapper that carries a schedule of its own, stays reachable through the proxy
        wrapper.wrapped = binding if isinstance(binding, (_PlainClass, _SourceWrapper)) else None
        # Literal replacements have the attribute set of their built-in type.
        target = args.given.get("target")
        if isinstance(target, ast.Constant):
            wrapper.target_type = type(target.value)
        elif isinstance(target, (ast.Dict, ast.List, ast.Set, ast.Tuple)):
            wrapper.target_type = {ast.Dict: dict, ast.List: list, ast.Set: set, ast.Tuple: tuple}[type(target)]
        # a named input that may still be a class, not settled as data, leaves the policy kind open
        if (
            isinstance(obj, (ast.Name, ast.Attribute))
            and len(policy_types) > 1
            and self.targets.classify(node=obj, shadow=shadow, depth=0).value[0] != "data"  # not classified as data
        ):
            wrapper.unresolved_input = ast.unparse(obj)
        # an ``args_mapping`` only matters when calling the proxy, and the target may not be callable
        if obj is not None and wrapper.config.args_mapping and not callable(wrapper.config.target):
            classification = self.targets.classify(node=obj, shadow=shadow, depth=0)
            if classification.value[0] == "data":
                wrapper = replace(wrapper, config=replace(wrapper.config, call_options_inert=True))
            elif classification.value[0] != "replacement" or classification.value[2] != "def":
                # only a ``def`` input is known to be callable, so the mapping check stays unsettled for any other
                wrapper.unresolved["args_mapping"] = (
                    f"{self.where}:{value.lineno}: callability of the proxied object is not settled"
                )
        return wrapper

    def _wrapper_expr(
        self,
        value: ast.expr,
        *,
        attr: Optional[str],
        shadow: Mapping[str, list],
        members: Optional[Mapping[str, _Value]] = None,
    ) -> Optional[_SourceWrapper]:
        """Recognize ``factory(...)(obj)`` and ``deprecated_instance(obj, ...)``; any other value is no wrapper."""
        if not isinstance(value, ast.Call) or self._shadowed_factory(value, shadow):
            return None
        if self.aliases.kind(value.func) is _Factory.INSTANCE:
            return self._instance_wrapper(value=value, attr=attr, shadow=shadow, members=members)
        if len(value.args) != 1 or value.keywords:
            return None
        kinds = (_Factory.DEPRECATED, _Factory.CALLABLE, _Factory.CLASS, _Factory.FIELDS)
        factory = self._factory_call(value.func, kinds, shadow)
        if factory is None:
            return None
        kind, settings = factory
        obj = value.args[0]
        if kind is _Factory.FIELDS:
            self.lookup_gaps.append(f"{self.parsed.name}.{ast.unparse(obj)}: unsupported `deprecated_fields` call form")
            return None
        binding = self._factory_input(obj=obj, members=members)
        obj_kind, is_dataclass, source = self._name_kind(node=obj, shadow=shadow, binding=binding)
        # the route, type rule, proxy flag and owning module all follow what the wrapped object is
        route, api_type, proxy, module = self._wrapped_route(kind, obj_kind, is_dataclass, source)
        display_type = _member_api_type(attr, None) if attr is not None else api_type
        kind_unresolved = route is _TargetRoute.UNKNOWN_FRONT
        # a wrapper that may not be a proxy and belongs to this module copies the name of the callable it wraps
        origin = self._callable_origin(obj, shadow=shadow) if proxy is not True and module == self.parsed.name else None
        # the wrapper's ``__name__``: a plain function's own name, else the one its aliases settle
        own_name = binding.name if isinstance(binding, _PlainFunction) else origin[0] if origin else None
        if route is _TargetRoute.UNKNOWN_FRONT and origin is not None:
            route, proxy = _TargetRoute.CALLABLE, False
            # the name alone does not settle the kind: a decorator may have replaced the function, a conditional
            # statement may not have run, and either leaves the kind the wrapper has at runtime unknown
            kind_unresolved = not origin[1]
        at = self._definition(obj=obj, shadow=shadow) if source == self.parsed.name else None
        wrapper = self._finish(settings, route, display_type, proxy=proxy, at=at)
        # A factory assignment may be the only public route to the original function or class.
        # An ordinary binding still leaves the kind of a factory input unknown.
        wrapper.wrapped = None if isinstance(binding, _PlainValue) else binding
        # a named input whose kind and origin stay unknown is reported by its spelling
        if obj_kind == "other" and origin is None and isinstance(obj, (ast.Name, ast.Attribute)):
            wrapper.unresolved_input = ast.unparse(obj)
        return replace(
            wrapper,
            module=module,
            own_name=own_name,
            policy_api_types=("callable", "class")
            if kind_unresolved
            else (api_type(bool(wrapper.config.args_mapping)),),
        )

    def _callable_origin(self, obj: ast.expr, shadow: Mapping[str, list]) -> Optional[tuple[str, bool]]:
        """Resolve the original name copied by a callable wrapper when its preceding bindings settle it.

        Returns the name and whether the binding also settles that the wrapped object is a plain function: an
        undecorated ``def`` made by a direct statement of its body, reached through bindings of the same kind and, at
        module level, written under no computed key. A decorator can return a class, and a ``def`` under an ``if`` or
        ``try`` may not run, so such a name leaves the kind open although the name is known.

        """
        if isinstance(obj, ast.Lambda):
            return "<lambda>", True
        seen: set[str] = set()
        settled = True
        while isinstance(obj, ast.Name) and obj.id not in seen:
            seen.add(obj.id)
            in_shadow = obj.id in shadow
            events = shadow.get(obj.id, []) if in_shadow else self.scope.get(obj.id, [])
            prior = [
                event
                for event in events
                if isinstance(event.value, (ast.expr, ast.stmt)) and event.value.lineno < obj.lineno
            ]
            if len(prior) != 1 or any(event.value is None for event in events):
                return None
            event = prior[0]
            settled = settled and event.value in self._direct_kind_values and (in_shadow or not self.globals_unsettled)
            if event.kind == "def" and isinstance(event.value, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return event.value.name, settled and not event.value.decorator_list
            if event.kind != "assign" or not isinstance(event.value, ast.Name):
                return None
            obj = event.value
        return None

    def _wrapped_route(
        self, kind: _Factory, obj_kind: str, is_dataclass: bool, origin: str
    ) -> tuple[_TargetRoute, Callable[[bool], str], Optional[bool], str]:
        """Return the route, api_type rule, proxy flag and module of ``factory(...)(obj)`` from what *obj* names.

        A function wrapper copies its source's ``__module__`` (``functools.wraps``), so wrapping an imported function
        gives a wrapper the import scan attributes to the module the function came from.

        """
        here = self.parsed.name
        if kind is _Factory.CLASS:
            return _TargetRoute.CLASS, _class_api_type(is_dataclass), True, here
        if kind is _Factory.CALLABLE:
            return _TargetRoute.CALLABLE_STRICT, _callable_api_type, False, origin
        if obj_kind == "class":
            return _TargetRoute.CLASS_FRONT, _class_api_type(is_dataclass), True, here
        if obj_kind == "def":
            return _TargetRoute.CALLABLE, _callable_api_type, False, origin
        return _TargetRoute.UNKNOWN_FRONT, _callable_api_type, None, origin

    def _factory_input(self, obj: ast.expr, members: Optional[Mapping[str, _Value]]) -> _Value:
        """Follow the current binding to its defining object, retaining an unread import for attribution."""
        binding = self._binding(node=obj, members=members)
        if isinstance(binding, _ImportRef) and self.resolve is not None:
            resolved, _ = self.resolve(binding)
            return resolved or binding
        return binding

    def _name_kind(self, node: ast.expr, shadow: Mapping[str, list], binding: _Value) -> tuple[str, bool, str]:
        """Return ``def``, ``class`` or ``other`` for what *node* names, whether it is a dataclass, and its module."""
        here = self.parsed.name
        if isinstance(binding, _ImportRef) or (isinstance(binding, _PlainValue) and binding.module != here):
            return "other", False, binding.module
        if isinstance(binding, _PlainClass):
            if binding.may_be_replaced:
                return "other", False, binding.module
            return "class", binding.is_dataclass, binding.module
        # a plain function, or a function wrapper that stays callable like one, counts as a ``def``
        if isinstance(binding, _PlainFunction) or (
            isinstance(binding, _SourceWrapper) and binding.proxy is False  # a function wrapper, not a proxy
        ):
            return "def", False, binding.module
        if isinstance(node, ast.Lambda):
            return "def", False, here
        node, event = self._definition_binding(node, shadow)
        if event is not None and isinstance(event.value, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            definition = event.value
            is_dataclass = isinstance(definition, ast.ClassDef) and _is_dataclass(definition, self._qualified)
            if definition.decorator_list and not is_dataclass:
                return "other", False, here
            return event.kind, is_dataclass, here
        if event is not None and isinstance(event.value, ast.ImportFrom) and isinstance(node, ast.Name):
            origin = _absolute_import(here, self.parsed.is_package, event.value)
            return "other", False, origin
        return "other", False, here

    def _definition_binding(
        self, node: ast.expr, shadow: Mapping[str, list]
    ) -> tuple[ast.expr, Optional[_NameBinding]]:
        """Follow simple preceding aliases to a local definition without guessing across rebindings."""
        seen: set[str] = set()
        while isinstance(node, ast.Name) and node.id not in seen:
            seen.add(node.id)
            # Class bodies can still see the global before binding a local of the same name.
            use = (node.lineno, node.col_offset)
            local = [
                event
                for event in shadow.get(node.id, ())
                if not isinstance(event.value, (ast.stmt, ast.expr))
                or (event.value.lineno, event.value.col_offset) < use
            ]
            if local:
                event = local[0] if len(local) == 1 else None
            else:
                event = None if self.globals_unsettled else _single(self.scope, node.id)
                shadow = {}
            if event is None or not isinstance(event.value, (ast.stmt, ast.expr)):
                return node, None
            if event.value not in self._direct_kind_values or (event.value.lineno, event.value.col_offset) >= use:
                return node, None
            if event.kind != "assign" or not isinstance(event.value, ast.expr):
                return node, event
            node = event.value
        return node, None

    def _instance_types(
        self, obj: Optional[ast.expr], shadow: Mapping[str, list], binding: _Value
    ) -> tuple[Callable[[bool], str], tuple[str, ...]]:
        """Preserve the display type and record which policy kinds the proxied object could have."""
        if obj is None:
            return (lambda _: "data"), ("data", "class")
        kind, is_dataclass, _ = self._name_kind(node=obj, shadow=shadow, binding=binding)
        if kind == "class":
            api_type = _class_api_type(is_dataclass)
            return api_type, ("class",)
        bound, _ = self._definition_binding(obj, shadow)
        if kind == "def" or isinstance(bound, _DATA_DISPLAYS):
            return (lambda _: "data"), ("data",)
        return (lambda _: "data"), ("data", "class")

    # -- argument reading -----------------------------------------------------------------------------------------

    def _factory_settings(self, call: ast.Call, kind: _Factory, shadow: Mapping[str, list]) -> _FactorySettings:
        """Read a decorator's settings, sharing a field mapping between argument and attribute migration."""
        args = self._bind(call=call, factory=kind, shadow=shadow)
        settings = self._read_settings(args=args, call=call, shadow=shadow)
        if kind is not _Factory.FIELDS:
            return settings
        mapping = self._mapping(args=args, name="mapping", shadow=shadow)
        # Reject malformed calls before treating their mapping as an installed layer.
        try:
            inspect.signature(deprecated_fields).bind(**args.given)
        except TypeError as error:
            mapping = _SettingValue(None, str(error))
        if args.splat or len(call.args) > 1 or args.duplicate:
            mapping = _SettingValue(None, "invalid or unsettled field arguments")
        # Only an actual empty dictionary is a no-op. None is not a valid mapping.
        elif (
            not mapping.reason
            and not mapping.value
            and not isinstance(self._literal(args.given["mapping"], shadow), ast.Dict)
        ):
            mapping = _SettingValue(None, "expected a field mapping")
        return settings._replace(args_mapping=mapping, attrs_mapping=mapping)

    def _bind(self, call: ast.Call, factory: _Factory, shadow: Mapping[str, list]) -> _FactoryCallArgs:
        """Map a factory call's arguments to parameter names, expanding settled literal ``**dict`` splats."""
        given: dict[str, ast.expr] = {}
        duplicate = False
        splat: Optional[str] = None
        names = _positional_params(factory)
        for index, arg in enumerate(call.args):
            if isinstance(arg, ast.Starred):
                splat = f"*{ast.unparse(arg.value)}"
                break
            if index < len(names):
                given[names[index]] = arg
        for keyword in call.keywords:
            if keyword.arg is not None:
                duplicate |= keyword.arg in given
                given[keyword.arg] = keyword.value
                continue
            entries = self._literal_dict(keyword.value, shadow)
            if entries is None:
                splat = f"**{ast.unparse(keyword.value)}"
            else:
                for key, value in entries.items():
                    duplicate |= key in given
                    given.setdefault(key, value)
        return _FactoryCallArgs(given, splat, duplicate)

    def _literal_dict(self, node: ast.expr, shadow: Mapping[str, list]) -> Optional[dict[str, ast.expr]]:
        """Return a literal dictionary's string-keyed entries when its value is known at the call.

        A name the enclosing class body binds is left unread: which binding a decorator sees depends on statement
        order, as for a string setting (:meth:`_string`).

        """
        if isinstance(node, ast.Name) and node.id not in self.escaped:
            node = self._literal(node, shadow)
        if not isinstance(node, ast.Dict):
            return None
        entries: dict[str, ast.expr] = {}
        for key, value in zip(node.keys, node.values):
            # a ``**other`` entry or a non-string key cannot be read as a keyword argument
            if key is None:
                return None
            literal = self._literal(key, shadow)
            if not isinstance(literal, ast.Constant) or not isinstance(literal.value, str):
                return None
            entries[literal.value] = value
        return entries

    def _literal(self, node: ast.expr, shadow: Mapping[str, list]) -> ast.expr:
        """Read a module setting only when a class body cannot shadow or mangle its name."""
        if isinstance(node, ast.Name) and node.id not in shadow and not _mangled(node.id, shadow):
            event = self.setting_binding(node)
            if event is not None and event.kind == "assign" and isinstance(event.value, ast.expr):
                return event.value
        return node

    def _setting(self, args: _FactoryCallArgs, name: str) -> Optional[ast.expr]:
        """Return the expression given for *name*, raising :class:`LookupError` when only a splat could carry it."""
        if name in args.given:
            return args.given[name]
        if args.splat is not None:
            raise LookupError(f"arguments come from `{args.splat}`")
        return None

    def _string(
        self, args: _FactoryCallArgs, name: str, shadow: Mapping[str, list], default: Optional[str]
    ) -> _SettingValue:
        """Read a literal string or the string bound to a name when the factory runs."""
        try:
            node = self._setting(args, name)
        except LookupError as err:
            return _SettingValue(default, str(err))
        if node is None:
            return _SettingValue(default)
        literal = self._literal(node, shadow)
        if isinstance(literal, ast.Constant) and literal.value is None:
            return _SettingValue(default)  # ``None`` leaves the setting unset, as the runtime reads a falsy version
        # a string literal settles the setting; another constant or a container display is not a string, and anything
        # else not a literal
        if isinstance(literal, ast.Constant) and isinstance(literal.value, str):
            return _SettingValue(literal.value)
        kind = "not a string" if isinstance(literal, _NON_STRING_LITERALS) else "not a literal"
        return _SettingValue(default, f"`{name}` is `{ast.unparse(node)}`, {kind}")

    def _mapping(self, args: _FactoryCallArgs, name: str, shadow: Mapping[str, list]) -> _SettingValue:
        """Read an unset mapping or a dictionary whose literal entries are known when the factory runs."""
        try:
            node = self._setting(args, name)
        except LookupError as err:
            return _SettingValue(None, str(err))
        # left out or ``None``: the mapping is simply not set
        if node is None or (isinstance(node, ast.Constant) and node.value is None):
            return _SettingValue(None)
        entries = self._literal_dict(node, shadow)
        if entries is None:
            return _SettingValue(None, f"`{name}` is `{ast.unparse(node)}`, not a literal")
        # the rules read the keys; a value matters only when it is ``None``, so each is read as far as it settles
        return _SettingValue(value={key: self._literal(value, shadow) for key, value in entries.items()} or None)

    def _target(self, args: _FactoryCallArgs, shadow: Mapping[str, list]) -> _SettingValue:
        """Read and classify the ``target`` setting; :func:`_store_target` stores it per factory route."""
        try:
            node = self._setting(args, "target")
        except LookupError as err:
            return _SettingValue(None, str(err))
        return _SettingValue(("default",)) if node is None else self.targets.classify(node, shadow, depth=0)

    @staticmethod
    def _fallback_attrs(mapping: _SettingValue) -> Optional[set[str]]:
        """Find warn-only mappings whose lookup can fall back to a source method."""
        if mapping.reason:
            return None
        fallback = set()
        for key, node in (mapping.value or {}).items():
            if not isinstance(node, ast.Constant):
                return None
            if node.value is None:
                fallback.add(key)
        return fallback

    def _read_settings(self, args: _FactoryCallArgs, call: ast.Call, shadow: Mapping[str, list]) -> _FactorySettings:
        """Read every setting the checks use from one factory call, in the scope it is spelled in."""
        template = self._string(args, "message_template", shadow, None)
        if template.reason is None and template.value is None:
            template = self._string(args, "template_mgs", shadow, None)
        # Capture the target before a later assignment can rebind its name.
        target = args.given.get("target")
        skip = args.given.get("skip_if")
        skip_if: Optional[bool] = False
        # a given ``skip_if``, or one a splat may hide, is settled only by a literal bool, else it is unknown
        if skip is not None or args.splat is not None:
            skip_if = skip.value if isinstance(skip, ast.Constant) and isinstance(skip.value, bool) else None
        # every setting read in the scope of the call, with the location gaps are reported at
        return _FactorySettings(
            where=f"{self.where}:{call.lineno}",
            deprecated_in=self._string(args, "deprecated_in", shadow, ""),
            remove_in=self._string(args, "remove_in", shadow, ""),
            template=template,
            args_mapping=self._mapping(args, "args_mapping", shadow),
            attrs_mapping=self._mapping(args, "attrs_mapping", shadow),
            target=self._target(args, shadow),
            target_binding=self._binding(node=target) if target is not None else None,
            skip_if=skip_if,
        )

    def _finish(
        self,
        settings: _FactorySettings,
        route: _TargetRoute,
        api_type: Callable[[bool], str],
        *,
        proxy: Optional[bool],
        at: Optional[_Definition] = None,
    ) -> _SourceWrapper:
        """Turn read settings into the configuration the factory of *route* stores, recording what stays unsettled.

        *at* is the ``def``, ``class`` or ``lambda`` the wrapper deprecates when this file shows it, which places the
        wrapper where the import scan places it; without one the wrapper has no source location.

        """
        args_mapping = _stored_mapping(settings.args_mapping.value)
        attrs_mapping = _stored_mapping(settings.attrs_mapping.value)
        target = _store_target(read=settings.target, route=route, mappings=(args_mapping, attrs_mapping))
        template = (
            _module_template(self.parsed.name, settings, target) if route is _TargetRoute.MODULE else settings.template
        )
        reads = {
            "deprecated_in": settings.deprecated_in,
            "remove_in": settings.remove_in,
            "message_template": template,
            "args_mapping": settings.args_mapping,
            "attrs_mapping": settings.attrs_mapping,
            "target": target,
        }
        # the configuration the factory stores; a new name the source does not settle is left ``None``
        config = DeprecationConfig(
            deprecated_in=settings.deprecated_in.value,
            remove_in=settings.remove_in.value,
            target=target.value,
            args_mapping=args_mapping,
            attrs_mapping=attrs_mapping,
            message_template=template.value,
        )
        unresolved = {name: f"{settings.where}: {read.reason}" for name, read in reads.items() if read.reason}
        # the wrapper record, with the skip and attribute-fallback facts the checks read
        wrapper = _SourceWrapper(
            module=self.parsed.name,
            proxy=proxy,
            api_type=api_type(bool(args_mapping)),  # the type name, which depends on whether args are remapped
            config=config,
            unresolved=unresolved,
            skip_if=settings.skip_if,
            target_binding=settings.target_binding,
            fallback_attrs=self._fallback_attrs(mapping=settings.attrs_mapping),  # warn-only keys served by the source
        )
        if at is not None:
            wrapper.source_file, wrapper.source_line = self._source_file, _first_line(at)
        return wrapper

    @property
    def _source_file(self) -> str:
        """Return the absolute path of the parsed file, as the import scan records ``co_filename``."""
        return os.path.abspath(self.parsed.path)

    def _definition(self, obj: ast.expr, shadow: Mapping[str, list]) -> Optional[_Definition]:
        """Return the same-file ``def``, ``class`` or ``lambda`` that *obj* of ``factory(...)(obj)`` names, if one."""
        seen: set[str] = set()
        while isinstance(obj, ast.Name) and obj.id not in seen:
            seen.add(obj.id)
            event = _single(shadow, obj.id) if obj.id in shadow else _single(self.scope, obj.id)
            # A later binding, a rebinding or an import cannot settle the value at this use.
            if event is None or not isinstance(event.value, (ast.expr, ast.stmt)) or event.value.lineno >= obj.lineno:
                return None
            if isinstance(event.value, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return event.value
            if event.kind != "assign":
                return None
            obj = event.value
        return obj if isinstance(obj, ast.Lambda) else None

    def _unrecognized(self) -> list[str]:
        """Return one gap detail per factory reference no recognized shape consumed.

        A reference is a pyDeprecate factory name, a name bound to a configured factory here or in an in-tree module, or
        a pyDeprecate name the source does not settle (imported inside a function, or rebound).

        """
        gaps: list[str] = []
        for node in ast.walk(self.parsed.tree):
            if isinstance(node, ast.Call) and self._is_foreign_factory_call(node):
                gaps.append(
                    f"{self.where}:{node.lineno}: `{ast.unparse(node.func)}` is called with `remove_in` but comes from"
                    " a module static mode does not read; if it is a pyDeprecate factory, its wrapper is not audited"
                )
            if not isinstance(node, (ast.Name, ast.Attribute)) or id(node) in self.consumed:
                continue
            if isinstance(node.ctx, ast.Load) and self._is_factory_reference(node):
                gaps.append(f"{self.where}:{node.lineno}: unrecognized use of `{ast.unparse(node)}`")
        return [*self.lookup_gaps, *gaps]  # the walk adds the import cycles it meets to ``lookup_gaps``

    def _is_foreign_factory_call(self, call: ast.Call) -> bool:
        """Tell whether *call* passes ``remove_in`` to a name that may hold a factory the reader cannot see.

        A factory re-exported by a module outside the scanned tree (``from compat import deprecated``, or a star import
        of one) is not recognized, so its wrappers would pass unseen. ``remove_in`` is pyDeprecate's own spelling, so a
        call passing it by keyword marks such a use; a call with positional settings stays out of reach.

        """
        if id(call.func) in self.consumed or not any(keyword.arg == "remove_in" for keyword in call.keywords):
            return False
        if isinstance(call.func, (ast.Name, ast.Attribute)) and self._is_factory_reference(call.func):
            return False  # already reported as an unrecognized use
        root = call.func
        while isinstance(root, ast.Attribute):
            root = root.value
        return isinstance(root, ast.Name) and self._is_foreign_name(root.id)

    def _is_foreign_name(self, name: str) -> bool:
        """Tell whether a module-level *name* comes from a module the reader does not follow, so it may be a factory."""
        if name not in self.scope:
            return self.foreign_star and not hasattr(builtins, name)
        event = _single(self.scope, name)
        if event is None or event.kind != "import":
            return False
        if isinstance(event.value, ast.Import):
            origin = next(a.name for a in event.value.names if (a.asname or a.name.split(".")[0]) == name)
        else:
            origin, source = self._import_origin(name) or ("", "")
            if self.in_tree(origin):
                resolved = self.resolve(_ImportRef(module=origin, name=source))[0] if self.resolve else None
                return resolved is None or isinstance(resolved, _PlainValue)
        return origin.split(".")[0] != "deprecate" and not _is_memberless_module(origin)

    def _is_factory_reference(self, node: Union[ast.Name, ast.Attribute]) -> bool:
        """Tell whether *node* refers to a factory, a configured factory, or a pyDeprecate name bound ambiguously."""
        if self.aliases.kind(node) not in (None, _Factory.TARGET_MODE):
            return True
        if not isinstance(node, ast.Name):
            return False
        if node.id in self.aliases.ambiguous:
            return self.aliases.ambiguous[node.id] is not _Factory.TARGET_MODE
        lookup = self._imported_configured(node.id)
        if isinstance(lookup, str):
            self._unfollowed(node, lookup)
            return False
        return node.id in self.ever_configured or lookup is not None

    def _unfollowed(self, node: ast.expr, reason: str) -> None:
        """Record once per expression why its binding could not be followed."""
        name = ast.unparse(node)
        if name not in self.unfollowed:
            self.unfollowed.add(name)
            self.lookup_gaps.append(f"{self.where}:{node.lineno}: `{name}` {reason}")
