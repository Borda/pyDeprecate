"""Turn what the reader found into the rows a static run hands to the checks.

The rows are named and ordered as the import scan names and orders them.

"""

import ast
import inspect
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple, Optional, Union

from deprecate._gaps import _STACKED_RENAME, _FoundGap, _GapKind
from deprecate._static.consts import _CYCLE, _INNER_START
from deprecate._static.discovery import _plain_modules, _StaticSource, _walk_namespace, _walk_package
from deprecate._static.model import _inner_layers, _ModuleFacts, _PlainClass, _SourceWrapper, _StaticWrapperInfo
from deprecate._static.reader import _TreeReader
from deprecate._static.scope import _scope_events, _single
from deprecate._types import DeprecationConfig
from deprecate.audit import DeprecationWrapperInfo
from deprecate.audit._scan import _is_excluded, _without_inner_rows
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
    covers = frozenset({id(wrapper.config)})
    unresolved = dict(wrapper.unresolved)
    # Report hidden schedules only for public rows that survived selection and member filtering.
    if reader is not None:
        layers = _inner_layers(wrapper=wrapper, resolve=reader.resolve)
        inner = layers.schedules
        covers |= layers.configs
        if layers.reason:
            reader.gaps.append(
                _FoundGap(
                    kind=_GapKind.STATIC_UNRESOLVED,
                    detail=f"{module}.{function}: {layers.reason}",
                    subject=(module, function),
                )
            )
        # Only a check that reads the start of a layer may name it, so it travels with the row, not as a gap here.
        if layers.start_reason and inner:
            unresolved[_INNER_START] = layers.start_reason
    config = replace(wrapper.config, name=function.rsplit(".", 1)[-1] if function else module)
    return _StaticWrapperInfo(
        module=module,
        function=function,
        deprecated_info=config,
        api_type=wrapper.api_type,
        _policy_api_types=wrapper.policy_api_types,
        _inner_schedules=inner,
        covers=covers,
        unresolved=unresolved,
        source_file=wrapper.source_file,
        source_line=wrapper.source_line,
    )


class _PrivateBinding(NamedTuple):
    """A wrapper bound under a private module-level name, kept until every public name had first claim."""

    module: str
    name: str
    #: Whether the scan may list the wrapper here, or only when its defining module binds it under no name.
    owned: bool
    module_classes: dict[_PlainClass, str]
    exported: Collection[int]


class _PrivateNames:
    """What the modules of one scan bind privately, listed only after every public name had first claim."""

    def __init__(self) -> None:
        self.wrappers: dict[_SourceWrapper, _PrivateBinding] = {}
        #: Each class no public name of its module leads to, with that module and its dotted name there.
        self.classes: dict[_PlainClass, tuple[str, str]] = {}
        #: Classes behind a module-level proxy. The proxy decides which members callers still reach, and the class goes
        #: away together with it.
        self.proxied: set[_PlainClass] = set()


def _module_rows(
    reader: _TreeReader,
    module: str,
    facts: _ModuleFacts,
    *,
    include_members: bool,
    attribute: bool,
    seen: set[int],
    deferred: dict[_SourceWrapper, tuple[str, str]],
    private: _PrivateNames,
    exclude: Sequence[str],
) -> list[DeprecationWrapperInfo]:
    """Return one module's rows in import-scan order: the module itself, then its public bindings by name.

    A wrapper under a private name is added to *private* instead (see :func:`_private_rows`).

    """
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
    unclaimed: list[_FieldClaim] = []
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
                        unclaimed=unclaimed,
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
                    unclaimed=unclaimed,
                )
            )
    rows.extend(_claim_private_fields(reader=reader, module=module, facts=facts, claims=unclaimed, seen=seen))
    _collect_private(
        reader=reader,
        module=module,
        facts=facts,
        attribute=attribute,
        private=private,
        include_members=include_members,
        module_classes=defined,
        exported=exported,
    )
    return rows


def _best_private_name(cls: _PlainClass, bindings: Mapping[str, object]) -> str:
    """Return the name of *bindings* equal to the class's own, else the first one that holds *cls*."""
    names = sorted(name for name, value in bindings.items() if value is cls)
    return cls.own_name if cls.own_name in names else names[0]


def _collect_private_classes(
    reader: _TreeReader,
    module: str,
    facts: _ModuleFacts,
    public: Mapping[_PlainClass, str],
    private: _PrivateNames,
) -> None:
    """Record the classes that only a private module-level name leads to, and every class behind a proxy.

    Classes nested in another class are audited under public names only.

    """
    values = {name: reader.resolve(facts.bindings[name])[0] for name in sorted(facts.bindings)}
    for cls in {value: None for value in values.values() if isinstance(value, _PlainClass) and value.module == module}:
        if cls not in public:
            private.classes.setdefault(cls, (module, _best_private_name(cls, values)))
    for value in values.values():
        followed: set[int] = set()
        # a stack of proxies ends at the class it wraps
        while isinstance(value, _SourceWrapper) and value.proxy is not False and id(value) not in followed:
            followed.add(id(value))
            value, _ = reader.resolve(value.wrapped)
            if isinstance(value, _PlainClass):
                private.proxied.add(value)


def _mangled(cls: _PlainClass, attr: str) -> str:
    """Return the name under which Python stores *attr* of the class body, as the import scan reads it."""
    owner = cls.own_name.lstrip("_")
    return f"_{owner}{attr}" if owner and attr.startswith("__") and not attr.endswith("__") else attr


def _collect_private(
    reader: _TreeReader,
    module: str,
    facts: _ModuleFacts,
    *,
    attribute: bool,
    private: _PrivateNames,
    include_members: bool,
    module_classes: dict[_PlainClass, str],
    exported: Collection[int],
) -> None:
    """Record the best private binding of every wrapper, and the private classes when members are audited.

    The defining module wins over an importing one, then the name equal to the wrapper's own, then the first one
    scanned, as in the import scan.

    """
    for name in sorted(name for name in facts.bindings if name.startswith("_")):
        value, cycle = reader.resolve(facts.bindings[name])
        if cycle:
            reader.gaps.append(
                _FoundGap(_GapKind.STATIC_UNRESOLVED, f"{module}.{name}: {_CYCLE}", subject=(module, name))
            )
        elif isinstance(value, _SourceWrapper):
            owned = not (attribute and value.proxy is False and _is_sibling_module(value.module, module))
            known = private.wrappers.get(value)
            if known is None or (owned, name == value.own_name) > (known.owned, known.name == value.own_name):
                private.wrappers[value] = _PrivateBinding(module, name, owned, module_classes, exported)
    if include_members:
        _collect_private_classes(reader=reader, module=module, facts=facts, public=module_classes, private=private)


def _is_sibling_module(defining: str, module: str) -> bool:
    """Tell whether *defining* is another module of the top-level package that holds *module*.

    Examples:
        >>> [_is_sibling_module(defining, "pkg.api") for defining in ("pkg.core", "pkg.api", "other")]
        [True, False, False]

    """
    return defining != module and defining.split(".")[0] == module.split(".")[0]


def _private_rows(
    reader: _TreeReader,
    private: _PrivateNames,
    *,
    listed: Sequence[DeprecationWrapperInfo],
    walked: Collection[str],
    include_members: bool,
    attribute: bool,
    exclude: Sequence[str],
    seen: set[int],
) -> list[DeprecationWrapperInfo]:
    """List the wrappers that no scanned module binds publicly under their best private name.

    A wrapper that a row in *listed* already covers stays out: it is a class member, or an inner layer whose schedule
    the outer row carries. The private rows cover each other the same way, in this order: proxies with their members,
    members of private classes, then functions, the best name of each first.

    """
    rows: list[DeprecationWrapperInfo] = []
    audited = [row for row in listed if isinstance(row, _StaticWrapperInfo) and not _is_excluded(row.module, exclude)]
    covered = {key for row in audited for key in row.covers}
    # a module-level proxy lists the members it still serves of the class below it, which a class attribute does not
    replaced = {key for row in audited if "." not in row.function for key in row.covers}
    for wrapper in private.wrappers:
        lower = _inner_layers(wrapper=wrapper, resolve=reader.resolve).configs
        covered |= lower
        replaced |= lower
    functions = [(wrapper, found) for wrapper, found in private.wrappers.items() if not wrapper.proxy]
    rows += _private_proxy_rows(
        reader,
        private,
        covered=covered,
        replaced=replaced,
        include_members=include_members,
        attribute=attribute,
        exclude=exclude,
        seen=seen,
    )
    if include_members:
        rows += _private_class_rows(reader=reader, private=private, covered=covered, seen=seen)
    for wrapper, found in sorted(
        functions, key=lambda item: (item[1].owned, item[1].name == item[0].own_name), reverse=True
    ):
        module, name, owned = found.module, found.name, found.owned
        if id(wrapper) in seen or id(wrapper.config) in covered:
            continue
        covered.add(id(wrapper.config))
        if not owned:
            # an import of a wrapper whose defining module the scan never reached is left out, as a public one is
            if wrapper.module in walked:
                seen.add(id(wrapper))
                rows.append(_row(module=module, function=name, wrapper=wrapper, reader=reader))
            continue
        rows.extend(_wrapper_rows(module, name, wrapper, reader, attribute=attribute, seen=seen))
        # a wrapper of unknown kind may wrap a class, which the member scan reports as a gap
        if include_members and wrapper.proxy is None:
            _proxy_members(
                reader=reader,
                module=module,
                name=name,
                wrapper=wrapper,
                exclude=exclude,
                module_classes=found.module_classes,
                unclaimed=[],
            )
    schedules = [row.covers if isinstance(row, _StaticWrapperInfo) else frozenset() for row in rows]
    return _without_inner_rows(rows, schedules)


def _private_proxy_rows(
    reader: _TreeReader,
    private: _PrivateNames,
    *,
    covered: set[int],
    replaced: Collection[int],
    include_members: bool,
    attribute: bool,
    exclude: Sequence[str],
    seen: set[int],
) -> list[DeprecationWrapperInfo]:
    """List the private proxies with the members they serve, and add the schedules they answer for to *covered*.

    A proxy whose schedule is in *replaced* is left out with its members. One that is merely in *covered* is an
    attribute of some class: that row answers for the proxy alone, so its members are listed here.

    """
    rows: list[DeprecationWrapperInfo] = []
    for wrapper, (module, name, _, module_classes, exported) in private.wrappers.items():
        if not wrapper.proxy or id(wrapper) in seen or id(wrapper.config) in replaced:
            continue
        source, _, _ = _proxy_source(reader=reader, wrapper=wrapper)
        # only a public name brings back a class from an excluded module
        if source is not None and _is_excluded(source.module, exclude):
            continue
        facts = reader.facts(module)
        proxy_rows = _wrapper_rows(module, name, wrapper, reader, attribute=attribute, seen=seen)
        unclaimed: list[_FieldClaim] = []
        if include_members and proxy_rows and facts is not None:
            proxy_rows += _proxy_members(
                reader=reader,
                module=module,
                name=name,
                wrapper=wrapper,
                exclude=exclude,
                module_classes=module_classes,
                exported=exported,
                unclaimed=unclaimed,
            )
        # a member that a public subclass lists already has its row
        proxy_rows = [row for row in proxy_rows if not _is_covered(row, covered)]
        covered.update(*(row.covers for row in proxy_rows if isinstance(row, _StaticWrapperInfo)))
        rows += proxy_rows
        if facts is not None:
            rows += _claim_private_fields(reader=reader, module=module, facts=facts, claims=unclaimed, seen=seen)
    return rows


def _is_covered(row: DeprecationWrapperInfo, covered: Collection[int]) -> bool:
    """Tell whether every schedule that *row* answers for is in *covered* already."""
    return isinstance(row, _StaticWrapperInfo) and bool(row.covers) and all(key in covered for key in row.covers)


def _private_class_rows(
    reader: _TreeReader, private: _PrivateNames, *, covered: set[int], seen: set[int]
) -> list[DeprecationWrapperInfo]:
    """List the deprecated members that a private class itself defines and no other row covers.

    A public subclass or proxy lists what it serves, so only a member that none of them shows is left. A member belongs
    to the class that defines it, which is why bases come first and nothing inherited is repeated.

    """
    rows: list[DeprecationWrapperInfo] = []
    found: list[tuple[int, _PlainClass, list[_PlainClass], list[str], dict[str, _SourceWrapper]]] = []
    for cls in private.classes:
        if cls in private.proxied:
            continue
        unaudited: list[str] = []
        lineage: list[_PlainClass] = []
        members = reader.class_members(info=cls, unaudited=unaudited, lineage=lineage)
        own = {
            attr: member
            for attr, member in members.items()
            if attr in cls.members and isinstance(member, _SourceWrapper)
        }
        found.append((len(lineage), cls, lineage, unaudited, own))
    # a base has a shorter resolution order than its subclasses
    for _, cls, lineage, unaudited, own in sorted(found, key=lambda item: item[0]):
        module, name = private.classes[cls]
        listed = {attr: member for attr, member in own.items() if id(member.config) not in covered}
        renames = bool(cls.field_layers) and id(cls) not in seen and id(cls) not in reader.settled_fields
        reason = None
        if cls.may_be_replaced:
            reason = "a decorator may replace the class; its members are not audited"
        elif renames and unaudited:
            reason = f"members inherited from {unaudited[0]} are not audited"
        if reason:
            reader.settled_fields.add(id(cls))
            reader.gaps.append(
                _FoundGap(
                    _GapKind.STATIC_UNRESOLVED, f"{module}.{name}: {reason}", subject=(module, name), field_class=name
                )
            )
        if cls.may_be_replaced:
            continue
        if renames and not unaudited:
            rows += _field_rows(
                reader=reader,
                module=module,
                name=name,
                lineage=lineage,
                members=dict(own),
                module_classes=None,
                seen=seen,
                only=None,
                claim_fields=True,
                settled_members=_settled_members(cls),
            )
        for attr in sorted(listed):
            row = _row(module=module, function=f"{name}.{_mangled(cls, attr)}", wrapper=listed[attr], reader=reader)
            covered |= row.covers
            rows.append(row)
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
    *,
    unclaimed: list["_FieldClaim"],
) -> list[DeprecationWrapperInfo]:
    """Scan retained classes under the public proxy binding, including re-exports.

    *module_classes* holds the classes the module scan already reads under their own binding, so a nested class of the
    source that is also bound at module level is reported once, under that binding, as the import scan reports it.
    *unclaimed* receives a class that still serves every member and the classes nested in it (see
    :func:`_claim_private_fields`).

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
    # a decorator may have swapped the class, so its members cannot be audited; that matters only while the proxy
    # may still serve some of them, and only here, where member scanning is on
    if wrapped.may_be_replaced and (only is None or only or reason is not None):
        reader.gaps.append(
            _FoundGap(
                kind=_GapKind.STATIC_UNRESOLVED,
                detail=f"{module}.{name}: a decorator may replace class `{wrapped.own_name}`;"
                " its members are not audited",
                subject=(module, name),
            )
        )
    # neither a class that may have been swapped nor a wrapper of unknown kind has member rows
    if wrapped.may_be_replaced or not wrapper.proxy:
        return []
    # an unsettled served share matters only when it may hide a member no row lists, or an unread base
    if reason and _has_auditable_members(reader=reader, value=wrapped, listed=only or ()):
        reader.gaps.append(
            _FoundGap(kind=_GapKind.STATIC_UNRESOLVED, detail=f"{module}.{name}: {reason}", subject=(module, name))
        )
    elif reason:
        # a base no public binding lists leaves its renames to this class, unless another subclass lists them
        unclaimed.append(_FieldClaim(cls=wrapped, name=name, module_classes=module_classes, reason=reason))
    if only is not None and not only:
        return []
    _defer_claim(unclaimed, _FieldClaim(cls=wrapped, name=name, module_classes=module_classes), eligible=only is None)
    known_gaps = len(reader.gaps)
    # scan every source member, or only those a warn-only fallback still exposes
    rows = _member_rows(
        reader=reader,
        module=module,
        name=name,
        value=wrapped,
        exclude=exclude,
        module_classes=module_classes,
        only=only,
        exported=exported,
        unclaimed=unclaimed,
    )
    # a class that holds this proxy hides nothing once its members are read here in full
    reader.read_proxies[id(wrapper.config)] = reason is None and len(reader.gaps) == known_gaps
    return rows


def _drop_settled_gaps(reader: _TreeReader) -> None:
    """Drop the gap of each proxy held by a class when a module-level name lists the members it serves.

    An outer layer serves no more than the layers inside it, so one of them read at module level is enough. Another
    proxy of the same class is not: it may hide members that the held one still serves.

    """
    settled = {
        id(gap) for gap, configs in reader.held_proxies if any(reader.read_proxies.get(config) for config in configs)
    }
    reader.gaps[:] = [gap for gap in reader.gaps if id(gap) not in settled]


def _has_auditable_members(reader: _TreeReader, value: _PlainClass, *, listed: Collection[str] = ()) -> bool:
    """Tell whether a class has deprecated members or nested classes beyond *listed*, or bases left unread.

    A proxy whose served share is unsettled is a gap only when there is something to audit behind it that no row
    lists: the members in *listed* are reported whichever way the share settles.

    """
    unaudited: list[str] = []
    members = reader.class_members(info=value, unaudited=unaudited)
    return bool(value.field_layers or unaudited) or any(key not in listed for key in members)


def _inherits_field_claim(
    reader: _TreeReader,
    module: str,
    value: _PlainClass,
    module_classes: Optional[Mapping[_PlainClass, str]],
    seen: Collection[int] = (),
) -> bool:
    """Tell whether a class inherits field renames that no public binding of their own class lists.

    *seen* holds the ids of the classes whose renames a row already lists, under whichever name.

    """
    lineage: list[_PlainClass] = []
    reader.class_members(info=value, unaudited=[], lineage=lineage)
    return any(
        base.field_layers and id(base) not in seen and _is_unlisted_base(base, module, module_classes)
        for base in lineage[1:]
    )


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


def _audit_nested_proxy(
    reader: _TreeReader,
    module: str,
    name: str,
    wrapper: _SourceWrapper,
    module_classes: Mapping[_PlainClass, str],
    exclude: Sequence[str],
    nested: Collection[_PlainClass],
    unclaimed: Optional[list["_FieldClaim"]],
) -> None:
    """Report a class proxy bound in a class body that may serve source members no row lists.

    The import scan lists them one level down; static mode names the proxy by a gap instead. *nested* holds the classes
    nested in the scanned class or its bases, so a proxy inherited from a base in another module still counts, as does
    one a decorator built over the class statement there. A source class from another module that is not nested there,
    one a module-level binding already scans, one excluded on purpose, or one the proxy replaces for good hides nothing
    here. *unclaimed* receives a class that still serves every member (see :func:`_claim_private_fields`).

    """
    if not wrapper.proxy:
        return
    wrapped, only, reason = _proxy_source(reader=reader, wrapper=wrapper)
    # only a class of this module, or one nested in the scanned class or its bases, that no module-level binding scans
    # and no pattern excludes is left unread
    if (
        not isinstance(wrapped, _PlainClass)
        # another module's class, neither nested in the scanned class nor deprecated in place there
        or (wrapped.module != module and wrapped not in nested and wrapper.nested_name is None)
        or wrapped in module_classes
        or _is_excluded(modname=wrapped.module, exclude=exclude)
    ):
        return
    # a layer that replaces the class for good serves none of its members
    if only is not None and not only and reason is None:
        return
    hidden = "members of a nested class proxy are not audited"
    if (
        wrapped.may_be_replaced
        or _has_auditable_members(reader=reader, value=wrapped)
        # renames of a private base that an unsettled layer may hide, with no later pass to see whether a row lists them
        or (
            reason
            and unclaimed is None
            and _inherits_field_claim(reader=reader, module=module, value=wrapped, module_classes=None)
        )
    ):
        gap = _FoundGap(kind=_GapKind.STATIC_UNRESOLVED, detail=f"{module}.{name}: {hidden}", subject=(module, name))
        reader.gaps.append(gap)
        # a module-level name read later, such as a private one, may still list the members
        layers = _inner_layers(wrapper=wrapper, resolve=reader.resolve).configs
        reader.held_proxies.append((gap, layers | {id(wrapper.config)}))
    else:
        claim = _FieldClaim(cls=wrapped, name=name, module_classes=None, reason=hidden)
        _defer_claim(unclaimed, claim, eligible=reason is not None)
        _defer_claim(unclaimed, _FieldClaim(cls=wrapped, name=name, module_classes=None), eligible=only is None)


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
        if cls.generates_init or "__init__" in cls.members:
            break
    return set(), set()


def _field_property_issue(old: str, layer: _SourceWrapper, lineage: Sequence[_PlainClass]) -> Optional[str]:
    """Require a deprecated getter and a matching schedule on every deprecated accessor."""
    # The nearest class that binds the old name decides, a literal slot of that name included.
    owner = next((cls for cls in lineage if old in cls.members or old in (_slot_names(cls) or ())), None)
    if owner is None:
        return f"existing attribute `{old}`" if hasattr(type, old) else None
    if old not in owner.members:
        return f"slots of `{owner.own_name}` already define `{old}`"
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


def _field_issue(lineage: Sequence[_PlainClass]) -> Optional[str]:
    """Validate the layers of a class against its own inheritance order, as the decorator checks them."""
    cls, *bases = lineage
    aliases = {old for base in bases for old in _field_renames(base)}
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
    return None


def _slot_names(cls: _PlainClass) -> Optional[set[str]]:
    """Return descriptor names for a literal ``__slots__`` string, tuple or list, or ``None`` for any other value.

    Examples:
        >>> sources = ["'a'", "['a', 'b']", "()", "('a', NAME)", "['a']; __slots__.append('b')"]
        >>> definitions = [ast.parse(f"class C: __slots__ = {source}").body[0] for source in sources]
        >>> names = [_slot_names(_PlainClass("pkg", {}, [], definition=definition)) for definition in definitions]
        >>> [found if found is None else sorted(found) for found in names]
        [['a'], ['a', 'b'], [], None, None]

    """
    if cls.definition is None:
        return None
    body = cls.definition.body
    binding = _single(_scope_events(body), "__slots__")
    uses = [node for stmt in body for node in ast.walk(stmt) if isinstance(node, ast.Name) and node.id == "__slots__"]
    # a second use may extend a list
    if binding is None or len(uses) != 1:
        return None
    elements = binding.value.elts if isinstance(binding.value, (ast.Tuple, ast.List)) else [binding.value]
    names = [
        element.value for element in elements if isinstance(element, ast.Constant) and isinstance(element.value, str)
    ]
    if len(names) != len(elements):
        return None
    # Python strips leading underscores from the declaring class before prefixing private slots.
    owner = cls.definition.name.lstrip("_")
    return {
        f"_{owner}{name}" if owner and name.startswith("__") and not name.endswith("__") else name for name in names
    }


def _field_layout_issue(cls: _PlainClass, inherited: Collection[str], is_dataclass: bool) -> Optional[str]:
    """Identify class attributes the ordinary member scan cannot rule out.

    A base the scan could not read is reported before this point, and one from the standard library holds no deprecated
    property, so an old name found there is already rejected when the class is decorated.

    """
    # The decorator rejects an alias in slots it already sees, but a subclass may shadow one it inherits.
    if inherited and "__slots__" in cls.members:
        slots = _slot_names(cls)
        if slots is None or not slots.isdisjoint(inherited):
            return f"slots of `{cls.own_name}` may define a field alias"
    if cls.metaclass_may_replace:
        return f"class `{cls.own_name}` may be replaced"
    # A bare annotation declares a field only where the class has, or inherits, a dataclass field table.
    if is_dataclass and not cls.field_names.isdisjoint(inherited):
        return f"`{cls.own_name}` redeclares an inherited alias"
    return None


def _field_renames(cls: _PlainClass) -> dict[str, Optional[str]]:
    """Merge the old names a class's own layers declare, each mapped to its current field."""
    return {old: new for layer in cls.field_layers for old, new in (layer.config.args_mapping or {}).items()}


def _field_conflict(reader: _TreeReader, lineage: Sequence[_PlainClass]) -> Optional[str]:
    """Reject uncertain declarations and descriptor changes before claiming a private base."""
    renames: dict[str, Optional[str]] = {}
    for cls in reversed(lineage):
        # Its creation and its decorator saw only this class's own bases, not the ones a subclass adds beside it.
        own: list[_PlainClass] = []
        reader.class_members(info=cls, unaudited=[], lineage=own)
        is_dataclass = any(base.is_dataclass for base in own)
        if issue := _field_layout_issue(cls=cls, inherited=renames.keys(), is_dataclass=is_dataclass):
            return issue
        if not cls.field_layers:
            continue
        if issue := _field_issue(own):
            return issue
        for old, new in _field_renames(cls).items():
            # Independent bases may share a rename. Python rejects a subclass that gets two destinations for one name.
            if renames.setdefault(old, new) != new:
                return f"conflicting field or alias `{old}`"
    aliases = renames.keys()
    # A write on a base can occupy a name before the subclass's decorator runs.
    if any(None in cls.changed_attrs or aliases & cls.changed_attrs for cls in lineage):
        return "a field alias may have been overwritten or deleted"
    if any(aliases & cls.conditional_members for cls in lineage):
        return "conditional binding of a field alias"
    if aliases & set(renames.values()):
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
            covers=frozenset({id(layer.config)}),
            _field_aliases=() if attr in generated else aliases,
        )
        for attr in ("__init__", "__setstate__", *sorted(generated))
        if only is None or attr in only
    ]


class _FieldOwner(NamedTuple):
    """A class that declares field renames, compared with what the scanned class serves under the old names."""

    cls: _PlainClass
    #: Old names its decorators added a property for; for any other they accepted an existing deprecated property.
    generated: set[str]
    #: Old names that an earlier class, or an override of the accepted property, takes over in the scanned class.
    hidden: set[str]


def _field_owners(
    reader: _TreeReader, lineage: Sequence[_PlainClass], members: Mapping[str, object]
) -> list[_FieldOwner]:
    """Find the classes of *lineage* that declare renames, and which old names the scanned class still takes from them.

    *members* holds the deprecated members the scanned class serves. It lists no added property, so the walk keeps track
    of the names each class binds.

    """
    owners: list[_FieldOwner] = []
    served = dict(members)
    bound: set[str] = set()
    for cls in lineage:
        renames = _field_renames(cls)
        accepted = reader.class_members(info=cls, unaudited=[]) if renames else {}
        generated = renames.keys() - accepted.keys()
        # an earlier binding hides an added property; an accepted one is hidden once another member is served instead
        hidden = {
            old for old in renames if (old in bound if old in generated else served.get(old) is not accepted[old])
        }
        # an added property hides the member of every later class
        for old in generated - hidden:
            served.pop(old, None)
        bound.update(cls.members, generated)
        if cls.field_layers:
            owners.append(_FieldOwner(cls=cls, generated=generated, hidden=hidden))
    return owners


def _is_unlisted_base(base: _PlainClass, module: str, module_classes: Optional[Mapping[_PlainClass, str]]) -> bool:
    """Tell whether no public binding lists the renames of *base*, so a subclass scanned in *module* has to.

    *module_classes* holds the classes with a public binding in *module*, ``None`` for a class nested in a class body.

    """
    # A nested scan can inherit a private declaration even without a module class table.
    local = module_classes is not None and base.module == module
    # public bases have their own scan, in this module or their own
    return base not in (module_classes or {}) and (local or base.own_name.startswith("_"))


def _claims_base(
    reader: _TreeReader,
    module: str,
    name: str,
    owner: _FieldOwner,
    module_classes: Optional[dict[_PlainClass, str]],
    *,
    report: bool,
    settled_members: frozenset[str],
) -> bool:
    """Tell whether a subclass lists the renames of an unclaimed base, reporting a private base it cannot list."""
    base = owner.cls
    if not _is_unlisted_base(base, module, module_classes):
        return False
    if base.module == module and not owner.hidden:
        return True
    if not report:
        # The caller's gap already names this class, which is the one that serves the renames.
        return True
    # A shadowed private base remains available to siblings.
    reason = "shadowed field aliases" if owner.hidden else "private field declarations in another module"
    detail = f"{module}.{name}: {reason} on {base.own_name}"
    reader.gaps.append(
        _FoundGap(
            _GapKind.STATIC_UNRESOLVED,
            detail,
            subject=(module, name),
            settled_members=settled_members,
            field_class=name,
        )
    )
    reader.settled_fields.add(id(base))
    return False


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
    settled_members: frozenset[str],
) -> list[DeprecationWrapperInfo]:
    """Claim local declarations once, leaving ordinary replacements and unrelated methods for the member scan."""
    rows: list[DeprecationWrapperInfo] = []
    owners = _field_owners(reader=reader, lineage=lineage, members=members)
    if not owners:
        return rows
    issue = _field_conflict(reader=reader, lineage=lineage)
    field_class = None
    for owner in owners:
        cls = owner.cls
        # Determine which binding owns the hooks even when a gap stops us from emitting rows.
        claim = claim_fields and (seen is None or id(cls) not in seen)
        # A base without a public binding can be claimed by its first public subclass. The member scan of a proxy only
        # names the conflict that keeps it from doing so: its turn comes last (see _claim_private_fields).
        deferred = seen is None and cls is not lineage[0]
        if claim and cls is not lineage[0]:
            report = not issue and not deferred
            claim = _claims_base(
                reader, module, name, owner, module_classes, report=report, settled_members=settled_members
            )
        field_class = name if claim else field_class
        claim = claim and not issue and not deferred
        # An added property replaces a later member. An accepted one keeps its row where its layers are claimed.
        for old in (owner.generated if claim else _field_renames(cls).keys()) - owner.hidden:
            members.pop(old, None)
        if not claim:
            continue
        reader.settled_fields.add(id(cls))
        if seen is not None:
            seen.add(id(cls))
        for layer in cls.field_layers:
            generated = owner.generated.intersection(layer.config.args_mapping or {})
            rows.extend(_layer_rows(module, name, layer, generated, only))
    if issue:
        reader.gaps.append(
            _FoundGap(
                _GapKind.STATIC_UNRESOLVED,
                f"{module}.{name}: {issue}",
                subject=(module, name),
                settled_members=settled_members,
                field_class=field_class,
            )
        )
        reader.settled_fields.update(id(owner.cls) for owner in owners)
    return rows


class _FieldClaim(NamedTuple):
    """A class behind a proxy that serves every member, so it may list the field renames of its private bases."""

    cls: _PlainClass
    #: Name the proxy is reported under.
    name: str
    #: The classes with a public binding of their own, ``None`` for a proxy bound in a class body.
    module_classes: Optional[dict[_PlainClass, str]]
    #: Why the served share is not settled: the claim then only reports the renames that nothing else lists.
    reason: Optional[str] = None


def _defer_claim(unclaimed: Optional[list[_FieldClaim]], claim: _FieldClaim, *, eligible: bool) -> None:
    """Keep *claim* for :func:`_claim_private_fields` when it is *eligible* and the scan collects claims at all."""
    if eligible and unclaimed is not None:
        unclaimed.append(claim)


def _claim_private_fields(
    reader: _TreeReader, module: str, facts: _ModuleFacts, claims: Sequence[_FieldClaim], seen: set[int]
) -> list[DeprecationWrapperInfo]:
    """List the private field renames that only a class behind a proxy still serves, as the import scan does.

    Runs after every ordinary class of the module, which lists a rename it shares with such a class. The class's own
    renames are left to the member scan of its proxy. So are, to their own gap (see :func:`_published_field_gaps`),
    those of a class that the module may also publish as an ordinary one in a way the source does not show.

    """
    rows: list[DeprecationWrapperInfo] = []
    published = {id(cls) for value, _ in facts.published for cls in _published_lineage(reader=reader, published=value)}
    # what stays unlisted is known only after every claim that can list a rename
    for claim in sorted(claims, key=lambda claim: claim.reason is not None):
        if claim.reason:
            if _inherits_field_claim(reader, module, claim.cls, claim.module_classes, seen=seen):
                detail = f"{module}.{claim.name}: {claim.reason}"
                reader.gaps.append(_FoundGap(_GapKind.STATIC_UNRESOLVED, detail, subject=(module, claim.name)))
            continue
        unaudited: list[str] = []
        lineage: list[_PlainClass] = []
        members = reader.class_members(info=claim.cls, unaudited=unaudited, lineage=lineage)
        # an unread base already has a gap, as has a conflict the member scan of a module-level proxy found
        if unaudited or (claim.module_classes is not None and _field_conflict(reader=reader, lineage=lineage)):
            continue
        skipped = published | {id(claim.cls)}
        claimed = seen | skipped
        rows += _field_rows(
            reader=reader,
            module=module,
            name=claim.name,
            lineage=lineage,
            members=members,
            module_classes=claim.module_classes,
            seen=claimed,
            only=None,
            claim_fields=True,
            settled_members=_settled_members(claim.cls),
        )
        # a skipped class stays available to another binding, which then lists its own renames
        seen.update(claimed - skipped)
    return rows


def _settled_members(value: _PlainClass) -> frozenset[str]:
    """Return the plain methods of a class that no later write may have replaced."""
    if None in value.changed_attrs:
        return frozenset()
    return frozenset(value.plain_methods.difference(value.changed_attrs))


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
    unclaimed: Optional[list[_FieldClaim]] = None,
) -> list[DeprecationWrapperInfo]:
    """Collect inherited and declared members, retaining diagnostics for unread bases.

    *unclaimed* receives the nested classes behind a proxy that may still list a private field rename.

    """
    if value.may_be_replaced:
        reader.settled_fields.add(id(value))
        # the decorator may return another class with members of its own, so even an empty class body is a gap
        reader.gaps.append(
            _FoundGap(
                kind=_GapKind.STATIC_UNRESOLVED,
                detail=f"{module}.{name}: a decorator may replace the class; its members are not audited",
                subject=(module, name),
                field_class=name,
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
    # Already-read methods remain visible when an inherited member or field schedule is unresolved.
    settled_members = _settled_members(value)
    for base in dict.fromkeys(unaudited):
        reader.settled_fields.add(id(value))
        reader.gaps.append(
            _FoundGap(
                kind=_GapKind.STATIC_UNRESOLVED,
                detail=f"{module}.{name}: members inherited from {base} are not audited",
                settled_members=settled_members,
                subject=(module, name),
                field_class=name if claim_fields else None,  # a second name of the class never carries its fields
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
        settled_members=settled_members,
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
            # a nested class proxy's source members are not read here, while the import scan lists those of a public
            # one; they are a gap, unless the same proxy at module level lists them (see :func:`_drop_settled_gaps`)
            if module_classes is not None and id(member) not in exported:
                _audit_nested_proxy(
                    reader, module, qualified, member, module_classes, exclude, nested=nested, unclaimed=unclaimed
                )
        # recurse once into a nested class under its own name, unless excluded or bound at module level
        elif (
            module_classes is not None
            and member not in module_classes
            and owners.get(member) == attr
            and not _is_excluded(modname=member.module, exclude=exclude)
        ):
            # below a class proxy, a nested class lists the renames of its private bases last, as the proxy itself does
            below_proxy = seen is None and not member.may_be_replaced
            _defer_claim(unclaimed, _FieldClaim(cls=member, name=qualified, module_classes=None), eligible=below_proxy)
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
    """Return the row of one binding of a wrapper, or none when another binding or module owns it."""
    # the wrapper is defined in another module of the same top-level package: a re-export, not this module's own
    foreign = _is_sibling_module(value.module, module)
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


def _captured_gaps(
    reader: _TreeReader, modules: Sequence[str], reported: set[int], *, attribute: bool, private: bool = False
) -> None:
    """Report wrappers a module-level name may hold from a circular import when no other row covers them, once each.

    Public names are judged before the private rows exist: such a row does not show the name callers import.

    """
    captured: dict[_SourceWrapper, tuple[str, str]] = {}
    for module in modules:
        facts = reader.facts(module)
        for name in sorted(facts.bindings) if facts is not None else ():
            if name.startswith("_") is private:
                for wrapper in reader.captured_wrappers(module=module, name=name):
                    captured.setdefault(wrapper, (module, name))
    for wrapper, (module, name) in captured.items():
        # the import scan also leaves out a re-exported function wrapper whose defining module it does not scan
        unscanned = attribute and wrapper.proxy is False and wrapper.module not in modules
        if id(wrapper) in reported or unscanned:
            continue
        reported.add(id(wrapper))
        reader.gaps.append(
            _FoundGap(
                kind=_GapKind.STATIC_UNRESOLVED,
                detail=f"{module}.{name}: may hold a deprecation wrapper from `{wrapper.module}` that its package"
                " rebinds or deletes later; it is not audited",
                subject=(module, name),
            )
        )


def _published_lineage(reader: _TreeReader, published: _PlainClass) -> list[_PlainClass]:
    """List a class that module-level code may publish, its bases, and those of the classes nested in it."""
    lineage: list[_PlainClass] = []
    members = reader.class_members(info=published, unaudited=[], lineage=lineage)
    # a public name also lists the classes nested in the class it holds
    for nested in _class_names(bindings=members):
        reader.class_members(info=nested, unaudited=[], lineage=lineage)
    return lineage


def _published_field_gaps(reader: _TreeReader, modules: Sequence[str]) -> None:
    """Report, once each, the field renames that module-level code may publish under a name no row covers."""
    for module in modules:
        facts = reader.facts(module)
        for published, line in facts.published if facts is not None else ():
            for cls in _published_lineage(reader=reader, published=published):
                # another module's public class is left to its own scan, as the import scan leaves it
                foreign = cls.module != module and not cls.own_name.startswith("_")
                if not cls.field_layers or foreign or id(cls) in reader.settled_fields:
                    continue
                reader.settled_fields.add(id(cls))
                reader.gaps.append(
                    _FoundGap(
                        kind=_GapKind.STATIC_UNRESOLVED,
                        detail=f"{module}.{cls.own_name}: line {line} may publish the class in a way that is not"
                        " followed; its field renames are not audited",
                        subject=(module, cls.own_name),
                        # The statement may bind any public name, so no class name can be given here.
                        field_class="*",
                    )
                )


def _source_modules(
    source: _StaticSource, gaps: list[_FoundGap], *, recursive: bool, exclude: Sequence[str]
) -> list[tuple[str, Optional[Path]]]:
    """List the modules of a located source with their files; a module without a file is a gap of the scan."""
    if source.portions:
        return list(_walk_namespace(source.portions, source.name, gaps, recursive=recursive, exclude=exclude))
    if source.kind == "package":
        return list(_walk_package(source.location, source.name, gaps, recursive=recursive, exclude=exclude))
    if source.kind == "plain":
        return list(_plain_modules(source.location, exclude, gaps))
    return [(source.name, source.location)]


def _read_static(
    source: _StaticSource, *, recursive: bool, include_members: bool, exclude: Sequence[str]
) -> tuple[list[DeprecationWrapperInfo], list[_FoundGap]]:
    """Return wrappers and ordered gaps for everything a located source alone does not settle, without printing."""
    # Only a package scanned without its submodules keeps re-exports under the importing module.
    attribute = recursive or source.kind != "package"
    reader = _TreeReader(source)
    modules = _source_modules(source, reader.gaps, recursive=recursive, exclude=exclude)
    reader.index_writes(modules)
    rows: list[DeprecationWrapperInfo] = []
    seen: set[int] = set()
    deferred: dict[_SourceWrapper, tuple[str, str]] = {}
    private = _PrivateNames()
    walked = {module for module, _ in modules}

    def _flush_private() -> None:
        rows.extend(
            _private_rows(
                reader=reader,
                private=private,
                listed=rows,
                walked=walked,
                include_members=include_members,
                attribute=attribute,
                exclude=exclude,
                seen=seen,
            )
        )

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
            _flush_private()
            private = _PrivateNames()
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
                private=private,
                exclude=exclude,
            )
        )
    rows.extend(_deferred_rows(reader=reader, deferred=deferred, seen=seen, walked=walked))
    audited = [module for module, path in modules if path is not None]
    # a copy, so that a wrapper whose public name is a gap still gets its row under the private one
    _captured_gaps(reader=reader, modules=audited, reported=(reported := set(seen)), attribute=attribute)
    # field renames have rows only in a scan that includes members
    _published_field_gaps(reader=reader, modules=audited if include_members else ())
    _flush_private()
    _drop_settled_gaps(reader)
    _captured_gaps(reader=reader, modules=audited, reported=reported | seen, attribute=attribute, private=True)
    for detail in reader.unwalked_gaps(walked=walked):
        reader.gaps.append(_FoundGap(_GapKind.STATIC_UNRESOLVED, detail))
    return [row for row in rows if not _is_excluded(row.module, exclude)], reader.gaps
