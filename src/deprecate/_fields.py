"""Keep a renamed instance field accessible while preserving the original class.

Purpose:
    Let existing callers use a retired constructor keyword or attribute during a field migration.
Scope:
    Each decoration owns one warning policy and one mapping in the declaring class's own namespace.
Usage:
    Apply :func:`~deprecate.deprecated_fields` outside the dataclass decorator or to a plain class.
Outputs:
    The same type, with property aliases, pickle migration and constructor hooks. The first allocation prepares
    initializers after subclass decorators have finished generating them.
Failure:
    Invalid declarations fail before installation. Calls retain native argument binding and respect the
    package's fatal deprecation policy.
Used by:
    Class authors migrating public fields and subclasses inheriting those migrations.

"""

from __future__ import annotations

import dataclasses
import inspect
import sys
import warnings
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from functools import update_wrapper, wraps
from threading import RLock
from types import MethodType
from typing import Any, ClassVar, TypeVar, get_origin

from deprecate._fatal import DeprecatedError, _resolve_as_exception
from deprecate._frames import _caller_stacklevel
from deprecate._types import (
    _DEPRECATION_CONFIG_ATTR,
    DeprecationConfig,
    TargetMode,
    _WrapperState,
    get_deprecation_config,
)
from deprecate._validate import _MAJOR_BREAK_VERSION
from deprecate.messaging import (
    TEMPLATE_WARNING_ARGUMENTS,
    TEMPLATE_WARNING_CALLABLE,
    _consume_argument_warn_budget,
    _emit,
    _format_deprecation_message,
    _release_warn_budget,
    _render_argument_map,
    _validate_message_template,
    _validate_stream,
    deprecation_warning,
)

if sys.version_info >= (3, 14):
    from annotationlib import Format

_T = TypeVar("_T")
_LOCK = RLock()
_MISSING = object()
_POSITIONAL_SETSTATE: Any = getattr(dataclasses, "_dataclass_setstate", _MISSING)
_KEYWORD_KINDS = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
#: Modules that define a PEP 702 ``deprecated`` decorator; Python 3.14 keeps the standard one in ``_py_warnings``.
_PEP702_MODULES = frozenset({"warnings", "_py_warnings", "typing_extensions"})


@dataclass(eq=False)
class _Layer:
    """Keep a declaration and its budgets shared by all inheriting classes."""

    mapping: dict[str, str]
    config: DeprecationConfig
    path: str
    num_warns: int
    stream: Callable[..., None] | None
    state: _WrapperState = field(default_factory=_WrapperState)
    descriptors: dict[str, property] = field(default_factory=dict)

    def owns_alias(self, descriptor: object) -> bool:
        """Distinguish generated aliases from subclass overrides and application-defined properties."""
        return type(descriptor) is property and get_deprecation_config(descriptor.fget) is self.config

    def message(self, old: str, operation: str) -> str:
        """Use the package's argument and attribute placeholder conventions."""
        new = self.mapping[old]
        dep = self.config
        keyword = operation == "keyword"
        template = TEMPLATE_WARNING_ARGUMENTS if keyword else TEMPLATE_WARNING_CALLABLE
        # A keyword belongs to the constructor, while an attribute is itself the deprecated object.
        return _format_deprecation_message(
            message_template=dep.message_template or template,
            source_name=dep.name if keyword else old,
            source_path=self.path if keyword else f"{self.path}.{old}",
            target_name=new,
            target_path="" if keyword else f"{dep.name}.{new}",
            argument_map=_render_argument_map({old: new}) if keyword else "",
            deprecated_in=dep.deprecated_in,
            remove_in=dep.remove_in,
        )

    def notice(self, old: str, operation: str) -> None:
        """Enforce strict mode independently of delivery, and reserve each warning once."""
        if _resolve_as_exception(self.config.as_exception):
            raise DeprecatedError(self.message(old, operation))
        if self.stream is None:
            return
        reason = {f"{operation}:{old}": None}
        with self.state.lock:
            if not _consume_argument_warn_budget(self.state, self.num_warns, reason):
                return
        # Never run a user stream under the lock. A failed delivery leaves the next attempt eligible.
        try:
            _emit(self.stream, self.message(old, operation), skip_modules=("dataclasses", "copy"))
        except BaseException:
            with self.state.lock:
                _release_warn_budget(self.state, self.num_warns, reason_callable=False, reason_argument=reason)
            raise


def _alias(layer: _Layer, old: str) -> property:
    """Forward through regular attribute operations, leaving descriptors and frozen checks active."""
    new = layer.mapping[old]

    def read(obj: object) -> object:
        """Read the current field."""
        layer.notice(old, "read")
        return getattr(obj, new)

    def write(obj: object, value: object) -> None:
        """Assign through the current field."""
        layer.notice(old, "write")
        setattr(obj, new, value)

    def delete(obj: object) -> None:
        """Remove the current field."""
        layer.notice(old, "delete")
        delattr(obj, new)

    for accessor in (read, write, delete):
        setattr(accessor, _DEPRECATION_CONFIG_ATTR, layer.config)
    return property(read, write, delete, doc=f"Deprecated alias for ``{new}``.")


def _entries(cls: type) -> dict[str, _Layer]:
    """Collect actual declarations once in method resolution order, rejecting ambiguous bases."""
    entries: dict[str, _Layer] = {}
    for base in cls.__mro__:
        for layer in vars(base).get("_field_layers", ()):
            for old, new in layer.mapping.items():
                previous = entries.setdefault(old, layer)
                if previous.mapping[old] != new:
                    raise TypeError(f"Conflicting inherited renames for {cls.__name__}.{old}")
    # Independent bases can turn each other's destinations into aliases.
    for old, entry in entries.items():
        if entry.mapping[old] in entries:
            raise TypeError(f"Conflicting inherited rename for {cls.__name__}.{old} to {entry.mapping[old]!r}")
    return entries


def _is_classvar(cls: type, hint: object) -> bool:
    """Recognize postponed ClassVar aliases without evaluating annotations."""
    if not isinstance(hint, str):
        return hint is ClassVar or get_origin(hint) is ClassVar
    head = hint.strip("'\" ").partition("[")[0].strip()
    if head in ("ClassVar", "typing.ClassVar"):
        return True
    # Resolve imported aliases by identity, including a qualified name such as t.ClassVar.
    module = sys.modules.get(cls.__module__)
    name, _, member = head.partition(".")
    source = vars(cls).get(name, vars(module).get(name) if module else None)
    if member:
        return member == "ClassVar" and source is sys.modules["typing"]
    return source is ClassVar


def _declared_fields(cls: type) -> set[str]:
    """Read only local annotations, without resolving forward references or inheriting a parent's hints."""
    if sys.version_info >= (3, 14):
        annotations = inspect.get_annotations(cls, format=Format.STRING)
    else:
        annotations = vars(cls).get("__annotations__", {})
    return {name for name, hint in annotations.items() if not _is_classvar(cls, hint)}


def _signature(func: Callable) -> inspect.Signature:
    """Inspect an unbound constructor without forcing deferred references to resolve."""
    if sys.version_info >= (3, 14):
        return inspect.signature(func, annotation_format=Format.FORWARDREF)
    return inspect.signature(func)


def _parameters(func: Callable | staticmethod | classmethod) -> Mapping[str, inspect.Parameter]:
    """Exclude the implicit receiver from explicit destination candidates."""
    static = isinstance(func, staticmethod)
    if isinstance(func, (staticmethod, classmethod)):
        func = func.__func__
    try:
        params = list(_signature(func).parameters.values())
    except (TypeError, ValueError):
        # Opaque allocators must retain their native call-time behavior.
        return {}
    positional = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    if not static and params and params[0].kind in positional:
        params.pop(0)
    return {param.name: param for param in params}


def _validate_property(cls: type, old: str, layer: _Layer) -> None:
    """Accept only existing deprecated properties with a matching release schedule."""
    existing = inspect.getattr_static(cls, old, _MISSING)
    if existing is _MISSING:
        return
    if not isinstance(existing, property):
        raise TypeError(f"{cls.__name__}.{old} is already defined")
    getter = get_deprecation_config(existing.fget)
    if getter is None:
        raise TypeError(f"{cls.__name__}.{old} must be a deprecated property")
    for accessor in (existing.fget, existing.fset, existing.fdel):
        config = get_deprecation_config(accessor)
        if config is None:
            continue
        if config.deprecated_in != layer.config.deprecated_in or config.remove_in != layer.config.remove_in:
            raise TypeError(f"{cls.__name__}.{old} has a different deprecated_in or remove_in")


def _validate_layer(cls: type, layer: _Layer) -> None:
    """Validate all aliases before changing any descriptor or constructor."""
    if is_dataclass(cls):
        names = {item.name for item in fields(cls)}
    else:
        names = set().union(*(_declared_fields(base) for base in cls.__mro__))
    entries = _entries(cls)
    params = _parameters(inspect.getattr_static(cls, "__init__"))
    # A destination must stay canonical. Forwarding to another alias can recurse or warn on the new spelling.
    destinations = {entry.mapping[old] for old, entry in entries.items()}
    destinations.update(layer.mapping.values())
    for old, new in layer.mapping.items():
        if old in names or old in entries or old in destinations or new in entries:
            raise TypeError(f"{cls.__name__}.{old} conflicts with a field or alias in the rename to {new!r}")
        param = params.get(new)
        if param is not None and param.kind == inspect.Parameter.POSITIONAL_ONLY:
            raise TypeError(f"{cls.__name__}.{new} is positional-only")
        # A non-init field still supports the attribute surface.
        if new not in names and (param is None or param.kind not in _KEYWORD_KINDS):
            raise TypeError(f"{cls.__name__}.{new} is neither a field nor an explicit constructor parameter")
        _validate_property(cls, old, layer)


def _eligible(func: Callable | staticmethod | classmethod, entries: dict[str, _Layer]) -> dict[str, _Layer]:
    """Translate only explicit keyword destinations when the old spelling is unclaimed."""
    params = _parameters(func)
    eligible = {}
    for old, layer in entries.items():
        dest = params.get(layer.mapping[old])
        if old not in params and dest is not None and dest.kind in _KEYWORD_KINDS:
            eligible[old] = layer
    return eligible


def _translate(kwargs: dict[str, Any], eligible: dict[str, _Layer], *, warn: bool) -> None:
    """Reject ambiguous migrations before emitting notices or replacing copied canonical values."""
    changes: dict[str, str] = {}
    for old, layer in eligible.items():
        if old in kwargs:
            new = layer.mapping[old]
            if new in changes:
                raise TypeError(f"Multiple values for {new!r} via {changes[new]!r} and {old!r}")
            changes[new] = old
    for new, old in changes.items():
        if warn:
            eligible[old].notice(old, "keyword")
        kwargs[new] = kwargs.pop(old)


def _wrap_init(init: Callable, eligible: dict[str, _Layer]) -> Callable:
    """Let Python bind the translated arguments, including any positional collisions."""

    @wraps(init)
    def initialize(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        """Translate this initializer's copy of the keyword arguments."""
        if kwargs.keys() & eligible.keys():
            _translate(kwargs, eligible, warn=True)
        return init(*args, **kwargs)

    # functools.wraps copies this marker onto a function around the wrapper, so it also names the wrapper it belongs to.
    setattr(initialize, "_field_init", (initialize, init))
    return initialize


def _prepare_init(cls: type, entries: dict[str, _Layer]) -> dict[str, _Layer]:
    """Keep inherited wrappers when applicable, isolating different mappings on the subclass."""
    owner = next(parent for parent in cls.__mro__ if "__init__" in vars(parent))
    descriptor = vars(owner)["__init__"]
    method = getattr(descriptor, "__func__", descriptor)
    marked, original = getattr(method, "_field_init", (method, method))
    init = original if marked is method else method
    eligible = _eligible(descriptor, entries)
    if is_dataclass(cls):
        # A plain parent's subclass becomes a dataclass only after __init_subclass__ runs.
        storage = fields(cls)
        for item in storage:
            if item.name in entries:
                raise TypeError(f"Cannot redeclare deprecated field {cls.__name__}.{item.name}")
        # A manual initializer can accept a parameter named after a computed, attribute-only field.
        excluded = {item.name for item in storage if not item.init}
        eligible = {old: layer for old, layer in eligible.items() if layer.mapping[old] not in excluded}
    if owner is not cls and eligible == vars(owner).get("_field_ready", {}):
        return eligible
    if eligible:
        wrapper = _wrap_init(init, eligible)
        if owner is not cls:
            setattr(wrapper, "_field_inherited", True)
        init = wrapper
    elif method is init:
        return eligible
    # Rebind after wrapping so subclasses receive their own class on every call.
    if isinstance(descriptor, (staticmethod, classmethod)):
        init = type(descriptor)(init)
    setattr(cls, "__init__", init)
    return eligible


def _prepare(cls: type) -> dict[str, _Layer]:
    """Publish wrappers once, including cold parents a subclass can call explicitly."""
    ready = vars(cls).get("_field_ready")
    if ready is not None:
        return ready
    with _LOCK:
        # Prepare parents first so a child with the same mapping simply inherits their wrapper.
        for base in reversed(cls.__mro__):
            if "_field_ready" in vars(base):
                continue
            entries = _entries(base)
            if not entries:
                continue
            # slots=True can create a replacement type with a newly generated positional restorer.
            if vars(base).get("__setstate__") is _POSITIONAL_SETSTATE:
                _hook_state(base)
            setattr(base, "_field_ready", _prepare_init(base, entries))
        return vars(cls)["_field_ready"]


class _Signature:
    """Find the effective user constructor after dataclasses has generated the subclass initializer."""

    def __get__(self, obj: object, owner: type) -> inspect.Signature:
        """Ignore synthetic allocators and bind the implicit receiver as inspect would."""
        if obj is not None:
            # An instance has no signature of its own, so inspect falls back to its ``__call__``.
            raise AttributeError(f"{owner.__name__!r} object has no attribute '__signature__'")
        if inspect.isfunction(type(owner).__call__):
            return _signature(MethodType(type(owner).__call__, owner))
        for base in owner.__mro__[:-1]:
            new = vars(base).get("__new__")
            function = getattr(new, "__func__", new)
            original = getattr(function, "_field_original", function)
            source = original or vars(base).get("__init__")
            if isinstance(source, (staticmethod, classmethod)):
                if getattr(source.__func__, "_field_inherited", False):
                    continue
                return _signature(source.__get__(None, owner))
            if source is not None and not getattr(source, "_field_inherited", False):
                return _signature(MethodType(source, owner))
        return inspect.Signature()


def _next_allocator(receiver: type, hook: Callable) -> Callable:
    """Skip synthetic hooks so only explicit cooperative calls forward arguments to object."""
    # A slotted dataclass can be a new type with a copy of the first class's namespace.
    bases = iter(receiver.__mro__)
    for base in bases:
        if getattr(vars(base).get("__new__"), "__func__", None) is hook:
            break
    for base in bases:
        if "__new__" in vars(base):
            allocator = base.__new__
            if getattr(allocator, "_field_original", allocator) is not None:
                return allocator
    return object.__new__


def _run_allocator(
    allocator: Callable,
    receiver: type,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    legacy: dict[str, _Layer],
    *,
    constructing: bool,
) -> object:
    """Run a custom allocator on a call with old keywords; *constructing* tells an outer call from a ``super()`` one."""
    # Only the initializer spends a warning, but strict mode must refuse the call before the allocator acts on it.
    if any(_resolve_as_exception(layer.config.as_exception) for layer in legacy.values()):
        _translate(dict(kwargs), legacy, warn=True)
    # An allocator can require the new spelling too.
    accepted = dict(kwargs)
    _translate(accepted, _eligible(allocator, legacy), warn=False)
    created = allocator(receiver, *args, **accepted)
    # Python skips the initializer, and so its notice, for an object of another type.
    if constructing and receiver not in type(created).__mro__:
        _translate(dict(kwargs), legacy, warn=True)
    return created


def _is_not_pep702_layer(function: Callable) -> bool:
    """Stop unwrapping at any allocator that no PEP 702 decorator installed.

    The globals tell where a function was written. Its other metadata does not, because ``functools.wraps`` copies it: a
    user's own allocator can carry the name, the module and the ``__deprecated__`` message of the one it wraps.

    """
    return getattr(function, "__globals__", {}).get("__name__") not in _PEP702_MODULES


def _hook(cls: type) -> None:
    """Intercept allocation before Python looks up a possibly generated initializer."""
    original = cls.__new__
    if hasattr(original, "_field_original"):
        return
    own = "__new__" in vars(cls)

    def allocate(receiver: type, /, *args: Any, **kwargs: Any) -> object:  # noqa: ANN401
        """Follow the receiver's actual MRO, including mixins added after decoration."""
        eligible = _prepare(receiver)
        allocator = original if own else _next_allocator(receiver, allocate)
        legacy = kwargs.keys() & eligible.keys()
        # The allocator that a PEP 702 decorator puts on a class only passes the call on to this hook.
        constructing = inspect.unwrap(receiver.__new__, stop=_is_not_pep702_layer) is allocate
        # Implicit allocation consumes no arguments. Preserve errors from explicit super() forwarding.
        if allocator is object.__new__ and (constructing or legacy):
            if constructing and getattr(receiver, "__init__") is object.__init__ and (args or kwargs):
                raise TypeError(f"{receiver.__name__}() takes no arguments")
            return allocator(receiver)
        if legacy:
            layers = {old: eligible[old] for old in legacy}
            created = _run_allocator(allocator, receiver, args, kwargs, layers, constructing=constructing)
        else:
            created = allocator(receiver, *args, **kwargs)
        # Python runs the initializer of the created type, which can be a subclass nobody has constructed yet.
        if constructing and receiver in type(created).__mro__:
            _prepare(type(created))
        return created

    if original is not object.__new__:
        update_wrapper(allocate, original)
    setattr(allocate, "_field_original", original if own else None)
    setattr(cls, "__new__", staticmethod(allocate))
    if inspect.getattr_static(cls, "__signature__", None) is None:
        setattr(cls, "__signature__", _Signature())


def _migrate_state(cls: type, state: object) -> tuple[object, bool]:
    """Return migrated state and whether it uses Python's named dictionary or slot format."""
    if isinstance(state, dict):
        parts = (state,)
    # Python stores an optional instance dictionary alongside a dictionary of slots.
    elif (
        isinstance(state, tuple)
        and len(state) == 2
        and (state[0] is None or isinstance(state[0], dict))  # optional instance dictionary
        and isinstance(state[1], dict)
    ):
        parts = state
    else:
        # Custom formats, including the positional list of a frozen slotted dataclass, belong to their restorer.
        return state, False

    entries = _entries(cls)
    present = {key for part in parts if part is not None for key in part}
    if not present.intersection(entries):
        return state, True
    # copy.copy can pass the live instance dictionary. Keep the original key set across both partitions.
    copies = tuple(part.copy() if part is not None else None for part in parts)
    winners: dict[str, tuple[dict, object]] = {}
    for old, layer in entries.items():
        alias = inspect.getattr_static(cls, old, None)
        # Migrate generated and accepted properties only while the receiver still resolves the original descriptor.
        if alias is not layer.descriptors[old]:
            continue
        new = layer.mapping[old]
        for part in copies:
            if part is not None and old in part:
                value = part.pop(old)
                if new not in present:
                    winners[new] = part, value
    for new, (part, value) in winners.items():
        part[new] = value
    return (copies[0] if isinstance(state, dict) else copies), True


def _restore_state(obj: object, state: Any) -> None:  # noqa: ANN401
    """Restore default pickle storage, including fields that moved between dictionaries and slots."""
    data, slots = state if isinstance(state, tuple) else (state, {})
    for key, value in (data or {}).items():
        # a dictionary value named like a slot that has a value of its own stays in the dictionary, as pickle leaves it
        beside_slot = key in slots and hasattr(obj, "__dict__")
        is_slot = isinstance(key, str) and inspect.ismemberdescriptor(inspect.getattr_static(type(obj), key, None))
        if is_slot and not beside_slot:
            object.__setattr__(obj, key, value)
        else:
            vars(obj)[key] = value
    for key, value in slots.items():
        object.__setattr__(obj, key, value)


def _reduce_slots(obj: object, protocol: int) -> str | tuple:
    """Request a slot-aware reduction even when the pickler writes protocol zero or one."""
    return object.__reduce_ex__(obj, max(protocol, 2))


def _hook_state(cls: type, *, subclass: bool = False) -> None:
    """Migrate named state before application hooks and preserve cooperative method resolution."""
    # The default protocol 0/1 reducer rejects slots without a custom getter, even for an inherited slot.
    if (
        hasattr(cls, "__slots__")
        and getattr(cls, "__getstate__", None) is getattr(object, "__getstate__", None)
        and cls.__reduce_ex__ is object.__reduce_ex__
        and cls.__reduce__ is object.__reduce__
    ):
        setattr(cls, "__reduce_ex__", _reduce_slots)

    method = getattr(cls, "__setstate__", None)
    own = vars(cls).get("__setstate__")
    # A subclass gets its own restorer even when it inherits one: dataclass(slots=True, frozen=True) runs after this
    # hook and installs a positional __setstate__ unless the class dictionary already holds one.
    if getattr(method, "_field_restore", False) and not (subclass and own is None):
        return
    if subclass and own is not None:
        # Only intercept an explicit cooperative override before it inspects its input. An independent
        # subclass controls its own format. Indirect delegation still reaches the parent hook at super().
        code = getattr(inspect.unwrap(own), "__code__", None)
        if code is None or "super" not in code.co_names or "__setstate__" not in code.co_names:
            return

    def restore(obj: object, state: object) -> None:
        """Use the actual receiver's declarations, including any later decorated bases."""
        migrated, named = _migrate_state(type(obj), state)
        if own is not None:
            # Bind descriptors just as pickle would, including static and class methods.
            following = own.__get__(obj, type(obj)) if hasattr(own, "__get__") else own
        else:
            # A slotted dataclass can copy this hook onto a replacement type outside the original MRO.
            owner = next(base for base in type(obj).__mro__ if vars(base).get("__setstate__") is restore)
            following = getattr(super(owner, obj), "__setstate__", None)
        # A frozen slotted dataclass restores a positional list. Named state still needs storage lookup.
        positional = getattr(following, "__func__", None) is _POSITIONAL_SETSTATE
        if following is not None and not (named and positional):
            following(migrated)
        elif named or _POSITIONAL_SETSTATE is _MISSING or not is_dataclass(obj):
            _restore_state(obj, migrated)
        else:
            # The restorer this one displaced was the positional one of a frozen slotted dataclass.
            _POSITIONAL_SETSTATE(obj, migrated)

    if method is not None:
        update_wrapper(restore, method)
    setattr(restore, "_field_restore", True)
    setattr(cls, "__setstate__", restore)


def _watch_children(owner: type) -> None:
    """Retain cooperative subclass hooks while checking declarations before dataclass processing."""
    prior = vars(owner).get("__init_subclass__")

    def watch(child: type, **kwargs: Any) -> None:  # noqa: ANN401
        """Validate all inherited renames once, even with multiple decorated parents."""
        if prior is None:
            super(owner, child).__init_subclass__(**kwargs)  # type: ignore[arg-type]
        else:
            prior.__get__(None, child)(**kwargs)
        # Only the nearest declaring base processes the complete receiver MRO.
        if next(base for base in child.__mro__[1:] if "_field_layers" in vars(base)) is not owner:
            return
        names = _declared_fields(child) if is_dataclass(child) else set()
        for old in _entries(child):
            if old in names:
                raise TypeError(f"Cannot redeclare deprecated field {child.__name__}.{old}")
            if old in vars(child):
                warnings.warn(
                    f"{child.__name__} overrides deprecated field {old}", UserWarning, stacklevel=_caller_stacklevel()
                )
        _hook(child)
        _hook_state(child, subclass=True)

    # Inherited hooks still carry their own schedule even when dispatch goes through super().
    original = inspect.getattr_static(owner, "__init_subclass__")
    if isinstance(original, (classmethod, staticmethod)):
        update_wrapper(watch, original.__func__)
    setattr(owner, "__init_subclass__", classmethod(watch))


def _install(cls: type, layer: _Layer) -> None:
    """Keep hooks unique to the declaring class and invalidate any earlier initializer selection."""
    _validate_layer(cls, layer)
    layers = vars(cls).get("_field_layers", ())
    setattr(cls, "_field_layers", (layer, *layers))
    if not layers:
        _watch_children(cls)
        _hook(cls)
        _hook_state(cls)
    if "_field_ready" in vars(cls):
        delattr(cls, "_field_ready")
    for old in layer.mapping:
        descriptor = inspect.getattr_static(cls, old, _MISSING)
        if descriptor is _MISSING:
            descriptor = _alias(layer, old)
            setattr(cls, old, descriptor)
        layer.descriptors[old] = descriptor


def deprecated_fields(
    mapping: Mapping[str, str],
    *,
    deprecated_in: str = "",
    remove_in: str = "",
    num_warns: int = 1,
    stream: Callable[..., None] | None = deprecation_warning,
    message_template: str | None = None,
) -> Callable[[type[_T]], type[_T]]:
    """Rename instance fields while keeping the class and its constructor signature.

    Place the decorator outside ``@dataclass``. An old keyword wins over a simultaneous new keyword, including the
    value supplied by ``dataclasses.replace``. An initializer must explicitly accept the destination by keyword and
    omit the old parameter. An existing deprecated property retains its own behavior and must share the schedule.

    Pickle restoration silently migrates named state across the receiver's bases. A current value wins, otherwise
    the last matching entry in the mapping wins. A subclass that defines its own ``__setstate__`` without
    ``super()`` skips migration. An override referencing ``super().__setstate__`` receives migrated keys on entry,
    even when the call is conditional. Indirect delegation migrates at the parent hook.
    On Python 3.10, a frozen slotted subclass restores a protocol 0 or 1 pickle holding old names correctly only
    after one instance has been constructed.

    Args:
        mapping: Retired names mapped to current field or initializer parameter names.
        deprecated_in: Release that deprecated these names.
        remove_in: Planned removal release.
        num_warns: Limit per declaring class, old name and operation (keyword, read, write or delete).
            A negative value allows unlimited warnings.
        stream: Warning recipient, or ``None`` to silence delivery. Strict mode still raises.
        message_template: Optional percent-style mapping template. Both surfaces supply ``deprecated_in``,
            ``remove_in`` and ``target_name`` (new name). For keywords, ``source_name`` and ``source_path`` give the
            class name and fully qualified path. ``argument_map`` displays the rename and ``target_path`` is empty.
            For attributes, ``source_name`` is the old name, ``source_path`` its fully qualified path, ``target_path``
            is ``Class.new_name`` and ``argument_map`` is empty. Use placeholders such as ``%(source_path)s``.

    Returns:
        A decorator returning the original class with the aliases installed.

    Raises:
        TypeError: A name, destination, class, property, or stream is invalid, or declarations conflict.
        ValueError: The warning template is invalid.

    Examples:
        >>> from deprecate import deprecated_fields
        >>> @deprecated_fields({"width": "columns"}, deprecated_in="1.0", remove_in="2.0", stream=None)
        ... @dataclass
        ... class Table:
        ...     columns: int
        >>> table = Table(width=4)
        >>> table.width == table.columns == 4
        True
    """
    _validate_stream(stream)
    _validate_message_template(message_template)
    if not isinstance(mapping, Mapping):
        raise TypeError("deprecated_fields requires a mapping of old names to new names")
    aliases = dict(mapping)
    for old, new in aliases.items():
        if not isinstance(old, str) or not old or not isinstance(new, str) or not new:
            raise TypeError(f"Expected non-empty string field names, got {old!r} -> {new!r}")

    def decorate(cls: type[_T]) -> type[_T]:
        """Install one layer only after validating the complete declaration."""
        if not isinstance(cls, type):
            raise TypeError("deprecated_fields requires a class")
        if not aliases:
            warnings.warn(
                f"`@deprecated_fields` on `{cls.__name__}` got an empty mapping, so it renames no field. Map each old"
                f" name to its new one. This will be `TypeError` in `{_MAJOR_BREAK_VERSION}`.",
                UserWarning,
                stacklevel=_caller_stacklevel(),
            )
            return cls
        # Both sets of accessors describe the same migration, with a single release schedule.
        config = DeprecationConfig(
            name=cls.__name__,
            deprecated_in=deprecated_in,
            remove_in=remove_in,
            target=TargetMode.ARGS_REMAP,
            args_mapping=dict(aliases),
            attrs_mapping=dict(aliases),
            message_template=message_template,
        )
        layer = _Layer(aliases, config, f"{cls.__module__}.{cls.__qualname__}", num_warns, stream)
        _install(cls, layer)
        return cls

    return decorate
