"""Read a tree of modules: parse each once, follow imports and star exports, and merge members across bases."""

import ast
import builtins
import functools
from collections import defaultdict
from collections.abc import Collection
from pathlib import Path
from typing import Optional, Union

from deprecate._gaps import _FoundGap, _GapKind
from deprecate._static.analyzer import _base_expression, _ModuleAnalyzer
from deprecate._static.consts import _BASE_DEPTH, _CYCLE, _DEPRECATE_MODULES, _DICT_MUTATORS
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
    _SettingValue,
    _SourceWrapper,
    _Value,
)
from deprecate._static.scope import (
    _copied_reads,
    _direct_aliases,
    _dotted,
    _is_memberless_module,
    _module_level_nodes,
    _NameBinding,
    _PyDeprecateNames,
    _scope_events,
    _single,
)
from deprecate._static.targets import _TargetClassifier
from deprecate.audit._version import _absolute_import, _literal_all, _module_source_file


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
        #: The attribute names any module writes on an object it imports from the tree, the names of such objects it
        #: hands to other code, and the original spellings of each name an import renames.
        self._written: set[str] = set()
        self._escaped: set[str] = set()
        self._renames: dict[str, set[str]] = defaultdict(set)
        #: Per module: its module-level star imports with their origins.
        self._star_imports: dict[str, list[tuple[str, ast.ImportFrom]]] = {}
        #: Per module: what its ``__all__`` lists, shared by every caller, so never changed in place.
        self._exports: dict[str, Union[set[str], None, str]] = {}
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
        # A dependency can run at startup even when it is excluded from the rows or the walk is nonrecursive.
        queue = list(modules) if self.root_package is not None else []
        known = {module for module, _ in queue}
        for module, path in queue:
            parsed = self.parse(module, path, report=False)
            try:
                dependencies = self._index_module(parsed) if parsed is not None else set()
            except (RecursionError, MemoryError) as err:
                self._parsed[module] = None
                self._errors[module] = f"its source is nested too deeply to analyze: {err!r}"
                self._report(module)
                continue
            # Dependencies queued without a path may never be walked. Only real read errors merit a gap,
            # since a possible submodule can be an ordinary imported name.
            if path is None:
                self._report(module)
            for dependency in sorted(dependencies):
                # Importing a dotted path also runs each parent package's initializer.
                while self.in_tree(dependency) and dependency not in known:
                    known.add(dependency)
                    queue.append((dependency, None))
                    dependency = dependency.rpartition(".")[0]
        renamed = list(self._escaped)
        while renamed:
            sources = self._renames.get(renamed.pop(), set()) - self._escaped
            self._escaped |= sources
            renamed.extend(sources)

    def _index_module(self, parsed: _ParsedModule) -> set[str]:
        """Record the imported objects *parsed* may change, by their last name alone, and return what it imports."""
        dependencies: set[str] = set()
        imported: set[str] = set()
        receivers: set[int] = set()
        for node in ast.walk(parsed.tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                package = ""
                if isinstance(node, ast.ImportFrom):
                    package = f"{_absolute_import(parsed.name, parsed.is_package, node)}."
                for alias in node.names:
                    if self.in_tree(package + alias.name):
                        dependencies.add(package + alias.name)
                        # An unaliased dotted import exposes only the top-level package.
                        imported.add(alias.asname or alias.name.partition(".")[0])
                        self._renames[alias.asname or alias.name].add(alias.name.rpartition(".")[2])
            elif isinstance(node, ast.Attribute) and node.attr not in _DICT_MUTATORS and node.attr != "__dict__":
                # Reading cfg.REM leaves cfg alone. Calling KW.update or exposing cfg.__dict__ may change it.
                receivers.add(id(node.value))
        self._index_changes(parsed, imported=imported, receivers=receivers)
        return dependencies

    def _index_changes(self, parsed: _ParsedModule, *, imported: set[str], receivers: set[int]) -> None:
        """Record what *parsed* writes on the names it *imported*, or hands to other code, excluding simple copies.

        *receivers* holds the ids of the expressions *parsed* only reads an attribute of.

        """
        copied = _copied_reads(parsed.tree, self.aliases(parsed).kind)
        stars = self._module_star_imports(parsed)
        for node in ast.walk(parsed.tree):
            if not isinstance(node, (ast.Name, ast.Attribute)) or id(node) in copied:
                continue
            root, _, rest = (_dotted(node) or "").partition(".")
            if not stars and root not in imported:
                continue
            name = rest.rpartition(".")[2] or root
            # A sibling can extend an export list through a method such as cfg.__all__.append.
            if isinstance(node.ctx, ast.Load) and (id(node) not in receivers or name == "__all__"):
                self._escaped.add(name)
            elif isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
                self._written.add(name)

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
        global_names = {name for node in ast.walk(parsed.tree) if isinstance(node, ast.Global) for name in node.names}
        for name in set(aliases.names) | set(aliases.modules):
            # a function may rebind the name at runtime through a ``global`` statement
            if name in global_names:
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
            # check sibling imports only for an analyzed module of a plain directory
            if facts is not None and self.source.kind == "plain" and parsed is not None:
                # Sibling imports may expose wrappers even when the sibling is excluded from the walk.
                module_nodes = _module_level_nodes(tree=parsed.tree)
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
        exports = self._export_list(parsed)
        if isinstance(exports, str):
            return exports
        # Import can load a listed child module even when the initializer never binds its name.
        return sorted(exports) if exports is not None else [name for name in facts.bindings if _is_public(name)]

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
            # an origin that deletes the name, or may not bind it, copies nothing and keeps a factory bound before it
            if found is None and star is not None and star.bindings.get(name) is None:
                earlier = self._configured_in(table=table, name=name, seen=seen, stars=index)
                if earlier is not None:
                    return f"may be deleted or unbound in `{origin}` at its star import, so its factory is not settled"
            return found  # this star import binds the name, to a configured factory or to something else
        if name in table.configured:
            return table.configured[name]
        value = table.bindings.get(name)
        return self.configured(value.module, value.name, seen) if isinstance(value, _ImportRef) else None

    def _star_lists(self, origin: str, name: str) -> bool:
        """Tell whether a star import of *origin* copies *name* if *origin* binds it."""
        parsed = self.parse(origin)
        exports = self._export_list(parsed) if parsed is not None else None
        return _is_public(name) if exports is None else isinstance(exports, set) and name in exports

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
        # some module writes an attribute of this name, or hands a module named like this one to other code
        if scope.unsettled or name in self._written or parsed.name.rpartition(".")[2] in self._escaped:
            return unknown
        use = (node.lineno, node.col_offset) if hasattr(node, "lineno") else None
        if use is None and "__getattr__" in scope.events:
            return unknown
        stars = self._module_star_imports(parsed)
        event = _single(scope.events, name)
        if event is None:
            return unknown if name in scope.events or stars else None
        value = event.value
        if not isinstance(value, (ast.stmt, ast.expr)) or value not in scope.direct:
            return unknown
        if isinstance(value, ast.Dict) and name in self._escaped:
            return unknown
        assigned = (value.lineno, value.col_offset)
        if use is not None and assigned >= use:
            return unknown
        for origin, star in stars:
            if use is not None and not assigned < (star.lineno, star.col_offset) < use:
                continue
            # the star may copy the name or a module hook, or a sibling may have changed the list of what it copies
            hook = use is None and self._star_binds(origin, "__getattr__")
            if hook or self._star_binds(origin, name, listed=False) or "__all__" in self._escaped | self._written:
                return unknown
        return event

    def _sibling_binding(self, package: str, name: str) -> Optional[_ModuleRef]:
        """Return the submodule ``from package import name`` gives a module of that package, if nothing else may.

        A package that binds the name to another object gives either one, depending on when each import runs.

        """
        child = f"{package}.{name}"
        parsed = self.parse(module=package)
        if parsed is None:
            return _ModuleRef(module=child)  # a namespace package has only submodules
        scope = self._scope(parsed=parsed)
        for event in scope.events.get(name, ()):
            stmt = event.value
            origin = _absolute_import(package, parsed.is_package, stmt) if isinstance(stmt, ast.ImportFrom) else None
            # the package's own import of the submodule binds the same object
            loaded = isinstance(stmt, (ast.Import, ast.ImportFrom)) and any(
                (alias.name if origin is None else f"{origin}.{alias.name}") == child for alias in stmt.names
            )
            if not loaded:
                return None
        # a computed global write, a module ``__getattr__`` or a star import may supply the name too
        contested = scope.unsettled or "__getattr__" in scope.events
        stars = self._module_star_imports(package=parsed)
        if contested or any(self._star_binds(origin=origin, name=name) for origin, _ in stars):
            return None
        return _ModuleRef(module=child)

    def _star_binds(self, origin: str, name: str, seen: frozenset[str] = frozenset(), *, listed: bool = True) -> bool:
        """Tell from syntax alone whether a star import of *origin* may bind *name*.

        Unless *listed*, a public name that ``__all__`` leaves out counts too: a circular import can copy it before the
        list is bound.

        """
        parsed = self.parse(module=origin) if self.in_tree(module=origin) else None
        if parsed is None:  # a module that is not read may bind any name
            return True
        if origin in seen or not (self._star_lists(origin=origin, name=name) or (not listed and _is_public(name))):
            return False
        scope = self._scope(parsed=parsed)
        stars = self._module_star_imports(package=parsed)
        return (
            name in scope.events
            or scope.unsettled
            or any(self._star_binds(origin=hop, name=name, seen=seen | {origin}, listed=listed) for hop, _ in stars)
        )

    def _submodule(self, package: _ParsedModule, name: str) -> Optional[_ModuleRef]:
        """Return the submodule a name the package does not bind falls back to, unless the package may supply it.

        ``from package import name`` asks the package first, so module ``__getattr__``, a computed global write or a
        star import of a module the reader does not follow may answer instead of the submodule file.

        """
        scope = self._scope(parsed=package)
        # module ``__getattr__``, a computed global write or an unread star import may answer before the submodule file
        if "__getattr__" in scope.events or scope.unsettled or scope.foreign_star:
            return None
        # the package directory holds a source file for that submodule
        if _module_source_file(module=name, roots=[package.path.parent]) is None:
            return None
        return _ModuleRef(module=f"{package.name}.{name}")

    def _export_list(self, parsed: _ParsedModule) -> Union[set[str], None, str]:
        """Return what *parsed*'s ``__all__`` lists (:func:`_literal_all`), read once since it walks the whole tree."""
        if parsed.name not in self._exports:
            self._exports[parsed.name] = _literal_all(parsed.tree)
        return self._exports[parsed.name]

    def _module_star_imports(self, package: _ParsedModule) -> list[tuple[str, ast.ImportFrom]]:
        """Return the module-level star imports of *package* with their origins, pyDeprecate's own aside, read once."""
        if package.name not in self._star_imports:
            module_level = _module_level_nodes(tree=package.tree)
            stars: list[tuple[str, ast.ImportFrom]] = []
            for node in ast.walk(package.tree):
                # a star import that runs at module level
                if isinstance(node, ast.ImportFrom) and id(node) in module_level and node.names[0].name == "*":
                    origin = _absolute_import(module=package.name, is_package=package.is_package, node=node)
                    if origin not in _DEPRECATE_MODULES:
                        stars.append((origin, node))
            self._star_imports[package.name] = sorted(stars, key=lambda pair: (pair[1].lineno, pair[1].col_offset))
        return self._star_imports[package.name]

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
        if scope.written or len(scope.events.get(root.id, [])) > 1:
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
