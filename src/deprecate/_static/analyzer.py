"""Read the wrappers one module builds: recognize factory calls and decorators in a parsed module body."""

import ast
import builtins
import inspect
import os
from collections import ChainMap
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from functools import cached_property
from typing import Callable, NamedTuple, Optional, Union

from deprecate._fields import deprecated_fields
from deprecate._static.consts import (
    _ACCESSOR_SLOTS,
    _ACCESSORS,
    _CONDITIONAL_STATEMENTS,
    _DATACLASS,
    _DICT_MUTATORS,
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
    _LOCALS_CALLS,
    _comprehension_frames,
    _deferred_annotations,
    _direct_bindings,
    _dotted,
    _dynamic_namespace,
    _escaped_names,
    _executed_nodes,
    _generates_init,
    _is_dataclass,
    _is_memberless_module,
    _is_namespace,
    _is_only_indexed,
    _literal_values,
    _mangled,
    _module_entry,
    _NameBinding,
    _namespace_respelled,
    _namespace_write,
    _PyDeprecateNames,
    _scope_events,
    _selected_values,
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

#: Calls that write or delete the attribute their second argument names on the class their first one gives.
_CLASS_WRITERS = frozenset(
    {
        "setattr",
        "delattr",
        "builtins.setattr",
        "builtins.delattr",
        "type.__setattr__",
        "type.__delattr__",
    }
)

#: Calls that only test a class or name it in a type, so none of them can publish it.
_CLASS_TESTS = frozenset({"isinstance", "issubclass", "typing.NewType", "typing.TypeVar"})

#: Literal nodes that can never hold a version string: a constant and the list, tuple, set and dict displays.
_NON_STRING_LITERALS = (ast.Constant, ast.List, ast.Tuple, ast.Set, ast.Dict)

#: The one gap a module gets, after its name, when it changes its namespace in a way the reader does not follow exactly.
_DYNAMIC_NAMESPACE_GAP = (
    "dynamic namespace changes are not fully analysed, so its rows and star exports may be incomplete"
)

#: The dict methods whose first argument is the one key they change.
_KEYED_MUTATORS = frozenset({"pop", "setdefault", "__setitem__", "__delitem__"})


def _produced_calls(value: ast.expr) -> list[ast.Call]:
    """List, in source order, the calls whose result *value* may evaluate to or pass on.

    A conditional expression, a boolean operation, an assignment expression or a starred item gives one of its parts;
    a call may return what it receives; a comprehension or a generator passed to a call or subscripted gives its
    element. A container display counts only when it is subscripted at once (``[wrap(f)][0]``), as a bare display or
    comprehension builds a new container, and a lambda body runs only when the lambda is called. Nested subscripts
    select through as many nested displays (``[[wrap(f)]][0][0]``).

    Examples:
        >>> source = "next(wrap(f) for _ in x) if flag else [pick(f)][0] or [keep(f)]"
        >>> [ast.unparse(call.func) for call in _produced_calls(ast.parse(source, mode="eval").body)]
        ['next', 'wrap', 'pick']

    """
    found: list[ast.Call] = []
    # each node, whether a call or a subscript reads it (so a comprehension there gives its element), and how many
    # subscripts apply to its result, so a display it holds may be selected from
    pending: list[tuple[ast.expr, bool, int]] = [(value, False, 0)]
    while pending:
        node, read, selected = pending.pop()
        if isinstance(node, ast.Call):
            found.append(node)
            pending.extend((argument, True, 0) for argument in [*node.args, *(kw.value for kw in node.keywords)])
        elif isinstance(node, ast.IfExp):
            pending.extend([(node.body, read, selected), (node.orelse, read, selected)])
        elif isinstance(node, ast.BoolOp):
            pending.extend((operand, read, selected) for operand in node.values)
        elif isinstance(node, (ast.NamedExpr, ast.Starred)):
            pending.append((node.value, read, selected))
        elif isinstance(node, ast.Subscript):
            pending.append((node.value, True, selected + 1))
        elif selected and isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            # a display subscripted at once gives one of its items; a dict is indexed by key, so one of its values
            items = node.values if isinstance(node, ast.Dict) else node.elts
            pending.extend((item, True, selected - 1) for item in items)
        elif read and isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            element = node.value if isinstance(node, ast.DictComp) else node.elt
            pending.append((element, True, max(selected - 1, 0)))
    return sorted(found, key=lambda call: (call.lineno, call.col_offset))


class _ClassImport(NamedTuple):
    """What a class-local import binds, and the dotted name it binds, such as ``functools`` or ``pkg.sibling.Helper``.

    Examples:
        >>> _ClassImport(value=None, origin="functools.partial").origin
        'functools.partial'

    """

    value: _Value
    origin: str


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


def _class_write(
    node: ast.AST, qualify: Callable[[ast.expr], Optional[str]]
) -> Optional[tuple[ast.expr, Optional[str]]]:
    """Return the owner and the name an attribute store, ``setattr`` or ``delattr`` changes, else ``None``.

    The name is ``None`` when the call computes it, so it may be any. *qualify* resolves the spelling of the call
    through the imports of its module.

    Examples:
        >>> sources = ("C.amount = 0", "del C.amount", "setattr(C, key, 0)", "C.total")
        >>> nodes = [ast.parse(source).body[0] for source in sources]
        >>> parts = [nodes[0].targets[0], nodes[1].targets[0], nodes[2].value, nodes[3].value]
        >>> [write and (write[0].id, write[1]) for write in (_class_write(part, lambda _: None) for part in parts)]
        [('C', 'amount'), ('C', 'amount'), ('C', None), None]

    """
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return node.value, node.attr
    # a ``setattr`` or ``delattr`` in any spelling, as written or through the module's imports
    if (
        isinstance(node, ast.Call)
        and len(node.args) >= 2
        and not _CLASS_WRITERS.isdisjoint((_dotted(node.func), qualify(node.func)))
    ):
        owner, attr = node.args[:2]
        # A computed name can affect any alias.
        return owner, attr.value if isinstance(attr, ast.Constant) and isinstance(attr.value, str) else None
    return None


def _named_classes(path: str, values: Mapping[str, Sequence[_Value]]) -> Iterator[_PlainClass]:
    """Follow a name, or a dotted path of nested classes, to a class for each value its first name may hold.

    Examples:
        >>> inner = _PlainClass("pkg", {}, [])
        >>> values = {"Outer": [_PlainClass("pkg", {"Inner": inner}, []), None]}
        >>> [found is inner for found in _named_classes(path="Outer.Inner", values=values)]
        [True]

    """
    root, *attributes = path.split(".")
    for value in values.get(root, ()):
        for name in attributes:
            value = value.members.get(name) if isinstance(value, _PlainClass) else None
        if isinstance(value, _PlainClass):
            yield value


def _may_interrupt_execution(stmt: ast.stmt, *, deferred: bool = False) -> bool:
    """Detect calls or imports executed while a module-level statement runs, which may raise before later bindings.

    Examples:
        >>> _may_interrupt_execution(ast.parse("def helper(): return work()").body[0])
        False
        >>> _may_interrupt_execution(ast.parse("def helper(value=work()): pass").body[0])
        True

    """
    # Use the same definition-time evaluation rules as the namespace walk.
    return any(
        isinstance(node, (ast.Call, ast.Import, ast.ImportFrom))
        for node, _, _ in _executed_nodes(stmt, deferred=deferred)
    )


def _stores_literal(stmt: ast.stmt) -> bool:
    """Tell whether *stmt* only assigns a literal value, which can publish no deprecation wrapper.

    Examples:
        >>> _stores_literal(ast.parse("globals()['count'] = 1").body[0])
        True
        >>> _stores_literal(ast.parse("count = make()").body[0])
        False

    """
    if not isinstance(stmt, (ast.Assign, ast.AnnAssign)) or stmt.value is None:
        return False
    try:
        ast.literal_eval(stmt.value)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False
    return True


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
        sibling_binding: Callable[[str, str, str], _Value],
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
        #: Bindings every run makes, at module level and in each class body read so far.
        self._direct_kind_values = module_scope.direct.copy()
        #: Ids of the ``if TYPE_CHECKING:`` statements, whose bodies the import never runs.
        self.dead = module_scope.dead
        #: Whether the module writes its globals under a computed key, so no module-level name is settled.
        self.globals_unsettled = module_scope.unsettled
        #: Reads outside a copy or known factory setting (``bump(KW)``) make a dictionary unsettled.
        self.escaped = _escaped_names(
            parsed.tree, lambda func: None if (kind := aliases.kind(func)) is _Factory.TARGET_MODE else kind
        )
        #: Whether a star import may bind names the reader cannot list (pyDeprecate's own star imports aside).
        self.foreign_star = module_scope.foreign_star
        self.setting_binding = setting_binding
        #: Only targets follow explicit in-tree imports.
        self.targets = _TargetClassifier(
            parsed, aliases, module_scope, in_tree, imported_target, setting_binding, direct=self._direct_kind_values
        )
        self.consumed: set[int] = set()
        self.bindings: dict[str, _Value] = {}
        self.possibly_absent: set[str] = set()
        #: Keep ordinary bindings distinct from absent or unsettled names when another module resolves them.
        self.plain = _PlainValue(module=parsed.name)
        #: Explicit imports load their child modules even while the parent package is being analyzed; each module
        #: maps to the position of its import, which a later binding of the attribute in the package overrides.
        self.imported_modules: dict[str, int] = {}
        #: What each class-local import binds, keyed by the class record and the name, while no rebinding hides it.
        self.class_imports: dict[tuple[int, str], _ClassImport] = {}
        #: The method names under which a class of another module serves a deprecation wrapper, read once per module.
        self.served_methods: dict[str, set[str]] = {}
        #: Names bound to a configured factory call (``_dep = deprecated(...)``), later applied as ``@_dep``.
        self.configured: dict[str, tuple[_Factory, _FactorySettings]] = {}
        #: Every name the module ever bound to a configured factory, whose unconsumed uses are gaps.
        self.ever_configured: set[str] = set()
        self.lookup_gaps: list[str] = []
        #: The class record of each class statement the reader read, or ``None`` where it keeps no record of the body.
        self.class_records: dict[int, Optional[_PlainClass]] = {}
        #: Ids of the statements and values whose class reads the reader follows, or already reports as a gap.
        self.followed: set[int] = set()
        #: Ids of the classes a rebinding gap names, and of the writes a class body resolved to its own nested class.
        self.rebound_classes: set[int] = set()
        self.placed_writes: set[int] = set()
        #: Unresolved expressions already reported as gaps, to avoid repeating them at every use.
        self.unfollowed: set[str] = set()
        self.module_wrapper: Optional[_SourceWrapper] = None
        self.star_sources: list[tuple[str, int]] = []
        #: The position of the statement being read, counted over block bodies too, so bindings can be ordered.
        self.position = 0
        self.positions: dict[str, int] = {}
        self.history: dict[str, list[_Value]] = {}
        self.uncertain_imports: dict[str, _ImportRef] = {}
        self.where = _display(parsed.path)

    def run(self) -> _ModuleFacts:
        """Walk the module body in order, so the last binding of a name wins as at runtime."""
        for stmt in self.parsed.tree.body:
            self._statement(stmt)
        # one coarse gap for the whole module when it changes its namespace in a way the walk above does not follow
        if self.star_names is not None and _dynamic_namespace(
            tree=self.parsed.tree, deferred=self.deferred, module=self.parsed.name, dead=self.dead
        ):
            self.lookup_gaps.append(f"{self.parsed.name}: {_DYNAMIC_NAMESPACE_GAP}")
            # a write under another spelling may replace any wrapper bound here, so none is known to stay
            if _namespace_respelled(
                list(_executed_nodes(self.parsed.tree, deferred=self.deferred, dead=self.dead)), module=self.parsed.name
            ):
                for name in [name for name in self.bindings if self._may_hold_wrapper(name=name)]:
                    self._set(name=name, value=None, conditional=True)
        executed = _executed_nodes(self.parsed.tree, deferred=self.deferred, dead=self.dead)
        self._class_writes(nodes=(node for node, _, _ in executed), values=self.history)
        unrecognized = self._unrecognized()
        return _ModuleFacts(
            bindings=self.bindings,
            module_wrapper=self.module_wrapper,
            gaps=unrecognized,
            star_sources=self.star_sources,
            possibly_absent=self.possibly_absent,
            configured=dict(self.configured),
            positions=self.positions,
            history=self.history,
            uncertain_imports=self.uncertain_imports,
            published=self._published_classes(),
        )

    def _class_writes(self, nodes: Iterable[ast.AST], values: Mapping[str, Sequence[_Value]]) -> None:
        """Track writes that can replace a field descriptor after decoration, including conditional writes.

        *values* maps each name to every value it may hold at the write: a temporary alias may be rebound or deleted by
        the end of the module, while a class body reads its own names as they stand.

        """
        for node in nodes:
            write = _class_write(node, qualify=self._qualified)
            if write is None or id(node) in self.placed_writes:
                continue
            owner, key = write
            for cls in _named_classes(_dotted(owner) or "", values):
                cls.changed_attrs.add(key)
                self.placed_writes.add(id(node))

    def _published_classes(self) -> list[tuple[_PlainClass, int]]:
        """List the classes module-level code may publish in a way the reader does not follow, each with its line.

        That is a class a module-level statement passes on, other than under a plain name or in a wrapper, and one a
        class statement the reader skipped inherits from. Code in a function body, and any other read in a class body,
        binds no public name by itself.

        """
        found: list[tuple[_PlainClass, int]] = []
        # each node to visit, the values its names may hold, and whether only a class statement in it still counts
        pending: list[tuple[ast.AST, Mapping[str, Sequence[_Value]], bool]] = [(self.parsed.tree, self.history, False)]
        while pending:
            node, values, in_class = pending.pop()
            if id(node) in self.followed:
                continue
            if isinstance(node, ast.ClassDef):
                if id(node) not in self.class_records:
                    pending.extend((_base_expression(base)[0], values, False) for base in node.bases)
                record = self.class_records.get(id(node))
                members = record.members if record is not None else {}
                own: dict[str, list[_Value]] = {name: [member] for name, member in members.items()}
                scope = ChainMap(own, self.history)
                pending.extend((stmt, scope, True) for stmt in node.body)
                continue
            if not in_class and isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
                found.extend((cls, node.lineno) for cls in _named_classes(_dotted(node) or "", values))
            pending.extend((part, values, in_class) for part in self._passed_on(node))
        return sorted((read for read in found if id(read[0]) not in self.rebound_classes), key=lambda read: read[1])

    def _passed_on(self, node: ast.AST) -> list[ast.AST]:
        """List the parts of *node* that may pass on a class they read.

        A class that is called, subscripted or read for an attribute is used, not passed on. A function definition binds
        only itself, and an annotation or a type test binds nothing.

        """
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return []
        if isinstance(node, ast.If) and id(node) in self.dead:
            return list(node.orelse)
        if isinstance(node, ast.AnnAssign):
            return [node.value] if node.value is not None else []
        if not isinstance(node, (ast.Call, ast.Subscript, ast.Attribute)):
            return list(ast.iter_child_nodes(node))
        used = node.func if isinstance(node, ast.Call) else node.value
        parts: list[ast.AST] = [] if _dotted(used) is not None else [used]
        if isinstance(node, ast.Call) and self._qualified(used) not in _CLASS_TESTS:
            parts += [*node.args, *(keyword.value for keyword in node.keywords)]
        return parts

    def _set(self, name: str, value: _Value, *, conditional: bool = False) -> None:
        """Bind a module-level name to *value* at the current position, dropping any configured factory it held."""
        # A guarded first assignment need not create a star export. A later definite assignment settles it.
        if not conditional:
            self.possibly_absent.discard(name)
        elif name not in self.bindings:
            self.possibly_absent.add(name)
        self.bindings[name] = value
        self.positions[name] = self.position
        self.configured.pop(name, None)
        self.uncertain_imports.pop(name, None)
        if value is not None and not isinstance(value, _PlainValue):
            self.history.setdefault(name, []).append(value)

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
        # a namespace write under a computed key may rebind any name; a block reaches it through its own statements, and
        # a function body that is never called writes nothing
        elif (
            not isinstance(stmt, (ast.With, ast.AsyncWith, ast.If))
            and _written_names(stmt=stmt, deferred=self.deferred, module=self.parsed.name)[1]
        ):
            self._rebind_opaque(stmt)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            self._assign(stmt)
        # a bare call statement, such as ``deprecated_module(...)`` or ``setattr(...)``, which may act on the module
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            self._call_statement(stmt=stmt, call=stmt.value)
        elif isinstance(stmt, ast.ImportFrom):
            self._import_from(stmt)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                # only the first load installs the submodule attribute; importing a cached module leaves it alone
                self.imported_modules.setdefault(alias.name, self.position)
                self._set(name=alias.asname or alias.name.split(".")[0], value=self._import_value(stmt, alias))
        elif isinstance(stmt, (ast.With, ast.AsyncWith, ast.If)):
            self._block(stmt)
        else:
            self._rebind_opaque(stmt)

    def _block(self, stmt: Union[ast.With, ast.AsyncWith, ast.If]) -> None:
        """Read the part of a block that always runs as module-level code; any other ``if`` binds opaque values."""
        if isinstance(stmt, ast.If):
            if self._qualified(stmt.test) not in _TYPE_CHECKING_FLAGS:
                self._rebind_opaque(stmt)
                return
            body = stmt.orelse  # an ``if TYPE_CHECKING:`` body is read by type checkers only; its ``else`` always runs
        else:
            # A ``with`` body starts as module-level code; its ``as`` targets bind opaque values.
            for name in _scope_events([ast.Expr(item.optional_vars) for item in stmt.items if item.optional_vars]):
                self._set(name, None)
            body = stmt.body
        may_interrupt = False
        non_suppressing = isinstance(stmt, (ast.With, ast.AsyncWith)) and all(
            isinstance(item.context_expr, ast.Call)
            and self._qualified(item.context_expr.func) == "warnings.catch_warnings"
            for item in stmt.items
        )
        for inner in body:
            if not isinstance(stmt, ast.If) and not non_suppressing:
                # a statement an earlier error may skip can publish a wrapper unless it only stores a literal
                skipped_publish = may_interrupt and not _stores_literal(inner)
                # A context manager may suppress an exception before a binding, a literal namespace write included.
                for name in _written_names(stmt=inner, deferred=self.deferred, module=self.parsed.name)[0]:
                    if skipped_publish or self._may_hold_wrapper(name=name):
                        self._report_rebound(stmt=stmt, name=name)
                        self.followed.add(id(inner))
                if isinstance(inner, ast.Raise):
                    break
                if may_interrupt:
                    self._rebind_opaque(inner, skipped=True)
                    continue
                may_interrupt = _may_interrupt_execution(inner, deferred=self.deferred)
            self._statement(inner)

    def _rebind_opaque(self, stmt: ast.stmt, *, part: Optional[ast.expr] = None, skipped: bool = False) -> None:
        """Bind every name *stmt* assigns to an opaque value, reporting a wrapper a conditional statement may replace.

        Whether an ``if``, ``try`` or loop body runs is not settled by the source, so a deprecated name it rebinds may
        still hold its wrapper at runtime, or may not; the wrapper is left out of the checks and the line says so. A
        namespace write under a computed key may rebind any name, so it unsettles every name that holds a wrapper. An
        assignment expression may also publish a wrapper it reads under its target. An in-tree star import there may
        copy any name it lists, or any name at all when its list cannot be read, and a listed name its origin binds to a
        wrapper or a class is reported even when nothing held one here before. With *part*, only the writes of that
        expression of *stmt* apply, such as the right-hand side that runs before an assignment binds its targets. With
        *skipped*, an earlier error may skip *stmt*, so a name it binds first stays possibly absent; the caller has
        already reported the names that matter.

        """
        # names the statement stores, literal namespace keys included, and whether it also writes a computed key
        uncertain: set[str] = set()
        walrus: list[ast.NamedExpr] = []
        stored: list[tuple[str, ast.expr]] = []
        written = stmt if part is None else ast.Expr(value=part)
        names, computed = _written_names(
            stmt=written,
            deferred=self.deferred,
            uncertain=uncertain,
            module=self.parsed.name,
            walrus=walrus,
            stored=stored,
        )
        if computed:
            names += [name for name in self.bindings if name not in names and self._may_hold_wrapper(name=name)]
        # the names an in-tree star import in the statement may copy, each a write that may or may not happen
        copied, introduced = self._reached_star_names(written=written)
        uncertain.update(copied)
        names += [name for name in copied if name not in names]
        # targets of an assignment expression, keys of a ``setattr`` and names a star import copies, whose value may be
        # a wrapper the opaque binding would hide
        handed = [(node.target.id, node.value) for node in walrus] + stored
        reported = [(key, value) for key, value in handed if self._may_be_wrapper(value=value)]
        published = {key for key, _ in reported} | introduced
        self.followed.update(id(value) for _, value in reported)
        unsettled = computed or isinstance(stmt, _CONDITIONAL_STATEMENTS)
        for name in names:
            conditional = unsettled or name in uncertain
            if (conditional and self._may_hold_wrapper(name=name)) or name in published:
                self._report_rebound(stmt=stmt, name=name)
            self._set(name, None, conditional=conditional or skipped)

    def _reached_star_names(self, written: ast.AST) -> tuple[list[str], set[str]]:
        """List the names the in-tree star imports in *written* may copy, every wrapper name for an unread list.

        Also returns the copied names whose origin binds a wrapper, a class or an in-tree module, which the import may
        bring in where nothing held one before (``from .helper import *`` exporting a private ``_old``).

        """
        copied: list[str] = []
        introduced: set[str] = set()
        if self.star_names is None:
            return copied, introduced  # an isolated table lists no star-imported names
        for node, _, _ in _executed_nodes(written, deferred=self.deferred):
            if not isinstance(node, ast.ImportFrom) or node.names[0].name != "*":
                continue
            origin = _absolute_import(self.parsed.name, self.parsed.is_package, node)
            names = self.star_names(origin) if self.in_tree(origin) else []
            if isinstance(names, str):
                self.lookup_gaps.append(self._unread_star_gap(origin=origin, reason=names))
                # an unread list may copy any name, so every name that holds a wrapper may be replaced
                names = [name for name in self.bindings if self._may_hold_wrapper(name=name)]
            else:
                # names the exporter binds to a wrapper, a class or a module, which may be new to this module
                refs = ((name, _ImportRef(module=origin, name=name)) for name in names)
                introduced.update(name for name, ref in refs if self._holds_wrapper(value=ref))
            copied += names
        return copied, introduced

    def _unread_star_gap(self, origin: str, reason: str) -> str:
        """Return the gap line for a star import of *origin* whose names cannot be listed, for *reason*."""
        return f"{self.parsed.name}: `from {origin} import *`: `{origin}` {reason}; its names are not audited"

    def _may_be_wrapper(self, value: ast.expr, members: Optional[Mapping[str, _Value]] = None) -> bool:
        """Tell whether reading *value*, a name or an attribute, may give a wrapper or a class that serves one.

        With *members*, a class body's bindings, a name the class binds hides the module-level one.

        """
        if isinstance(value, ast.Name):
            if members is not None and value.id in members:
                member = members[value.id]
                # a class-local import of an in-tree name is followed as a module-level one is; a cycle may hide one
                if isinstance(member, _ImportRef) and self.resolve is not None:
                    member, cycle = self.resolve(member)
                    if cycle:
                        return True
                return isinstance(member, (_SourceWrapper, _PlainClass))
            return self._may_hold_wrapper(name=value.id)
        bound = self._factory_input(obj=value, members=members) if isinstance(value, ast.Attribute) else None
        return isinstance(bound, (_SourceWrapper, _PlainClass, _ImportRef))

    def _may_hold_wrapper(self, name: str) -> bool:
        """Check the previous binding, including imported aliases, before a conditional write hides it.

        A class or an in-tree module counts as well, since a later read through it (``helper.Service.old``) may reach a
        wrapper that the opaque binding would hide.

        """
        return self._holds_wrapper(value=self.bindings.get(name))

    def _holds_wrapper(self, value: _Value) -> bool:
        """Tell whether *value*, followed through an in-tree import, is a wrapper, a class or an in-tree module."""
        if isinstance(value, _ImportRef) and self.resolve is not None:
            value, cycle = self.resolve(value)
            if cycle:
                return True
        return isinstance(value, (_SourceWrapper, _PlainClass, _ModuleRef))

    def _report_rebound(self, stmt: ast.stmt, name: str) -> None:
        """Record the gap for a module-level *name* that *stmt* may rebind, which covers a class it held so far."""
        self.lookup_gaps.append(self._rebound_gap(stmt, name))
        held = self.bindings.get(name)
        if isinstance(held, _PlainClass):
            self.rebound_classes.add(id(held))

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
        """Bind names and literal namespace keys to the same snapshot of the right-hand side."""
        if stmt.value is None:
            self._evaluate_annotation(stmt)
            return
        # the right-hand side runs first, so a walrus or namespace write in it lands before the targets bind
        self._rebind_opaque(stmt, part=stmt.value)
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        value = stmt.value
        configured = self._configured_factory(value)
        result: _Value = None
        if configured is None:
            result = self._assigned_value(value)
        # a value bound to plain names only is followed, and one that settles to nothing already has a gap
        if not isinstance(result, _PlainValue) and all(self._assignment_name(target=target) for target in targets):
            self.followed.add(id(value))
        for target in targets:
            name = self._assignment_name(target=target)
            if name is not None:
                self._set(name=name, value=result)
                if configured is not None:
                    self.configured[name] = configured
                    self.ever_configured.add(name)
                continue
            self._assign_unfollowed(stmt=stmt, target=target, value=result)
        self._evaluate_annotation(stmt)

    def _assign_unfollowed(self, stmt: Union[ast.Assign, ast.AnnAssign], target: ast.expr, value: _Value) -> None:
        """Apply an assignment target that is no followed name: an entry of ``sys.modules`` or an unpacking."""
        key = self._module_entry_key(target=target)
        if key is None:
            for node in ast.walk(target):  # unpacking or attribute targets bind no readable value
                # tuple unpacking or an attribute target stores names whose values the source does not show
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    self._set(node.id, None)
        # as for a ``setattr`` there, the entry may be this module, so a wrapper stored under *key* is a gap
        elif self._holds_wrapper(value=value):
            self._report_rebound(stmt=stmt, name=key)
            self._set(name=key, value=None)
        else:
            self._rebind_opaque(stmt, part=target)

    def _evaluate_annotation(self, stmt: Union[ast.Assign, ast.AnnAssign]) -> None:
        """Apply the namespace writes of an annotation, which runs after the targets bind unless it is deferred."""
        if isinstance(stmt, ast.AnnAssign) and not self.deferred:
            self._rebind_opaque(stmt, part=stmt.annotation)

    def _assignment_name(self, target: ast.expr) -> Optional[str]:
        """Recognize a module binding only when the namespace and key identify this module's own name."""
        if isinstance(target, ast.Name):
            return target.id
        if isinstance(target, ast.Attribute) and self._current_module(node=target.value):
            return target.attr
        # a keyed write into a namespace call such as ``globals()[...]`` or ``vars()[...]``
        if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Call) and _is_namespace(target.value):
            key = target.slice
            # only an unshadowed namespace builtin with a literal string key names the bound global
            if (
                _dotted(node=target.value.func) not in self.bindings
                and isinstance(key, ast.Constant)
                and isinstance(key.value, str)
            ):
                return key.value
        # a literal key written into this module's own ``sys.modules[__name__].__dict__``
        if (
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Attribute)
            and target.value.attr == "__dict__"
            and self._current_module(node=target.value.value)
            and isinstance(target.slice, ast.Constant)
            and isinstance(target.slice.value, str)
        ):
            return target.slice.value
        return None

    def _module_entry_key(self, target: ast.expr) -> Optional[str]:
        """Return the literal key *target* stores into a ``sys.modules`` entry that is or may be this module's.

        That is the entry under this module's own literal name or a computed one. The ``__name__`` entry is followed
        exactly (see :meth:`_assignment_name`), and a literal entry of another module stores nothing here.

        """
        write = _namespace_write(node=target, module_scope=True)
        if write is None:
            return None
        owner, key = write
        # the entry itself, or the entry whose ``__dict__`` the target subscripts; ``globals()`` is no entry
        entry = owner.value if isinstance(owner, ast.Attribute) else owner
        if not isinstance(entry, ast.Subscript) or _module_entry(owner=owner, module=self.parsed.name) is False:
            return None
        return key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else None

    def _current_module(self, node: ast.expr) -> bool:
        """Recognize the current module in a namespace write or alias."""
        # only ``sys.modules[__name__]``, resolved through the imports and with ``__name__`` not rebound here
        return (
            isinstance(node, ast.Subscript)
            and _is_namespace(node=node)
            and _dotted(node=node.slice) == "__name__"
            and "__name__" not in self.bindings
            and self._qualified(node=node.value) == "sys.modules"
        )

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
            # an attribute of an instance, named like a method a class here deprecates
            if isinstance(value, ast.Attribute) and (
                # built on the spot from a class that serves the method, so nothing binds the instance
                (
                    isinstance(value.value, ast.Call)
                    and value.attr
                    in self._served_methods({"": self._factory_input(obj=value.value.func, members=None)})
                )
                # a bound instance looks like any plain value
                or (
                    isinstance(bound, _PlainValue)
                    and isinstance(self._factory_input(obj=value.value, members=None), _PlainValue)
                    and self._unresolved_member(source=value, member=bound)
                )
            ):
                self._unfollowed(
                    node=value, reason="is not resolved, so the deprecated method it may copy is not audited"
                )
                return None
            return bound
        if self._current_module(node=value):
            return _ModuleRef(module=self.parsed.name)
        wrapper = self._wrapper_expr(value, attr=None, shadow={})
        if wrapper is not None:
            return wrapper
        # an unrecognized call the value may give, in a branch, an operand or an argument too, may return the wrapper
        # or class it receives, as the same callee used as a decorator may
        passing = [
            call for call in _produced_calls(value=value) if self._passes_wrapper(call=call, nested=call is not value)
        ]
        for call in passing:
            self._unaudited_call(call=call)
        return None if passing else self.plain

    def _unaudited_call(self, call: ast.Call) -> None:
        """Record the gap for an unrecognized *call* whose result may be the wrapper or class it receives."""
        self.lookup_gaps.append(
            f"{self.where}:{call.lineno}: `{ast.unparse(call.func)}` receives a deprecation wrapper or a"
            " class that may serve one and may return it; its result is not audited"
        )

    def _passes_wrapper(
        self,
        call: ast.Call,
        members: Optional[Mapping[str, _Value]] = None,
        imported_callee: Optional[str] = None,
        nested: bool = False,
    ) -> bool:
        """Tell whether an unrecognized *call* receives a value that may be a wrapper or a class that serves one.

        A pyDeprecate factory keeps its own rules, and a builtin or a callee from the standard library or a typing
        backport (``TypeVar``, ``NewType``) is left out, as it builds a new object rather than a deprecation wrapper.
        With *members*, a class body's bindings, the call's names are read there first, then at module level; a callee
        the class body binds is left out only when *imported_callee*, its dotted name through the class-local import
        that binds it, places it in such a module. A *nested* call, one the assigned value reaches through a branch, an
        operand or an argument, counts a class only when it serves a wrapper or may inherit one, as does a class that
        only one branch or operand of an argument gives.

        """
        if self.aliases.kind(call.func) is not None:
            return False
        root = _dotted(node=call.func)
        # a class-body binding of the callee's first name hides both the builtin and the module's import of it
        if members is not None and (root or "").split(".")[0] in members:
            qualified, builtin = imported_callee, False
        else:
            qualified = self._qualified(node=call.func)
            builtin = root is not None and hasattr(builtins, root) and root not in self.bindings
        # a builtin, or a dotted callee whose import places it in the standard library or a typing backport
        if builtin or (
            qualified is not None and "." in qualified and _is_memberless_module(qualified.rpartition(".")[0])
        ):
            return False
        arguments = [
            argument.value if isinstance(argument, ast.Starred) else argument
            for argument in [*call.args, *(keyword.value for keyword in call.keywords)]
        ]
        # an argument may pick its value at runtime (``wrap(_old if flag else new)``), so each candidate counts
        return any(
            self._may_be_wrapper(value=part, members=members)
            and not ((nested or part is not argument) and self._serves_nothing(value=part, members=members))
            for argument in arguments
            for part in _selected_values(argument)
        )

    def _serves_nothing(self, value: ast.expr, members: Optional[Mapping[str, _Value]]) -> bool:
        """Tell whether *value* reads a class that neither serves a wrapper nor may inherit or gain one."""
        bound = (
            self._factory_input(obj=value, members=members) if isinstance(value, (ast.Name, ast.Attribute)) else None
        )
        return isinstance(bound, _PlainClass) and self._class_serves_nothing(cls=bound, seen=set())

    def _class_serves_nothing(self, cls: _PlainClass, seen: set[int]) -> bool:
        """Tell whether *cls* and its nested classes neither serve a wrapper nor may inherit or gain one."""
        if cls.may_be_replaced or id(cls) in seen:
            return not cls.may_be_replaced  # a class already being checked adds nothing new
        seen.add(id(cls))
        unaudited: list[str] = []
        served = cls.members if self.class_members is None else self.class_members(cls, unaudited)
        if cls.field_layers or unaudited or any(isinstance(member, _SourceWrapper) for member in served.values()):
            return False
        # a nested class may serve one in turn
        return all(
            self._class_serves_nothing(cls=member, seen=seen)
            for member in served.values()
            if isinstance(member, _PlainClass)
        )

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

    def _import_from(self, stmt: ast.ImportFrom) -> None:
        """Bind names imported from another module of the scanned tree; any other import binds opaque values."""
        origin = _absolute_import(self.parsed.name, self.parsed.is_package, stmt)
        for alias in stmt.names:
            if alias.name == "*":
                if self.in_tree(origin):
                    self._import_star(origin=origin, stmt=stmt)
                continue
            local = alias.asname or alias.name
            value = self._import_value(stmt=stmt, alias=alias)
            self._set(name=local, value=value)
            # a sibling module whose binding is not settled yet stays reachable through the import itself
            if value is None and origin != self.parsed.name:
                self.uncertain_imports[local] = _ImportRef(module=origin, name=alias.name)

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
            and stmt.level == 1
            and not stmt.module
            # the source file of a module so named, looked up in this file's own directory
            and _module_source_file(module=alias.name, roots=[self.parsed.path.parent])
        )
        if origin == self.parsed.name:
            # ``from . import sub`` in a package's ``__init__`` takes the attribute already bound here, else the
            # submodule; a reference back to this module would chase itself in a cycle
            fallback = _ModuleRef(module=f"{origin}.{alias.name}") if sibling else None
            return self.bindings.get(alias.name, fallback)
        if sibling:
            return self.sibling_binding(origin, alias.name, self.parsed.name)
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
                self._set(name=name, value=None, conditional=True)
            return
        # A conditional export can leave a wrapper in the importing module untouched.
        facts = self.known_modules.get(origin)
        for name in names:
            absent = facts is not None and name in facts.possibly_absent
            if absent and self._may_hold_wrapper(name):
                self.lookup_gaps.append(self._rebound_gap(stmt, name))
            # a name the origin may not bind stays possibly absent here, for a module that star-imports this one
            self._set(name=name, value=_ImportRef(module=origin, name=name), conditional=absent)

    def _call_statement(self, stmt: ast.Expr, call: ast.Call) -> None:
        """Record what a bare call statement *stmt*, running *call*, binds or deprecates in this module.

        A ``setattr`` or ``delattr`` on a module entry the reader does not place exactly binds its key opaquely, with a
        published wrapper under a gap; the whole statement goes through that handling once, the call's write included.

        """
        if self._unplaced_write(call):
            self._rebind_opaque(stmt)
            return
        # the callee and the arguments run before the call acts, so their writes land first
        evaluated = ast.Tuple(elts=[call.func, *call.args, *(kw.value for kw in call.keywords)], ctx=ast.Load())
        self._rebind_opaque(stmt, part=evaluated)
        self._module_call(call)

    def _unplaced_write(self, call: ast.Call) -> bool:
        """Tell whether *call* is a ``setattr`` or ``delattr`` on a module namespace not read as this module's own.

        Only ``sys.modules[__name__]`` under a literal string key is followed exactly (see :meth:`_module_call`). Any
        other entry, such as ``sys.modules[key]`` or this module's literal name, may or may not be this module, so the
        caller binds its key opaquely; a literal entry of another module writes nothing here.

        """
        # a shadowed ``setattr`` or ``delattr`` is an ordinary call
        if _dotted(node=call.func) in self.bindings:
            return False
        write = _namespace_write(node=call, module_scope=True)
        if write is None:
            return False
        owner, key = write
        # this module's own ``sys.modules[__name__]`` entry under a literal string key, which the call reads exactly
        exact = self._current_module(node=owner) and isinstance(key, ast.Constant) and isinstance(key.value, str)
        return not exact

    def _module_call(self, call: ast.Call) -> None:
        """Record explicit module writes and the first deprecation of this module."""
        # a three-argument call of the unshadowed ``setattr`` builtin
        if _dotted(node=call.func) == "setattr" and "setattr" not in self.bindings and len(call.args) == 3:
            owner, key, value = call.args
            # a literal string key set on this module's own entry binds that global
            if self._current_module(node=owner) and isinstance(key, ast.Constant) and isinstance(key.value, str):
                self._set(name=key.value, value=self._assigned_value(value=value))
            return
        # a two-argument call of the unshadowed ``delattr`` builtin
        if _dotted(node=call.func) == "delattr" and "delattr" not in self.bindings and len(call.args) == 2:
            owner, key = call.args
            # a literal string key deleted from this module's own entry unbinds that global, as ``del`` does
            if self._current_module(node=owner) and isinstance(key, ast.Constant) and isinstance(key.value, str):
                self._set(name=key.value, value=None)
            return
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
        self.class_records[id(node)] = None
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
        info = self._class_body(node=node, decorators=decorators, outer=outer)
        # A known empty mapping installs nothing, even when its deadline is computed.
        info.field_layers = [
            layer for layer in layers if layer.config.args_mapping or "args_mapping" in layer.unresolved
        ]
        if wrapper is not None:
            wrapper.wrapped = info
            return wrapper
        return info

    def _class_body(
        self, node: ast.ClassDef, decorators: Sequence[ast.expr], outer: Optional[_PlainClass]
    ) -> _PlainClass:
        """Read members shared by ordinary classes and proxies that retain the original class."""
        info = self._class_header(node=node, decorators=decorators)
        self.class_records[id(node)] = info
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
        if node.bases or node.decorator_list:
            # Ordinary single bindings remain known when a base or field schedule is unread.
            info.plain_methods.update(
                stmt.name
                for stmt in node.body
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                and not stmt.decorator_list
                and len(body_scope[stmt.name]) == 1
            )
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

    @cached_property
    def _module_stars(self) -> list[tuple[int, int]]:
        """Locate possible module-level star imports once, including those inside compound statements."""
        return [
            (node.lineno, node.col_offset)
            for node, module_scope, _ in _executed_nodes(self.parsed.tree, deferred=self.deferred, dead=self.dead)
            if module_scope and isinstance(node, ast.ImportFrom) and node.names[0].name == "*"
        ]

    def _class_branch(
        self, info: _PlainClass, stmt: ast.If, body_scope: Mapping[str, list]
    ) -> Optional[list[ast.stmt]]:
        """Choose the active class branch when a literal flag settles an inherited override."""
        flag = stmt.test
        if isinstance(flag, ast.Name) and _mangled(flag.id, body_scope):
            return None
        if self._qualified(flag) in _TYPE_CHECKING_FLAGS:
            return stmt.orelse
        if not info.bases:
            return None
        if isinstance(flag, ast.Name) and flag.id not in info.members:
            literal = self._literal(flag, body_scope)
            if flag.id not in self.bindings or not isinstance(literal, ast.Constant):
                return None
            # Keep conditional overrides unsettled across any intervening star import.
            assigned = (literal.lineno, literal.col_offset)
            use = (flag.lineno, flag.col_offset)
            if any(assigned < star < use for star in self._module_stars):
                return None
            flag = literal
        if isinstance(flag, ast.Constant) and isinstance(flag.value, bool):
            return stmt.body if flag.value else stmt.orelse
        return None

    def _class_statement(
        self,
        info: _PlainClass,
        stmt: ast.stmt,
        body_scope: Mapping[str, list],
        accessors: dict[str, dict[str, Optional[_SourceWrapper]]],
    ) -> None:
        """Record what one class-body statement binds as a member; *accessors* holds each property's accessor slots."""
        if isinstance(stmt, ast.If) and (branch := self._class_branch(info, stmt, body_scope)) is not None:
            # the one branch that runs binds its names as surely as the class body itself
            self._direct_kind_values.update(_direct_bindings(branch))
            for inner in branch:
                self._class_statement(info, inner, body_scope, accessors)
            return
        # A write to a class this body binds reaches the binding held so far. A nested class body does not see it.
        nested = {name: [member] for name, member in info.members.items() if isinstance(member, _PlainClass)}
        if nested:
            executed = _executed_nodes(stmt, deferred=self.deferred)
            self._class_writes(nodes=(node for node, own_scope, _ in executed if own_scope), values=nested)
        # a ``vars()`` or ``locals()`` change in a value, a default or a decorator runs before the statement binds
        self._class_namespace_change(info=info, stmt=stmt)
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            info.conditional_members.discard(stmt.name)
            self._member_def(info, stmt, body_scope, accessors)
            # the definition rebinds its name, and any walrus in its decorators or defaults another one, once it ran
            self._definition_writes(info=info, stmt=stmt, published={stmt.name})
            self._end_class_imports(info=info, written=_scope_events([stmt]))
            return
        written = _scope_events([stmt])
        for name in written:
            accessors.pop(name, None)
        if isinstance(stmt, ast.Delete) and all(isinstance(target, ast.Name) for target in stmt.targets):
            # the class's own binding is gone, so an inherited member of that name shows through again
            for name in written:
                info.conditional_members.discard(name)
                info.members.pop(name, None)
            self._end_class_imports(info=info, written=written)
            return
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
            # the value is read, and the members it names bound, before the writes end the imports of those names
            self._class_assign(info=info, stmt=stmt, body_scope=body_scope)
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            self._definition_writes(info=info, stmt=stmt, published={t.id for t in targets if isinstance(t, ast.Name)})
            self._end_class_imports(info=info, written=written)
            return
        if isinstance(stmt, ast.ClassDef):
            self._end_class_imports(info=info, written=written)
            info.conditional_members.discard(stmt.name)
            defined = self._class(node=stmt, outer=info, shadow=body_scope)
            self._definition_writes(info=info, stmt=stmt, published={stmt.name})
            info.members[stmt.name] = defined
        else:
            # a conditional rebinding is checked against the class-local imports it may hide before they end
            self._opaque_members(info, stmt)
            self._end_class_imports(info=info, written=written)
            self._class_import(info, stmt)

    def _class_namespace_change(self, info: _PlainClass, stmt: ast.stmt) -> None:
        """Apply what *stmt* does to the class namespace through ``vars()`` or ``locals()`` while the body runs.

        A ``pop`` or ``del`` under a literal key that surely runs removes the member, so an inherited one shows through
        again. Any other change (a write, a bulk method such as ``update``, a computed key, or a change that may not
        run) leaves each member it may touch opaque, with a gap for one that held a wrapper, a class or a module. A
        change that may not run keeps an inherited member under a gap too. A write of a value that may be a wrapper, and
        a ``pop`` whose result the statement uses, publish a member the source does not follow, which is a gap. In a
        comprehension both builtins return the names of the comprehension, so a change there leaves the class alone.

        """
        for node, own_scope, conditional in _executed_nodes(stmt, deferred=self.deferred):
            change = self._class_namespace_key(node=node, members=info.members) if own_scope else None
            if change is None or id(node) in _comprehension_frames(stmt):
                continue
            key, deleting = change
            # A class namespace edit invalidates any own method it can replace.
            info.plain_methods.difference_update(info.members if key is None else (key,))
            # a ``pop`` in an assignment may bind the member it removed under another name
            taken = deleting and isinstance(node, ast.Call) and isinstance(stmt, (ast.Assign, ast.AnnAssign))
            if self._publishes_member(info=info, stmt=stmt, key=key, taken=taken, deleting=deleting):
                self.lookup_gaps.append(
                    f"{self.where}:{stmt.lineno}: class `{info.own_name}` publishes a value through its namespace,"
                    " which is not followed, so its members may be incomplete; they are not audited"
                )
            if key is not None and deleting and not conditional:
                info.members.pop(key, None)
                info.conditional_members.discard(key)
                self.class_imports.pop((id(info), key), None)
                continue
            imported = [name for owner, name in self.class_imports if owner == id(info) and name not in info.members]
            for name in [key] if key is not None else [*info.members, *imported]:
                saved = self.class_imports.pop((id(info), name), None)
                held = info.members.get(name) or (saved.value if saved is not None else None)
                if self._holds_wrapper(value=held):
                    self.lookup_gaps.append(self._rebound_gap(stmt, name))
                elif conditional and info.bases and name not in info.members:
                    info.conditional_members.add(name)
                info.members[name] = None

    def _publishes_member(
        self, info: _PlainClass, stmt: ast.stmt, *, key: Optional[str], taken: bool, deleting: bool
    ) -> bool:
        """Tell whether a namespace change in *stmt* may publish a wrapper under a name the source does not follow.

        A ``pop`` whose result is *taken* gives away the member under *key*, or any member for a computed one. A change
        that is not *deleting* stores a value, which may be a wrapper when the statement reads a name or an attribute
        that may be one.

        """
        if taken:
            removed = info.members.values() if key is None else [info.members.get(key)]
            return any(self._holds_wrapper(value=member) for member in removed)
        if deleting:
            return False
        return any(
            isinstance(node, (ast.Name, ast.Attribute))
            and isinstance(node.ctx, ast.Load)
            and self._may_be_wrapper(value=node, members=info.members)
            for node in ast.walk(stmt)
        )

    def _class_namespace_key(
        self, node: ast.AST, members: Mapping[str, _Value]
    ) -> Optional[tuple[Optional[str], bool]]:
        """Return the literal key *node* changes in the running frame's namespace, if any, and whether it deletes it.

        Only a change through the ``vars()`` or ``locals()`` builtin, called without arguments and shadowed neither by
        the module nor by the class *members* bound so far, counts; the key is ``None`` when the change is not limited
        to one literal key.

        """
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _DICT_MUTATORS:
            owner, method = node.func.value, node.func.attr
            key = node.args[0] if node.args and method in _KEYED_MUTATORS else None
            deleting = method in ("pop", "__delitem__")
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            owner, key, deleting = node.value, node.slice, isinstance(node.ctx, ast.Del)
        else:
            return None
        # the frame's own namespace, read through an unshadowed builtin with no argument
        frame = (
            isinstance(owner, ast.Call)
            and not owner.args
            and not owner.keywords
            and _dotted(node=owner.func) in _LOCALS_CALLS
            and _dotted(node=owner.func) not in self.bindings
            and _dotted(node=owner.func) not in members
        )
        if not frame:
            return None
        literal = key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else None
        return literal, deleting

    def _end_class_imports(self, info: _PlainClass, written: Iterable[str]) -> None:
        """Forget the class-local imports of the *written* names, as the class no longer holds what they bound."""
        for name in written:
            self.class_imports.pop((id(info), name), None)

    def _class_assign(
        self, info: _PlainClass, stmt: Union[ast.Assign, ast.AnnAssign], body_scope: Mapping[str, list]
    ) -> None:
        """Bind the members a class-body assignment names: an alias, a built wrapper, or no wrapper.

        As at module level (:meth:`_assigned_value`), an unrecognized call that receives a possible wrapper or class may
        return it, also one the value reaches through a branch, an operand or an argument, so its result is not audited
        and the call is named in a gap; its arguments are read before any
        target rebinds one of them, such as ``old = wrap(old)`` over an existing deprecated member.

        """
        value = stmt.value
        if value is None:
            return  # a bare annotation binds no member
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        names = [target.id for target in targets if isinstance(target, ast.Name)]
        # each unrecognized call the value may give over a value that may be a wrapper, read with class locals and
        # class-local imports first and before any target rebinds one of its arguments
        passing = [
            call
            for call in _produced_calls(value=value)
            if self._passes_wrapper(
                call=call,
                # the class body's bindings, with the class-local imports the arguments start from
                members=self._class_locals(info=info, reads=[*call.args, *(kw.value for kw in call.keywords)]),
                imported_callee=self._class_imported_name(info=info, node=call.func),
                nested=call is not value,
            )
        ]
        # every target takes the one value, so each is read before the first target rebinds a name it starts from
        bound: list[tuple[str, Union[_SourceWrapper, _PlainClass, _ModuleRef, None]]] = []
        for name in names:
            if isinstance(value, (ast.Name, ast.Attribute)):
                member = self._class_alias(info=info, source=value, target=name)
            else:
                # any other value is a member wrapper only when it builds one, reading class locals first
                member = self._wrapper_expr(value=value, attr=name, shadow=body_scope, members=info.members)
            bound.append((name, member))
        for name, member in bound:
            info.conditional_members.discard(name)
            info.members[name] = member
        # a factory call builds its wrapper itself; any other such call leaves its result unaudited, once per statement
        if passing and all(info.members[name] is None for name in names):
            for call in passing:
                self._unaudited_call(call=call)

    def _class_import(self, info: _PlainClass, stmt: ast.stmt) -> None:
        """Keep what a class-local import binds, so an alias of it is followed as a module-level one would be."""
        if not isinstance(stmt, (ast.Import, ast.ImportFrom)):
            self._class_block_import(info=info, stmt=stmt)
            return
        for alias in stmt.names:
            value = self._import_value(stmt=stmt, alias=alias)
            # an in-tree name the reader cannot settle yet stays a reference it reports if it cannot follow
            if value is None and isinstance(stmt, ast.ImportFrom):
                origin = _absolute_import(self.parsed.name, self.parsed.is_package, stmt)
                value = _ImportRef(module=origin, name=alias.name)
            name = alias.asname or alias.name.split(".")[0]
            # ``import a.b`` binds package ``a``, ``import a.b as c`` module ``a.b``, ``from m import n`` name ``m.n``
            origin = (
                (alias.name if alias.asname else name)
                if isinstance(stmt, ast.Import)
                else f"{_absolute_import(self.parsed.name, self.parsed.is_package, stmt)}.{alias.name}"
            )
            self.class_imports[(id(info), name)] = _ClassImport(value=value, origin=origin)
            # an imported wrapper is a class attribute the import scan lists as a member, so the slot keeps it
            slot = ast.copy_location(ast.Name(id=name, ctx=ast.Load()), stmt)
            member = self._class_alias(info=info, source=slot, target=name)
            if isinstance(member, _SourceWrapper):
                info.members[name] = member

    def _class_alias(
        self, info: _PlainClass, source: Union[ast.Name, ast.Attribute], target: str
    ) -> Union[_SourceWrapper, _PlainClass, _ModuleRef, None]:
        """Resolve a class or module binding and classify it under the exposed member name."""
        # A class local hides the module import even when the class binds it to an opaque value.
        root = _base_expression(base=source)[1]
        # a name the class body binds to an opaque value other than through an import it keeps
        if (
            isinstance(root, ast.Name)
            and root.id in info.members
            and info.members[root.id] is None
            and (id(info), root.id) not in self.class_imports
        ):
            return None
        # a class-local import, bare or dotted, is followed like a module-level one, and reported when it cannot be
        member = self._factory_input(obj=source, members=self._class_locals(info=info, reads=[source]))
        if isinstance(member, _ModuleRef):
            return member
        # a class local other than an import, or the nested class of a base that this class republishes, keeps its own
        # members; an imported class stays the other module's, as it does when imported at module level
        if isinstance(member, _PlainClass) and (
            # a bare name of a class defined in this class body
            (
                isinstance(source, ast.Name)
                and source.id in info.members
                and (id(info), source.id) not in self.class_imports
            )
            or self._is_inherited(info=info, nested=member)
        ):
            return member
        if isinstance(member, _ImportRef) and self.resolve is not None and self.resolve(member)[1]:
            # an import cycle leaves the wrapper unread, and no other line reports it: say that the member is skipped
            self.lookup_gaps.append(
                f"{self.where}:{source.lineno}: `{ast.unparse(source)}` is imported from `{member.module}`"
                f" through an import cycle that is not followed, so member `{target}` is not audited"
            )
        elif isinstance(source, ast.Attribute) and self._unresolved_member(source, member):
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
            # only a class republished from a base is still nested in the class that lists it
            nested_name=member.nested_name if self._is_inherited(info=info, nested=member) else None,
        )

    def _class_locals(self, info: _PlainClass, reads: Sequence[ast.expr]) -> Mapping[str, _Value]:
        """Return the class body's bindings, with each class-local import that one of *reads* starts from.

        A class-local import leaves its name opaque among the members, and :meth:`_class_import` keeps what it bound
        apart, so a read rooted at that name, bare or dotted, is followed as a read of a module-level import would be.

        """
        imported: dict[str, _Value] = {}
        for read in reads:
            for part in _selected_values(read.value if isinstance(read, ast.Starred) else read):
                root = _base_expression(base=part)[1]
                # a name the class body binds to an opaque value through an import whose binding is kept
                if (
                    isinstance(root, ast.Name)
                    and root.id in info.members
                    and info.members[root.id] is None
                    and (id(info), root.id) in self.class_imports
                ):
                    imported[root.id] = self.class_imports[(id(info), root.id)].value
        return {**info.members, **imported} if imported else info.members

    def _class_imported_name(self, info: _PlainClass, node: ast.expr) -> Optional[str]:
        """Return the dotted name *node* spells through the class-local import still binding its first name, if any.

        ``partial`` after ``from functools import partial`` in the class body reads ``functools.partial``, as
        :meth:`_qualified` reads a name through the module's imports.

        """
        root, dot, rest = (_dotted(node=node) or "").partition(".")
        imported = self.class_imports.get((id(info), root))
        # only an import whose name the class body still binds to it, and not to a wrapper the import brought in
        if imported is None or info.members.get(root) is not None:
            return None
        return f"{imported.origin}{dot}{rest}"

    def _unresolved_member(self, source: ast.Attribute, member: _Value) -> bool:
        """Check whether an unread sibling attribute could expose a wrapper as a method."""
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
    def _is_inherited(info: _PlainClass, nested: Union[_PlainClass, _SourceWrapper]) -> bool:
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

    def _class_block_import(self, info: _PlainClass, stmt: ast.stmt) -> None:
        """Report an import from the scanned tree inside a block of a class body, such as ``if`` or ``try``.

        The block runs with the class, but which of its imports run is not settled, so the names are not followed.

        """
        origins: list[tuple[int, str]] = []
        for node, _, _ in _executed_nodes(stmt, deferred=self.deferred):
            if isinstance(node, ast.ImportFrom):
                origins.append((node.lineno, _absolute_import(self.parsed.name, self.parsed.is_package, node)))
            elif isinstance(node, ast.Import):
                origins.extend((node.lineno, alias.name) for alias in node.names)
        # a name from outside the scanned tree is opaque here as at module level
        line = next((lineno for lineno, origin in origins if self.in_tree(origin)), None)
        if line is not None:
            self.lookup_gaps.append(
                f"{self.where}:{line}: class `{info.own_name}` imports names in a block of its body, which are not"
                " followed, so its members may be incomplete; they are not audited"
            )

    def _opaque_members(self, info: _PlainClass, stmt: ast.stmt) -> None:
        """Bind each member *stmt* assigns to no wrapper, reporting a deprecated one an ``if`` or ``try`` may replace.

        As for module-level names (:meth:`_rebind_opaque`): whether an ``if``, ``try`` or loop body runs is not settled
        by the source, so a deprecated member it rebinds may still hold its wrapper at runtime, where the import scan
        reports it. A class-local import of a module or a name that may be a wrapper counts as well. A multi-statement
        ``with`` body may stop before a rebinding if its manager suppresses an error. An assignment expression that an
        operator or a passing ``assert`` skips is as unsettled in any statement.

        """
        conditional = isinstance(stmt, _CONDITIONAL_STATEMENTS) or (
            isinstance(stmt, (ast.With, ast.AsyncWith))
            and any(isinstance(node, (ast.Call, ast.Raise)) for inner in stmt.body for node in ast.walk(inner))
        )
        uncertain: set[str] = set()
        _written_names(stmt=stmt, deferred=self.deferred, uncertain=uncertain)
        for name in _scope_events([stmt]):
            self._opaque_member(info=info, stmt=stmt, name=name, conditional=conditional or name in uncertain)

    def _definition_writes(self, info: _PlainClass, stmt: ast.stmt, published: Collection[str]) -> None:
        """Bind each other member *stmt* writes while it runs to no wrapper, as it may replace a nested class.

        A default value, a decorator, an eager annotation or a base of a ``def`` or ``class``, and the value of an
        assignment, run in the class body when the statement does, so an assignment expression there replaces the member
        it names before the import scan reads the class; an unpacking target does too. *published* holds the names the
        statement itself binds, which the caller records. A write that may be skipped, such as ``flag and (Inner :=
        None)``, leaves a deprecated member under a gap.

        """
        uncertain: set[str] = set()
        _written_names(stmt=stmt, deferred=self.deferred, uncertain=uncertain)
        for name in _scope_events([stmt]):
            if name not in published:
                self._opaque_member(info=info, stmt=stmt, name=name, conditional=name in uncertain)

    def _opaque_member(self, info: _PlainClass, stmt: ast.stmt, name: str, *, conditional: bool) -> None:
        """Bind member *name* to no wrapper, with a gap for a deprecated one a *conditional* write replaces."""
        # a wrapper, or a class or module a later read may reach one through
        held = info.members.get(name)
        imported = self.class_imports.get((id(info), name))
        # a class-local import leaves its member opaque and keeps what it bound apart
        if held is None and imported is not None:
            held = imported.value
        # a wrapper, a class, or a module a later read may reach a wrapper through
        if conditional and self._holds_wrapper(value=held):
            self.lookup_gaps.append(self._rebound_gap(stmt, name))
        elif conditional and info.bases and name not in info.members:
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
        # an input the source does not settle is reported by its spelling
        if obj is not None and (
            # a named input that may still be a class, not settled as data, leaves the policy kind open
            (
                isinstance(obj, (ast.Name, ast.Attribute))
                and len(policy_types) > 1
                and self.targets.classify(node=obj, shadow=shadow, depth=0).value[0] != "data"
            )
            or self._picks_unread_input(obj=obj, shadow=shadow, members=members)  # picked at runtime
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
        # an input the source does not settle is reported by its spelling
        if (
            # a named input whose kind and origin stay unknown
            (obj_kind == "other" and origin is None and isinstance(obj, (ast.Name, ast.Attribute)))
            or self._picks_unread_input(obj=obj, shadow=shadow, members=members)  # picked at runtime
        ):
            wrapper.unresolved_input = ast.unparse(obj)
        return replace(
            wrapper,
            module=module,
            own_name=own_name,
            policy_api_types=("callable", "class")
            if kind_unresolved
            else (api_type(bool(wrapper.config.args_mapping)),),
        )

    def _picks_unread_input(
        self, obj: ast.expr, shadow: Mapping[str, list], members: Optional[Mapping[str, _Value]]
    ) -> bool:
        """Tell whether a factory input picks its object at runtime and a candidate may carry a deprecation.

        A candidate counts when it is a wrapper or a class that serves one, a call that may return one, or a name that
        would leave the wrapper unresolved on its own. ``new_a if flag else new_b`` over two plain functions hides
        nothing, whichever one it gives. A lookup or a call is such a pick even as the whole input, unless the lookup
        reads a container that holds nothing of the kind.

        """
        candidates = _selected_values(obj)
        # the caller judges an input that spells its object, such as a name
        if candidates == [obj] and not isinstance(obj, (ast.Subscript, ast.Call)):
            return False
        followed: set[int] = set()  # a container may hold a lookup in another one, or in itself
        while candidates:
            candidate = candidates.pop()
            if id(candidate) in followed:
                continue
            followed.add(id(candidate))
            if isinstance(candidate, ast.Call):
                hides = self._passes_wrapper(call=candidate, members=members)
            elif self._may_be_wrapper(value=candidate, members=members):
                hides = not self._serves_nothing(value=candidate, members=members)
            elif isinstance(candidate, (ast.Name, ast.Attribute)):
                binding = self._factory_input(obj=candidate, members=members)
                hides = (
                    self._name_kind(node=candidate, shadow=shadow, binding=binding)[0] == "other"
                    and self._callable_origin(candidate, shadow=shadow) is None
                    and self.targets.classify(node=candidate, shadow=shadow, depth=0).value[0] != "data"
                )
            elif isinstance(candidate, ast.Subscript):
                # A registry lookup can select a wrapper whose earlier deadline the outer layer hides.
                held = self._held_values(lookup=candidate, shadow=shadow)
                hides = held is None
                candidates += held or []
            else:
                hides = False
            if hides:
                return True
        return False

    def _held_values(self, lookup: ast.Subscript, shadow: Mapping[str, list]) -> Optional[list[ast.expr]]:
        """List the values a container lookup may give, or return ``None`` when the source does not settle them.

        Settled are a literal bound once at module level that the module only ever reads by key, whose entries name
        nothing the module binds twice, and an object of the standard library or a generic alias
        (``os.environ["HOME"]``, ``Dict[str, int]``), which hold no wrapper.

        """
        container: ast.expr = lookup
        while isinstance(container, ast.Subscript):
            container = container.value
        root = _dotted(node=container)
        if root is None or root.split(".")[0] in shadow:
            return None
        qualified = self._qualified(node=container)
        if (hasattr(builtins, root) and root not in self.bindings) or (  # ``dict[str, int]``
            qualified is not None and "." in qualified and _is_memberless_module(qualified.rpartition(".")[0])
        ):
            return []
        event = _single(self.scope, root)
        if event is None or not isinstance(event.value, ast.expr) or not _is_only_indexed(self.parsed.tree, root):
            return None
        # an entry keeps the object its name had when the container was built, whatever the name is bound to later
        if any(isinstance(node, ast.Name) and len(self.scope.get(node.id, ())) > 1 for node in ast.walk(event.value)):
            return None
        return _literal_values(event.value)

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
