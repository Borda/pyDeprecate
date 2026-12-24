"""Pickle and copy instances of a class deprecated in place.

This module resolves such a class behind the proxy that took over its name, rebuilds its instances without a warning and
registers the :mod:`copyreg` reducer that writes the payloads. Copy and pickle support for the proxies themselves lives
in :mod:`deprecate.proxy.core`.

"""

import contextlib
import copyreg
import enum
import importlib
import sys
from typing import Any, Callable, Union, cast

from deprecate.proxy.core import _DeprecatedProxy, _innermost_source

__all__: list[str] = []

# ------------------------------------------------------------------
# Pickle support for instances of a class deprecated in place
#
# ``@deprecated_class`` without a replacement class rebinds the class's module-level name to the proxy. The instances
# are ordinary objects of the wrapped class, but pickle saves their class by reference and refuses it, because
# ``module.<qualname>`` is now the proxy, not the class. A ``copyreg`` reducer, keyed on the exact class, swaps that
# class reference for ``(module, qualname)`` and a rebuild helper that resolves the published proxy back to the class.
# ------------------------------------------------------------------

#: Marks a qualname part missing from its namespace while resolving a published class.
_UNRESOLVED = object()


def _published_object(root: Any, qualname: str) -> Any:  # noqa: ANN401
    """Return what *qualname* names under *root*, or :data:`_UNRESOLVED` when a part is missing or *root* is ``None``.

    Walks the namespaces (``__dict__``) rather than ``getattr`` so no lookup goes through a proxy's warning
    ``__getattr__`` or a deprecated module's attribute hook. A proxy met on the way (a nested class inside a deprecated
    host) is unwrapped to its class first; the last part is returned as found, so the caller can tell the class itself
    from a proxy that took over its name.

    Example:
        >>> import types
        >>> inner = types.SimpleNamespace(leaf=1)
        >>> _published_object(types.SimpleNamespace(inner=inner), "inner.leaf")
        1
        >>> _published_object(inner, "missing") is _UNRESOLVED
        True

    """
    found = root
    for part in qualname.split("."):
        namespace = getattr(_innermost_source(found), "__dict__", None)
        found = _UNRESOLVED if namespace is None else namespace.get(part, _UNRESOLVED)
        if found is _UNRESOLVED:
            break
    return found


def _resolve_class(module: str, qualname: str) -> type:
    """Import *module* and return the class published as *qualname*, unwrapping the proxy that holds its name.

    Only a class whose name a deprecation proxy holds is returned, the mirror of the condition
    :func:`_reduce_class_instance` checks before it writes a payload naming these helpers. Any other class is refused,
    so a restricted ``Unpickler`` that admits the rebuild helpers does not thereby admit every importable class (such
    as ``subprocess.Popen``): a payload can reach only classes deprecated in place. The module is still imported
    before the check, as pickle's own ``find_class`` would import it.

    Raises:
        AttributeError: When *module* no longer defines a class at *qualname*, or when the class there is not held by
            a deprecation proxy, so no payload written by :func:`_reduce_class_instance` can name it.

    """
    published = _published_object(importlib.import_module(module), qualname)
    cls = _innermost_source(published)
    if not isinstance(cls, type):
        raise AttributeError(f"Cannot rebuild the pickled instance: `{module}.{qualname}` no longer names a class.")
    if not isinstance(published, _DeprecatedProxy):
        raise AttributeError(
            f"Cannot rebuild the pickled instance: `{module}.{qualname}` is not a class deprecated in place, so"
            " pyDeprecate's rebuild helpers refuse it; only instances of a class whose name a deprecation proxy holds"
            " are pickled through them."
        )
    return cls


def _rebuild_class_instance(module: str, qualname: str, *args: Any) -> Any:  # noqa: ANN401
    """Recreate an instance of a class deprecated in place, without a deprecation warning.

    The pickle counterpart of :func:`copyreg.__newobj__`: *module* and *qualname* replace the class reference, which
    pickle cannot save while the proxy holds the class's name.  The import path of this function is stored in every
    such payload, so it is part of the pickle compatibility contract.

    Args:
        module: ``__module__`` of the wrapped class.
        qualname: ``__qualname__`` of the wrapped class.
        args: Positional arguments for ``__new__`` (from ``__getnewargs__``).

    """
    cls = _resolve_class(module, qualname)
    return cls.__new__(cls, *args)


def _rebuild_class_instance_ex(module: str, qualname: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:  # noqa: ANN401
    """Recreate an instance whose ``__new__`` takes keyword arguments, without a deprecation warning.

    The pickle counterpart of :func:`copyreg.__newobj_ex__`, used when the class defines ``__getnewargs_ex__``; see
    :func:`_rebuild_class_instance`.  Its import path is part of the pickle compatibility contract.

    Args:
        module: ``__module__`` of the wrapped class.
        qualname: ``__qualname__`` of the wrapped class.
        args: Positional arguments for ``__new__``.
        kwargs: Keyword arguments for ``__new__``.

    """
    cls = _resolve_class(module, qualname)
    return cls.__new__(cls, *args, **kwargs)


def _rebuild_class_call(module: str, qualname: str, *args: Any) -> Any:  # noqa: ANN401
    """Recreate an instance by calling its class, as a ``__reduce__`` that names the class itself asks.

    The counterpart of a reduction whose callable is the class, the shape :class:`BaseException` and
    :class:`collections.OrderedDict` return; see :func:`_rebuild_class_instance`.  The class is called directly rather
    than through the proxy, so no deprecation warning fires.  Its import path is part of the pickle compatibility
    contract.

    Args:
        module: ``__module__`` of the wrapped class.
        qualname: ``__qualname__`` of the wrapped class.
        args: Positional arguments for the class call.

    """
    return _resolve_class(module, qualname)(*args)


#: The default ``__newobj__`` constructors mapped to the helpers that rebuild a class deprecated in place. Look a
#: reduction's callable up by identity, never by key: the callable a ``__reduce__`` returns may be unhashable.
_REBUILDERS: dict[Any, Callable[..., Any]] = {
    copyreg.__newobj__: _rebuild_class_instance,  # type: ignore[attr-defined]  # public in CPython, absent from typeshed
    copyreg.__newobj_ex__: _rebuild_class_instance_ex,  # type: ignore[attr-defined]  # public in CPython, absent from typeshed
}


def _reduce_class_instance(obj: Any) -> Union[str, tuple[Any, ...]]:  # noqa: ANN401
    """Reduce an instance of a class deprecated in place so pickle need not save its class by reference.

    Registered in :data:`copyreg.dispatch_table`, so it receives no protocol and always starts from the default
    protocol-2 reduction, which every pickle protocol loads.  The class's published name is resolved lazily, at pickle
    time:

    - it is the class itself (the alias form ``Alias = deprecated_class(...)(Cls)``): the default reduction, unchanged;
    - it is a proxy over this very class: the same reduction with the class reference replaced by a rebuild helper,
      both for the default ``__newobj__`` form and for a ``__reduce__`` (own or inherited, as from
      :class:`BaseException`) whose callable is the class itself or the proxy over it (``return (Cls, args)`` written
      in the class body reads the module-level name, which holds the proxy by then);
    - anything else (missing module, a local class, a name rebound to another object): the default reduction, so
      pickle raises its own error instead of loading an instance of the wrong class.

    The standard by-value :class:`~enum.Enum` reducer supplies ``(EnumClass, (value,))``, which rebuilds the same member
    after the class reference is swapped. A class that gains a custom ``__reduce_ex__`` after registration gets its
    result back unchanged. Reductions that name another class or rebuild through a different callable also pass through.
    ``copy.copy`` and ``copy.deepcopy`` consult the same dispatch table and rebuild through the same tuple, which yields
    the same object as the default reduction would.  A reducer cannot tell a copy from a pickle, so each copy pays the
    published-name walk here and the import plus walk in the rebuild helper, about a microsecond more per copy. That
    cost is accepted on purpose: caching the resolved class would need invalidating whenever the module rebinds the
    name, extra state for an operation on a class that is on its way out.

    """
    cls = type(obj)
    reducer = cls.__reduce_ex__
    if reducer is object.__reduce_ex__:
        reduced = object.__reduce_ex__(obj, 2)
    else:
        reduced = cast("Union[str, tuple[Any, ...]]", obj.__reduce_ex__(2))
        if reducer is not enum.Enum.__reduce_ex__:
            return reduced
    if not isinstance(reduced, tuple):
        return reduced
    # The callable is matched by identity, never hashed: a ``__reduce__`` may return an unhashable callable object.
    newobj_rebuild = next((helper for newobj, helper in _REBUILDERS.items() if newobj is reduced[0]), None)
    # A hand-written ``__reduce__`` that names the class by its module-level name gets the proxy holding that name.
    if _innermost_source(reduced[0]) is cls:
        rebuild, args = _rebuild_class_call, reduced[1]
    elif newobj_rebuild is not None and reduced[1][0] is cls:
        rebuild, args = newobj_rebuild, reduced[1][1:]
    else:
        return reduced
    published = _published_object(sys.modules.get(cls.__module__), cls.__qualname__)
    if published is cls or _innermost_source(published) is not cls:
        return reduced
    return (rebuild, (cls.__module__, cls.__qualname__, *args), *reduced[2:])


def _register_class_instance_reducer(proxy: _DeprecatedProxy) -> None:
    """Make instances of the class *proxy* deprecates in place picklable, unless the class decides ``__reduce_ex__``.

    Registers :func:`_reduce_class_instance` for the wrapped class in :data:`copyreg.dispatch_table`. Skipped when the
    proxy is stacked over another proxy (the inner one registered already), when it redirects to a replacement class
    (instances are the target's, which pickles by its own name), when the class defines or inherits its own
    custom ``__reduce_ex__``, and when a reducer is already registered for it. Enums that use the standard by-value
    reducer are registered because their protocol-independent ``(EnumClass, (value,))`` reduction can rebuild from the
    real class. Custom overrides visible at decoration retain the caller's pickle protocol. Dispatch is keyed on the
    exact class.

    Also skipped for a class that cannot be hashed (its metaclass sets ``__hash__ = None``, which defining ``__eq__``
    without ``__hash__`` does implicitly): it cannot key the table, and registering it would abort the decoration with
    ``TypeError`` although the deprecation does not need the reducer. Instances of such a class were never picklable or
    copyable anyway, since ``pickle`` and ``copy`` hash ``type(obj)`` to find a reducer.

    Also skipped for a class defined inside a function (``<locals>`` in its ``__qualname__``): no module attribute can
    ever publish that name, so the reducer would always fall back to the default reduction and pickle would refuse the
    instance anyway, while the process-global table would keep every such class alive after its last user dropped it.
    The ``<locals>`` marker is the only check available here: the decorator runs before the module binds the class's
    name, so a lookup in :data:`sys.modules` would miss every ordinary module-level class too. A class the table does
    hold stays alive for the life of the process, which costs nothing extra for a class its module keeps anyway. Two
    cases the marker misses are still retained after their module lets go: a class built by :func:`type` inside a
    factory under a plain qualified name, and the old class of a module that was reloaded. ``copy.copy`` and
    ``copy.deepcopy`` of the instances then run through the reducer too, a small accepted slowdown described in
    :func:`_reduce_class_instance`.

    """
    source = proxy._cfg.obj
    if not isinstance(source, type) or proxy._unskipped_active() is not source:
        return
    reducer = source.__reduce_ex__
    standard_enum = reducer is enum.Enum.__reduce_ex__ and issubclass(source, enum.Enum)
    # copyreg does not receive the requested protocol, so only register Enum's protocol-independent reducer.
    if (reducer is not object.__reduce_ex__ and not standard_enum) or "<locals>" in source.__qualname__:
        return
    # An unhashable class cannot key the table; skip it rather than let the decoration fail (see the docstring).
    with contextlib.suppress(TypeError):
        copyreg.dispatch_table.setdefault(source, _reduce_class_instance)


# Payloads name the rebuild helpers by their home before the package split, deprecate.proxy (which re-exports them);
# keep that identity so released versions load new payloads and this one loads theirs.
_rebuild_class_instance.__module__ = "deprecate.proxy"
_rebuild_class_instance_ex.__module__ = "deprecate.proxy"
_rebuild_class_call.__module__ = "deprecate.proxy"
