"""Read a tree of modules: parse each once, follow imports and star exports, and merge members across bases."""

import ast
import builtins
import functools
from collections import OrderedDict, defaultdict
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Optional, Union

from deprecate._gaps import _FoundGap, _GapKind
from deprecate._static.analyzer import _base_expression, _class_write, _ModuleAnalyzer, _named_classes
from deprecate._static.consts import _BASE_DEPTH, _CONDITIONAL_STATEMENTS, _CYCLE, _DEPRECATE_MODULES, _DICT_MUTATORS
from deprecate._static.discovery import _StaticSource
from deprecate._static.model import (
    _ImportRef,
    _Lookup,
    _module_scope,
    _ModuleFacts,
    _ModuleRef,
    _ModuleScope,
    _ParsedModule,
    _PlainClass,
    _qualified_name,
    _SettingValue,
    _SourceWrapper,
    _Value,
)
from deprecate._static.scope import (
    _binds_package_only,
    _copied_reads,
    _deferred_annotations,
    _deletes_namespace_key,
    _direct_aliases,
    _dotted,
    _executed_nodes,
    _globals_rebinds,
    _is_memberless_module,
    _is_namespace,
    _module_entry,
    _module_level_nodes,
    _NameBinding,
    _namespace_writes,
    _PyDeprecateNames,
    _scope_events,
    _single,
    _written_names,
)
from deprecate._static.targets import _TargetClassifier
from deprecate.audit._version import _absolute_import, _literal_all, _module_source_file, _star_exports

#: List methods that change which names an ``__all__`` holds; a read such as ``[*helper.__all__]`` changes nothing.
_LIST_MUTATORS = frozenset(
    {"append", "extend", "insert", "remove", "pop", "clear", "__setitem__", "__delitem__", "__iadd__"}
)
#: Why the literal ``__all__`` of a module does not settle its star export: a sibling may change it before the import.
_PATCHED_ALL = "has an `__all__` that another module may change"
#: Statements that bind their targets after evaluating a value, which may delete a global first.
_ASSIGNMENTS: tuple[type, ...] = (ast.Assign, ast.AnnAssign, ast.AugAssign)
#: Statements whose value always runs, so a deletion in it is certain unless an operator may skip it.
_VALUE_STATEMENTS: tuple[type, ...] = (ast.Expr, *_ASSIGNMENTS)


def _mutated_list(node: ast.AST) -> Optional[ast.expr]:
    """Identify the receiver of an item write, augmented assignment or list mutation."""
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return node.value
    if isinstance(node, ast.AugAssign):
        return node.target
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _LIST_MUTATORS:
        return node.func.value
    return None


class _TreeReader:
    """Parse and analyze the modules of one scanned tree on demand, following in-tree imports between them.

    Two analyses run per module. The *table* is read with no cross-module lookups, so it settles what a module's names
    hold on their own (its configured factories and its re-exports) and can be asked for while another module is being
    analyzed, import cycles included. The *facts* are the full analysis, which asks other modules' tables.

    """

    def __init__(self, source: _StaticSource) -> None:
        self.source = source
        self.root_package = source.name if source.kind == "package" else None
        self.gaps: list[_FoundGap] = []
        #: Whether the members of a module-level proxy were read without a gap, by the id of its config.
        self.read_proxies: dict[int, bool] = {}
        #: Each gap for a proxy held by a class, with the ids of the configs of that proxy and the layers inside it.
        self.held_proxies: list[tuple[_FoundGap, frozenset[int]]] = []
        #: Ids of the classes whose field renames have their rows or a gap, so no later gap repeats them.
        self.settled_fields: set[int] = set()
        self._parsed: dict[str, Optional[_ParsedModule]] = {}
        #: Why a module's source could not be read or analyzed, collected once as a ``module not audited`` gap.
        self._errors: dict[str, str] = {}
        self._reported: set[str] = set()
        self._facts: dict[str, Optional[_ModuleFacts]] = {}
        self._tables: dict[str, Optional[_ModuleFacts]] = {}
        self._aliases: dict[str, _PyDeprecateNames] = {}
        self._scopes: dict[str, _ModuleScope] = {}
        self._attribute_writes: set[str] = set()
        self._escaped: set[str] = set()
        #: Imported objects a module changes in place, by the name it reads them under.
        self._mutated: set[str] = set()
        #: Modules whose ``__all__`` another module may change, known once every write is indexed.
        self._patched_exports: set[str] = set()
        #: Attributes a module writes while it is imported on an object it imported, by the dotted name of the object;
        #: ``None`` stands for a computed attribute name.
        self._sibling_writes: dict[str, set[Optional[str]]] = defaultdict(set)
        #: A helper's local import can share a spelling with a module export. Keep both possible origins.
        self._reexports: dict[str, set[str]] = defaultdict(set)
        #: Per module: its module-level star imports with their origins, and its module-level import statements.
        self._star_imports: dict[str, list[tuple[str, ast.ImportFrom]]] = {}
        self._imports: dict[str, list[tuple[Union[ast.Import, ast.ImportFrom], bool]]] = {}
        #: Per module: what its ``__all__`` lists, shared by every caller, so never changed in place.
        self._exports: dict[str, Union[set[str], None, str]] = {}
        #: Per module: definite, possible and unplaced deletions. The members are read-only after analysis.
        self._star_deleted: dict[str, tuple[set[str], set[str], set[str]]] = {}
        self._in_progress: set[str] = set()

    def in_tree(self, module: str) -> bool:
        """Whether *module* belongs to the scanned package, whose source the reader may follow imports into."""
        root = self.root_package
        return root is not None and (module == root or module.startswith(f"{root}."))

    def parse(self, module: str, path: Optional[Path] = None, *, report: bool = True) -> Optional[_ParsedModule]:
        """Parse *module* once; a file that cannot be read is a ``module not audited`` gap, collected when first met.

        The gap is collected where the failure happens, so a module reached only through another module's import (never
        walked itself under ``--no-recursive`` or ``--exclude``) still reports why its names were not audited.

        """
        if module not in self._parsed:
            roots = [portion.parent for portion in self.source.portions]
            roots = roots or ([self.source.import_root] if self.source.import_root is not None else [])
            path = path if path is not None else _module_source_file(module, roots) if self.in_tree(module) else None
            if path is None:
                namespace_root = bool(self.source.portions) and module == self.source.name
                if report and self.in_tree(module) and not namespace_root:
                    self.missing(module)
                return None  # nothing to cache: a later call may name the file
            parsed: Optional[_ParsedModule] = None
            try:
                parsed = _ParsedModule(module, path, ast.parse(path.read_bytes(), filename=str(path)))
            except (OSError, SyntaxError, ValueError, RecursionError, MemoryError) as err:
                self._errors[module] = f"could not read its source: {err!r}"
            self._parsed[module] = parsed
        if report and self._parsed[module] is None:
            self._report(module)
        return self._parsed[module]

    def index_writes(self, modules: Collection[tuple[str, Optional[Path]]]) -> None:
        """Record writes through imported modules before any consumer reads their attributes.

        A sibling can patch a module before the consumer imports it, regardless of file discovery order. Cache the
        parsed trees now but leave parse failures of walked modules for the rows pass.

        """
        if self.root_package is None:
            return
        # A dependency can run at startup even when it is excluded from the rows or the walk is nonrecursive.
        pending = OrderedDict(modules)
        visited: set[str] = set()
        while pending:
            module, path = pending.popitem(last=False)
            visited.add(module)
            parsed = self.parse(module, path, report=False)
            if parsed is None:
                # Dependencies queued without a path may never be walked. Only real read errors merit a gap,
                # since a possible submodule can be an ordinary imported name.
                if path is None:
                    self._report(module)
                continue
            try:
                dependencies = self._index_module(parsed)
            except (RecursionError, MemoryError) as err:
                self._parsed[module] = None
                self._errors[module] = f"its source is nested too deeply to analyze: {err!r}"
                self._report(module)
                continue
            for dependency in sorted(dependencies):
                # Importing a dotted path also runs each parent package's initializer.
                while self.in_tree(dependency) and dependency not in visited:
                    pending.setdefault(dependency, None)
                    dependency = dependency.rpartition(".")[0]
        self._settle_writes()

    def _settle_writes(self) -> None:
        """Extend every write recorded so far to all the names its object goes by in the tree."""
        # Rebinding an attribute changes only its owner. Mutating a dictionary reaches the object itself.
        for write in tuple(self._attribute_writes):
            owner, _, attr = write.rpartition(".")
            self._attribute_writes.update(f"{module}.{attr}" for module in self._origins(owner))
        self._escaped = {origin for name in self._escaped for origin in self._origins(name)}
        for owner, attrs in tuple(self._sibling_writes.items()):
            for origin in self._origins(owner) - {owner}:
                self._sibling_writes[origin] |= attrs
        # Last, since the origins above follow each export list as its module spells it.
        changed = self._attribute_writes.union(*(self._origins(name) for name in self._mutated))
        self._patched_exports = {name.rpartition(".")[0] for name in changed if name.endswith(".__all__")}

    def _origins(self, qualified: str) -> set[str]:
        """Follow re-exports at each step of a dotted path, including any intermediate module aliases."""
        root, *parts = qualified.split(".")
        names = {root}
        for part in parts:
            # Resolve each component before appending the next so even cyclic aliases have a finite search.
            names = {f"{module}.{part}" for module in names}
            pending = list(names)
            while pending:
                bound = pending.pop()
                module, _, name = bound.rpartition(".")
                origins = set(self._reexports.get(bound, ()))
                parsed = self._parsed.get(module)
                if parsed is not None:
                    for origin, _ in self._module_star_imports(parsed):
                        source = self._parsed.get(origin)
                        if source is not None and _star_exports(self._export_list(source), name) is not False:
                            origins.add(f"{origin}.{name}")
                pending.extend(origins - names)
                names.update(origins)
        return names

    def _index_module(self, parsed: _ParsedModule) -> set[str]:
        """Record possible mutations through imports, including imports local to startup helpers."""
        dependencies: set[str] = set()
        receivers: set[ast.expr] = set()
        for node in ast.walk(parsed.tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if self.in_tree(alias.name):
                        dependencies.add(alias.name)
                        # An unaliased dotted import exposes only the top-level package.
                        source = alias.name if alias.asname else alias.name.partition(".")[0]
                        self._reexports[f"{parsed.name}.{alias.asname or source}"].add(source)
            elif isinstance(node, ast.ImportFrom):
                dependencies |= self._index_from_import(parsed, node)
            elif isinstance(node, ast.Attribute) and node.attr not in _DICT_MUTATORS and node.attr != "__dict__":
                # Reading cfg.REM leaves cfg alone. Calling KW.update or exposing cfg.__dict__ may change it.
                receivers.add(node.value)
        self._index_writes(parsed, receivers)
        return dependencies

    def _index_from_import(self, parsed: _ParsedModule, node: ast.ImportFrom) -> set[str]:
        """Record the names a ``from`` import re-exports and return the modules of the tree it loads."""
        origin = _absolute_import(parsed.name, parsed.is_package, node)
        if not self.in_tree(origin):
            return set()
        dependencies = {origin}
        for alias in node.names:
            if alias.name != "*":
                source = f"{origin}.{alias.name}"
                if not self._holds_attribute(package=origin, name=alias.name, importer=parsed.name):
                    dependencies.add(source)
                self._reexports[f"{parsed.name}.{alias.asname or alias.name}"].add(source)
        return dependencies

    def _holds_attribute(self, package: str, name: str, importer: str) -> bool:
        """Tell whether *package* surely binds *name* itself, so importing the name from it loads no submodule.

        ``from package import name`` falls back to the submodule only where the package has no such attribute. The
        package's own ``from . import name`` loads the submodule, and a binding that may not run settles nothing.

        """
        parsed = self.parse(package, report=False)
        if parsed is None:
            return False
        try:
            scope = self._scope(parsed)
        except (RecursionError, MemoryError):
            return False  # indexing the package itself reports that it is nested too deeply
        event = _single(scope.events, name)
        if event is None or event.value not in scope.direct:
            return False
        # A facade loaded before this binding can still trigger the submodule fallback.
        if not isinstance(event.value, (ast.stmt, ast.expr)):
            return False
        if self._imports_before(package=parsed, module=importer, binding=event.value) is not False:
            return False
        # the package's own import of the submodule, which is what loads it
        return not (
            isinstance(event.value, ast.ImportFrom)
            and _absolute_import(parsed.name, parsed.is_package, event.value) == package
            and any(alias.name == name for alias in event.value.names)
        )

    def _index_writes(self, parsed: _ParsedModule, receivers: set[ast.expr]) -> None:
        """Track imported objects that are changed or handed to other code, excluding simple copies."""
        aliases = self.aliases(parsed)
        copied = _copied_reads(parsed.tree, aliases.kind)
        stars = self._module_star_imports(parsed)
        # A list may change in a function another module calls at startup, so every body counts but that of an
        # ``if TYPE_CHECKING:``, which never runs.
        deferred, dead = _deferred_annotations(parsed.tree), self._scope(parsed).dead
        walked = _executed_nodes(parsed.tree, deferred=deferred, include_bodies=True, dead=dead)
        nodes = [node for node, _, _ in walked]
        self._index_object_writes(parsed, nodes, any_root=bool(stars))
        for node in nodes:
            if not isinstance(node, (ast.Name, ast.Attribute)) or id(node) in copied:
                continue
            # A sibling can extend an export list through a method such as cfg.__all__.append.
            if node in receivers and not (isinstance(node, ast.Attribute) and node.attr == "__all__"):
                continue
            name = _dotted(node)
            if name is None:
                continue
            # Keep the spelling used here until all modules' import aliases are known.
            root = name.partition(".")[0]
            if not stars and f"{parsed.name}.{root}" not in self._reexports:
                continue
            if isinstance(node.ctx, ast.Load):
                self._escaped.add(f"{parsed.name}.{name}")
            elif isinstance(node, ast.Attribute):
                self._attribute_writes.add(f"{parsed.name}.{name}")

    def _index_list_mutations(self, parsed: _ParsedModule, nodes: Sequence[ast.AST], *, any_root: bool) -> None:
        """Track changes to imported lists, including direct local aliases of a sibling's export list."""
        # Keep the full imported path until all modules are indexed. A local alias is not a module re-export.
        mutations: dict[str, list[int]] = defaultdict(list)
        for node in nodes:
            changed = _mutated_list(node)
            if changed is None:
                continue
            if isinstance(changed, ast.Name):
                mutations[changed.id].append(changed.lineno)
            name = self._imported_name(parsed, changed, any_root=any_root)
            if name is not None:
                self._mutated.add(name)
        if not mutations:
            return

        self._index_export_aliases(parsed, nodes, mutations, any_root=any_root)

    def _index_export_aliases(
        self, parsed: _ParsedModule, nodes: Sequence[ast.AST], mutations: dict[str, list[int]], *, any_root: bool
    ) -> None:
        """Link writes through direct aliases to the sibling whose export list they can change."""
        # A direct copy only separates the writes between this binding and the next alias assignment.
        copies = {
            stmt.targets[0].id: stmt.lineno
            for stmt in parsed.tree.body
            if isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and isinstance(stmt.value, ast.Call)
            and _dotted(stmt.value.func) == f"{stmt.targets[0].id}.copy"
        }
        for node in nodes:
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            if not isinstance(node.value, ast.Attribute) or node.value.attr != "__all__":
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                copied = copies.get(target.id, 0)
                if any(not node.lineno < copied < line for line in mutations.get(target.id, ())):
                    origin = self._imported_name(parsed, node.value, any_root=any_root)
                    if origin is not None:
                        self._mutated.add(origin)

    def _index_object_writes(self, parsed: _ParsedModule, nodes: Sequence[ast.AST], *, any_root: bool) -> None:
        """Record the imported objects *parsed* changes in place, and the attributes its import writes on others.

        A list may change in a function another module calls at startup, so every body counts. An attribute write counts
        only where the import runs it, as a write in the module that defines the class does. With *any_root*, a star
        import may bind any name, so every root counts as imported.

        """
        qualify = functools.partial(_qualified_name, parsed, self._scope(parsed).events)
        writes: list[tuple[int, str, Optional[str]]] = []
        self._index_list_mutations(parsed, nodes, any_root=any_root)
        for node in nodes:
            write = _class_write(node, qualify=qualify)
            if write is not None and (owner := self._imported_name(parsed, write[0], any_root=any_root)) is not None:
                writes.append((id(node), owner, write[1]))
        if not writes:
            return
        dead = self._scope(parsed).dead
        executed = _executed_nodes(parsed.tree, deferred=_deferred_annotations(parsed.tree), dead=dead)
        runs = {id(node) for node, _, _ in executed}
        for node_id, owner, attr in writes:
            if node_id in runs:
                self._sibling_writes[owner].add(attr)
            # Startup helpers can replace exports with setattr without an attribute store node.
            if attr == "__all__":
                self._attribute_writes.add(f"{owner}.__all__")

    def _imported_name(self, parsed: _ParsedModule, node: ast.expr, *, any_root: bool) -> Optional[str]:
        """Return the dotted name *node* spells below *parsed* when its root is or may be imported from the tree."""
        name = _dotted(node)
        if name is None or not (any_root or f"{parsed.name}.{name.partition('.')[0]}" in self._reexports):
            return None
        return f"{parsed.name}.{name}"

    def missing(self, module: str) -> None:
        """Report a module of the scanned tree that has no Python source to read, once."""
        self._errors.setdefault(module, "no Python source to read")
        self._report(module)

    def _report(self, module: str) -> None:
        """Collect the ``module not audited`` gap of a module that could not be read or analyzed, once."""
        if module in self._errors and module not in self._reported:
            self._reported.add(module)
            self.gaps.append(_FoundGap(_GapKind.MODULE_NOT_AUDITED, f"{module}: {self._errors[module]}"))

    def aliases(self, parsed: _ParsedModule) -> _PyDeprecateNames:
        """Return the pyDeprecate names *parsed* binds, following in-tree modules that re-export them."""
        if parsed.name in self._aliases:
            return self._aliases[parsed.name]
        self._aliases[parsed.name] = _PyDeprecateNames()  # an import cycle back here re-exports nothing
        aliases = _direct_aliases(parsed.tree)
        top = _module_level_nodes(parsed.tree)
        scope = _scope_events(parsed.tree.body)
        for node in ast.walk(parsed.tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            origin = _absolute_import(parsed.name, parsed.is_package, node)
            hop = self.parse(origin) if self.in_tree(origin) and origin != parsed.name else None
            if hop is None:
                continue
            exported = self.aliases(hop)
            exports = self._export_list(hop)
            for alias in node.names:
                bound = _PyDeprecateNames()
                if alias.name == "*":
                    public = (lambda name: name in exports) if isinstance(exports, set) else _is_public
                    bound.names = {name: kind for name, kind in exported.names.items() if public(name)}
                    unsettled = {name: kind for name, kind in exported.ambiguous.items() if public(name)}
                elif alias.name in exported.names:
                    bound.names = {alias.asname or alias.name: exported.names[alias.name]}
                    unsettled = {}
                else:
                    kind = exported.ambiguous.get(alias.name)
                    unsettled = {alias.asname or alias.name: kind} if alias.name in exported.ambiguous else {}
                aliases.merge(bound, settled=id(node) in top, scope=scope, star=alias.name == "*")
                aliases.ambiguous.update(unsettled)
        # Namespace writes can replace an imported factory without a syntactic name assignment.
        rebinds = _globals_rebinds(parsed.tree, dead=self._scope(parsed).dead)
        global_names = {name for node in ast.walk(parsed.tree) if isinstance(node, ast.Global) for name in node.names}
        for name in set(aliases.names) | set(aliases.modules):
            # the name may be rebound at runtime (computed ``globals()`` key, literal key, or a ``global`` statement)
            if rebinds is None or name in rebinds or name in global_names:
                kind = aliases.names.pop(name, None)
                aliases.modules.pop(name, None)
                aliases.ambiguous[name] = kind
        aliases.settle()
        self._aliases[parsed.name] = aliases
        return aliases

    def _analyze(self, parsed: _ParsedModule, *, isolated: bool) -> Optional[_ModuleFacts]:
        """Run the analyzer on *parsed*; isolated, it asks no other module, for the table."""
        configured = (lambda _module, _name: None) if isolated else self.configured
        try:
            # Only targets and factory names follow imports, including in the isolated table.
            aliases = self.aliases(parsed)
            # analyze the module; an isolated run skips the resolver, configured lookups and star-import listing
            return _ModuleAnalyzer(
                parsed=parsed,
                aliases=aliases,
                module_scope=self._scope(parsed),
                in_tree=self.in_tree,
                known_modules={} if isolated else self._facts,
                sibling_binding=self._sibling_binding,
                resolve=None if isolated else self.resolve,  # isolated: follow no reference into another module
                imported_configured=configured,
                imported_target=self.imported_target,
                setting_binding=functools.partial(self._setting_binding, parsed),
                star_names=None if isolated else self._star_names,  # isolated: list no star-imported names
                class_members=None if isolated else self.class_members,
            ).run()
        except (RecursionError, MemoryError) as err:
            self._errors.setdefault(parsed.name, f"its source is nested too deeply to analyze: {err!r}")
            self._report(parsed.name)
            return None

    def table(self, module: str) -> Optional[_ModuleFacts]:
        """Return *module*'s isolated analysis: what its names hold without following any other module."""
        if module not in self._tables:
            parsed = self.parse(module)
            self._tables[module] = self._analyze(parsed, isolated=True) if parsed is not None else None
        return self._tables[module]

    def facts(self, module: str, path: Optional[Path] = None) -> Optional[_ModuleFacts]:
        """Analyze *module* once, or return ``None`` when its source cannot be read or analyzed."""
        parsed = self.parse(module, path)
        if module not in self._facts:
            self._in_progress.add(module)
            facts = self._analyze(parsed, isolated=False) if parsed is not None else None
            if facts is not None:
                # a sibling's write on a class of this module counts like one of the module's own
                for owner, attrs in self._sibling_writes.items():
                    if owner.startswith(f"{module}."):
                        for cls in _named_classes(owner[len(module) + 1 :], facts.history):
                            cls.changed_attrs |= attrs
            # check sibling imports only for an analyzed module of a plain directory
            if facts is not None and self.source.kind == "plain" and parsed is not None:
                # Sibling imports may expose wrappers even when the sibling is excluded from the walk.
                module_nodes = _module_level_nodes(tree=parsed.tree, dead=self._scope(parsed).dead)
                for node in ast.walk(parsed.tree):
                    if (
                        # a module-level ``from sibling import ...`` whose sibling is a file or package here
                        isinstance(node, ast.ImportFrom)
                        and id(node) in module_nodes
                        and node.module
                        and (  # the sibling exists in the scanned directory
                            (self.source.location / f"{node.module}.py").is_file()  # as a module file
                            or (self.source.location / node.module / "__init__.py").is_file()  # as a package
                        )
                    ):
                        facts.gaps.append(f"{module}: import from `{node.module}` is not audited in a plain directory")
            self._in_progress.discard(module)
            self._facts[module] = facts
        return self._facts[module]

    def unwalked_gaps(self, walked: Collection[str]) -> list[str]:
        """Return the gap details of every analyzed module outside *walked*, in module order, each module once.

        A module the walk skips (``--no-recursive``, ``--exclude``) is still analyzed when a walked module re-exports a
        name from it or star-imports it, and what that analysis could not place is the only sign the importer's view is
        incomplete.

        """
        outside = (self._facts[module] for module in sorted(set(self._facts) - set(walked)))
        return [detail for facts in outside if facts is not None for detail in facts.gaps]

    def _star_names(self, origin: str) -> Union[list[str], str]:
        """List bindings copied at a star import, or explain why its exports cannot be read."""
        if origin in self._in_progress:
            return "is part of an import cycle"
        facts = self.facts(module=origin)
        parsed = self.parse(module=origin)
        if facts is None or parsed is None:
            return []  # the source failure already has a module gap
        # A name copied from a module where it is possibly absent may be absent here too.
        for name, value in facts.bindings.items():
            if not isinstance(value, _ImportRef):
                continue
            source = self._facts.get(value.module)
            if source is not None and value.name in source.possibly_absent:
                facts.possibly_absent.add(name)
        exports = self._export_list(parsed)
        if isinstance(exports, str):
            return exports
        # Import can load a listed child module even when the initializer never binds its name.
        if exports is not None:
            return sorted(exports)
        deleted, uncertain, unplaced = self._deletions(parsed)
        # A conditional deletion can leave the importer's own wrapper live even when the exporter held none. A name it
        # leaves unbound (a later star import restores the others) is possibly absent, so only an importer holding a
        # wrapper under it reports a gap, at its star import.
        facts.possibly_absent.update(
            name
            for name in uncertain
            # the analysis holds no value after a deletion it places, but keeps the earlier value of an unplaced one
            if name in facts.bindings and (facts.bindings[name] is None or name in unplaced)
        )
        return [name for name in facts.bindings if _is_public(name) and name not in deleted]

    def configured(self, module: str, name: str, seen: frozenset[tuple[str, str]] = frozenset()) -> _Lookup:
        """Return the configured factory an in-tree module binds *name* to, following its re-exports to the end.

        A star import after the module's own binding of *name* replaces it, the latest one first, as at runtime.

        """
        if (module, name) in seen:
            return _CYCLE
        seen |= {(module, name)}
        table = self.table(module)
        if table is None:
            return None
        return self._configured_in(table=table, name=name, seen=seen, stars=len(table.star_sources))

    def _configured_in(self, table: _ModuleFacts, name: str, seen: frozenset[tuple[str, str]], stars: int) -> _Lookup:
        """Look *name* up through the first *stars* star imports of *table*, the latest first, then its own binding."""
        local = table.positions.get(name, -1)
        for index in reversed(range(stars)):
            origin, position = table.star_sources[index]
            if position < local or not self._star_lists(origin, name):
                continue
            found = self.configured(origin, name, seen)
            star = self.table(origin)
            # skip a star import that binds the name to nothing at all
            if found is None and (star is None or name not in star.bindings):
                continue
            # a star import whose origin may delete the name, or never bind it, copies nothing then, keeping a factory
            # bound before it
            if found is None and (
                (star is not None and name in star.possibly_absent)  # the origin binds the name only under a guard
                or self._star_may_delete(origin=origin, name=name)  # or a block of it may delete the name
            ):
                earlier = self._configured_in(table=table, name=name, seen=seen, stars=index)
                if earlier is not None:
                    return f"may be deleted or unbound in `{origin}` at its star import, so its factory is not settled"
            return found  # this star import binds the name, to a configured factory or to something else
        if name in table.configured:
            return table.configured[name]
        value = table.bindings.get(name)
        return self.configured(value.module, value.name, seen) if isinstance(value, _ImportRef) else None

    def _star_lists(self, origin: str, name: str) -> bool:
        """Check the export list or, without one, whether a public name may still be bound."""
        parsed = self.parse(origin)
        exports = self._export_list(parsed) if parsed is not None else None
        if exports is not None:
            return isinstance(exports, set) and name in exports
        # Isolated factory lookups must skip the same deletions as a full star import.
        return _is_public(name) and (parsed is None or name not in self._deletions(parsed)[0])

    def _star_may_delete(self, origin: str, name: str) -> bool:
        """Check whether *origin* has no export list and a block of it may delete *name* before a star import."""
        parsed = self.parse(origin)
        if parsed is None or self._export_list(parsed) is not None:
            return False
        return name in self._deletions(parsed)[1]

    def imported_target(
        self, module: str, name: str, seen: frozenset[tuple[str, str]] = frozenset()
    ) -> Optional[_SettingValue]:
        """Classify what an in-tree module binds *name* to as a ``target``; ``None`` when its source is unread.

        Only the module's syntax and pyDeprecate aliases are read, never another module's analysis, so a module being
        analyzed (its isolated table included) may ask. In-tree re-exports are followed; a re-export cycle is a gap.

        """
        if (module, name) in seen:
            return _SettingValue(("expr", name), f"`target` is `{name}`, which {_CYCLE}")
        parsed = self.parse(module)
        if parsed is None:
            return None
        try:
            imported = functools.partial(self.imported_target, seen=seen | {(module, name)})
            scope = self._scope(parsed)
            # classify targets from this module's bindings, following in-tree imports through *imported*
            targets = _TargetClassifier(
                parsed=parsed,
                aliases=self.aliases(parsed=parsed),  # the names this module binds to pyDeprecate
                scope=scope,
                in_tree=self.in_tree,
                imported=imported,
                binding=functools.partial(self._setting_binding, parsed),
            )
            return targets.classify(ast.Name(id=name, ctx=ast.Load()), {}, depth=0)
        except (RecursionError, MemoryError):  # a value nested too deeply to unparse settles nothing
            return _SettingValue(("expr", name), f"`target` is `{name}`, whose source is nested too deeply to analyze")

    def _scope(self, parsed: _ParsedModule) -> _ModuleScope:
        """Share one scan of module bindings across imported targets and repeated base resolution."""
        if parsed.name not in self._scopes:
            self._scopes[parsed.name] = _module_scope(parsed=parsed)
        return self._scopes[parsed.name]

    def _setting_binding(self, parsed: _ParsedModule, node: ast.Name) -> Optional[_NameBinding]:
        """Find one direct binding before use, returning ``None`` only for an unbound name.

        Imported targets have no local use position. A circular import can see a hook or a star export before the final
        assignment, so the order of those stores cannot settle an imported target.

        """
        scope = self._scope(parsed)
        name = node.id
        unknown = _NameBinding("other")
        qualified = f"{parsed.name}.{name}"
        if scope.unsettled or parsed.name in self._escaped or qualified in self._attribute_writes:
            return unknown
        use = (node.lineno, node.col_offset) if hasattr(node, "lineno") else None
        if use is None and "__getattr__" in scope.events:
            return unknown
        stars = self._module_star_imports(parsed)
        event = self._settling_event(scope=scope, name=name)
        if event is None:
            return unknown if name in scope.events or stars else None
        value = event.value
        if not isinstance(value, (ast.stmt, ast.expr)) or value not in scope.direct:
            return unknown
        if isinstance(value, ast.Dict) and qualified in self._escaped:
            return unknown
        assigned = (value.lineno, value.col_offset)
        if use is not None and assigned >= use:
            return unknown
        for origin, star in stars:
            if use is not None and not assigned < (star.lineno, star.col_offset) < use:
                continue
            if not self._star_excludes(origin, name, parsed.name, imported=use is None):
                return unknown
        return event

    @staticmethod
    def _settling_event(scope: _ModuleScope, name: str) -> Optional[_NameBinding]:
        """Return the binding that settles *name*: its only one, or the first sure import of the same package."""
        bindings = scope.events.get(name, ())
        if len(bindings) < 2 or not _binds_package_only(bindings, name):
            return _single(scope.events, name)
        # each ``import deprecate[.sub]`` binds the same package, so a later one changes nothing
        sure = [binding for binding in bindings if binding.value in scope.direct]
        return min(sure, key=lambda binding: getattr(binding.value, "lineno", 0), default=None)

    def _star_excludes(self, origin: str, name: str, consumer: str, *, imported: bool) -> bool:
        """Trust exclusion or deletion only when startup cannot change the exports before the star import."""
        source = self.parse(origin) if self.in_tree(origin) else None
        if source is None or origin in self._escaped or self._imports_before(source, consumer) is not False:
            return False
        # A patch can extend the export list or restore a deleted name.
        if (
            f"{origin}.__all__" in self._escaped
            or f"{origin}.__all__" in self._attribute_writes
            or f"{origin}.{name}" in self._attribute_writes
        ):
            return False
        exports = self._export_list(source)
        if imported and _star_exports(exports, "__getattr__") is not False:
            return False
        return _star_exports(exports, name) is not None and not self._star_lists(origin, name)

    def _sibling_binding(self, package: str, name: str, importer: str) -> _Value:
        """Prefer the package attribute unless rebinding makes its value at import time uncertain."""
        parsed = self.parse(module=package)
        if parsed is None:
            return None
        scope = self._scope(parsed=parsed)
        events = scope.events.get(name, ())
        # computed global writes, a repeated binding, or a star import that may copy the name leave no single value
        if scope.unsettled or len(events) > 1 or (not events and self._star_may_bind(parsed, name, importer)):
            return None
        if not events:
            return self._submodule(package=parsed, name=name)
        first = events[0].value
        # an opaque store (loop target, namespace write, ``del``) has no position to compare with the import
        if not isinstance(first, (ast.stmt, ast.expr)):
            return None
        # A facade imported here sees only attributes already installed by the initializer.
        before = self._imports_before(package=parsed, module=importer, binding=first)
        # an import order the source leaves open, or a star import that may rebind the name around it, settles nothing
        if before is None or self._star_rebinds(
            package=parsed, name=name, importer=importer, binding=first, before=before
        ):
            return None
        return _ModuleRef(module=f"{package}.{name}") if before else _ImportRef(module=package, name=name)

    def _star_rebinds(
        self, package: _ParsedModule, name: str, importer: str, binding: Union[ast.stmt, ast.expr], before: bool
    ) -> bool:
        """Check whether a star import the analysis follows gives *importer* another value of *name* than it reads.

        The package's final value holds the copy of the latest such star import after the single binding, else the
        binding itself. A facade imported before the binding (*before*) may instead read an earlier star import's copy;
        one imported after it reads the binding, which a later star import replaces only after the facade may be loaded.

        """
        for origin, star in self._module_star_imports(package=package):
            # the importer's own star export runs only after it was loaded
            if origin == importer or not self._star_copies(origin=origin, name=name):
                continue
            # an earlier star import matters only to a facade loaded before the binding replaces its copy
            if (star.lineno, star.col_offset) < (binding.lineno, binding.col_offset):
                if before:
                    return True
            # a later one matters to a facade loaded after the binding but possibly before that star import runs
            elif not before and self._imports_before(package, importer, star) is not False:
                return True
        return False

    def _submodule(self, package: _ParsedModule, name: str) -> Optional[_ModuleRef]:
        """Return the submodule a name the package does not bind falls back to, unless the package may supply it.

        ``from package import name`` asks the package first, so module ``__getattr__``, a computed global write or a
        star import of a module the reader does not follow may answer instead of the submodule file.

        """
        scope = self._scope(parsed=package)
        if (
            "__getattr__" in scope.events  # module ``__getattr__`` answers before the import system
            or scope.unsettled  # a computed global write may install the name
            or self._star_may_bind(package=package, name=name, importer=None)  # an unread star import may copy it
        ):
            return None
        # the package directory holds a source file for that submodule
        if _module_source_file(module=name, roots=[package.path.parent]) is None:
            return None
        return _ModuleRef(module=f"{package.name}.{name}")

    def _star_may_bind(self, package: _ParsedModule, name: str, importer: Optional[str]) -> bool:
        """Tell from syntax alone whether a module-level star import of *package* may bind *name*.

        A star import from outside the scanned tree may bind any name. An in-tree one counts only for an *importer*
        reading the attribute while the package may still be initializing; ``None`` means the caller reads the finished
        analysis, where those names are already listed. The importer's own star export runs only after it, so it is
        skipped.

        """
        for origin, _ in self._module_star_imports(package=package):
            if not self.in_tree(module=origin):
                return True
            if importer is None or origin == importer:
                continue
            hop = self.parse(module=origin)
            if hop is None:  # an unread in-tree source already has its own gap
                continue
            hop_scope = self._scope(parsed=hop)
            # the star copies the name when it is listed and the origin binds it, or may bind it in ways not listed here
            if self._star_lists(origin=origin, name=name) and (
                name in hop_scope.events or hop_scope.unsettled or hop_scope.foreign_star
            ):
                return True
        return False

    def _star_copies(self, origin: str, name: str) -> bool:
        """Check whether the analysis copies *name* at a star import of the in-tree *origin*, by syntax alone."""
        hop = self.parse(module=origin) if self.in_tree(module=origin) else None
        if hop is None:  # a star import the analysis does not follow copies no name into the package's final value
            return False
        # a name the export list holds, or else a public name the origin binds and does not delete outright
        return self._star_lists(origin=origin, name=name) and (
            self._export_list(hop) is not None or name in self._scope(parsed=hop).events
        )

    def _export_list(self, parsed: _ParsedModule) -> Union[set[str], None, str]:
        """Return what *parsed*'s ``__all__`` lists (:func:`_literal_all`), read once since it walks the whole tree.

        A list another module may change before the star import runs is as unreadable as a computed one.

        """
        if parsed.name not in self._exports:
            self._exports[parsed.name] = _literal_all(parsed.tree)
        exports = self._exports[parsed.name]
        # a list its own module computes keeps that reason
        return _PATCHED_ALL if parsed.name in self._patched_exports and not isinstance(exports, str) else exports

    def _deletions(self, parsed: _ParsedModule) -> tuple[set[str], set[str], set[str]]:
        """Read all star-import deletion facts once for the module's source tree."""
        if parsed.name not in self._star_deleted:
            self._star_deleted[parsed.name] = _star_deletions(tree=parsed.tree, module=parsed.name)
        return self._star_deleted[parsed.name]

    def _module_star_imports(self, package: _ParsedModule) -> list[tuple[str, ast.ImportFrom]]:
        """Return the module-level star imports of *package* with their origins, pyDeprecate's own aside, read once."""
        if package.name not in self._star_imports:
            module_level = _module_level_nodes(tree=package.tree, dead=self._scope(package).dead)
            stars: list[tuple[str, ast.ImportFrom]] = []
            for node in ast.walk(package.tree):
                # a star import that runs at module level
                if isinstance(node, ast.ImportFrom) and id(node) in module_level and node.names[0].name == "*":
                    origin = _absolute_import(module=package.name, is_package=package.is_package, node=node)
                    if origin not in _DEPRECATE_MODULES:
                        stars.append((origin, node))
            self._star_imports[package.name] = sorted(stars, key=lambda pair: (pair[1].lineno, pair[1].col_offset))
        return self._star_imports[package.name]

    def _module_imports(self, package: _ParsedModule) -> list[tuple[Union[ast.Import, ast.ImportFrom], bool]]:
        """Return *package*'s module-level import statements, each with whether it is a direct statement of the body."""
        if package.name not in self._imports:
            direct = set(package.tree.body)
            module_level = _module_level_nodes(tree=package.tree, dead=self._scope(package).dead)
            self._imports[package.name] = [
                (stmt, stmt in direct)
                for stmt in ast.walk(package.tree)
                # consider only import statements that run at module level
                if isinstance(stmt, (ast.Import, ast.ImportFrom)) and id(stmt) in module_level
            ]
        return self._imports[package.name]

    def _imports_before(
        self, package: _ParsedModule, module: str, binding: Optional[Union[ast.stmt, ast.expr]] = None
    ) -> Optional[bool]:
        """Check direct imports in a module, optionally stopping at a binding in its body."""
        indirect = False
        for stmt, is_direct in self._module_imports(package=package):
            if binding is not None and (stmt.lineno, stmt.col_offset) >= (binding.lineno, binding.col_offset):
                continue
            if isinstance(stmt, ast.Import):
                # an unconditional top-level ``import module`` runs before the binding
                if is_direct and any(alias.name == module for alias in stmt.names):  # it imports the consumer
                    return True
                indirect |= any(self.in_tree(module=alias.name) for alias in stmt.names)
            else:
                origin = _absolute_import(module=package.name, is_package=package.is_package, node=stmt)
                # an unconditional top-level ``from module import ...`` or ``from pkg import module`` runs first
                if is_direct and (  # it imports from the consumer, or imports the consumer as a submodule
                    origin == module or any(f"{origin}.{alias.name}" == module for alias in stmt.names)
                ):
                    return True
                # Another in-tree module may load the consumer before this initializer resumes.
                indirect |= self.in_tree(module=origin)
        return None if indirect else False

    def resolve(self, value: _Value) -> tuple[_Value, bool]:
        """Follow in-tree import references to the wrapper or class they name; also tell whether they form a cycle."""
        seen: set[_ImportRef] = set()
        while isinstance(value, _ImportRef):
            # a reference seen before, or into a module still being analyzed, closes an import cycle
            if value in seen or value.module in self._in_progress:
                return None, True
            seen.add(value)
            facts = self.facts(value.module)
            if facts is None:
                return None, False
            if value.name not in facts.bindings:
                package = self.parse(module=value.module)
                # a name the package does not bind may still be one of its submodules
                if package is not None and package.is_package:
                    return self._submodule(package=package, name=value.name), False
                return None, False
            value = facts.bindings[value.name]
        return value, False

    def captured_wrappers(self, module: str, name: str) -> list[_SourceWrapper]:
        """Return the wrappers *name* may hold because a module imported them from its own package too early to settle.

        A module the package initializer loads copies what a package name holds at that moment. The initializer may then
        delete or rebind the name, so the finished package shows another value, or none. Re-exports of *name* are
        followed to every such import, and the wrappers its package name held besides the final one are returned.

        """
        captured: list[_SourceWrapper] = []
        seen: set[tuple[str, str]] = set()
        while (module, name) not in seen:
            seen.add((module, name))
            facts = self.facts(module)
            if facts is None:
                break
            binding = facts.bindings.get(name)
            ref = binding if isinstance(binding, _ImportRef) else facts.uncertain_imports.get(name)
            if ref is None:
                break
            owner = self.facts(ref.module) if module.startswith(f"{ref.module}.") else None
            if owner is not None:
                # an unsettled import has no final value to set apart from the others
                final = self.resolve(value=ref)[0] if ref is binding else None
                held = (self.resolve(value=value)[0] for value in owner.history.get(ref.name, ()))
                captured.extend(value for value in held if isinstance(value, _SourceWrapper) and value is not final)
            module, name = ref.module, ref.name
        return captured

    def class_members(
        self, info: _PlainClass, unaudited: list[str], *, lineage: Optional[list[_PlainClass]] = None
    ) -> dict[str, Union[_SourceWrapper, _PlainClass]]:
        """Return deprecated members and nested classes, including those inherited from bases in the scanned tree.

        Each member resolves through the method resolution order, so a plain member of an earlier base hides a
        deprecated one of a later base, as at runtime. A base the source does not show to be a class of the tree is
        added to *unaudited* unless it comes from the standard library, which holds no deprecated member. *lineage*
        collects every class of the resolution order that is read, also one after such a base.

        """
        merged: dict[str, Union[_SourceWrapper, _PlainClass, None]] = {}
        unknown: dict[tuple[str, str], _PlainClass] = {}
        conditional: set[str] = set()
        order = self._mro(info, unaudited, unknown, depth=0)
        if lineage is not None:
            lineage.extend(cls for cls in order if cls not in unknown.values())
        for cls in order:
            if cls in unknown.values():
                break  # an unread base may hide any member of a later base
            for attr, wrapper in cls.members.items():
                if attr in merged:
                    continue
                if attr in cls.conditional_members:
                    conditional.add(attr)
                    continue
                # A module alias shadows an inherited method without being an auditable member itself.
                if isinstance(wrapper, _ModuleRef):
                    wrapper = None
                # Only an actual inherited schedule or nested class makes the uncertain override relevant.
                if attr in conditional and wrapper is not None:
                    unaudited.append(f"`{cls.own_name}` (conditional override of `{attr}`)")
                    wrapper = None
                merged[attr] = wrapper
        return {attr: wrapper for attr, wrapper in merged.items() if wrapper is not None}

    def _mro(
        self, info: _PlainClass, unaudited: list[str], unknown: dict[tuple[str, str], _PlainClass], depth: int
    ) -> list[_PlainClass]:
        """Return the C3 linearization of *info* over the bases the reader resolves, noting the others."""
        bases: list[_PlainClass] = []
        for base in info.bases:
            # a name the enclosing class body binds wins over a lookup in the module, even when it is not read
            resolved = info.local_bases[base] if base in info.local_bases else self._base(module=info.module, base=base)
            if isinstance(resolved, _PlainClass) and resolved.may_be_replaced:
                resolved = "a decorator may replace the class"
            if isinstance(resolved, _PlainClass) and depth < _BASE_DEPTH:
                bases.append(resolved)
            elif isinstance(resolved, _PlainClass):
                unaudited.append(f"`{ast.unparse(base)}` (base classes nest more than {_BASE_DEPTH} levels)")
                key = (info.module, ast.unparse(base))
                bases.append(unknown.setdefault(key, _PlainClass(info.module, {}, [])))
            elif resolved is not None:
                unaudited.append(f"`{ast.unparse(base)}` ({resolved})")
                key = (info.module, ast.unparse(base))
                bases.append(unknown.setdefault(key, _PlainClass(info.module, {}, [])))
        return _c3_merge(info, [self._mro(base, unaudited, unknown, depth + 1) for base in bases] + [bases])

    def _base(self, module: str, base: ast.expr) -> Union[_PlainClass, str, None]:
        """Return the in-tree class a base expression names, ``None`` for a memberless one, else why it is unread."""
        base, root = _base_expression(base)
        # An exported alias can request the MRO while this module is still being analyzed.
        facts = self.table(module) if module in self._in_progress else self.facts(module)
        parsed = self.parse(module)
        # the base must be a name (or attribute chain on one) of a module the reader could analyze
        if not isinstance(root, ast.Name) or facts is None or parsed is None:
            return "not a name the source settles"
        scope = self._scope(parsed=parsed)
        if scope.unsettled or len(scope.events.get(root.id, [])) > 1:
            return "not a class the source settles after rebinding"
        if isinstance(base, ast.Name):
            resolved, _ = self.resolve(facts.bindings.get(base.id))
            if isinstance(resolved, _PlainClass):
                return resolved
        event = _single(scope.events, root.id)
        if event is None:
            unbound = root.id not in scope.events
            return None if unbound and hasattr(builtins, root.id) else "not a class the source defines"
        if event.kind != "import":
            return "not a class the scanned source defines"
        origin = (
            _absolute_import(module, parsed.is_package, event.value)
            if isinstance(event.value, ast.ImportFrom)
            else root.id
        )
        resolved = self._qualified_base(base=base, binding=facts.bindings.get(root.id))
        if resolved is not None:
            return resolved
        if self.in_tree(origin):
            return "not a class the scanned source defines"
        if _is_memberless_module(origin):
            return None
        return f"imported from `{origin}`, whose source is not read"

    def _qualified_base(self, base: ast.expr, binding: _Value) -> Optional[_PlainClass]:
        """Read a qualified base from the object the import actually bound."""
        if not isinstance(base, ast.Attribute) or not isinstance(base.value, ast.Name):
            return None
        owner, _ = self.resolve(value=binding)
        # read the attribute off a class no decorator may replace, else off an in-tree module
        if isinstance(owner, _PlainClass) and not owner.may_be_replaced:
            resolved = owner.members.get(base.attr)
        elif isinstance(owner, _ModuleRef):
            resolved, _ = self.resolve(value=_ImportRef(module=owner.module, name=base.attr))
        else:
            return None
        return resolved if isinstance(resolved, _PlainClass) else None


def _star_deletions(tree: ast.Module, module: Optional[str]) -> tuple[set[str], set[str], set[str]]:
    """Separate names deleted outright from names a block may delete before a star import of *module*.

    The third set holds the names deleted through a ``sys.modules`` entry the source does not settle, which may be
    *module* or another one, or by a statement whose other writes may bind them again; the analysis keeps their earlier
    value, so they count as uncertain whatever it holds. So does a ``delattr`` call in a module that binds its own
    ``delattr``, and a deletion through ``sys.modules[__name__]`` in a module that rebinds ``__name__``.

    """
    deleted: set[str] = set()
    uncertain: set[str] = set()
    unplaced: set[str] = set()
    deferred = _deferred_annotations(tree)
    bound = _scope_events(body=tree.body)
    # a module that binds ``delattr`` may call its own function rather than the builtin, which deletes nothing
    shadowed = "delattr" in bound
    # a module that rebinds ``__name__`` reaches another entry through ``sys.modules[__name__]``
    name_settled = "__name__" not in bound and not any(
        "__name__" in _written_names(stmt=stmt, deferred=deferred, module=module)[0] for stmt in tree.body
    )
    # a module that binds a namespace builtin may call its own function, whose result is not the module namespace
    own_builtins = {"globals", "vars", "locals"} & set(bound)
    for stmt in tree.body:
        # A later write restores a name even if the analyzer cannot identify its value.
        if deleted or uncertain:
            guarded: set[str] = set()
            names, computed = _written_names(stmt, deferred=deferred, uncertain=guarded, module=module)
            # A computed write or another star import could restore any deleted name.
            if computed or (isinstance(stmt, ast.ImportFrom) and stmt.names[0].name == "*"):
                guarded.update(deleted)
            if isinstance(stmt, _CONDITIONAL_STATEMENTS):
                guarded.update(names)
            uncertain.update(deleted & guarded)
            uncertain.difference_update(set(names) - guarded)
            deleted.difference_update(guarded, names)
        # Only a direct del, delattr or assignment statement is certain. Ignore deletions local to a class or function.
        if not isinstance(stmt, (*_CONDITIONAL_STATEMENTS, ast.With, ast.AsyncWith, ast.Delete, *_VALUE_STATEMENTS)):
            continue
        # the names the statement's targets bind after its value ran, and those it may bind before or after a deletion
        rebound, may_rebind = _value_rebinds(stmt, module=module)
        for node, module_scope, conditional in _executed_nodes(stmt, deferred=deferred):
            deletion = _deleted_global(node, module_scope=module_scope, module=module, name_settled=name_settled)
            if deletion is None or deletion[0] in rebound:
                continue
            name, own = deletion
            # a ``delattr`` call that may reach the module's own function surely deletes nothing
            own = own and not (shadowed and isinstance(node, ast.Call))
            owner = node.args[0] if isinstance(node, ast.Call) else getattr(node, "value", None)
            own = own and not (isinstance(owner, ast.Call) and _dotted(owner.func) in own_builtins)
            # another write of the statement may bind the name again, so the analysis keeps whatever it held before
            restorable = may_rebind is None or name in may_rebind
            # A ``del`` of a name always runs, a ``delattr`` call unless an operator may skip it, in a ``del`` target
            # too; either way the name surely goes only when the namespace it is deleted from is this module's, and no
            # other write of the statement may bind it again.
            certain = (
                own
                and not restorable
                # a ``del``, call statement or assignment whose deletion no operator may skip
                and not conditional
                and isinstance(stmt, (ast.Delete, *_VALUE_STATEMENTS))
            )
            (deleted if certain else uncertain).add(name)
            if not own or restorable:
                unplaced.add(name)
    return deleted, uncertain, unplaced


def _value_rebinds(stmt: ast.stmt, module: Optional[str]) -> tuple[set[str], Optional[set[str]]]:
    """Return the names a value statement surely binds after its value ran, and those it may bind around a deletion.

    An assignment binds its targets, plain names or literal keys of this module's namespace, only once its value has
    run, so they undo a deletion there. Targets bind left to right, so one up to the last target that itself deletes
    from a module namespace may be bound before that deletion. A name the value binds itself, through an assignment
    expression or a ``setattr`` on this module's namespace, may be bound before or after a deletion in the same value,
    as may a target in a ``sys.modules`` entry the source does not settle; the second set is ``None`` when a target or
    a value store under a computed key may bind any name.

    Examples:
        >>> stmt = ast.parse("globals()['old'] = x = (new := 1) or delattr(ns, 'old')").body[0]
        >>> [sorted(names) for names in _value_rebinds(stmt, module=None)]
        [['old', 'x'], ['new']]
        >>> stmt = ast.parse("sys.modules[key].old = delattr(sys.modules[__name__], 'old')").body[0]
        >>> [sorted(names) for names in _value_rebinds(stmt, module="pkg")]
        [[], ['old']]
        >>> stmt = ast.parse("x = delattr(globals(), 'old') or setattr(globals(), 'old', None)").body[0]
        >>> [sorted(names) for names in _value_rebinds(stmt, module="pkg")]
        [['x'], ['old']]
        >>> stmt = ast.parse("old = [delattr(globals(), 'old')][0] = new = 1").body[0]
        >>> [sorted(names) for names in _value_rebinds(stmt, module="pkg")]
        [['new'], ['old']]

    """
    if not isinstance(stmt, (ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign)) or stmt.value is None:
        return set(), set()  # a ``del`` or another statement, or a bare annotation, which binds nothing
    targets: list[ast.expr] = []  # a bare expression statement binds no target
    if isinstance(stmt, ast.Assign):
        targets = list(stmt.targets)
    elif not isinstance(stmt, ast.Expr):
        targets = [stmt.target]
    # the targets up to the last one that deletes from a module namespace, which bind before that deletion may run
    split = max((index + 1 for index, target in enumerate(targets) if _deletes_in(target, module=module)), default=0)
    unsure: set[str] = set()
    # the later targets' plain names and literal namespace keys, keys of an unsettled ``sys.modules`` entry in *unsure*
    bound, computed = _written_names(stmt=_as_statement(targets[split:]), uncertain=unsure, module=module)
    surely = set(bound) - unsure
    early, early_computed = _written_names(stmt=_as_statement(targets[:split]), module=module)
    # names the value stores into this module's namespace, which may restore a name it also deletes
    restored = _namespace_writes(
        [
            (node, module_scope, conditional)
            for node, module_scope, conditional in _executed_nodes(stmt.value, deferred=False)
            # a deletion is no store, so it restores nothing
            if not _deletes_namespace_key(node, module_scope=module_scope, module=module)
        ],
        module=module,
    )
    if computed or early_computed or restored is None:
        return surely, None
    # names the value binds itself, assignment expressions included, which may run before or after its deletion
    unsure.update(early, restored, _scope_events(body=[ast.Expr(value=stmt.value)]))
    return surely, unsure


def _as_statement(targets: list[ast.expr]) -> ast.stmt:
    """Wrap assignment *targets* in an expression statement, so the statement walk reads the names they store."""
    return ast.Expr(value=ast.Tuple(elts=targets, ctx=ast.Load()))


def _deletes_in(node: ast.AST, module: Optional[str]) -> bool:
    """Tell whether *node*, or code it runs at once, deletes a key from this module's namespace or may.

    Examples:
        >>> [_deletes_in(ast.parse(src).body[0], module="pkg") for src in ("[delattr(globals(), 'x')][0] = 1", "a = 1")]
        [True, False]

    """
    # any deletion from a module namespace among the nodes that run with *node*, lambda and function bodies excluded
    return any(
        _deletes_namespace_key(inner, module_scope=module_scope, module=module)
        for inner, module_scope, _ in _executed_nodes(node, deferred=False)
    )


def _deleted_global(
    node: ast.AST, *, module_scope: bool, module: Optional[str] = None, name_settled: bool = True
) -> Optional[tuple[str, bool]]:
    """Return the module global a deletion removes, and whether it surely removes it from this module.

    The global is a module-level name, or a literal key of a module namespace. A literal ``sys.modules`` entry of
    another module than *module* deletes nothing here; an entry the source does not settle may name either module, as
    may ``sys.modules[__name__]`` unless *name_settled* says the module never rebinds ``__name__``.

    Examples:
        >>> sources = ["del old", "del globals()['old']", "del sys.modules[__name__].old", "del cache['old']"]
        >>> [_deleted_global(ast.parse(src).body[0].targets[0], module_scope=True) for src in sources]
        [('old', True), ('old', True), ('old', True), None]
        >>> calls = [f"delattr(sys.modules[{entry}], 'old')" for entry in ("__name__", "'pkg'", "'other'", "key")]
        >>> [_deleted_global(ast.parse(src).body[0].value, module_scope=True, module="pkg") for src in calls]
        [('old', True), ('old', True), None, ('old', False)]

    """
    # ``delattr(sys.modules[__name__], 'name')`` removes the same global as ``del name``
    if isinstance(node, ast.Call):
        namespace = len(node.args) == 2 and _is_namespace(node.args[0], module_scope=module_scope)
        if _dotted(node.func) != "delattr" or not namespace:
            return None
        owner, key = node.args
    elif not isinstance(getattr(node, "ctx", None), ast.Del):
        return None
    elif isinstance(node, ast.Name):
        return (node.id, True) if module_scope else None
    # ``del globals()['name']`` and ``del sys.modules[__name__].name`` do as well
    elif isinstance(node, (ast.Subscript, ast.Attribute)) and _is_namespace(node.value, module_scope=module_scope):
        owner = node.value
        key = node.slice if isinstance(node, ast.Subscript) else ast.Constant(value=node.attr)
    else:
        return None
    own = _module_entry(owner=owner, module=module)
    # after a rebinding of ``__name__``, its ``sys.modules`` entry, or that entry's ``__dict__``, may be another module
    entry = owner.value if isinstance(owner, ast.Attribute) and owner.attr == "__dict__" else owner
    if own and not name_settled and isinstance(entry, ast.Subscript) and _dotted(entry.slice) == "__name__":
        own = None
    # only a string literal names one global, and another module's literal entry deletes none of this module's
    if own is False or not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
        return None
    return key.value, own is True


def _is_public(name: str) -> bool:
    """Whether a star import without ``__all__`` copies *name*: any name not starting with an underscore.

    Examples:
        >>> _is_public("exported"), _is_public("_internal")
        (True, False)

    """
    return not name.startswith("_")


def _c3_merge(head: _PlainClass, sequences: list[list[_PlainClass]]) -> list[_PlainClass]:
    """Merge base linearizations as Python's C3 does; an inconsistent order falls back to depth-first.

    The result is the method resolution order of *head*, which decides whose member wins when several bases define it.

    Examples:
        >>> first, second, head = _PlainClass("A", {}, []), _PlainClass("B", {}, []), _PlainClass("Head", {}, [])
        >>> [cls.module for cls in _c3_merge(head, [[first], [second], [first, second]])]
        ['Head', 'A', 'B']
        >>> [cls.module for cls in _c3_merge(head, [[first, second], [second, first]])]  # contradictory: no C3 order
        ['Head', 'A', 'B']

    """
    result = [head]
    pending = [list(seq) for seq in sequences if seq]
    while pending:
        candidate = next(
            (seq[0] for seq in pending if not any(seq[0] in other[1:] for other in pending)),
            None,
        )
        if candidate is None:  # Python refuses such a class; keep every base once rather than drop members
            result.extend(cls for seq in pending for cls in seq if cls not in result)
            break
        result.append(candidate)
        pending = [seq[1:] if seq[0] is candidate else seq for seq in pending]
        pending = [seq for seq in pending if seq]
    return result
