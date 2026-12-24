"""Turn what the reader found into the rows a static run hands to the checks.

The rows are named and ordered as the import scan names and orders them.

"""

import ast
import inspect
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from typing import Optional, Union

from deprecate._gaps import _STACKED_RENAME, _FoundGap, _GapKind
from deprecate._static.consts import _CYCLE
from deprecate._static.discovery import _plain_modules, _StaticSource, _walk_namespace, _walk_package
from deprecate._static.model import _inner_layers, _ModuleFacts, _PlainClass, _SourceWrapper, _StaticWrapperInfo
from deprecate._static.reader import _TreeReader
from deprecate._types import DeprecationConfig
from deprecate.audit import DeprecationWrapperInfo
from deprecate.audit._scan import _is_excluded
from deprecate.audit._wrappers import _classify_member_api_type
from deprecate.proxy import _DeprecatedProxy
from deprecate.proxy.core import _PROTOCOL_FORWARDS
from deprecate.proxy.resolve import _is_replacement_target, _served_source_names

#: Marks a name the proxy class does not define, as :func:`inspect.getattr_static` reports it.
_MISSING = object()

#: Why a warn-only protocol dunder is not listed: the proxy type built at runtime may carry its own forward for it.
_PROTOCOL_FALLBACK = "a warn-only protocol dunder may be answered by the proxy type instead of the source"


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
    inner: tuple[DeprecationConfig, ...] = ()
    # Report hidden schedules only for public rows that survived selection and member filtering.
    if reader is not None:
        wrapped, _ = reader.resolve(value=wrapper.wrapped)
        inner, reason = _inner_layers(wrapper=wrapper, resolve=reader.resolve)
        if reason is None and wrapped is None and wrapper.unresolved_input:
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
        _inner_schedules=inner,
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
    # a class proxy the module exports has its row under that binding, not a second one as a nested class
    exported = {id(value) for value, _ in resolved.values() if isinstance(value, _SourceWrapper) and value.proxy}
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
                rows.extend(
                    _proxy_members(
                        reader=reader,
                        module=module,
                        name=name,
                        wrapper=value,
                        exclude=exclude,
                        module_classes=defined,
                        exported=exported,
                    )
                )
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
                    exported=exported,
                    seen=seen,
                    claim_fields=owners[value] == name,
                )
            )
    return rows


def _proxy_source(
    reader: _TreeReader, wrapper: _SourceWrapper
) -> tuple[Optional[_PlainClass], Optional[set[str]], Optional[str]]:
    """Find the original class and the source names reachable through every proxy layer."""
    seen: set[_SourceWrapper] = set()
    only: Optional[set[str]] = None
    reason = None
    replaced = False
    renames = False
    while wrapper not in seen:
        seen.add(wrapper)
        wrapped, cycle = reader.resolve(value=wrapper.wrapped)
        if cycle:
            return None, None, _CYCLE
        target, _ = reader.resolve(value=wrapper.target_binding)
        served, unsettled = _served_source(wrapper=wrapper, same_class=target is wrapped)
        # An unrestricted layer preserves earlier restrictions, including an empty intersection.
        if served is not None:
            only = served if only is None else only & served
        elif wrapper.skip_if is not True:
            renames = renames or _may_rename(wrapper)
        reason = reason or unsettled
        # A layer that replaces the class for good hides every member, whatever another layer's condition returns.
        replaced = replaced or (served is not None and not served and unsettled is None)
        if isinstance(wrapped, _PlainClass):
            # a rename in a stack that also replaces the source can send any name anywhere, so it is not followed: no
            # member counts as served, and the reason names the stack, as the import scan does
            if only is not None and renames and not replaced:
                return wrapped, set(), reason or _STACKED_RENAME
            return wrapped, only, None if replaced else reason
        if not isinstance(wrapped, _SourceWrapper) or not wrapped.proxy:
            return None, None, None
        wrapper = wrapped
    return None, None, _CYCLE


def _proxy_members(
    reader: _TreeReader,
    module: str,
    name: str,
    wrapper: _SourceWrapper,
    exclude: Sequence[str],
    module_classes: dict[_PlainClass, str],
    exported: Collection[int] = (),
) -> list[DeprecationWrapperInfo]:
    """Scan retained classes under the public proxy binding, including re-exports.

    *module_classes* holds the classes the module scan already reads under their own binding, so a nested class of the
    source that is also bound at module level is reported once, under that binding, as the import scan reports it.

    """
    # a function wrapper has no source members; one of unknown kind may still wrap a class
    if wrapper.proxy is False:
        return []
    wrapped, only, reason = _proxy_source(reader=reader, wrapper=wrapper)
    if wrapped is None:
        if reason:
            reader.gaps.append(
                _FoundGap(_GapKind.STATIC_UNRESOLVED, f"{module}.{name}: {reason}", subject=(module, name))
            )
        return []
    # only a retained class that no pattern excludes has members to scan; an excluded source module is left out of the
    # audit on purpose, so it stays silent here too, as the import scan skips it
    if _is_excluded(wrapped.module, exclude):
        return []
    if wrapped.may_be_replaced:
        # a decorator may have swapped the class, so its members cannot be audited; that matters only while the proxy
        # may still serve some of them, and only here, where member scanning is on
        if only is None or only or reason is not None:
            reader.gaps.append(
                _FoundGap(
                    kind=_GapKind.STATIC_UNRESOLVED,
                    detail=f"{module}.{name}: a decorator may replace class `{wrapped.own_name}`;"
                    " its members are not audited",
                    subject=(module, name),
                )
            )
        return []
    # a wrapper of unknown kind reports no member rows, as before
    if not wrapper.proxy:
        return []
    # an unsettled served share matters only when it may hide a member no row lists, or an unread base
    if reason and _has_auditable_members(reader=reader, value=wrapped, listed=only or ()):
        reader.gaps.append(
            _FoundGap(kind=_GapKind.STATIC_UNRESOLVED, detail=f"{module}.{name}: {reason}", subject=(module, name))
        )
    if only is not None and not only:
        return []
    # scan every source member, or only those a warn-only fallback still exposes
    return _member_rows(
        reader=reader,
        module=module,
        name=name,
        value=wrapped,
        exclude=exclude,
        module_classes=module_classes,
        only=only,
        exported=exported,
    )


def _has_auditable_members(reader: _TreeReader, value: _PlainClass, *, listed: Collection[str] = ()) -> bool:
    """Tell whether a class has deprecated members or nested classes beyond *listed*, or bases left unread.

    A proxy whose served share is unsettled is a gap only when there is something to audit behind it that no row
    lists: the members in *listed* are reported whichever way the share settles.

    """
    unaudited: list[str] = []
    members = reader.class_members(info=value, unaudited=unaudited)
    return bool(value.field_layers or unaudited) or any(key not in listed for key in members)


def _may_rename(wrapper: _SourceWrapper) -> bool:
    """Tell whether a proxy may rename an attribute: it maps a key that is not warn-only, or its mapping is unsettled.

    Examples:
        >>> from deprecate._types import DeprecationConfig
        >>> wrapper = _SourceWrapper("pkg", True, "class", DeprecationConfig(attrs_mapping={"old": None}))
        >>> _may_rename(replace(wrapper, fallback_attrs={"old"})), _may_rename(replace(wrapper, fallback_attrs=set()))
        (False, True)

    """
    fallback = wrapper.fallback_attrs
    return fallback is None or any(key not in fallback for key in wrapper.config.attrs_mapping or {})


def _nested_proxy_hides(
    reader: _TreeReader,
    module: str,
    wrapper: _SourceWrapper,
    module_classes: Mapping[_PlainClass, str],
    exclude: Sequence[str],
    nested: Collection[_PlainClass] = (),
) -> bool:
    """Tell whether a class proxy bound in a class body may serve source members that no row lists.

    The import scan lists them one level down; static mode names the proxy by a gap instead. *nested* holds the classes
    nested in the scanned class or its bases, so a proxy inherited from a base in another module still counts. A source
    class from another module that is not nested there, one a module-level binding already scans, one excluded on
    purpose, or one the proxy replaces for good hides nothing here.

    """
    if not wrapper.proxy:
        return False
    wrapped, only, reason = _proxy_source(reader=reader, wrapper=wrapper)
    # only a class of this module, or one nested in the scanned class or its bases, that no module-level binding scans
    # and no pattern excludes is left unread
    if (
        not isinstance(wrapped, _PlainClass)
        or (wrapped.module != module and wrapped not in nested)  # another module's class not nested in the class
        or wrapped in module_classes
        or _is_excluded(modname=wrapped.module, exclude=exclude)
    ):
        return False
    # a layer that replaces the class for good serves none of its members
    if only is not None and not only and reason is None:
        return False
    return wrapped.may_be_replaced or _has_auditable_members(reader=reader, value=wrapped)


def _served_source(wrapper: _SourceWrapper, *, same_class: bool = False) -> tuple[Optional[set[str]], Optional[str]]:
    """Return the source members a class proxy may serve (``None`` for all of them) and why that is not settled.

    The rule is the import scan's own (:func:`~deprecate.proxy.resolve._served_source_names`), fed from what the source
    shows. A replacement named by a variable is not read statically, so its attributes are never checked: a warn-only
    key beside such a target stays unsettled, a known limit that leaves a gap rather than a wrong row.

    Examples:
        >>> from deprecate._types import DeprecationConfig
        >>> wrapper = _SourceWrapper("pkg", True, "class", DeprecationConfig(target=int))
        >>> _served_source(wrapper)
        (set(), None)
        >>> _served_source(replace(wrapper, skip_if=True))
        (None, None)

    """
    # An alias pointing back to the source keeps all of its methods reachable.
    replaces: Optional[bool] = not same_class and _is_replacement_target(target=wrapper.config.target)
    if not same_class and "target" in wrapper.unresolved:
        replaces = None
    target_type = wrapper.target_type
    fallback = wrapper.fallback_attrs
    # the proxy answers its own attributes, such as ``wrapped``, before it falls back to the source
    if fallback is not None:
        fallback = {key for key in fallback if inspect.getattr_static(_DeprecatedProxy, key, _MISSING) is _MISSING}
    return _served_source_names(
        replaces=replaces,
        skip_if=wrapper.skip_if,
        fallback_keys=fallback,
        # Literal replacements have no instance attributes. Check their type, never the placeholder object.
        lacks_key=None
        if target_type is None
        # a key the replacement lacks is one that no class in the target type's MRO defines
        else (lambda key: not any(key in vars(base) for base in target_type.__mro__)),
    )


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


def _field_parameters(lineage: Sequence[_PlainClass]) -> tuple[set[str], set[str]]:
    """Find keyword and positional-only destinations on the nearest explicit initializer."""
    for cls in lineage:
        if cls.definition is None:
            continue
        for stmt in reversed(cls.definition.body):
            if not isinstance(stmt, ast.FunctionDef) or stmt.name != "__init__":
                continue
            args = stmt.args
            positional = [arg.arg for arg in args.posonlyargs]
            keywords = [arg.arg for arg in args.args]
            # Only static initializers lack an implicit receiver.
            if not any(isinstance(d, ast.Name) and d.id == "staticmethod" for d in stmt.decorator_list):
                del (positional or keywords)[:1]
            return set(keywords).union(arg.arg for arg in args.kwonlyargs), set(positional)
        if cls.is_dataclass or "__init__" in cls.members:
            break
    return set(), set()


def _field_property_issue(old: str, layer: _SourceWrapper, lineage: Sequence[_PlainClass]) -> Optional[str]:
    """Require a deprecated getter and a matching schedule on every deprecated accessor."""
    owner = next((cls for cls in lineage if old in cls.members), None)
    if owner is None:
        return f"existing attribute `{old}`" if hasattr(type, old) else None
    slots = owner.properties.get(old, {})
    if not slots.get("fget") or slots["fget"] is not owner.members[old]:
        return f"`{old}` is not a deprecated property"
    for accessor in slots.values():
        if accessor is None:
            continue
        for key in ("deprecated_in", "remove_in"):
            if key in accessor.unresolved or key in layer.unresolved:
                continue
            if getattr(accessor.config, key) != getattr(layer.config, key):
                return f"property `{old}` has a different {key}"
    return None


def _field_issue(lineage: Sequence[_PlainClass], aliases: set[str], destinations: set[str]) -> Optional[str]:
    """Validate local layers and add their names to the inherited aliases and destinations."""
    cls = lineage[0]
    keywords, positional = _field_parameters(lineage)
    # An undecorated subclass inherits the dataclass field table without adding its own annotations.
    is_dataclass = any(base.is_dataclass for base in lineage)
    fields = {name for base in lineage if base.is_dataclass or not is_dataclass for name in base.field_names}
    for layer in cls.field_layers:
        if "args_mapping" in layer.unresolved:
            return layer.unresolved["args_mapping"]
        for old, new in (layer.config.args_mapping or {}).items():
            if not old or not new:
                return f"unresolved or empty field name in mapping for `{old}`"
            if old in fields or old in aliases:
                return f"conflicting field or alias `{old}`"
            if new in positional or new not in fields | keywords:
                return f"`{new}` is not a field or keyword parameter"
            if issue := _field_property_issue(old=old, layer=layer, lineage=lineage):
                return issue
            aliases.add(old)
            destinations.add(new)
    return None


def _field_layout_issue(cls: _PlainClass, inherited: set[str]) -> Optional[str]:
    """Identify class attributes the ordinary member scan cannot rule out.

    A base the scan could not read is reported before this point, and one from the standard library holds no deprecated
    property, so an old name found there is already rejected when the class is decorated.

    """
    # Slots on the declaring class cannot hold an alias, but a subclass may shadow one it inherits.
    if inherited and "__slots__" in cls.members:
        return f"slots of `{cls.own_name}` may define a field alias"
    if cls.definition and cls.definition.keywords:
        return f"class `{cls.own_name}` may be replaced"
    if inherited & cls.field_names:
        return f"`{cls.own_name}` redeclares an inherited alias"
    return None


def _field_conflict(lineage: Sequence[_PlainClass]) -> Optional[str]:
    """Reject uncertain declarations and descriptor changes before claiming a private base."""
    aliases: set[str] = set()
    destinations: set[str] = set()
    for index in reversed(range(len(lineage))):
        cls = lineage[index]
        if issue := _field_layout_issue(cls=cls, inherited=aliases):
            return issue
        if cls.field_layers:
            issue = _field_issue(lineage=lineage[index:], aliases=aliases, destinations=destinations)
            if issue:
                return issue
    # A write on a base can occupy a name before the subclass's decorator runs.
    if any(None in cls.changed_attrs or aliases.intersection(cls.changed_attrs) for cls in lineage):
        return "a field alias may have been overwritten or deleted"
    if any(aliases & cls.conditional_members for cls in lineage):
        return "conditional binding of a field alias"
    if aliases & destinations:
        return "a field destination is itself an alias"
    return None


def _layer_rows(
    module: str, name: str, layer: _SourceWrapper, generated: set[str], only: Optional[set[str]]
) -> list[DeprecationWrapperInfo]:
    """Keep the declaring class name and distinguish shared hooks by their layer's old names."""
    aliases = tuple(sorted(layer.config.args_mapping or {}))
    # A handwritten property keeps its own ordinary row and source location.
    return [
        _StaticWrapperInfo(
            module=module,
            function=f"{name}.{attr}",
            deprecated_info=layer.config,
            api_type=_classify_member_api_type(member_name=attr, descriptor_kind=None, has_mapping=attr == "__init__"),
            source_file=layer.source_file,
            source_line=layer.source_line,
            unresolved=layer.unresolved,
            _field_aliases=() if attr in generated else aliases,
        )
        for attr in ("__init__", "__setstate__", *sorted(generated))
        if only is None or attr in only
    ]


def _field_rows(
    reader: _TreeReader,
    module: str,
    name: str,
    lineage: Sequence[_PlainClass],
    members: dict[str, Union[_SourceWrapper, _PlainClass]],
    module_classes: Optional[dict[_PlainClass, str]],
    seen: Optional[set[int]],
    only: Optional[set[str]],
    *,
    claim_fields: bool,
) -> list[DeprecationWrapperInfo]:
    """Claim local declarations once, leaving ordinary replacements and unrelated methods for the member scan."""
    rows: list[DeprecationWrapperInfo] = []
    declarations = [(index, cls) for index, cls in enumerate(lineage) if cls.field_layers]
    if not declarations:
        return rows
    issue = _field_conflict(lineage)
    if issue:
        reader.gaps.append(_FoundGap(_GapKind.STATIC_UNRESOLVED, f"{module}.{name}: {issue}", subject=(module, name)))
    for index, owner in declarations:
        # A base without a public binding can be claimed by its first public subclass.
        local = module_classes is not None and owner.module == module
        # A nested scan can inherit a private declaration even without a module class table.
        eligible = (
            seen is not None
            and owner not in (module_classes or {})  # public bases have their own scan
            and (local or owner.own_name.startswith("_"))  # foreign private bases need a gap
        )
        claim = not issue and claim_fields and (index == 0 or eligible)
        aliases = {old for layer in owner.field_layers for old in layer.config.args_mapping or {}}
        hidden = {old for old in aliases if any(old in cls.members for cls in lineage[:index])}
        if claim and index and (hidden or owner.module != module):
            reason = "shadowed field aliases" if hidden else "private field declarations in another module"
            detail = f"{module}.{name}: {reason} on {owner.own_name}"
            reader.gaps.append(_FoundGap(_GapKind.STATIC_UNRESOLVED, detail, subject=(module, name)))
            claim = False
        # All layers of one class are claimed together. A shadowed private base remains available to siblings.
        if not claim or (seen is not None and id(owner) in seen):
            for old in aliases - hidden:
                members.pop(old, None)
            continue
        if seen is not None:
            seen.add(id(owner))
        for layer in owner.field_layers:
            generated = set(layer.config.args_mapping or {}) - members.keys()
            rows.extend(_layer_rows(module, name, layer, generated, only))
    return rows


def _member_rows(
    reader: _TreeReader,
    module: str,
    name: str,
    value: _PlainClass,
    exclude: Sequence[str],
    module_classes: Optional[dict[_PlainClass, str]],
    exported: Collection[int] = (),
    *,
    only: Optional[set[str]] = None,
    seen: Optional[set[int]] = None,
    claim_fields: bool = True,
) -> list[DeprecationWrapperInfo]:
    """Collect inherited and declared members, retaining diagnostics for unread bases."""
    if value.may_be_replaced:
        # the decorator may return another class with members of its own, so even an empty class body is a gap
        reader.gaps.append(
            _FoundGap(
                kind=_GapKind.STATIC_UNRESOLVED,
                detail=f"{module}.{name}: a decorator may replace the class; its members are not audited",
                subject=(module, name),
            )
        )
        return []
    unaudited: list[str] = []
    lineage: list[_PlainClass] = []
    members = reader.class_members(info=value, unaudited=unaudited, lineage=lineage)
    # the classes nested in this class or its bases, read before *only* narrows the members
    nested = [member for member in members.values() if isinstance(member, _PlainClass)]
    if only is not None:
        # the proxy type built at runtime may answer a warn-only protocol dunder itself, which the source does not show
        forwarded = only & members.keys() & _PROTOCOL_FORWARDS.keys()
        if forwarded:
            reader.gaps.append(
                _FoundGap(
                    kind=_GapKind.STATIC_UNRESOLVED,
                    detail=f"{module}.{name}: {_PROTOCOL_FALLBACK}",
                    subject=(module, name),
                )
            )
        members = {key: member for key, member in members.items() if key in only and key not in forwarded}
    for base in dict.fromkeys(unaudited):
        reader.gaps.append(
            _FoundGap(
                kind=_GapKind.STATIC_UNRESOLVED,
                detail=f"{module}.{name}: members inherited from {base} are not audited",
            )
        )
    # A nested class also exposed at module level already has a direct scan there.
    owners = _class_names(bindings=members) if module_classes is not None else {}
    # Field schedules precede ordinary members. A second binding still lists unrelated methods.
    rows = _field_rows(
        reader=reader,
        module=module,
        name=name,
        lineage=[] if unaudited else lineage,  # an unread base could already supply the property
        members=members,
        module_classes=module_classes,
        seen=seen,
        only=only,
        claim_fields=claim_fields,
    )
    for attr in sorted(members):
        member = members[attr]
        qualified = f"{name}.{attr}"
        if isinstance(member, _SourceWrapper):
            # as the import scan does, leave a nested class proxy the module exports to its module-level row
            exported_elsewhere = id(member) in exported and member.nested_name == attr
            if module_classes is not None and exported_elsewhere:
                continue
            rows.append(_row(module=module, function=qualified, wrapper=member, reader=reader))
            # the import scan lists a nested class proxy's source members one level down, which are not read here
            if module_classes is not None and _nested_proxy_hides(
                reader, module, member, module_classes, exclude, nested=nested
            ):
                reader.gaps.append(
                    _FoundGap(
                        kind=_GapKind.STATIC_UNRESOLVED,
                        detail=f"{module}.{qualified}: members of a nested class proxy are not audited",
                        subject=(module, qualified),
                    )
                )
        # recurse once into a nested class under its own name, unless excluded or bound at module level
        elif (
            module_classes is not None
            and member not in module_classes
            and owners.get(member) == attr
            and not _is_excluded(modname=member.module, exclude=exclude)
        ):
            rows.extend(
                _member_rows(
                    reader=reader,
                    module=module,
                    name=qualified,
                    value=member,
                    exclude=exclude,
                    module_classes=None,
                    seen=seen,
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
    # Only a package scanned without its submodules keeps re-exports under the importing module.
    attribute = recursive or source.kind != "package"
    reader = _TreeReader(source)
    if source.portions:
        modules = list(_walk_namespace(source.portions, source.name, reader.gaps, recursive=recursive, exclude=exclude))
    elif source.kind == "package":
        modules = list(_walk_package(source.location, source.name, reader.gaps, recursive=recursive, exclude=exclude))
    elif source.kind == "plain":
        modules = list(_plain_modules(source.location, exclude, reader.gaps))
    else:
        modules = [(source.name, source.location)]
    reader.index_writes(modules)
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
