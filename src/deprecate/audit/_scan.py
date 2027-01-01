"""Discovery: walk a module or package and collect every deprecated wrapper into :class:`DeprecationWrapperInfo`.

:func:`~deprecate.audit.find_deprecation_wrappers` is the entry point every other audit function scans through.

Copyright (C) 2020-2026 Jiri Borovec <6035284+Borda@users.noreply.github.com>

"""

import errno
import fnmatch
import importlib
import inspect
import os
import pkgutil
import stat
import string
import sys
import types
import warnings
import weakref
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from functools import cached_property, lru_cache, partial
from importlib.machinery import all_suffixes
from operator import itemgetter
from pathlib import Path
from typing import Any, NamedTuple, Optional, Union, cast

from deprecate._fields import _Layer
from deprecate._frames import _caller_stacklevel
from deprecate._gaps import _INNER_DEPRECATION, _NAMESPACE_CHILD, _NAMESPACE_LIMIT, _STACKED_RENAME
from deprecate._properties import _DeprecatedProperty
from deprecate._types import (
    _DEPRECATION_CONFIG_ATTR,
    _LEGACY_DEPRECATED_ATTR,
    DeprecationConfig,
    _has_deprecation_meta,
    get_deprecation_config,
)
from deprecate.audit._wrappers import (
    DeprecationWrapperInfo,
    _classify_member_api_type,
    _classify_wrapper_api_type,
    _scan_module_meta,
    _source_location,
    validate_deprecation_wrapper,
)
from deprecate.proxy import _DeprecatedProxy
from deprecate.proxy.core import _STATIC_TYPE_VIEW, _innermost_source, _proxy_sources, _static_type_view
from deprecate.proxy.resolve import _is_replacement_target, _served_source_names


def _weak_proxy_state(proxy: Any) -> str:  # noqa: ANN401
    """Return what a ``weakref.proxy`` prints about its object, without the proxy's own address.

    The text comes from the proxy type, so a live object behind the proxy is neither read nor loaded.

    Examples:
        >>> session = {"user"}
        >>> "set" in _weak_proxy_state(weakref.proxy(session))
        True

    """
    return repr(proxy).partition(" at ")[2].lstrip("x" + string.hexdigits)


#: What every proxy of a collected object prints; its temporary object is gone right away. The wording depends on the
#: Python version.
_DEAD_WEAK_PROXY_STATE = _weak_proxy_state(weakref.proxy(set()))


def _is_dead_weak_proxy(value: Any) -> bool:  # noqa: ANN401
    """Return whether *value* is a ``weakref.proxy`` of a collected object, on which even ``isinstance`` raises.

    Examples:
        >>> session = {"user"}
        >>> link = weakref.proxy(session)
        >>> _is_dead_weak_proxy(link), _is_dead_weak_proxy(session)
        (False, False)

    """
    return issubclass(type(value), weakref.ProxyTypes) and _weak_proxy_state(value) == _DEAD_WEAK_PROXY_STATE


def _unlisted_metaclass_names(obj: Any) -> set[str]:  # noqa: ANN401
    """Return the names a custom metaclass of class *obj* stores, when its ``__dir__`` hook could list them.

    The default listing leaves metaclass members out, and so does the scan. A custom one can offer them as members of
    the class, but it is application code and never runs, so every stored name is a candidate.

    Examples:
        >>> class Meta(type):
        ...     label = "shared"
        ...     def __dir__(cls):
        ...         return ["label"]
        >>> "label" in _unlisted_metaclass_names(Meta("Sample", (), {})), _unlisted_metaclass_names(int)
        (True, set())

    """
    if not issubclass(type(obj), type) or inspect.getattr_static(type(obj), "__dir__") is type.__dir__:
        return set()
    metaclasses = type.__dict__["__mro__"].__get__(type(obj))
    # the hook's own classes only; what ``type`` and ``object`` define is no member of a class
    return {
        name
        for owner in metaclasses
        if owner is not type and owner is not object
        for name in _own_namespace(owner)
        if isinstance(name, str)
    }


# Note: Proxy objects are discoverable via the generic ``_has_deprecation_meta(obj)`` gate (no ``callable(obj)``
# test, so a non-callable ``deprecated_instance`` proxy qualifies too) in :func:`find_deprecation_wrappers` and
# :func:`~deprecate.audit.validate_deprecation_expiry`. The ``__deprecation_config__`` schema is unified
# across ``@deprecated`` and :class:`~deprecate.proxy._DeprecatedProxy` via
# :class:`~deprecate._types.DeprecationConfig` — both always populate the ``name`` field,
# so ``validate_deprecation_wrapper`` can read it correctly for proxy objects too.
def _getmembers_static_compat(obj: Any) -> list[tuple[str, Any]]:  # noqa: ANN401
    """Return members without triggering dynamic ``getattr`` side effects.

    Supplement a curated or broken ``__dir__`` with concrete bindings. Static lookup keeps descriptors inert.

    Examples:
        >>> dict(_getmembers_static_compat(type("Sample", (), {"limit": 3})))["limit"]
        3

    """
    # ``dir`` can execute application hooks, including imports; those must observe the live proxy view.
    token = _STATIC_TYPE_VIEW.set(False)
    try:
        # Even the default dir() reads __dict__ dynamically through a property or an attribute hook.
        namespace_owner = type if inspect.isclass(obj) else types.ModuleType
        names: set[str] = set()
        if (
            inspect.getattr_static(type(obj), "__dict__", None) is vars(namespace_owner)["__dict__"]
            and inspect.getattr_static(type(obj), "__getattribute__") is vars(namespace_owner)["__getattribute__"]
            and (namespace_owner is not type or inspect.getattr_static(type(obj), "__dir__") is type.__dir__)
        ):
            try:
                names.update(dir(obj))
            except (Exception, SystemExit):
                # Application hooks can fail on arbitrary configuration or imports. Inspect known bindings directly.
                names.clear()
        # Merge from base to subclass so a fallback binding respects Python's method resolution order.
        bindings: dict[str, Any] = {}
        if inspect.isclass(obj):
            for owner in reversed(type.__dict__["__mro__"].__get__(obj)):
                bindings.update(_own_namespace(owner))
        else:
            bindings.update(_own_namespace(obj))
        names.update(name for name in bindings if isinstance(name, str))
        names.update(_unlisted_metaclass_names(obj))
        members: list[tuple[str, Any]] = []
        missing = object()
        for name in sorted(names):
            # Static lookup can miss stored members when __dict__ is shadowed.
            value = inspect.getattr_static(obj, name, bindings.get(name, missing))
            if value is not missing and not _is_dead_weak_proxy(value):
                members.append((name, value))
        return members
    finally:
        _STATIC_TYPE_VIEW.reset(token)


def _report_omission(subject: str, reason: str) -> None:
    """Surface incomplete discovery to strict CLI scans even when Python warnings are filtered."""
    collected = _SKIPPED_MODULES.get()
    if collected is not None:
        collected.setdefault(subject, reason)
    else:
        warnings.warn(f"audit: skipped {subject}: {reason}", stacklevel=_caller_stacklevel())


def _is_renamed_class_proxy(
    obj: object,
    name: str,
    bindings: Optional[dict[str, Any]],
) -> bool:
    """Identify a class proxy published only under a different name in this scope."""
    if not isinstance(obj, _DeprecatedProxy):
        return False
    wrapped = obj.wrapped
    if not issubclass(type(wrapped), type):
        return False
    # Use the built-in descriptor to avoid a custom metaclass name hook.
    class_name = type.__dict__["__name__"].__get__(wrapped)
    return name != class_name and (bindings is None or bindings.get(class_name) is not obj)


def _scan_callable(
    obj: Any,  # noqa: ANN401
    module_name: str,
    qualified_name: str,
    *,
    member_name: Optional[str] = None,
    descriptor_kind: Optional[str] = None,
    bindings: Optional[dict[str, Any]] = None,
) -> Optional[DeprecationWrapperInfo]:
    """Emit a result if ``obj`` carries ``__deprecation_config__`` metadata."""
    if _has_deprecation_meta(obj):
        # Validation follows proxy sources to locate the definition and needs a concrete end to the chain.
        if issubclass(type(obj), _DeprecatedProxy) and issubclass(type(_innermost_source(obj)), _DeprecatedProxy):
            _report_omission(subject=f"{module_name}.{qualified_name}", reason="cannot resolve proxy source")
            return None
        info = validate_deprecation_wrapper(obj)
        api_type = _classify_wrapper_api_type(obj, info, member_name=member_name, descriptor_kind=descriptor_kind)
        # A rename still has an effect. An alias of an in-place proxy keeps the self-reference finding.
        if info.self_reference and _is_renamed_class_proxy(obj, qualified_name.rpartition(".")[2], bindings):
            info = replace(info, self_reference=False, no_effect=False)
        policy_types = (
            (_classify_wrapper_api_type(obj, info),) if member_name and isinstance(obj, _DeprecatedProxy) else ()
        )
        return replace(
            info,
            module=module_name,
            function=qualified_name,
            api_type=api_type,
            _policy_api_types=policy_types,
            _inner_schedules=_inner_schedules(
                obj=obj, outer=info.deprecated_info, subject=f"{module_name}.{qualified_name}"
            ),
        )
    return None


def _own_attribute(obj: Any, name: str) -> Any:  # noqa: ANN401
    """Return ``name`` from ``obj``'s own ``__dict__`` — never through its type or MRO — or ``None`` when absent.

    ``object.__getattribute__`` reads the namespace without running a foreign ``__getattr__`` hook, keeping the scan
    free of dynamic side effects; builtins and ``__slots__`` instances have no ``__dict__`` and so own nothing.

    Examples:
        >>> class Base:
        ...     marker = "on the class"
        >>> _own_attribute(Base, "marker"), _own_attribute(Base(), "marker")
        ('on the class', None)
        >>> _own_attribute(len, "marker") is None
        True

    """
    namespace = _own_namespace(obj)
    return None if namespace is None or namespace is _UNREADABLE else namespace.get(name)


#: What :func:`_own_namespace` and :func:`_stored_value` return for what only an application hook could read.
_UNREADABLE = object()
#: What :func:`_type_entry` returns for a name that no class declares; ``None`` can be a declared value.
_MISSING = object()


def _type_entry(cls: type, name: str) -> Any:  # noqa: ANN401
    """Return what the first class in *cls*'s MRO that declares *name* stores there, else :data:`_MISSING`.

    Examples:
        >>> _type_entry(bool, "real") is vars(int)["real"], _type_entry(bool, "missing") is _MISSING
        (True, True)

    """
    namespace_of = type.__dict__["__dict__"].__get__
    # Python 3.9 has no resolution order yet for a C extension type that nothing has used; it can only add to ``object``
    bases = type.__dict__["__mro__"].__get__(cls) or (object,)
    return next((namespace_of(base)[name] for base in bases if name in namespace_of(base)), _MISSING)


def _read_storage(getter: Any, obj: Any) -> Any:  # noqa: ANN401
    """Return the value the built-in descriptor *getter* stores for *obj*, or ``None`` while it is unset.

    Any other *getter*, such as a property, is application code: it never runs and yields :data:`_UNREADABLE`.

    Examples:
        >>> class Slotted:
        ...     __slots__ = ("value",)
        >>> _read_storage(Slotted.value, Slotted()), _read_storage(property(print), Slotted()) is _UNREADABLE
        (None, True)

    """
    if not issubclass(type(getter), (types.GetSetDescriptorType, types.MemberDescriptorType)):
        return _UNREADABLE
    try:
        return getter.__get__(obj, type(obj))
    except AttributeError:
        return None
    except (Exception, SystemExit):
        # a built-in read can still fail on a broken object; report it instead of aborting the scan
        return _UNREADABLE


def _own_namespace(obj: Any) -> Any:  # noqa: ANN401
    """Return *obj*'s own namespace through a built-in descriptor, ``None`` without one, else :data:`_UNREADABLE`.

    Classes and modules use their built-in descriptors. Other objects are read only when their type stores the namespace
    the built-in way (a getset or member descriptor), so a ``__dict__`` property of the object's class never runs; such
    a namespace, or a built-in read that fails, is unreadable and callers report it rather than guess.

    Examples:
        >>> class Sample:
        ...     marker = 1
        >>> class Slotted:
        ...     __slots__ = ("value",)
        >>> "marker" in _own_namespace(Sample), _own_namespace(Sample()), _own_namespace(types)["__name__"]
        (True, {}, 'types')
        >>> _own_namespace(Slotted()) is None, _own_namespace(len) is None, _own_namespace(_own_namespace)
        (True, True, {})

    """
    namespace_of = type.__dict__["__dict__"].__get__
    if issubclass(type(obj), type):
        return namespace_of(obj)
    if issubclass(type(obj), types.ModuleType):
        return vars(types.ModuleType)["__dict__"].__get__(obj)
    getter = _type_entry(type(obj), "__dict__")
    return None if getter is _MISSING else _read_storage(getter, obj)


def _stored_value(obj: Any, name: str) -> Any:  # noqa: ANN401
    """Return the value *obj* itself stores as *name*, ``None`` without one, else :data:`_UNREADABLE`.

    The value is in a slot or in the object's own namespace, and an assigned slot wins as in normal attribute access. A
    property, another data descriptor or a ``cached_property`` without a cached value computes it in application code,
    which never runs. Anything else on the class, such as the callable ``functools.wraps`` leaves there, describes the
    class, not the object, and does not count.

    Examples:
        >>> class Slotted:
        ...     __slots__ = ("value",)
        ...     label = "on the class"
        ...     computed = property(print)
        >>> sample = Slotted()
        >>> sample.value = 1
        >>> _stored_value(sample, "value"), _stored_value(sample, "label")
        (1, None)
        >>> _stored_value(sample, "computed") is _UNREADABLE
        True

    """
    entry = _type_entry(type(obj), name)
    # a slot or a property comes before the namespace; a ``cached_property`` comes after it
    is_data = _type_entry(type(entry), "__set__") is not _MISSING
    value = _read_storage(entry, obj) if is_data else None
    if value is not None:
        return value
    namespace = _own_namespace(obj)
    if namespace is _UNREADABLE:
        return _UNREADABLE
    if namespace is not None:
        # A custom instance dictionary can override get() too. Class namespaces are built-in mapping proxies.
        lookup = partial(dict.get, namespace) if issubclass(type(namespace), dict) else namespace.get
        value = lookup(name, _MISSING)
        # a stored ``None`` is an answer, for example of a ``cached_property`` that found nothing
        if value is not _MISSING:
            return value
    return _UNREADABLE if issubclass(type(entry), cached_property) else None


def _inner_schedules(obj: object, outer: DeprecationConfig, subject: str) -> tuple[DeprecationConfig, ...]:
    """Return every distinct schedule of a deeper stacked layer of *obj*, outermost first.

    Wrapped links are followed even when a decorator omits metadata or copies a schedule; a copy (the same
    configuration object again, as ``functools.wraps`` leaves it) is no schedule of its own and is listed once. A
    proxy links to its ``wrapped`` source, which is the inner proxy of a stacked class deprecation. That source's
    metadata is read from its own storage, so neither the proxy, its condition nor a lookup hook of the source runs.
    Metadata or a link that only an application hook could read (see :func:`_stored_value`) is reported as an omission
    of *subject*, and such a link ends the walk.

    Examples:
        >>> from deprecate import TargetMode, deprecated
        >>> @deprecated(TargetMode.ARGS_REMAP, args_mapping={"old_arg": "new_arg"}, deprecated_in="2", remove_in="3.0")
        ... @deprecated(target=TargetMode.NOTIFY, deprecated_in="1.0", remove_in="2.0")
        ... def old(old_arg=None, new_arg=None) -> None: ...
        >>> [config.remove_in for config in _inner_schedules(old, get_deprecation_config(old), "pkg.old")]
        ['2.0']

    """
    schedules: list[DeprecationConfig] = []
    seen: set[int] = set()
    while obj is not None and id(obj) not in seen:
        seen.add(id(obj))
        # A bound method stores its wrapper links and deprecation metadata on the underlying function.
        if type(obj) is types.MethodType:
            obj = obj.__func__
        # Mirror get_deprecation_config's legacy fallback without dispatching attribute hooks on a wrapped object.
        inner = _stored_value(obj, _DEPRECATION_CONFIG_ATTR)
        if inner is not _UNREADABLE and not issubclass(type(inner), DeprecationConfig):
            inner = _stored_value(obj, _LEGACY_DEPRECATED_ATTR)
        # a schedule of its own: neither the outer one nor one already listed, which a copying decorator repeats
        if issubclass(type(inner), DeprecationConfig) and inner is not outer and all(inner is not s for s in schedules):
            schedules.append(cast(DeprecationConfig, inner))
        # a proxy knows its source; any other layer stores a link
        is_proxy = issubclass(type(obj), _DeprecatedProxy)
        obj = cast(_DeprecatedProxy, obj).wrapped if is_proxy else _stored_value(obj, "__wrapped__")
        # by identity, because an equality check could run a hook of the wrapped object
        if inner is _UNREADABLE or obj is _UNREADABLE:
            _report_omission(subject=subject, reason=_INNER_DEPRECATION)
    return tuple(schedules)


def _pep702_message(obj: Any) -> Optional[str]:  # noqa: ANN401
    """Return the message of an object deprecated only by ``warnings.deprecated``/``typing_extensions.deprecated``.

    PEP 702 records nothing but the message string on ``__deprecated__``. An object that also carries pyDeprecate
    metadata (the documented stacking pattern) is a pyDeprecate wrapper and yields ``None`` here. Every object is
    checked on its own ``__dict__`` only, so neither a subclass that inherits ``__deprecated__`` through the MRO nor an
    instance that reaches it through its deprecated class is reported.

    Examples:
        >>> import typing_extensions
        >>> @typing_extensions.deprecated("Use `new_func` instead.")
        ... def old_func() -> None: ...
        >>> _pep702_message(old_func)
        'Use `new_func` instead.'
        >>> @typing_extensions.deprecated("Use `NewCallable` instead.", category=None)
        ... class OldCallable:
        ...     def __call__(self) -> None: ...
        >>> _pep702_message(OldCallable), _pep702_message(OldCallable())
        ('Use `NewCallable` instead.', None)
        >>> _pep702_message(len) is None
        True

    """
    if not callable(obj) or _has_deprecation_meta(obj):
        return None
    message = _own_attribute(obj, "__deprecated__")
    return message if isinstance(message, str) else None


def _descriptor_kind(obj: Any) -> Optional[str]:  # noqa: ANN401
    """Return the descriptor kind that API-type classification distinguishes, or ``None`` for any other member.

    Examples:
        >>> _descriptor_kind(classmethod(len)), _descriptor_kind(staticmethod(len)), _descriptor_kind(len)
        ('classmethod', 'staticmethod', None)

    """
    if isinstance(obj, classmethod):
        return "classmethod"
    if isinstance(obj, staticmethod):
        return "staticmethod"
    return None


def _descriptor_pep702_message(obj: Any) -> Optional[str]:  # noqa: ANN401
    """Return the message of the first PEP 702-only callable behind ``obj``, peeking through descriptors.

    Examples:
        >>> import typing_extensions
        >>> @typing_extensions.deprecated("Use `new` instead.")
        ... def old() -> None: ...
        >>> _descriptor_pep702_message(staticmethod(old))
        'Use `new` instead.'
        >>> _descriptor_pep702_message(staticmethod(len)) is None
        True

    """
    messages = map(_pep702_message, _descriptor_underlying_callables(obj))
    return next((item for item in messages if item is not None), None)


def _pep702_row(
    obj: Any,  # noqa: ANN401
    module_name: str,
    qualified_name: str,
    message: str,
    *,
    member_name: Optional[str] = None,
) -> DeprecationWrapperInfo:
    """Build the row for ``obj``, whose PEP 702 ``message`` the caller already looked up once.

    ``api_type`` names the shape exactly as for a pyDeprecate wrapper (``callable``, ``class``, ``class method``,
    ``staticmethod``, ...); the mechanism is marked by ``pep702_message``, which is a string here (possibly empty) and
    ``None`` on every pyDeprecate row.

    """
    source_file, source_line = _source_location(obj)
    info = DeprecationWrapperInfo(
        module=module_name,
        function=qualified_name,
        deprecated_info=DeprecationConfig(name=qualified_name.rsplit(".", 1)[-1]),
        pep702_message=message,
        source_file=source_file,
        source_line=source_line,
    )
    api_type = _classify_wrapper_api_type(obj, info, member_name=member_name, descriptor_kind=_descriptor_kind(obj))
    return replace(info, api_type=api_type)


def _descriptor_underlying_callables(obj: Any) -> tuple[Any, ...]:  # noqa: ANN401
    """Return the underlying callable(s) from a descriptor, or a 1-tuple of *obj* for plain callables.

    Centralises the descriptor-unwrapping logic shared by the member scan and
    :func:`_scan_class` so each descriptor type is handled in exactly one place.

    Args:
        obj: A raw class member — may be a ``classmethod``, ``staticmethod``, ``property``,
            ``cached_property``, or a plain callable.

    Returns:
        A tuple of the underlying callable objects.  Empty when ``obj`` is a ``cached_property``
        with no ``func`` attribute (degenerate case).

    Examples:
        >>> import warnings
        >>> _descriptor_underlying_callables(classmethod(warnings.warn))  # doctest: +ELLIPSIS
        (<built-in function warn>,)
        >>> _descriptor_underlying_callables(staticmethod(warnings.warn))
        (<built-in function warn>,)

    """
    if isinstance(obj, (classmethod, staticmethod)):
        return (obj.__func__,)
    if isinstance(obj, property):
        return tuple(a for a in (obj.fget, obj.fset, obj.fdel) if a is not None)
    if isinstance(obj, cached_property):
        func = getattr(obj, "func", None)
        return (func,) if func is not None else ()
    return (obj,)


def _scan_class_member(
    obj: Any,  # noqa: ANN401
    module_name: str,
    qualified: str,
    attr_name: str,
    *,
    bindings: Optional[dict[str, Any]] = None,
) -> Optional[DeprecationWrapperInfo]:
    """Scan one class member for pyDeprecate metadata, peeking through its descriptor.

    ``bindings`` maps every member name of the class to its value, with a ``staticmethod``/``classmethod`` resolved to
    the callable it wraps, so a self-targeting class proxy bound both under an alias and under its wrapped class's own
    name keeps the self-reference finding on the alias, plain or descriptor-wrapped.

    """
    if isinstance(obj, (classmethod, staticmethod)):
        kind = _descriptor_kind(obj)
        return _scan_callable(
            obj.__func__, module_name, qualified, member_name=attr_name, descriptor_kind=kind, bindings=bindings
        )
    if isinstance(obj, property):
        _prop_accessor = next(
            (c for c in _descriptor_underlying_callables(obj) if _has_deprecation_meta(c)),
            None,
        )
        if _prop_accessor is None:
            return None
        result = _scan_callable(_prop_accessor, module_name, qualified, member_name=attr_name)
        # Inner-order ``@property @deprecated``: a *plain* ``property`` (not ``_DeprecatedProperty``)
        # whose ``fget`` is deprecation-wrapped. Only ``fget`` warns; any setter/deleter rebound
        # afterwards is built from the plain ``property`` base and stays silent. Flag every such
        # wrapper (getter-only included) since the canonical form is outer ``@deprecated(...) @property``.
        if (
            result is not None
            and not isinstance(obj, _DeprecatedProperty)
            and obj.fget is not None
            and _has_deprecation_meta(obj.fget)
        ):
            result = replace(result, inner_order_property=True)
        return result
    if isinstance(obj, cached_property):
        return _scan_callable(obj.func, module_name, qualified, member_name=attr_name)
    return _scan_callable(obj, module_name, qualified, member_name=attr_name, bindings=bindings)


#: Hooks ``warnings.deprecated`` / ``typing_extensions.deprecated`` install on a class they decorate with a warning
#: category (the default), each stamped with the class's own message; the class row already reports that deprecation.
_PEP702_CLASS_HOOKS = frozenset({"__new__", "__init_subclass__"})


def _pep702_member_names(cls: Any) -> frozenset[str]:  # noqa: ANN401
    """Return the names of the members ``cls`` defines itself that may carry their own PEP 702 marker.

    Static member listing walks the whole MRO, so without this filter a subclass would repeat every PEP 702-deprecated
    method of its bases (a one-field pydantic model yields a row per deprecated ``BaseModel`` method). Inherited members
    are reported on the class that defines them. When ``cls`` is itself PEP 702-deprecated, the ``__new__`` and
    ``__init_subclass__`` hooks the decorator installed are left out too: they carry the class's own message. A hook
    with a message of its own, as on a ``category=None`` class that deprecates it explicitly, stays in.

    Examples:
        >>> import typing_extensions
        >>> @typing_extensions.deprecated("Use `NewCls` instead.")
        ... class OldCls: ...
        >>> {"__new__", "__init_subclass__", "__deprecated__"} <= set(vars(OldCls))
        True
        >>> {"__new__", "__init_subclass__"} & _pep702_member_names(OldCls)
        set()
        >>> @typing_extensions.deprecated("Use `NewCls` instead.", category=None)
        ... class OwnHook:
        ...     @typing_extensions.deprecated("Do not subclass.", category=None)
        ...     def __init_subclass__(cls, **kwargs): ...
        >>> sorted({"__new__", "__init_subclass__"} & _pep702_member_names(OwnHook))
        ['__init_subclass__']

    """
    members = _own_namespace(cls)
    names = frozenset(members)
    class_message = _pep702_message(cls)
    if class_message is None:
        return names
    installed = {
        name for name in _PEP702_CLASS_HOOKS & names if _descriptor_pep702_message(members[name]) == class_message
    }
    return names - installed


def _member_defined_in_other_package(obj: Any, module_name: str) -> bool:  # noqa: ANN401
    """Return True when the PEP 702-deprecated callable behind class member ``obj`` is defined in another package.

    A class can re-expose a dependency's deprecated helper (``alias = staticmethod(helper)``); that deprecation belongs
    to the dependency, exactly as for a module-level import (see :func:`_defined_in_other_package`).

    Examples:
        >>> import json
        >>> import typing_extensions
        >>> @typing_extensions.deprecated("Use `new` instead.", category=None)
        ... def old() -> None: ...
        >>> _member_defined_in_other_package(staticmethod(old), "json.decoder")
        True
        >>> _member_defined_in_other_package(staticmethod(old), __name__)
        False

    """
    owner = next((c for c in _descriptor_underlying_callables(obj) if _pep702_message(c) is not None), None)
    return owner is not None and _defined_in_other_package(owner, module_name)


def _stored_module(cls: type) -> Optional[str]:
    """Return the module name Python stored on a class, or ``None`` when it stored none.

    A class that ``type(...)`` creates in a namespace without ``__name__``, as ``exec`` in a new dict is, has none. The
    built-in descriptor reads the stored name, so no metaclass hook of the audited package runs.

    Examples:
        >>> _stored_module(inspect.Signature)
        'inspect'
        >>> namespace = {}
        >>> exec("Bare = type('Bare', (), {})", namespace)
        >>> _stored_module(namespace["Bare"]) is None
        True

    """
    try:
        module = type.__dict__["__module__"].__get__(cls)
    except AttributeError:
        return None
    return module if isinstance(module, str) else None


def _defining_module(obj: Any) -> Any:  # noqa: ANN401
    """Return the ``__module__`` of *obj*, for a class the stored one, so that no metaclass hook runs.

    Examples:
        >>> _defining_module(inspect.Signature), _defining_module(inspect.signature), _defining_module(3)
        ('inspect', 'inspect', None)

    """
    return _stored_module(obj) if issubclass(type(obj), type) else getattr(obj, "__module__", None)


def _nested_class_names(
    cls: type,
    members: Sequence[tuple[str, Any]],
    module_name: str,
    exclude: Sequence[str],
) -> dict[int, str]:
    """Choose one public binding for each class defined directly inside an owner in the MRO."""
    mro = type.__dict__["__mro__"].__get__(cls)
    namespaces: list[Mapping[str, Any]] = []
    for base in mro:
        namespace = _own_namespace(base)
        if not isinstance(namespace, Mapping):
            owner = type.__dict__["__name__"].__get__(cls)
            _report_omission(subject=f"{module_name}.{owner}", reason="cannot read class namespace")
            return {}
        namespaces.append(namespace)

    names: dict[int, str] = {}
    for attr, binding in members:
        # Check lexical ownership on the original class, but claim the binding callers actually see.
        obj = _innermost_source(binding) if issubclass(type(binding), _DeprecatedProxy) else binding
        if attr.startswith("_") or not issubclass(type(obj), type):
            continue
        # A metaclass attribute alone is not a binding on the scanned class.
        if not any(attr in namespace for namespace in namespaces):
            continue
        module = _stored_module(obj)
        # skip classes without a module name, from another package, or from an excluded module
        if module is None or not _same_top_package(module, module_name) or _is_excluded(module, exclude):
            continue
        name = type.__dict__["__name__"].__get__(obj)
        qualified = type.__dict__["__qualname__"].__get__(obj)
        # A subclass can rebind a base's nested class. Its defining parent need not own the public alias.
        if not any(
            module == _stored_module(base) and qualified == f"{type.__dict__['__qualname__'].__get__(base)}.{name}"
            for base in mro
        ):
            continue
        # prefer the binding named like the class, otherwise keep the first binding seen
        if attr == name or id(binding) not in names:
            names[id(binding)] = attr
    return names


def _field_layers(cls: type) -> tuple[_Layer, ...]:
    """Read only local field declarations, ignoring unrelated application attributes of the same name."""
    layers = _own_attribute(cls, "_field_layers")
    if type(layers) is tuple and all(type(layer) is _Layer for layer in layers):
        return layers
    return ()


def _field_bases(
    cls: type, module_name: str, module_classes: Optional[frozenset[int]], listed: Collection[int] = ()
) -> Iterator[type]:
    """Find field declarations that have no public class binding in the scanned module.

    *listed* holds the ``id`` of every layer that has its rows already; a base with no other layer is left out.

    """
    for base in type.__dict__["__mro__"].__get__(cls)[1:]:
        # Public bases have their own scan even when they sort after the subclass.
        layers = _field_layers(base)
        if all(id(layer) in listed for layer in layers) or (module_classes is not None and id(base) in module_classes):
            continue
        # Leave other modules' public declarations to their own scan.
        owner = _stored_module(base)
        name = type.__dict__["__name__"].__get__(base)
        if (owner != module_name or module_classes is None) and not name.startswith("_"):
            continue
        # Shadowed names cannot carry the private schedule. Leave it available for another public sibling.
        hidden = {
            old
            for layer in layers
            for old, descriptor in layer.descriptors.items()
            if _type_entry(cls, old) is not descriptor
        }
        if hidden:
            _report_omission(subject=f"{owner}.{name}", reason=f"shadowed field aliases: {', '.join(sorted(hidden))}")
            continue
        yield base


def _scan_fields(
    cls: type,
    module_name: str,
    cls_name: str,
    members: list[tuple[str, Any]],
    only: Optional[set[str]],
    *,
    claimed: bool,
    module_classes: Optional[frozenset[int]],
    seen: Optional[set[int]],
) -> tuple[list[DeprecationWrapperInfo], list[tuple[str, Any]]]:
    """Report each field declaration once and leave unrelated descriptors for ordinary member inspection.

    The class owns the schedule even before an initializer is prepared. Accessor signatures describe reads and writes,
    not constructor arguments, so validating them as argument-remapping wrappers would report false errors.

    """
    if _type_entry(cls, "_field_layers") is _MISSING:
        return [], members
    rows: list[DeprecationWrapperInfo] = []
    # A second module binding repeats the class's own aliases as well as inherited ones.
    mro = type.__dict__["__mro__"].__get__(cls)
    owners = [cls] if claimed else []
    if claimed and seen is not None:
        # a private class, scanned last and by member name, must not report a shadowed declaration that has its rows
        listed = seen if only is not None else ()
        owners.extend(_field_bases(cls=cls, module_name=module_name, module_classes=module_classes, listed=listed))
    # Claim only schedules. A later public class binding still owns its nested classes and PEP 702 rows.
    layers = {
        layer: owner for owner in owners for layer in _field_layers(owner) if seen is None or id(layer) not in seen
    }
    if seen is not None:
        seen.update(id(layer) for layer in layers)
    # Suppress only the original descriptors. A replacement keeps its own schedule on every binding.
    aliases = {
        old
        for base in mro
        for layer in _field_layers(base)
        if layer not in layers
        for old, descriptor in layer.descriptors.items()
        if _type_entry(cls, old) is descriptor
    }
    for layer, owner in layers.items():
        source_file, source_line = _source_location(owner)
        # A pre-existing deprecated getter keeps its own config and source location in the ordinary scan.
        generated = {old for old in layer.mapping if layer.owns_alias(_type_entry(cls, old))}
        aliases.update(generated)
        # Method names are shared across layers. Old names identify the schedule even after reordering.
        layer_names = tuple(sorted(layer.mapping))
        for name in ("__init__", "__setstate__", *sorted(generated)):
            if only is not None and name not in only:
                continue
            # Only the constructor remaps arguments. The state hook and properties operate on stored attributes.
            api_type = _classify_member_api_type(member_name=name, descriptor_kind=None, has_mapping=name == "__init__")
            rows.append(
                DeprecationWrapperInfo(
                    module=module_name,
                    function=f"{cls_name}.{name}",
                    deprecated_info=layer.config,
                    api_type=api_type,
                    source_file=source_file,
                    source_line=source_line,
                    _field_aliases=() if name in generated else layer_names,
                )
            )
    return rows, [(name, value) for name, value in members if name not in aliases]


class _FieldClaim(NamedTuple):
    """A class deprecated in place that may list the field declarations of its private bases.

    Attributes:
        cls: The class behind the proxy.
        name: Name the proxy is reported under.
        module_classes: The classes with a public binding of their own, as for :func:`_scan_class`.
        reason: Why the served share of the class is not settled. The claim then lists nothing and only reports the
            declarations that no other class lists.
        scan: The member scan of the class, given with *reason*.

    """

    cls: type
    name: str
    module_classes: Optional[frozenset[int]]
    reason: Optional[str] = None
    scan: Optional[Callable[..., list[DeprecationWrapperInfo]]] = None


def _defer_claim(unclaimed: Optional[list[_FieldClaim]], claim: _FieldClaim, *, eligible: bool) -> None:
    """Keep *claim* for :func:`_claim_private_fields` when it is *eligible* and the scan collects claims at all."""
    if eligible and unclaimed is not None:
        unclaimed.append(claim)


def _claim_private_fields(claim: _FieldClaim, module_name: str, seen: set[int]) -> list[DeprecationWrapperInfo]:
    """Report the private field declarations that only a class deprecated in place still serves.

    Runs after every ordinary class of the module, which lists a declaration it shares with such a class. The class's
    own declarations are already reported with its members.

    """
    if claim.scan is not None:
        # the class's own declarations are already judged, so only an inherited one that no class listed counts
        own_rows = claim.scan()
        if claim.reason and any(row not in own_rows for row in claim.scan(seen=set(seen))):
            _report_omission(subject=f"{module_name}.{claim.name}", reason=claim.reason)
        return []
    own = {id(layer) for layer in _field_layers(claim.cls)}
    claimed = seen | own
    try:
        rows, _ = _scan_fields(
            claim.cls,
            module_name,
            claim.name,
            members=[],
            only=None,
            claimed=True,
            module_classes=claim.module_classes,
            seen=claimed,
        )
    except Exception as exc:
        # A metaclass hook of the audited package can raise any error; one class must not end the audit of the others.
        _report_omission(subject=f"{module_name}.{claim.name}", reason=f"cannot inspect class members: {exc!r}")
        return []
    # the class can also be bound under its own name elsewhere, which then lists its own declarations again
    seen.update(claimed - own)
    return rows


def _scan_class(
    cls: Any,  # noqa: ANN401
    module_name: str,
    cls_name: str,
    include_pep702: bool = False,
    *,
    module_classes: Optional[frozenset[int]] = frozenset(),
    exclude: Sequence[str] = (),
    only: Optional[set[str]] = None,
    claim_fields: bool = True,
    seen: Optional[set[int]] = None,
    unclaimed: Optional[list[_FieldClaim]] = None,
) -> list[DeprecationWrapperInfo]:
    """Scan class members, peeking through descriptors.

    With ``include_pep702`` a PEP 702 marker counts only on a member the class defines itself (see
    :func:`_pep702_member_names`). Field migrations belong to their declaring class. Other pyDeprecate members include
    inherited bindings either way. ``only`` limits the scan to the members a replacing proxy still serves, and
    ``unclaimed`` collects the nested classes behind a proxy that may still list a private field declaration (see
    :func:`_proxy_members`).

    """
    results: list[DeprecationWrapperInfo] = []
    try:
        members = _getmembers_static_compat(cls)
        if only is not None:
            members = [(name, value) for name, value in members if name in only]
        # Private field declarations may need a public subclass to expose their schedules.
        results, members = _scan_fields(
            cls, module_name, cls_name, members, only, claimed=claim_fields, module_classes=module_classes, seen=seen
        )
        # map nested classes to one binding only for a claimed module-level class; a nested scan goes no deeper
        nested_names = _nested_class_names(cls, members, module_name, exclude) if module_classes is not None else {}
        # Ownership first: only these names are ever probed for a PEP 702 marker, so an opt-in scan never inspects the
        # dozens of members every class inherits from ``object`` and its bases.
        pep702_names = _pep702_member_names(cls) if include_pep702 else frozenset()
    except Exception as exc:
        # A metaclass hook of the audited package can raise any error; one class must not end the audit of the others.
        _report_omission(subject=f"{module_name}.{cls_name}", reason=f"cannot inspect class members: {exc!r}")
        return results
    # A proxy aliased under another member name is a rename only while the class's own name does not hold it too.
    # A ``staticmethod``/``classmethod`` binding holds its proxy one level down, so it is compared by that proxy.
    bindings = {
        name: value.__func__ if isinstance(value, (classmethod, staticmethod)) else value for name, value in members
    }
    for attr_name, obj in members:
        # Looked up once per owned member; the private-member gate and the row below share it.
        pep702_message = _descriptor_pep702_message(obj) if attr_name in pep702_names else None
        if pep702_message is not None and _member_defined_in_other_package(obj, module_name):
            pep702_message = None
        if (
            # skip private helpers and dunders; keep ``__init__``, and any private member that is itself deprecated
            attr_name.startswith("_")
            and attr_name != "__init__"
            # a descriptor keeps the metadata on the callable it wraps, not on itself
            and not (
                any(_has_deprecation_meta(func) for func in _descriptor_underlying_callables(obj))
                or pep702_message is not None
            )
        ):
            continue
        nested = nested_names.get(id(obj)) == attr_name
        # A public module binding already reports the nested proxy itself as well as its members.
        nested_proxy = nested and issubclass(type(obj), _DeprecatedProxy)
        if nested_proxy and module_classes is not None and id(obj) in module_classes:
            continue
        qualified = f"{cls_name}.{attr_name}"
        result = _scan_class_member(obj, module_name, qualified, attr_name, bindings=bindings)
        if result is None and pep702_message is not None:
            result = _pep702_row(obj, module_name, qualified, pep702_message, member_name=attr_name)
        if result is not None:
            results.append(result)
        # descend once into a nested class that has no module-level binding, under its chosen attribute name
        if not nested or module_classes is None or id(_innermost_source(obj)) in module_classes:
            continue
        # below a class proxy, a nested class lists the declarations of its private bases last, as the proxy itself does
        _defer_claim(unclaimed, _FieldClaim(obj, qualified, None), eligible=not nested_proxy and seen is None)
        nested_rows = (
            _proxy_members(obj, result, attr_name in pep702_names, exclude, module_classes=None, unclaimed=unclaimed)
            if nested_proxy and result is not None
            else _scan_class(obj, module_name, qualified, attr_name in pep702_names, module_classes=None, seen=seen)
        )
        results.extend(nested_rows)
    return results


def _reexport_module(obj: Any) -> Optional[str]:  # noqa: ANN401
    """Return the defining module of a non-proxy deprecated wrapper, for re-export attribution.

    ``functools.wraps`` preserves ``__module__`` on ``@deprecated`` functions, so a wrapper re-exported through another
    package's ``__init__`` still reports the module it was defined in and can be attributed there rather than counted
    once per importing module.

    Proxies (:class:`~deprecate.proxy._DeprecatedProxy`) have no reliable defining module — normal lookup returns the
    proxy class's own ``__module__`` and the wrapped object commonly lives in a different module than where the proxy
    was created — so this returns ``None`` for them and the caller falls back to id-based dedup.

    Examples:
        >>> _reexport_module(len)
        'builtins'

    """
    if isinstance(obj, _DeprecatedProxy):
        return None
    return _defining_module(obj)


def _same_top_package(mod_a: str, mod_b: str) -> bool:
    """Return True when ``mod_a`` and ``mod_b`` share the same top-level package.

    Examples:
        >>> _same_top_package("pkg.a", "pkg.b.c"), _same_top_package("pkg.a", "other.a")
        (True, False)

    """
    return mod_a.split(".")[0] == mod_b.split(".")[0]


def _defined_in_other_package(obj: Any, mod_name: str) -> bool:  # noqa: ANN401
    """Return True when ``obj`` names a defining module outside the top-level package of ``mod_name``.

    Gates PEP 702-only rows: importing a deprecated helper from a dependency is routine, and that deprecation belongs to
    the dependency. A missing or non-string ``__module__`` cannot be attributed anywhere, so it never counts as foreign.

    Examples:
        >>> import json
        >>> _defined_in_other_package(json.dumps, "my_package.utils")
        True
        >>> _defined_in_other_package(json.dumps, "json.decoder")
        False

    """
    defining_module = _defining_module(obj)
    return isinstance(defining_module, str) and not _same_top_package(defining_module, mod_name)


def _should_skip_reexported_wrapper(
    obj: Any,  # noqa: ANN401
    mod_name: str,
    attribute_to_defining_module: bool,
) -> bool:
    """Return True when a re-exported wrapper should be attributed elsewhere.

    That is the case when the wrapper was defined in a different module of the same top-level package than the one
    being scanned, and *attribute_to_defining_module* asks to report it there instead.

    Examples:
        >>> _should_skip_reexported_wrapper(len, "builtins.extra", True)
        True
        >>> _should_skip_reexported_wrapper(len, "builtins.extra", False)
        False
        >>> _should_skip_reexported_wrapper(len, "builtins", True)
        False

    """
    if not attribute_to_defining_module:
        return False
    defining_module = _reexport_module(obj)
    return defining_module is not None and defining_module != mod_name and _same_top_package(defining_module, mod_name)


def _claim_wrapper(
    obj: Any,  # noqa: ANN401
    mod_name: str,
    attribute_to_defining_module: bool,
    seen: set[int],
) -> bool:
    """Return True — and mark ``obj`` seen — when this module is where ``obj`` should be reported.

    Examples:
        >>> seen = set()
        >>> _claim_wrapper(len, "builtins", True, seen), _claim_wrapper(len, "builtins", True, seen)
        (True, False)

    """
    if _should_skip_reexported_wrapper(obj, mod_name, attribute_to_defining_module) or id(obj) in seen:
        return False
    seen.add(id(obj))
    return True


def _claim_class_members(cls: Any, name: str, seen: set[int], canonical: frozenset[int]) -> bool:  # noqa: ANN401
    """Claim a class's field declarations, nested classes and PEP 702 members under one public binding.

    One class bound under two names in a module (``ShortName = LongName``) owns one set of members, reported once, as
    :func:`_claim_wrapper` does for a top-level symbol. The binding named like the class (``cls.__name__``) wins, so
    the rows read ``LongName.*`` whatever the alphabetical scan order; a class with no such binding in the module
    (every public name is an alias) falls back to the first name scanned. ``canonical`` holds the ``id`` of every class
    that has a binding named like itself. The negative id keeps this claim apart from the class-row claim, which is
    keyed on ``id(cls)`` itself.

    Examples:
        >>> class Sample: ...
        >>> seen = set()
        >>> _claim_class_members(Sample, "Sample", seen, frozenset([id(Sample)]))
        True
        >>> _claim_class_members(Sample, "Sample", seen, frozenset([id(Sample)]))
        False
        >>> _claim_class_members(Sample, "Alias", set(), frozenset([id(Sample)]))
        False

    """
    if name != type.__dict__["__name__"].__get__(cls) and id(cls) in canonical:
        return False
    key = -id(cls)
    if key in seen:
        return False
    seen.add(key)
    return True


def _wrapper_own_name(obj: Any) -> Optional[str]:  # noqa: ANN401
    """Return the name a deprecated wrapper reports as its own (``__name__``), or ``None`` when it has no reliable one.

    ``functools.wraps`` keeps the decorated function's name on a ``@deprecated`` wrapper, so the binding that carries it
    is the one a reader expects the finding to name. A proxy (:class:`~deprecate.proxy._DeprecatedProxy`) answers
    ``__name__`` from the object it wraps or forwards to, which is not its own, so it has none; neither does an object
    without a string ``__name__``.

    Examples:
        >>> _wrapper_own_name(len)
        'len'
        >>> _wrapper_own_name(object()) is None
        True

    """
    if isinstance(obj, _DeprecatedProxy):
        return None
    name = getattr(obj, "__name__", None)
    return name if isinstance(name, str) else None


def _canonical_wrapper_ids(members: Sequence[tuple[str, Any]]) -> frozenset[int]:
    """Return the ``id`` of every deprecated wrapper that has a public binding named like itself.

    A wrapper kept under a second public name (``old = new``-style aliases) is otherwise reported under whichever name
    sorts first, so adding an unrelated alias would rename its finding id. The binding named like the wrapper wins; a
    wrapper without one (a private ``__name__``, a proxy) is not in the set and keeps the first name scanned.

    """
    return frozenset(
        id(obj)
        for name, obj in members
        if not name.startswith("_")
        and not inspect.ismodule(obj)
        and _has_deprecation_meta(obj)
        and name == _wrapper_own_name(obj)
    )


def _proxy_source_names(proxy: _DeprecatedProxy) -> tuple[Optional[set[str]], Optional[str]]:
    """Determine which names one proxy serves from its source without invoking a condition or lookup hook."""
    config = proxy._dep
    target = config.target
    skip_if = proxy._cfg.skip_if
    missing = object()
    only, reason = _served_source_names(
        replaces=target is not proxy.wrapped and _is_replacement_target(target=target),
        skip_if=True if skip_if is True else (None if callable(skip_if) else False),
        # the proxy answers its own attributes, such as ``wrapped``, before it falls back to the source
        fallback_keys={
            key
            for key, redirect in (config.attrs_mapping or {}).items()
            if redirect is None and inspect.getattr_static(type(proxy), key, missing) is missing
        },
        lacks_key=lambda key: inspect.getattr_static(target, key, missing) is missing,
    )
    # A dynamic replacement can provide a warn-only key even when static lookup found no binding.
    if only and (
        inspect.getattr_static(type(target), "__getattr__", None) is not None
        or not inspect.ismethoddescriptor(inspect.getattr_static(type(target), "__getattribute__"))
    ):
        return set(), reason or "dynamic replacement attributes may shadow source members"
    return only, reason


def _proxy_member_names(layers: Sequence[_DeprecatedProxy]) -> tuple[Optional[set[str]], Optional[str]]:
    """Return the source members every layer still serves (``None`` for all) and why that is not settled.

    A rename in one layer of a stack that also replaces the source can send any name anywhere, so it is not followed: no
    member counts as served, and the reason turns the hidden ones into a gap.

    """
    only: Optional[set[str]] = None
    reason = None
    renames = False
    for layer in layers:
        served, unsettled = _proxy_source_names(layer)
        # A permanent replacement hides every member, regardless of conditions on other layers.
        if served == set() and unsettled is None:
            return set(), None
        reason = reason or unsettled
        if served is not None:
            only = served if only is None else only & served
        elif layer._cfg.skip_if is not True:
            renames = renames or any(redirect is not None for redirect in (layer._cfg.attrs_mapping or {}).values())
    if only is not None and renames:
        return set(), reason or _STACKED_RENAME
    return only, reason


def _proxy_members(
    obj: object,
    info: DeprecationWrapperInfo,
    include_pep702: bool,
    exclude: Sequence[str],
    *,
    module_classes: Optional[frozenset[int]] = frozenset(),
    unclaimed: Optional[list[_FieldClaim]] = None,
) -> list[DeprecationWrapperInfo]:
    """Inspect source members the proxy still serves without calling the proxy or its condition.

    ``module_classes`` holds the classes whose members the module-level scan already reads directly, so a nested class
    of the source that is also bound at module level is reported once, under that binding. A nested proxy passes
    ``None`` to keep the scan one level deep. ``unclaimed`` receives a class that still serves every member, and the
    classes nested in it, so the module scan can list the field declarations of their private bases there once no
    ordinary class has done so.

    """
    if not issubclass(type(obj), _DeprecatedProxy):
        return []
    *layers, wrapped = _proxy_sources(obj)
    if not issubclass(type(wrapped), type):
        return []
    module = _stored_module(wrapped)
    if module is None:
        _report_omission(subject=f"{info.module}.{info.function}", reason="cannot identify proxy source module")
        return []
    if not _same_top_package(module, info.module) or _is_excluded(modname=module, exclude=exclude):
        return []

    try:
        only, reason = _proxy_member_names(layers)
    except Exception as exc:
        # A metaclass hook of the replacement can raise any error, as one of the scanned class can.
        only, reason = set(), f"cannot inspect replacement members: {exc!r}"
    scan = partial(
        _scan_class,
        cls=wrapped,
        module_name=info.module,
        cls_name=info.function,
        include_pep702=include_pep702,
        module_classes=module_classes,
        exclude=exclude,
    )
    # the class itself comes before the classes nested in it, which the scan of its members adds
    _defer_claim(unclaimed, _FieldClaim(wrapped, info.function, module_classes), eligible=only is None)
    rows = [] if only is not None and not only else scan(only=only, unclaimed=unclaimed)
    # An unsettled reason matters only when the source has deprecations beyond the reported ones, which are a subset.
    # A base without a public binding leaves its declarations to this class, unless another subclass lists them.
    if reason and (len(scan()) > len(rows) or (unclaimed is None and len(scan(seen=set())) > len(rows))):
        _report_omission(subject=f"{info.module}.{info.function}", reason=reason)
    elif reason and unclaimed is not None:
        unclaimed.append(_FieldClaim(wrapped, info.function, module_classes, reason=reason, scan=scan))
    return rows


def _defines_class(obj: Any, mod_name: str) -> bool:  # noqa: ANN401
    """Return whether *obj* is a class defined in module *mod_name*, one whose members the module scan reads directly.

    Examples:
        >>> _defines_class(inspect.Signature, "inspect"), _defines_class(inspect.Signature, "os")
        (True, False)
        >>> _defines_class(len, "builtins")
        False

    """
    return issubclass(type(obj), type) and _stored_module(obj) == mod_name


class _PrivateBinding(NamedTuple):
    """A deprecated wrapper bound under a private module-level name, kept until every public name had first claim."""

    obj: Any
    module: str
    name: str
    #: Whether the scan may list the wrapper here, or only when its defining module binds it under no name.
    owned: bool
    bindings: Optional[dict[str, Any]]
    module_classes: frozenset[int]


class _PrivateClass(NamedTuple):
    """A class no public name of its module leads to, whose own deprecated members no other class may list."""

    cls: type
    module: str
    name: str


class _PrivateNames:
    """What the modules of one scan bind privately, listed only after every public name had first claim."""

    def __init__(self) -> None:
        self.wrappers: dict[int, _PrivateBinding] = {}
        self.classes: dict[int, _PrivateClass] = {}
        #: The ``id`` of every class behind a module-level proxy. Its proxy decides which members callers still reach,
        #: and the class goes away together with it.
        self.proxied: set[int] = set()
        #: Functions and classes marked only with ``warnings.deprecated``, with their message.
        self.pep702: dict[int, tuple[Any, str, str, str]] = {}
        #: The ``id`` of every function or class a member leads to, with the module and dotted name its row would have.
        self.held: dict[int, set[tuple[str, str]]] = {}


def _best_private_name(obj: Any, bindings: Iterable[tuple[str, Any]], own: str) -> str:  # noqa: ANN401
    """Return the name of *bindings* that best names *obj*: its *own* name, else the first one that holds it."""
    names = [name for name, value in bindings if value is obj]
    return own if own in names else names[0]


def _class_namespace(cls: type) -> list[tuple[str, Any]]:
    """Return what *cls* itself stores, sorted by name and read without a metaclass hook.

    ``type(name, bases, namespace)`` accepts a key that is no string, which names no attribute.

    """
    namespace = type.__dict__["__dict__"].__get__(cls)
    return sorted(((name, value) for name, value in namespace.items() if type(name) is str), key=itemgetter(0))


def _collect_private_classes(
    members: Sequence[tuple[str, Any]], *, mod_name: str, public: frozenset[int], private: _PrivateNames
) -> None:
    """Record the classes that only a private module-level name leads to, and every class behind a proxy.

    Classes nested in another class are audited under public names only.

    """
    for key, cls in {id(obj): obj for _, obj in members if _defines_class(obj, mod_name)}.items():
        if key not in public:
            name = _best_private_name(cls, members, own=type.__dict__["__name__"].__get__(cls))
            private.classes.setdefault(key, _PrivateClass(cls, mod_name, name))
    private.proxied.update(id(_innermost_source(obj)) for _, obj in members if issubclass(type(obj), _DeprecatedProxy))


def _collect_held_symbols(obj: Any, mod_name: str, outer: str, held: dict[int, set[tuple[str, str]]]) -> None:  # noqa: ANN401
    """Record what the members of a class lead to, as ``outer.member``, with one level of nested classes.

    A ``warnings.deprecated`` symbol that a listed member already reports needs no second row under its private name.

    """
    members = _served_members(obj)
    nested = [(f"{outer}.{name}.{inner}", value) for name, cls in members for inner, value in _served_members(cls)]
    for name, value in [*((f"{outer}.{name}", value) for name, value in members), *nested]:
        for func in _stored_callables(value):
            held.setdefault(id(func), set()).add((mod_name, name))


def _served_members(obj: Any) -> list[tuple[str, Any]]:  # noqa: ANN401
    """Return the members of a class or of the class behind a proxy, inherited ones included, and none for the rest."""
    cls = _innermost_source(obj) if issubclass(type(obj), _DeprecatedProxy) else obj
    if not issubclass(type(cls), type):
        return []
    # the order is missing for an unused C extension type on Python 3.9
    bases = reversed(type.__dict__["__mro__"].__get__(cls) or (object,))
    return list({name: value for base in bases for name, value in _class_namespace(base)}.items())


def _stored_callables(obj: Any) -> tuple[Any, ...]:  # noqa: ANN401
    """Return what a class member wraps, or the member itself, without running any attribute hook.

    Unlike :func:`_descriptor_underlying_callables` it goes by the real type and reads storage, because ``isinstance``
    runs a dynamic ``__class__`` of a lazy member, and a descriptor subclass can compute what it wraps. Such a value is
    left out.

    Examples:
        >>> _stored_callables(classmethod(len)), _stored_callables(3)
        ((<built-in function len>,), (3,))

    """
    kind = type(obj)
    if issubclass(kind, (classmethod, staticmethod)):
        names = ("__func__",)
    elif issubclass(kind, property):
        names = ("fget", "fset", "fdel")
    elif issubclass(kind, cached_property):
        names = ("func",)
    else:
        return (obj,)
    values = [_stored_value(obj, name) for name in names]
    return tuple(value for value in values if value is not None and value is not _UNREADABLE)


def _stores_deprecation_meta(obj: Any) -> bool:  # noqa: ANN401
    """Tell whether *obj* is a deprecated wrapper without running any attribute hook of it.

    A private name often holds a lazy backend or cache that loads itself on first use, which an audit must not trigger.

    Examples:
        >>> from deprecate import deprecated
        >>> _stores_deprecation_meta(deprecated(deprecated_in="1.0", remove_in="2.0")(lambda: None))
        True
        >>> _stores_deprecation_meta(len), _stores_deprecation_meta(inspect)
        (False, False)

    """
    if issubclass(type(obj), types.ModuleType):
        return False
    return issubclass(type(obj), _DeprecatedProxy) or any(
        issubclass(type(_stored_value(obj, attr)), DeprecationConfig)
        for attr in (_DEPRECATION_CONFIG_ATTR, _LEGACY_DEPRECATED_ATTR)
    )


#: Objects whose attributes the scan can read without running code of the audited package.
_READABLE_KINDS = (types.FunctionType, type(lru_cache(len)), type, _DeprecatedProxy)


def _private_wrapper(obj: Any) -> Any:  # noqa: ANN401
    """Return the deprecated wrapper a private name leads to, or ``None``, without running any attribute hook.

    That is the object itself, the function of a bound method, or the function an object such as a registered task
    stores as ``__wrapped__``. An object of a class this library does not know can run code on every read, so it is
    never the answer itself, even when it copied the metadata of the function.

    Examples:
        >>> from deprecate import deprecated
        >>> class Service:
        ...     @deprecated(deprecated_in="1.0", remove_in="2.0")
        ...     def old(self) -> None: ...
        >>> _private_wrapper(Service().old) is Service.old, _private_wrapper(len) is None
        (True, True)

    """
    followed: set[int] = set()
    while obj is not None and id(obj) not in followed:
        followed.add(id(obj))
        kind = type(obj)
        if issubclass(kind, (types.MethodType, classmethod, staticmethod)):
            # from storage, because a subclass can answer a normal read with its own code
            obj = _stored_value(obj, "__func__")
        elif issubclass(kind, _READABLE_KINDS) and _stores_deprecation_meta(obj):
            return obj
        else:
            obj = _stored_value(obj, "__wrapped__")
    return None


def _runs_code_when_read(obj: Any) -> bool:  # noqa: ANN401
    """Tell whether reading an attribute or the class of *obj* can run Python code of the audited package.

    Examples:
        >>> class Lazy:
        ...     __class__ = property(lambda self: int)
        >>> _runs_code_when_read(Lazy()), _runs_code_when_read("text")
        (True, False)

    """
    kind = type(obj)
    if issubclass(kind, (*_READABLE_KINDS, types.ModuleType)):
        return False
    hooks = (_type_entry(kind, "__getattribute__"), _type_entry(kind, "__getattr__"))
    return _type_entry(kind, "__class__") is not _type_entry(object, "__class__") or any(
        issubclass(type(hook), types.FunctionType) for hook in hooks
    )


def _foreign_holder(obj: Any, mod_name: str) -> Optional[tuple[str, bool]]:  # noqa: ANN401
    """Name another top-level package that holds the wrapper under a private name of *mod_name*, and if it owns it.

    ``from dependency import old as _old`` is a private import: the deadline is the dependency's to meet. Where the
    wrapped object comes from does not settle it, because a wrapper this package puts around a dependency's function or
    class names the dependency too. So another package must hold the same schedule object, in one of its loaded modules
    or, for a class member, where the dotted name leads. ``functools.wraps`` copies that object, so a shim around a
    dependency's wrapper counts as the dependency's. The package that the wrapped object names is the owner; for any
    other one the question stays open. An instance proxy names no package and stays listed.

    """
    source = _innermost_source(obj) if issubclass(type(obj), _DeprecatedProxy) else obj
    if source is not obj and not issubclass(type(source), type):
        return None
    origin = _defining_module(source)
    if not isinstance(origin, str) or _same_top_package(origin, mod_name):
        return None
    config = get_deprecation_config(obj)

    def _is_same(value: Any) -> bool:  # noqa: ANN401
        """Compare by schedule, also through a task object that only stores its function."""
        # a class that is no proxy carries no schedule, and its metaclass may run code
        wrapper = None if issubclass(type(value), type) else _private_wrapper(value)
        return wrapper is not None and get_deprecation_config(wrapper) is config

    owner = origin.split(".")[0]
    holder: Any = sys.modules.get(origin)
    is_class = issubclass(type(source), type)
    path = type.__dict__["__qualname__"].__get__(source) if is_class else getattr(source, "__qualname__", "")
    for part in str(path).split("."):
        holder = _own_attribute(holder, part)
        if issubclass(type(holder), (classmethod, staticmethod)):
            holder = _stored_value(holder, "__func__")
        if _is_same(holder):
            return owner, True
        # go on inside the class behind a proxy
        holder = _innermost_source(holder) if issubclass(type(holder), _DeprecatedProxy) else holder
    packages = {
        name.split(".")[0]
        for name, module in list(sys.modules.items())
        if not _same_top_package(name, mod_name) and any(_is_same(value) for value in _module_values(module))
    }
    if owner in packages:
        return owner, True
    return (min(packages), False) if packages else None


def _module_values(module: object) -> list[Any]:
    """Return what *module* stores, or nothing for a stand-in object in ``sys.modules``, whose hooks must not run."""
    if not issubclass(type(module), types.ModuleType):
        return []
    namespace = _own_namespace(module)
    return [] if namespace is None or namespace is _UNREADABLE else list(namespace.values())


def _private_rank(binding: _PrivateBinding) -> tuple[bool, bool]:
    """Rank a private binding: the defining module first, then the name equal to the wrapper's ``__name__``."""
    return binding.owned, binding.name == _wrapper_own_name(binding.obj)


def _keep_private_binding(private: dict[int, _PrivateBinding], found: _PrivateBinding) -> None:
    """Record a private binding of a wrapper, unless a better one is known.

    The defining module wins over an importing one, then the name equal to the wrapper's ``__name__``, then the first
    one scanned, so an alias or an import never renames the row.

    """
    known = private.get(id(found.obj))
    if known is None or _private_rank(found) > _private_rank(known):
        private[id(found.obj)] = found


def _wrapper_rows(
    obj: Any,  # noqa: ANN401
    *,
    mod_name: str,
    name: str,
    include_members: bool,
    include_pep702: bool,
    exclude: Sequence[str],
    module_classes: frozenset[int],
    bindings: Optional[dict[str, Any]],
    unclaimed: Optional[list[_FieldClaim]],
) -> list[DeprecationWrapperInfo]:
    """Return the row of one module-level wrapper and, for a proxy, those of its source class's members."""
    result = _scan_callable(obj, mod_name, name, bindings=bindings)
    if result is None:
        return []
    # with member scanning on, add the proxied source class's member rows, leaving nested classes the module scan
    # owns to that scan
    source_rows = (
        _proxy_members(
            obj=obj,
            info=result,
            include_pep702=include_pep702,
            exclude=exclude,
            module_classes=module_classes,
            unclaimed=unclaimed,
        )
        if include_members
        else []
    )
    return [result, *source_rows]


def _collect_private_member(
    obj: Any,  # noqa: ANN401
    *,
    mod_name: str,
    name: str,
    attribute_to_defining_module: bool,
    include_pep702: bool,
    bindings: Optional[dict[str, Any]],
    module_classes: frozenset[int],
    private: _PrivateNames,
) -> None:
    """Keep the deprecated object behind a private module-level name for the end of the scan.

    A wrapper or marker that another top-level package owns is left to that package.

    """
    wrapper = _private_wrapper(obj)
    if wrapper is None and _stores_deprecation_meta(obj):
        _report_omission(subject=f"{mod_name}.{name}", reason="cannot read the deprecated function behind this object")
        return
    if wrapper is not None:
        holder = _foreign_holder(wrapper, mod_name)
        if holder is None:
            owned = not _should_skip_reexported_wrapper(wrapper, mod_name, attribute_to_defining_module)
            binding = _PrivateBinding(wrapper, mod_name, name, owned, bindings, module_classes)
            _keep_private_binding(private.wrappers, binding)
        elif not holder[1]:
            # that package wrapped an object of a third one, or imports the private name itself, as a test module does
            _report_omission(
                subject=f"{mod_name}.{name}",
                reason=f"package `{holder[0]}` holds the same wrapper; its owner is unknown",
            )
        return
    # only a function or a class can hold a marker, and it is read from storage, so nothing behind the name wakes up
    if not include_pep702 or not issubclass(type(obj), (types.FunctionType, type)):
        return
    message = _own_attribute(obj, "__deprecated__")
    if (
        isinstance(message, str)
        and not _defined_in_other_package(obj, mod_name)
        and not _should_skip_reexported_wrapper(obj, mod_name, attribute_to_defining_module)
    ):
        private.pep702.setdefault(id(obj), (obj, mod_name, name, message))


def _scan_module_member(
    obj: Any,  # noqa: ANN401
    *,
    mod_name: str,
    name: str,
    include_members: bool,
    attribute_to_defining_module: bool,
    deferred: dict[int, tuple[Any, str, str]],
    exclude: Sequence[str],
    seen: set[int],
    include_pep702: bool = False,
    canonical_classes: frozenset[int] = frozenset(),
    module_classes: frozenset[int] = frozenset(),
    canonical_wrappers: frozenset[int] = frozenset(),
    bindings: Optional[dict[str, Any]] = None,
    unclaimed: Optional[list[_FieldClaim]] = None,
    private: Optional[_PrivateNames] = None,
) -> list[DeprecationWrapperInfo]:
    """Scan one module member for deprecated wrappers or nested class members.

    A wrapper under a private name gets no row yet: it is added to *private*, because a module scanned later may still
    give it a public name.

    """
    if name.startswith("_"):
        if private is not None:
            _collect_private_member(
                obj,
                mod_name=mod_name,
                name=name,
                attribute_to_defining_module=attribute_to_defining_module,
                include_pep702=include_pep702,
                bindings=bindings,
                module_classes=module_classes,
                private=private,
            )
        return []
    if inspect.ismodule(obj):
        return []
    if _has_deprecation_meta(obj):
        # An alias of a wrapper that is also bound under its own name leaves it to that binding, so the row (and the
        # finding id built from it) never depends on which alias sorts first.
        if id(obj) in canonical_wrappers and name != _wrapper_own_name(obj):
            return []
        # Keep a fallback when the defining module exposes the wrapper only under a private name.
        if _should_skip_reexported_wrapper(obj, mod_name, attribute_to_defining_module):
            deferred.setdefault(id(obj), (obj, mod_name, name))
            return []
        if id(obj) in seen:
            return []
        seen.add(id(obj))
        return _wrapper_rows(
            obj,
            mod_name=mod_name,
            name=name,
            include_members=include_members,
            include_pep702=include_pep702,
            exclude=exclude,
            module_classes=module_classes,
            bindings=bindings,
            unclaimed=unclaimed,
        )
    results: list[DeprecationWrapperInfo] = []
    pep702_message = _descriptor_pep702_message(obj) if include_pep702 else None
    # A PEP 702 symbol imported from another top-level package is that package's deprecation; drop it whatever the
    # re-export attribution mode (pyDeprecate rows above keep their long-standing behaviour).
    if (
        pep702_message is not None
        and not _defined_in_other_package(obj, mod_name)
        and _claim_wrapper(obj, mod_name, attribute_to_defining_module, seen)
    ):
        results.append(_pep702_row(obj, mod_name, name, pep702_message))
    # descend into a class only when asked to, and only into one defined here, not one imported from elsewhere
    if include_members and _defines_class(obj=obj, mod_name=mod_name):
        # Ordinary pyDeprecate members retain their one-per-binding behavior.
        claimed = _claim_class_members(cls=obj, name=name, seen=seen, canonical=canonical_classes)
        results.extend(
            _scan_class(
                cls=obj,
                module_name=mod_name,
                cls_name=name,
                include_pep702=include_pep702 and claimed,  # PEP 702 rows only under the claiming binding
                claim_fields=claimed,
                seen=seen,
                module_classes=module_classes if claimed else None,  # nested classes only under the claiming binding
                exclude=exclude,
                unclaimed=unclaimed,
            )
        )
    return results


# Inspect only after imports finish, leaving imported application code in the live type view.
@_static_type_view
def _scan_module(
    mod: Any,  # noqa: ANN401
    *,
    include_members: bool,
    seen: set[int],
    deferred: dict[int, tuple[Any, str, str]],
    private: Optional[_PrivateNames] = None,
    exclude: Sequence[str],
    attribute_to_defining_module: bool = True,
    include_pep702: bool = False,
) -> list[DeprecationWrapperInfo]:
    """Scan a single module for deprecated functions and class members.

    ``seen`` accumulates ``id()`` of every wrapper already recorded across the whole :func:`find_deprecation_wrappers`
    run so a re-exported wrapper (the same object bound in more than one module) is reported once, not once per
    importing module.

    When ``attribute_to_defining_module`` is True (the default), wrappers whose ``__module__`` differs from ``mod_name``
    but belongs to the same top-level package are skipped — they will be counted when the recursive walk reaches their
    defining submodule.  Pass False when the defining submodule will not be visited (package scanned with
    ``recursive=False``) so that re-exports visible on the public surface are not silently dropped.

    """
    results: list[DeprecationWrapperInfo] = []

    # Pre-loop: if the module itself is deprecated (via deprecated_module()), record it first.
    # Use __dict__.get to avoid triggering foreign PEP 562 __getattr__ hooks on third-party modules.
    if get_deprecation_config(mod) is not None:
        results.append(_scan_module_meta(mod))

    try:
        members = _getmembers_static_compat(mod)
    except (AttributeError, TypeError, ImportError, RuntimeError, OSError) as exc:
        _report_omission(subject=mod.__name__, reason=f"cannot inspect module members: {exc!r}")
        return results

    mod_name = mod.__name__ if hasattr(mod, "__name__") else str(mod)
    # Prefer the class's own name when claiming nested classes and PEP 702 members.
    canonical_classes = frozenset(
        id(obj)
        for name, obj in members
        # a public class bound under its own name, read without a metaclass hook
        if not name.startswith("_") and issubclass(type(obj), type) and name == type.__dict__["__name__"].__get__(obj)
    )
    canonical_wrappers = _canonical_wrapper_ids(members)
    # Public proxies also own their members. A foreign plain class is skipped here, so its owner still descends.
    module_classes = frozenset(
        id(obj)
        for name, obj in members
        if not name.startswith("_") and (issubclass(type(obj), _DeprecatedProxy) or _defines_class(obj, mod_name))
    )
    bindings = dict(members)
    unclaimed: list[_FieldClaim] = []
    for name, obj in members:
        results.extend(
            _scan_module_member(
                obj=obj,
                mod_name=mod_name,
                name=name,
                include_members=include_members,
                attribute_to_defining_module=attribute_to_defining_module,
                seen=seen,
                include_pep702=include_pep702,
                deferred=deferred,
                exclude=exclude,
                canonical_classes=canonical_classes,
                module_classes=module_classes,
                canonical_wrappers=canonical_wrappers,
                bindings=bindings,
                unclaimed=unclaimed,
                private=private,
            )
        )
    if private is not None and include_members:
        _collect_private_classes(members, mod_name=mod_name, public=module_classes, private=private)
        for name, obj in members if include_pep702 else ():
            _collect_held_symbols(obj, mod_name, name, held=private.held)
    # what stays unlisted is known only after every claim that can list a declaration
    for claim in sorted(unclaimed, key=lambda claim: claim.reason is not None):
        results.extend(_claim_private_fields(claim, module_name=mod_name, seen=seen))
    return results


def _configs(rows: Iterable[DeprecationWrapperInfo]) -> set[int]:
    """Return the ``id`` of every configuration the rows list, each wrapper's own and those of its inner layers."""
    return {id(config) for row in rows for config in (row.deprecated_info, *row._inner_schedules)}


def _without_inner_rows(
    rows: Sequence[DeprecationWrapperInfo], schedules: Sequence[Collection[int]]
) -> list[DeprecationWrapperInfo]:
    """Drop each of the *rows* whose *schedules* another row answers for together with its own.

    A private class can hold a function that a class scanned later wraps again. Only the finished list shows that, and
    the result must not depend on the order of the names.

    Examples:
        >>> _without_inner_rows(["_A.run", "_Z.run", "_B.run"], [{1}, {1, 2}, {3}])
        ['_Z.run', '_B.run']

    """
    stacks = [set(keys) for keys in schedules if len(keys) > 1]
    return [row for row, keys in zip(rows, schedules) if not keys or not any(set(keys) < stack for stack in stacks)]


def _hides_all_members(obj: Any) -> bool:  # noqa: ANN401
    """Tell whether the proxy *obj* surely serves no member of the class it wraps, so the scan reads none."""
    *layers, _ = _proxy_sources(obj)
    try:
        only, reason = _proxy_member_names(layers)
    except Exception:
        # a metaclass hook of the replacement can raise any error, which settles nothing
        return False
    return only is not None and not only and not reason


def _private_proxy_rows(
    proxies: Mapping[int, _PrivateBinding],
    *,
    covered: set[int],
    replaced: Collection[int],
    include_members: bool,
    include_pep702: bool,
    exclude: Sequence[str],
    seen: set[int],
) -> list[DeprecationWrapperInfo]:
    """List the private proxies with the members they serve, and add the schedules they answer for to *covered*.

    A proxy whose schedule is in *replaced* is left out with its members. One that is merely in *covered* is an
    attribute of some class: that row answers for the proxy alone, so its members are listed here.

    The member scan reads attributes, so a class that holds an object with code behind them is a gap instead.

    """
    results: list[DeprecationWrapperInfo] = []
    for key, found in proxies.items():
        if id(get_deprecation_config(found.obj)) in replaced:
            continue
        seen.add(key)
        unclaimed: list[_FieldClaim] = []
        lazy = [name for name, value in _served_members(found.obj) if _runs_code_when_read(value)]
        # a lazy member is out of reach when a replacement hides every member of the class
        lazy = [] if lazy and _hides_all_members(found.obj) else lazy
        if include_members and lazy:
            reason = f"member `{lazy[0]}` can run code when it is read; class members are not audited"
            _report_omission(subject=f"{found.module}.{found.name}", reason=reason)
        rows = _wrapper_rows(
            found.obj,
            mod_name=found.module,
            name=found.name,
            include_members=include_members and not lazy,
            include_pep702=include_pep702,
            exclude=exclude,
            module_classes=found.module_classes,
            bindings=found.bindings,
            unclaimed=unclaimed,
        )
        rows = [row for row in rows if id(row.deprecated_info) not in covered]
        covered |= _configs(rows)
        results.extend(rows)
        for claim in unclaimed:
            results.extend(_claim_private_fields(claim, module_name=found.module, seen=seen))
    return results


@_static_type_view
def _scan_private_bindings(
    private: _PrivateNames,
    *,
    listed: Sequence[DeprecationWrapperInfo],
    visited: set[str],
    include_members: bool,
    include_pep702: bool,
    exclude: Sequence[str],
    seen: set[int],
) -> list[DeprecationWrapperInfo]:
    """List the wrappers that no scanned module binds publicly under their best private name.

    A wrapper that a row in *listed* already covers stays out: it is a class member, or an inner layer whose schedule
    the outer row carries. The private rows cover each other the same way, in this order: proxies with their members,
    members of private classes, then functions, the best name of each first.

    """
    results: list[DeprecationWrapperInfo] = []
    audited = [row for row in listed if not _is_excluded(row.module, exclude)]
    covered = _configs(audited)
    # a module-level proxy lists the members it still serves of the class below it, which a class attribute does not
    replaced = _configs(row for row in audited if "." not in row.function)
    candidates = {
        key: found
        for key, found in private.wrappers.items()
        if key not in seen
        and id(get_deprecation_config(found.obj))
        not in (replaced if issubclass(type(found.obj), _DeprecatedProxy) else covered)
        # an import of a wrapper whose defining module the scan never reached is left out, as a public one is
        and (found.owned or _reexport_module(found.obj) in visited)
        and not _wraps_excluded_class(found.obj, exclude)
    }
    layers: dict[int, set[int]] = {}
    for found in candidates.values():
        # only the layers below the wrapper: its own configuration must not hide it
        own = cast(DeprecationConfig, get_deprecation_config(found.obj))
        inner = {id(config) for config in _inner_schedules(found.obj, own, f"{found.module}.{found.name}")}
        layers.setdefault(id(own), set()).update(inner)
    # wrappers whose links form a loop are each other's layers, so none of them hides another before one has a row
    lower = {key for own, inner in layers.items() for key in inner if own not in layers.get(key, ())}
    covered |= lower
    replaced |= lower
    proxies = {key: found for key, found in candidates.items() if issubclass(type(found.obj), _DeprecatedProxy)}
    results.extend(
        _private_proxy_rows(
            proxies,
            covered=covered,
            replaced=replaced,
            include_members=include_members,
            include_pep702=include_pep702,
            exclude=exclude,
            seen=seen,
        )
    )
    hidden: list[tuple[str, Any, str]] = []
    results.extend(
        _private_class_rows(private, covered=covered, include_pep702=include_pep702, seen=seen, hidden=hidden)
    )
    for key, found in sorted(candidates.items(), key=lambda item: _private_rank(item[1]), reverse=True):
        if key in proxies or id(get_deprecation_config(found.obj)) in covered:
            continue
        seen.add(key)
        row = _scan_callable(found.obj, found.module, found.name, bindings=found.bindings)
        if row is not None:
            covered |= _configs([row])
            results.append(row)
    results = _without_inner_rows(results, [_configs([row]) for row in results])
    # only now is it known which schedules no row lists
    for subject, wrapper, reason in hidden:
        if wrapper is None or id(get_deprecation_config(wrapper)) not in covered:
            _report_omission(subject=subject, reason=reason)
    marked = {
        (row.module, row.function)
        for row in [*listed, *results]
        if row.pep702_message is not None and not _is_excluded(row.module, exclude)
    }
    for key, (obj, module_name, name, message) in private.pep702.items():
        if key not in seen and marked.isdisjoint(private.held.get(key, ())):
            seen.add(key)
            results.append(_pep702_row(obj, module_name, name, message))
    return results


def _wraps_excluded_class(obj: Any, exclude: Sequence[str]) -> bool:  # noqa: ANN401
    """Tell whether *obj* is a proxy of a class from an excluded module, which only a public name brings back."""
    source = _innermost_source(obj) if issubclass(type(obj), _DeprecatedProxy) else None
    return issubclass(type(source), type) and _is_excluded(_stored_module(cast(type, source)) or "", exclude)


def _own_deprecated_names(found: _PrivateClass, include_pep702: bool, hidden: list[tuple[str, Any, str]]) -> set[str]:
    """Return the members the class itself declares deprecated, judged from storage so that no lazy member wakes up.

    A member that only an object of an unknown class leads to goes to *hidden*, with the wrapper inside if it can be
    read and the reason for a gap. So does a wrapper of unknown owner. A member taken from another package's class is
    left to that package.

    """
    layers = _field_layers(found.cls)
    # a field rename is listed under the old names and the two hooks it installs, wherever the class stores them
    names = {name for layer in layers for name in layer.mapping} | ({"__init__", "__setstate__"} if layers else set())
    for name, value in _class_namespace(found.cls):
        funcs = _stored_callables(value)
        # the member scan would read a descriptor with attribute hooks through them
        is_hooked = _runs_code_when_read(value)
        readable = [] if is_hooked else [func for func in funcs if issubclass(type(func), _READABLE_KINDS)]
        holders = [_foreign_holder(func, found.module) for func in readable if _stores_deprecation_meta(func)]
        # a pyDeprecate wrapper carries the PEP 702 marker too, but its owner is settled already
        unowned = [func for func in readable if not _stores_deprecation_meta(func)]
        if None in holders or (
            include_pep702 and any(isinstance(_own_attribute(func, "__deprecated__"), str) for func in unowned)
        ):
            names.add(name)
            continue
        subject = f"{found.module}.{found.name}.{name}"
        for package, is_owner in filter(None, holders):
            if not is_owner:
                hidden.append((subject, None, f"package `{package}` holds the same wrapper; its owner is unknown"))
        for func in funcs:
            # a readable one is settled above
            if not is_hooked and issubclass(type(func), _READABLE_KINDS):
                continue
            wrapper = _private_wrapper(func)
            if wrapper is not None or _stores_deprecation_meta(func):
                hidden.append((subject, wrapper, "the object around the method is not read"))
    return names


def _private_class_rows(
    private: _PrivateNames,
    *,
    covered: set[int],
    include_pep702: bool,
    seen: set[int],
    hidden: list[tuple[str, Any, str]],
) -> list[DeprecationWrapperInfo]:
    """List the deprecated members that a private class itself defines and no other row covers.

    A public subclass or proxy lists what it serves, so only a member that none of them shows is left. A member belongs
    to the class that defines it, which is why bases come first and nothing inherited is repeated.

    """
    results: list[DeprecationWrapperInfo] = []
    # a base has a shorter resolution order than its subclasses
    classes = [found for key, found in private.classes.items() if key not in private.proxied]
    for found in sorted(classes, key=lambda found: len(type.__dict__["__mro__"].__get__(found.cls))):
        only = _own_deprecated_names(found, include_pep702=include_pep702, hidden=hidden)
        if not only:
            continue
        rows = _scan_class(
            found.cls,
            found.module,
            found.name,
            include_pep702,
            module_classes=None,
            only=only,
            seen=seen,
        )
        rows = [row for row in rows if id(row.deprecated_info) not in covered]
        covered |= _configs(rows)
        results.extend(rows)
    return results


def _is_excluded(modname: str, exclude: Sequence[str]) -> bool:
    """Return True if *modname* or any package above it matches one of the *exclude* glob patterns.

    Patterns are :func:`fnmatch.fnmatchcase` globs over the full dotted module name; a pattern that matches a
    package excludes its whole subtree, so ``"pkg.tests"`` covers ``pkg.tests.fixtures`` too.

    Examples:
        >>> _is_excluded("pkg.tests.fixtures", ["pkg.tests"])
        True
        >>> _is_excluded("pkg.legacy_api", ["*.legacy*"])
        True
        >>> _is_excluded("pkg.core", ["pkg.tests", "*._*"])
        False

    """
    parts = modname.split(".")
    prefixes = [".".join(parts[:end]) for end in range(1, len(parts) + 1)]
    return any(fnmatch.fnmatchcase(prefix, pattern) for prefix in prefixes for pattern in exclude)


#: Submodules skipped for failing to import (or ``<package>.*`` for a walk that stopped early) -> the reason, while
#: :func:`_collect_skipped_modules` runs.
_SKIPPED_MODULES: ContextVar[Optional[dict[str, str]]] = ContextVar("_SKIPPED_MODULES", default=None)


@contextmanager
def _collect_skipped_modules() -> Iterator[dict[str, str]]:
    """Record every submodule a scan inside the block skips because importing it raised, or never reaches.

    The ``audit: skipped`` warning is no reliable signal for a caller that must report the gap: the audited package
    runs inside the scan and can silence it with its own filters (``warnings.filterwarnings("ignore")`` in its
    ``__init__``), as can ``PYTHONWARNINGS=ignore``. This record bypasses :mod:`warnings` entirely, so the CLI can
    always print it. The warning itself is still emitted for library callers.

    A recursive walk that stops early is recorded under ``<package>.*``, since the package's own wrappers were audited
    but the submodules after the stop were not. A failed path probe adds the path after the wildcard so separate
    entries in a split package do not overwrite each other's omissions.

    Yields:
        Mapping of skipped module name (or ``<package>.*`` for a stopped walk) to the reason, filled while the block
        runs: the ``repr`` of the import error, or ``submodule walk stopped early: <repr>``. The first reason
        recorded for a name is kept.

    """
    collected: dict[str, str] = {}
    token = _SKIPPED_MODULES.set(collected)
    try:
        yield collected
    finally:
        _SKIPPED_MODULES.reset(token)


def _status(path: Path) -> Optional[os.stat_result]:
    """Return the status of what *path* leads to, or ``None`` when nothing is there.

    An access error is raised for the caller to report. ``Path.is_dir`` and ``Path.is_file`` hide it since Python 3.14.

    Examples:
        >>> stdlib = Path(inspect.__file__).parent
        >>> stat.S_ISDIR(_status(stdlib).st_mode), _status(stdlib / "no_such_module")
        (True, None)

    """
    try:
        return path.stat()
    except OSError as exc:
        # a missing entry, a file used as a directory, or a link that leads only to itself
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return None
        raise


def _has_kind(path: Path, kind: Callable[[int], bool]) -> bool:
    """Return whether *path* leads to an entry of *kind*, a mode predicate of :mod:`stat`, raising an access error.

    Examples:
        >>> module = Path(inspect.__file__)
        >>> _has_kind(module, kind=stat.S_ISREG), _has_kind(module.parent, kind=stat.S_ISREG)
        (True, False)
        >>> _has_kind(module, kind=stat.S_ISDIR), _has_kind(module.parent, kind=stat.S_ISDIR)
        (False, True)

    """
    status = _status(path)
    return status is not None and kind(status.st_mode)


def _is_regular_child(directory: Path, name: str) -> bool:
    """Return whether *directory* holds a regular package or module *name*, which import prefers over a namespace.

    Every supported module suffix counts: source, bytecode and extension modules alike.

    Examples:
        >>> stdlib = Path(inspect.__file__).parent
        >>> _is_regular_child(directory=stdlib, name="inspect"), _is_regular_child(directory=stdlib, name="json")
        (True, True)
        >>> _is_regular_child(directory=stdlib, name="no_such_module")
        False

    """
    # a package initializer inside the child, or a module file named like it, in any supported suffix
    return any(
        _has_kind(directory / name / f"__init__{suffix}", kind=stat.S_ISREG)
        or _has_kind(directory / f"{name}{suffix}", kind=stat.S_ISREG)
        for suffix in all_suffixes()
    )


def _importable_name(path: Path) -> Optional[str]:
    """Return the name under which import finds *path*, a package directory or a module file, or ``None``.

    Examples:
        >>> [_importable_name(Path(name)) for name in ("plugins", "api.py", "data.txt", "__pycache__", "my-tool.py")]
        ['plugins', 'api', None, None, None]

    """
    # getmodulename removes the full extension suffix, including an interpreter tag on a compiled module.
    name = path.name if path.name.isidentifier() else inspect.getmodulename(path.name)
    return name if name and name.isidentifier() and name != "__pycache__" else None


#: Maximum directory listings per namespace child, including sibling links with distinct exclusion patterns.
_MAX_NAMESPACE_DIRECTORIES = 1000


class _SearchLimitError(Exception):
    """Raised by :func:`_holds_module` when the directory limit stops its search before an answer."""


def _holds_module(child: Path, package: str, exclude: Sequence[str]) -> bool:
    """Return whether directory *child* holds, at any depth, a module importable under *package* and not excluded.

    Source, bytecode and extension modules all count; a bytecode cache directory never does. Directory links are
    followed as import does, except back into a directory on the way to the link. Raise :class:`_SearchLimitError`
    when the directory limit prevents another listing, so the caller reports the folder as not fully searched.

    Examples:
        >>> _holds_module(child=Path(inspect.__file__).parent / "json", package="json", exclude=[])
        True
        >>> _holds_module(child=Path(inspect.__file__).parent / "json", package="json", exclude=["json.*"])
        True
        >>> _holds_module(child=Path(inspect.__file__).parent / "json", package="json", exclude=["json"])
        False

    """
    # Path.rglob suppresses directory listing errors. Visit directories explicitly so each failure is visible.
    start = child.stat()
    pending = [(child, package, frozenset({(start.st_dev, start.st_ino)}))]
    listed = 0
    while pending:
        # Sibling aliases can multiply paths exponentially, but their dotted names can match different exclusions.
        if listed >= _MAX_NAMESPACE_DIRECTORIES:
            raise _SearchLimitError
        listed += 1
        directory, parent, ancestors = pending.pop()
        try:
            entries = sorted(directory.iterdir())
        except OSError as exc:
            _report_omission(subject=f"{parent}: {directory}", reason=f"cannot inspect namespace: {exc!r}")
            continue
        for path in entries:
            name = _importable_name(path)
            # an initializer is the package itself, so only a pattern that covers the package leaves it out
            if name is None or _is_excluded(parent if name == "__init__" else f"{parent}.{name}", exclude):
                continue
            # A failed stat must not cost the remaining entries their inspection.
            try:
                status = _status(path)
            except OSError as exc:
                _report_omission(subject=f"{parent}.{name}: {path}", reason=f"cannot inspect namespace: {exc!r}")
                continue
            if status is None:
                continue
            # a module file has a suffix, a package directory has none
            if name != path.name and stat.S_ISREG(status.st_mode):
                return True
            identity = (status.st_dev, status.st_ino)
            if name == path.name and stat.S_ISDIR(status.st_mode) and identity not in ancestors:
                pending.append((path, f"{parent}.{name}", ancestors | {identity}))
    return False


def _namespace_omissions(directory: Path, package: str, exclude: Sequence[str]) -> Iterator[str]:
    """Identify namespace children with importable modules missed by regular package traversal."""
    try:
        # a package path entry can be missing, or a zip archive, which holds no directory to list
        children = sorted(directory.iterdir()) if _has_kind(directory, kind=stat.S_ISDIR) else []
    except OSError as exc:
        _report_omission(subject=f"{package}.*: {directory}", reason=f"cannot inspect package path: {exc!r}")
        return
    for child in children:
        name = f"{package}.{child.name}"
        if not child.name.isidentifier() or child.name == "__pycache__" or _is_excluded(modname=name, exclude=exclude):
            continue
        # A failed stat or recursive listing must not cost the remaining siblings their inspection.
        try:
            if not _has_kind(child, kind=stat.S_ISDIR) or _is_regular_child(directory=directory, name=child.name):
                continue
            if _holds_module(child=child, package=name, exclude=exclude):
                yield name
        except _SearchLimitError:
            # Keyed by the folder, like a failed inspection, so it never hides a module found on another path entry.
            _report_omission(subject=f"{name}: {child}", reason=_NAMESPACE_LIMIT)
        except OSError as exc:
            _report_omission(subject=f"{name}: {child}", reason=f"cannot inspect namespace: {exc!r}")


def _report_namespace_omissions(locations: Sequence[Path], package: str, exclude: Sequence[str]) -> None:
    """Check all package paths for regular modules that shadow a namespace child."""
    for location in locations:
        for missing in _namespace_omissions(directory=location, package=package, exclude=exclude):
            child_name = missing.rpartition(".")[2]
            # A failed shadow check on one path says nothing about the remaining entries.
            for other in locations:
                try:
                    if other != location and _is_regular_child(directory=other, name=child_name):
                        break
                except OSError as exc:
                    _report_omission(subject=f"{package}.*: {other}", reason=f"cannot inspect package path: {exc!r}")
            else:
                _report_omission(subject=missing, reason=_NAMESPACE_CHILD)


def _walk_submodules(package: Any, exclude: Sequence[str]) -> Iterator[Any]:  # noqa: ANN401
    """Import and yield every submodule of *package* depth-first, never entering an excluded subtree.

    Replaces :func:`pkgutil.walk_packages`, which imports a package before it can be told to skip it; here the walk
    neither imports an excluded package nor descends into it (the package's own imports may still load it). Submodule
    top-level code can raise anything at import time (``RuntimeError``, ``OSError``, ``KeyError`` from env lookups,
    ...), not just ``ImportError``, and an unguarded ``__main__.py`` or script module calls ``sys.exit()``. One broken
    submodule must not abort the whole scan — and with it every audit gate built on top — so the failure is kept as a
    warning (and recorded for an active :func:`_collect_skipped_modules` block) and the walk continues with the
    remaining submodules.

    """
    # read once, since a package may set its search path to an iterator
    search_path = list(package.__path__)
    _report_namespace_omissions([Path(location) for location in search_path], package.__name__, exclude)
    for _finder, modname, ispkg in pkgutil.iter_modules(search_path, package.__name__ + "."):
        if _is_excluded(modname, exclude):
            continue
        try:
            submod = importlib.import_module(modname)
        except (Exception, SystemExit) as exc:
            collected = _SKIPPED_MODULES.get()
            if collected is not None:
                collected.setdefault(modname, repr(exc))
            warnings.warn(f"audit: skipped {modname}: {exc!r}", stacklevel=_caller_stacklevel())
            continue
        yield submod
        if ispkg and hasattr(submod, "__path__"):
            yield from _walk_submodules(submod, exclude)


def _reject_function_target(module: object) -> None:
    """Reject functions and methods that could otherwise pass for clean modules."""
    # Inspect the actual type so the scan does not run a target's attribute hooks.
    if issubclass(type(module), (types.FunctionType, types.MethodType, types.BuiltinFunctionType)):
        name = getattr(module, "__name__")
        raise TypeError(f"The audit expects a module or its dotted path, got the function `{name}`.")


def find_deprecation_wrappers(
    module: Union[Any, str],  # noqa: ANN401
    recursive: bool = True,
    include_members: bool = True,
    *,
    exclude: Optional[Sequence[str]] = None,
    include_pep702: bool = False,
) -> list[DeprecationWrapperInfo]:
    """Scan a module or package for deprecated wrappers and validate them.

    This is a development/CI tool to scan a codebase for all wrappers created with :func:`~deprecate.deprecated`,
    :func:`~deprecate.deprecated_class`, :func:`~deprecate.deprecated_instance`, or
    :func:`~deprecate.module.deprecated_module` (module-level deprecation) and validate that each wrapper
    configuration is meaningful.
    Returns comprehensive information about each deprecated wrapper including validation results that help identify
    misconfigured wrappers.

    A wrapper bound under several public names in one module is reported once, under the binding named like the wrapper
    (its ``__name__``), so an unrelated alias never renames its row; when no binding carries that name (a private
    ``__name__``, a deprecated class or instance proxy) the first public name in alphabetical order reports it. A
    wrapper that no scanned module binds under a public name is reported under its private one.

    Args:
        module: A Python module or package to scan for deprecated wrappers. Can be:
            - Imported module object (e.g., ``import my_package; find_deprecation_wrappers(my_package)``)
            - String module path (e.g., ``find_deprecation_wrappers("my_package.submodule")``)
        recursive: If True (default), recursively scan submodules. If False, only scan the top-level module.
        include_members: If True, scan members of module-level classes and one level of public nested classes.
        exclude: Glob patterns (:func:`fnmatch.fnmatchcase`) over full dotted module names, e.g.
            ``["my_package.tests", "*._legacy*"]``. The walk itself never imports a matching submodule nor
            descends into a matching package (another module importing it still loads it), and no wrapper whose
            reported ``module`` matches is included (on a
            ``recursive=False`` package scan a re-export is attributed to the package itself, so it stays).
            ``None`` (default) excludes nothing; a single string is one pattern.
        include_pep702: If True, also report functions, classes, methods and property getters deprecated **only**
            with ``warnings.deprecated`` / ``typing_extensions.deprecated`` (PEP 702). Their rows classify
            ``api_type`` by shape like any other row (``callable``, ``class``, ``class method``, ...) and hold the
            decorator's message in ``pep702_message`` — a string, possibly empty, where every pyDeprecate row has
            ``None``. Such objects carry no version schedule, so ``deprecated_info`` is empty and
            ``empty_deprecated_in`` is True; drop them (``pep702_message is not None``) before feeding the rows to
            schedule-based checks. A class member is
            reported only on the class that defines it, never again under a subclass, and the ``__new__`` /
            ``__init_subclass__`` hooks the decorator installs on a class are covered by the class row. A class bound
            under a second name (``ShortName = LongName``) lists its own PEP 702 members once, under the binding named
            like the class (``LongName``; the first name scanned when no binding is). Direct pyDeprecate member rows
            still appear under each name. A module-level
            symbol whose ``__module__`` lies in another top-level package (a deprecated helper imported from a
            dependency) is left out; one with an unknown ``__module__`` is kept. A pyDeprecate wrapper with a PEP 702
            decorator stacked on top is always a regular row. ``False`` (default) keeps every audit gate built on
            this scan unchanged.

    Returns:
        List of :class:`~deprecate.audit.DeprecationWrapperInfo` dataclasses, one per deprecated wrapper found: where
        it is defined (``module``, ``function``), its decorator metadata (``deprecated_info``) and every validation
        field its attributes document.

    Raises:
        TypeError: If ``module`` is a function or method, which has nothing to scan.

    Example:
        >>> from deprecate import find_deprecation_wrappers
        >>> from tests.collections.api_deprecated import core as my_package
        >>>
        >>> results = find_deprecation_wrappers(my_package)
        >>> print(len(results) > 0)  # Should find deprecated wrappers
        True
        >>> # Also works with string module paths
        >>> results = find_deprecation_wrappers("tests.collections.api_deprecated.core")
        >>> print(len(results) > 0)
        True

        >>> # Filter to find only problematic wrappers
        >>> problematic = [r for r in results if r.invalid_args or r.no_effect]
        >>> print(len(results) > 0)  # May or may not have problematic ones
        True

    Note:
        - Requires that the module be importable
        - Recursive scans import every submodule of the package, executing their module-level code; packages
          with heavy import-time work (GPU init, network access) make the scan correspondingly expensive
        - Skips submodules that fail to import — any exception raised by module-level code, ``SystemExit``
          included, is reported as a ``UserWarning`` (``audit: skipped <module>: ...``) and the scan continues
        - Inspects the ``__deprecation_config__`` attribute set by the :func:`~deprecate.deprecated` decorator
        - Lists a deprecated object bound only under a private name under that name, and the deprecated members of a
          private class that no public subclass or proxy lists under the private class
        - Uses static member inspection to avoid scan-time side effects from dynamic attribute access

    """
    results: list[DeprecationWrapperInfo] = []
    # Track object identity across the whole scan so a wrapper re-exported through several modules
    # (the standard packaging pattern) is recorded once, not once per importing module.
    seen: set[int] = set()

    deferred: dict[int, tuple[Any, str, str]] = {}
    private = _PrivateNames()
    # Handle string module path
    if isinstance(module, str):
        module = importlib.import_module(module)
    _reject_function_target(module)

    # Disable the attribution filter only when the top module is a package AND recursive=False.
    # In that case the submodules that own the re-exported wrappers will never be visited, so
    # skipping re-exports would silently drop them.  For single-file modules or recursive package
    # scans the old behaviour (attribute re-exports to their defining submodule) is preserved.
    _is_package = hasattr(module, "__path__")
    # a single pattern is a string too, which would otherwise be read letter by letter
    patterns = [exclude] if isinstance(exclude, str) else list(exclude or ())
    visited = {module.__name__}
    results.extend(
        _scan_module(
            mod=module,
            include_members=include_members,
            seen=seen,
            deferred=deferred,
            private=private,
            exclude=patterns,
            attribute_to_defining_module=not (_is_package and not recursive),
            include_pep702=include_pep702,
        )
    )

    if recursive and _is_package:
        try:
            for submod in _walk_submodules(module, patterns):
                visited.add(submod.__name__)
                results.extend(
                    _scan_module(
                        mod=submod,
                        include_members=include_members,
                        seen=seen,
                        deferred=deferred,
                        private=private,
                        exclude=patterns,
                        include_pep702=include_pep702,
                    )
                )
        except (OSError, ImportError) as exc:
            # ``_walk_submodules`` already warns per broken submodule import; this catches the walk itself failing
            # (unreadable package dir, a member scan triggering an import) — keep what was found, say why it stopped.
            # The submodules after the stop were never audited, so record that too — the package's own wrappers were
            # scanned, hence the ``<package>.*`` key instead of the package name, which would read as unaudited.
            collected = _SKIPPED_MODULES.get()
            if collected is not None:
                collected.setdefault(f"{module.__name__}.*", f"submodule walk stopped early: {exc!r}")
            warnings.warn(
                f"audit: submodule walk of {module.__name__} stopped early: {exc!r}", stacklevel=_caller_stacklevel()
            )

    for key, (obj, owner, alias) in deferred.items():
        # fall back to the re-export when the defining module was scanned but never bound the wrapper publicly
        if key not in seen and _reexport_module(obj=obj) in visited:
            row = _scan_callable(obj=obj, module_name=owner, qualified_name=alias)
            if row is not None:
                results.append(row)
    results.extend(
        _scan_private_bindings(
            private,
            listed=results,
            visited=visited,
            include_members=include_members,
            include_pep702=include_pep702,
            exclude=patterns,
            seen=seen,
        )
    )

    # Belt for the paths the walk does not cover — a ``deprecated_module`` entry, a per-file directory scan,
    # or the top module itself — judged by the module each wrapper is reported under.
    return [info for info in results if not _is_excluded(info.module, patterns)]


def validate_deprecation_chains(
    module: Union[Any, str],  # noqa: ANN401
    recursive: bool = True,
    include_members: bool = True,
    *,
    exclude: Optional[Sequence[str]] = None,
) -> list[DeprecationWrapperInfo]:
    """Validate that deprecated functions don't form chains with other deprecated code.

    This is a developer utility that scans a module or package for deprecated functions that form chains in two ways:

    1. **TARGET chains**: The ``target`` argument points to another deprecated callable instead of the final
       non-deprecated implementation.
    2. **STACKED chains**: Multiple ``@deprecated(target=TargetMode.ARGS_REMAP, ...)`` decorators are stacked on the
       same function with argument mappings that should be collapsed, or a callable ``target`` is itself a
       self-deprecation (``target=TargetMode.ARGS_REMAP``) requiring mapping composition.

    Both types are wasteful: wrappers should point directly to the final (non-deprecated) implementation with
    composed argument mappings.

    Detection is based purely on decorator metadata (``__deprecation_config__`` attributes) — no source-code or AST
    inspection is performed.

    Args:
        module: A Python module or package to scan for deprecation chains. Can be:
            - Imported module object (e.g., ``import my_package; validate_deprecation_chains(my_package)``)
            - String module path (e.g., ``validate_deprecation_chains("my_package.submodule")``)
        recursive: If True (default), recursively scan submodules. If False, only scan the top-level module.
        include_members: If True (default), also scan deprecated class members (methods, constructors,
            descriptors), matching :func:`~deprecate.audit.find_deprecation_wrappers`. Pass False to check
            module-level wrappers only.
        exclude: Glob patterns over full dotted module names to leave out of the scan, as in
            :func:`~deprecate.audit.find_deprecation_wrappers` (e.g. ``["my_package.tests"]``); ``None`` excludes
            nothing.

    Returns:
        List of :class:`~deprecate.audit.DeprecationWrapperInfo` where ``chain_type`` is not ``None``, i.e. every
        deprecated wrapper that forms a chain (``ChainType.TARGET`` or ``ChainType.STACKED``).

    Example:
        >>> from deprecate import validate_deprecation_chains
        >>> import tests.collections.chains as test_module
        >>>
        >>> issues = validate_deprecation_chains(test_module, recursive=False)
        >>> len(issues) > 0  # Should find chains
        True

    Note:
        - Only flags callees using the :func:`~deprecate.deprecated` decorator
        - Uses :func:`~deprecate.audit.find_deprecation_wrappers` and inspects ``chain_type`` to detect chains

    """
    wrappers = find_deprecation_wrappers(module, recursive=recursive, include_members=include_members, exclude=exclude)
    return [info for info in wrappers if info.chain_type is not None]


def validate_mapping_compatibility(
    module: Union[Any, str],  # noqa: ANN401
    recursive: bool = True,
    include_members: bool = True,
    *,
    exclude: Optional[Sequence[str]] = None,
) -> list[DeprecationWrapperInfo]:
    """Return wrappers whose ``args_mapping`` remaps deprecated names to POSITIONAL_ONLY constructor params.

    A non-empty ``args_mapping_positional_only`` on the returned ``DeprecationWrapperInfo`` identifies
    mappings whose values the proxy forwards positionally to the constructor. Use this validator for
    advisory visibility into :func:`~deprecate.proxy.deprecated_class` mappings that require positional forwarding.

    Args:
        module: A Python module or package to scan.  Accepts an imported module object or a dotted
            module path string.
        recursive: When ``True`` (default) recursively scan submodules.
        include_members: When ``True`` (default) also scan class members, so a ``deprecated_class`` proxy bound as
            a class attribute is checked too, matching :func:`~deprecate.audit.find_deprecation_wrappers`. Pass
            ``False`` to check module-level wrappers only.
        exclude: Glob patterns over full dotted module names to leave out of the scan, as in
            :func:`~deprecate.audit.find_deprecation_wrappers` (e.g. ``["my_package.tests"]``); ``None`` excludes
            nothing.

    Returns:
        List of ``DeprecationWrapperInfo`` instances whose ``args_mapping_positional_only`` field is
        non-empty. Returns an empty list when no such mappings are found.

    Examples:
        >>> from deprecate import validate_mapping_compatibility
        >>> import tests.collections.api_deprecated.core as col
        >>> results = validate_mapping_compatibility(col, recursive=False)
        >>> len(results) > 0  # DepPositionalOnly remaps to a POSITIONAL_ONLY param
        True
        >>> results[0].function
        'DepPositionalOnly'

    """
    return [
        info
        for info in find_deprecation_wrappers(
            module, recursive=recursive, include_members=include_members, exclude=exclude
        )
        if info.args_mapping_positional_only
    ]
