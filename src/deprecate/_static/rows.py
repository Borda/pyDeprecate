"""Turn what the reader found into the rows a static run hands to the checks.

The rows are named and ordered as the import scan names and orders them.

"""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Optional

from deprecate._gaps import _INNER_DEPRECATION, _FoundGap, _GapKind
from deprecate._static.consts import _CYCLE
from deprecate._static.discovery import _plain_modules, _StaticSource, _walk_namespace, _walk_package
from deprecate._static.model import _ModuleFacts, _PlainClass, _SourceWrapper, _StaticWrapperInfo
from deprecate._static.reader import _TreeReader
from deprecate.audit import DeprecationWrapperInfo
from deprecate.audit._scan import _is_excluded
from deprecate.proxy.resolve import _is_replacement_target


def _row(
    module: str, function: str, wrapper: _SourceWrapper, reader: Optional[_TreeReader] = None
) -> _StaticWrapperInfo:
    """Build the synthetic wrapper info the checks read, named as the import scan names it.

    A module's own wrapper has an empty *function* and is named by the module; any other row is named by the last part
    of its dotted *function* (``Cls.old`` is ``old``).

    Examples:
        >>> from deprecate._types import DeprecationConfig
        >>> wrapper = _SourceWrapper("pkg.mod", False, "callable", DeprecationConfig(deprecated_in="1.0"))
        >>> row = _row("pkg.mod", "Cls.old", wrapper)
        >>> row.module, row.function, row.deprecated_info.name
        ('pkg.mod', 'Cls.old', 'old')
        >>> _row("pkg.mod", "", wrapper).deprecated_info.name
        'pkg.mod'

    """
    # Report hidden schedules only for public rows that survived selection and member filtering.
    if reader is not None:
        wrapped, _ = reader.resolve(value=wrapper.wrapped)
        reason = None
        if wrapper.stacked or isinstance(wrapped, _SourceWrapper):
            reason = _INNER_DEPRECATION
        # a class a decorator may replace matters only while the proxy may still serve some of its members
        elif isinstance(wrapped, _PlainClass) and wrapped.may_be_replaced and _serves_source(wrapper=wrapper):
            reason = f"a decorator may replace class `{wrapped.own_name}`; its members are not audited"
        elif wrapped is None and wrapper.unresolved_input:
            reason = f"factory input `{wrapper.unresolved_input}` is not resolved"
        if reason:
            reader.gaps.append(
                _FoundGap(
                    kind=_GapKind.STATIC_UNRESOLVED, detail=f"{module}.{function}: {reason}", subject=(module, function)
                )
            )
    config = replace(wrapper.config, name=function.rsplit(".", 1)[-1] if function else module)
    return _StaticWrapperInfo(
        module=module,
        function=function,
        deprecated_info=config,
        api_type=wrapper.api_type,
        _policy_api_types=wrapper.policy_api_types,
        unresolved=dict(wrapper.unresolved),
        source_file=wrapper.source_file,
        source_line=wrapper.source_line,
    )


def _module_rows(
    reader: _TreeReader,
    module: str,
    facts: _ModuleFacts,
    *,
    include_members: bool,
    attribute: bool,
    seen: set[int],
    deferred: dict[_SourceWrapper, tuple[str, str]],
    exclude: Sequence[str],
) -> list[DeprecationWrapperInfo]:
    """Return one module's rows in import-scan order: the module itself, then its public bindings by name."""
    rows: list[DeprecationWrapperInfo] = []
    if facts.module_wrapper is not None:
        rows.append(_row(module=module, function="", wrapper=facts.module_wrapper, reader=reader))
    resolved = {
        name: reader.resolve(facts.bindings[name]) for name in sorted(facts.bindings) if not name.startswith("_")
    }
    owners = _class_names(bindings={name: value for name, (value, _) in resolved.items()})
    # only a class this module defines has a scan of its own here; an alias of a foreign one must not hide its members
    defined = {value: name for value, name in owners.items() if value.module == module}
    # a wrapper kept under a second public name is reported under the binding named like itself, as the import scan does
    canonical = {
        id(value)
        for name, (value, _) in resolved.items()
        if isinstance(value, _SourceWrapper) and value.proxy is False and name == value.own_name
    }
    for name, (value, cycle) in resolved.items():
        if cycle:
            reader.gaps.append(
                _FoundGap(_GapKind.STATIC_UNRESOLVED, f"{module}.{name}: {_CYCLE}", subject=(module, name))
            )
        elif isinstance(value, _SourceWrapper):
            # a wrapper bound under several public names keeps only the binding named like itself
            if id(value) in canonical and name != value.own_name:
                continue
            # defer a re-exported in-tree function wrapper; its defining module has first claim on the row
            if attribute and value.proxy is False and value.module != module and reader.in_tree(module=value.module):
                deferred.setdefault(value, (module, name))
                continue
            # the row of this public binding, unless another binding or module owns the wrapper
            wrapper_rows = _wrapper_rows(module, name, value, reader, attribute=attribute, seen=seen)
            rows.extend(wrapper_rows)
            if include_members and wrapper_rows:
                rows.extend(_proxy_members(reader=reader, module=module, name=name, wrapper=value, exclude=exclude))
        # audit the members of a class this module defines itself; classes imported from elsewhere are audited there
        elif isinstance(value, _PlainClass) and include_members and value.module == module:
            # a class a decorator may replace is reported once, under its owning name
            if value.may_be_replaced and owners[value] != name:
                continue
            rows.extend(
                _member_rows(
                    reader=reader,
                    module=module,
                    name=name,
                    value=value,
                    exclude=exclude,
                    # nested classes are scanned only under the class's owning name
                    module_classes=defined if owners[value] == name else None,
                )
            )
    return rows


def _proxy_members(
    reader: _TreeReader, module: str, name: str, wrapper: _SourceWrapper, exclude: Sequence[str]
) -> list[DeprecationWrapperInfo]:
    """Scan retained classes under the public proxy binding, including re-exports."""
    if not wrapper.proxy:
        return []
    wrapped, _ = reader.resolve(value=wrapper.wrapped)
    # only a retained class that no decorator may replace and no pattern excludes has members to scan
    if not isinstance(wrapped, _PlainClass) or wrapped.may_be_replaced or _is_excluded(wrapped.module, exclude):
        return []
    only, reason = _served_source(wrapper=wrapper)
    if reason:
        reader.gaps.append(
            _FoundGap(kind=_GapKind.STATIC_UNRESOLVED, detail=f"{module}.{name}: {reason}", subject=(module, name))
        )
    if only is not None and not only:
        return []
    # scan every source member, or only those a warn-only fallback still exposes
    return _member_rows(
        reader=reader, module=module, name=name, value=wrapped, exclude=exclude, module_classes={}, only=only
    )


def _served_source(wrapper: _SourceWrapper) -> tuple[Optional[set[str]], Optional[str]]:
    """Return the source members a class proxy may serve (``None`` for all of them) and why that is not settled.

    An always-true ``skip_if``, or a settled target that names no replacement, serves every source member. A settled
    replacement serves only the warn-only fallback attributes its type lacks, so with none listed it serves no member.

    Examples:
        >>> from deprecate._types import DeprecationConfig
        >>> wrapper = _SourceWrapper("pkg", True, "class", DeprecationConfig(target=int))
        >>> _served_source(wrapper)
        (set(), None)
        >>> _served_source(replace(wrapper, skip_if=True))
        (None, None)

    """
    unresolved = "target" in wrapper.unresolved
    # an always-true skip_if or a settled non-replacement target leaves every source member reachable
    if wrapper.skip_if is True or (
        # the target is settled and names no replacement object
        not unresolved and not _is_replacement_target(target=wrapper.config.target)
    ):
        return None, None
    only: set[str] = set()
    reason = None
    if unresolved:
        reason = "an unresolved target may expose source members"
    # fallback attributes unknown, or listed without a target type to check them against
    elif wrapper.fallback_attrs is None or (
        # some fallback attributes are listed, but no target type to check them against
        wrapper.fallback_attrs and wrapper.target_type is None
    ):
        reason = "cannot determine which warn-only attributes fall back to the source"
    elif wrapper.target_type is not None:
        # Literal replacements have no instance attributes. Check their type, never the placeholder object.
        only = {
            # keep fallback attributes that no class in the target type's MRO defines
            key
            for key in wrapper.fallback_attrs
            if not any(key in vars(base) for base in wrapper.target_type.__mro__)
        }
    if wrapper.skip_if is None:
        reason = "a dynamic skip_if may expose additional source members"
    return only, reason


def _serves_source(wrapper: _SourceWrapper) -> bool:
    """Tell whether a class proxy may serve any source member: all of them, some fallbacks, or an unsettled share."""
    only, reason = _served_source(wrapper=wrapper)
    return only is None or bool(only) or reason is not None


def _class_names(bindings: Mapping[str, object]) -> dict[_PlainClass, str]:
    """Prefer the class's own public name, falling back to the first public alias in scan order."""
    owners: dict[_PlainClass, str] = {}
    for name in sorted(bindings):
        value = bindings[name]
        # take the first public alias of a class, letting the class's own name replace it
        if (
            isinstance(value, _PlainClass)
            and not name.startswith("_")
            and (value not in owners or name == value.own_name)  # first alias seen, or the class's own name
        ):
            owners[value] = name
    return owners


def _member_rows(
    reader: _TreeReader,
    module: str,
    name: str,
    value: _PlainClass,
    exclude: Sequence[str],
    module_classes: Optional[dict[_PlainClass, str]],
    *,
    only: Optional[set[str]] = None,
) -> list[DeprecationWrapperInfo]:
    """Collect inherited and declared members, retaining diagnostics for unread bases."""
    if value.may_be_replaced:
        # report the gap only when the class has bases, deprecated members or nested classes to audit
        if value.bases or any(value.members.values()):
            reader.gaps.append(
                _FoundGap(
                    kind=_GapKind.STATIC_UNRESOLVED,
                    detail=f"{module}.{name}: a decorator may replace the class; its members are not audited",
                    subject=(module, name),
                )
            )
        return []
    unaudited: list[str] = []
    members = reader.class_members(info=value, unaudited=unaudited)
    if only is not None:
        members = {key: member for key, member in members.items() if key in only}
    for base in dict.fromkeys(unaudited):
        reader.gaps.append(
            _FoundGap(
                kind=_GapKind.STATIC_UNRESOLVED,
                detail=f"{module}.{name}: members inherited from {base} are not audited",
            )
        )
    # A nested class also exposed at module level already has a direct scan there.
    owners = _class_names(bindings=members) if module_classes is not None else {}
    rows: list[DeprecationWrapperInfo] = []
    for attr in sorted(members):
        member = members[attr]
        qualified = f"{name}.{attr}"
        if isinstance(member, _SourceWrapper):
            rows.append(_row(module=module, function=qualified, wrapper=member, reader=reader))
        # recurse once into a nested class under its own name, unless excluded or bound at module level
        elif (
            module_classes is not None
            and member not in module_classes
            and owners.get(member) == attr
            and not _is_excluded(modname=member.module, exclude=exclude)
        ):
            rows.extend(
                _member_rows(
                    reader=reader, module=module, name=qualified, value=member, exclude=exclude, module_classes=None
                )
            )
    return rows


def _wrapper_rows(
    module: str, name: str, value: _SourceWrapper, reader: _TreeReader, *, attribute: bool, seen: set[int]
) -> list[DeprecationWrapperInfo]:
    """Return the row of one public binding of a wrapper, or none when another binding or module owns it."""
    # the wrapper is defined in another module of the same top-level package: a re-export, not this module's own
    foreign = value.module != module and value.module.split(".")[0] == module.split(".")[0]
    # first sight of a wrapper over an object imported from a sibling module that is not shown to be a class or function
    if attribute and foreign and value.proxy is None and id(value) not in seen:
        seen.add(id(value))
        reader.gaps.append(
            _FoundGap(
                _GapKind.STATIC_UNRESOLVED,
                f"{module}.{name}: wraps an object imported from `{value.module}` that the source does not show"
                " to be a class or a function, so its row cannot be attributed",
                subject=(module, name),
            )
        )
        return []
    # skip a function wrapper re-exported from a sibling module (that module owns its row) and one already reported
    if (attribute and value.proxy is False and foreign) or id(value) in seen:
        return []
    seen.add(id(value))
    return [_row(module=module, function=name, wrapper=value, reader=reader)]


def _deferred_rows(
    reader: _TreeReader, deferred: Mapping[_SourceWrapper, tuple[str, str]], seen: set[int], walked: set[str]
) -> list[DeprecationWrapperInfo]:
    """Report a deferred wrapper under its re-export name when its walked defining module did not report it."""
    rows: list[DeprecationWrapperInfo] = []
    for wrapper, (module, name) in deferred.items():
        if id(wrapper) not in seen and wrapper.module in walked:
            seen.add(id(wrapper))
            rows.append(_row(module=module, function=name, wrapper=wrapper, reader=reader))
    return rows


def _captured_gaps(reader: _TreeReader, modules: Sequence[str], reported: set[int], *, attribute: bool) -> None:
    """Report wrappers a public name may hold from a circular import when no other row covers them, once each."""
    captured: dict[_SourceWrapper, tuple[str, str]] = {}
    for module in modules:
        facts = reader.facts(module)
        for name in sorted(facts.bindings) if facts is not None else ():
            if not name.startswith("_"):
                for wrapper in reader.captured_wrappers(module=module, name=name):
                    captured.setdefault(wrapper, (module, name))
    for wrapper, (module, name) in captured.items():
        # the import scan also leaves out a re-exported function wrapper whose defining module it does not scan
        unscanned = attribute and wrapper.proxy is False and wrapper.module not in modules
        if id(wrapper) in reported or unscanned:
            continue
        reader.gaps.append(
            _FoundGap(
                kind=_GapKind.STATIC_UNRESOLVED,
                detail=f"{module}.{name}: may hold a deprecation wrapper from `{wrapper.module}` that its package"
                " rebinds or deletes later; it is not audited",
                subject=(module, name),
            )
        )


def _read_static(
    source: _StaticSource, *, recursive: bool, include_members: bool, exclude: Sequence[str]
) -> tuple[list[DeprecationWrapperInfo], list[_FoundGap]]:
    """Return wrappers and ordered gaps for everything a located source alone does not settle, without printing."""
    reader = _TreeReader(source)
    if source.portions:
        modules = list(_walk_namespace(source.portions, source.name, reader.gaps, recursive=recursive, exclude=exclude))
    elif source.kind == "package":
        modules = list(_walk_package(source.location, source.name, reader.gaps, recursive=recursive, exclude=exclude))
    elif source.kind == "plain":
        modules = list(_plain_modules(source.location, exclude, reader.gaps))
    else:
        modules = [(source.name, source.location)]
    # the import scan turns re-export attribution off only for a package scanned without its submodules
    attribute = not (source.kind == "package" and not recursive)
    rows: list[DeprecationWrapperInfo] = []
    seen: set[int] = set()
    deferred: dict[_SourceWrapper, tuple[str, str]] = {}
    for module, path in modules:
        if path is None:
            reader.missing(module)
            continue
        facts = reader.facts(module, path)
        if facts is None:
            continue
        for detail in facts.gaps:
            reader.gaps.append(_FoundGap(_GapKind.STATIC_UNRESOLVED, detail))
        if source.kind == "plain":
            seen = set()  # each top-level module of a plain directory is scanned on its own
        rows.extend(
            _module_rows(
                reader=reader,
                module=module,
                facts=facts,
                include_members=include_members,
                attribute=attribute,
                seen=seen,
                deferred=deferred,
                exclude=exclude,
            )
        )
    walked = {module for module, _ in modules}
    rows.extend(_deferred_rows(reader=reader, deferred=deferred, seen=seen, walked=walked))
    _captured_gaps(
        reader=reader,
        modules=[module for module, path in modules if path is not None],
        reported=seen,
        attribute=attribute,
    )
    for detail in reader.unwalked_gaps(walked=walked):
        reader.gaps.append(_FoundGap(_GapKind.STATIC_UNRESOLVED, detail))
    return [row for row in rows if not _is_excluded(row.module, exclude)], reader.gaps
