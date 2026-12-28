"""Module-level deprecation via ``__getattribute__`` interception.

Call :func:`deprecated_module` once at module level to mark an entire module deprecated. The function
changes the module's ``__class__`` to :class:`_DeprecatedModuleWrapper` so that every public attribute
access on the module invokes its :class:`FutureWarning` path — including real attributes already in ``__dict__``.
Standard warning filters can suppress repeated display at the same location.
PEP 562 ``__getattr__`` only sees missing names, so the module subclass is required to catch existing
attributes too. It also attaches ``__deprecation_config__`` metadata so that
:func:`~deprecate.audit.find_deprecation_wrappers` can discover it like any other deprecated wrapper.

Three deprecation modes are supported:

* **Mode 1 — in-place warn**: the module stays at its original path; every public attribute access (real or missing)
  invokes its :class:`FutureWarning` path, subject to the configured warning filter's display policy.
* **Mode 2 — redirect**: only missing public attribute access is forwarded to a replacement module; every public
  attribute access invokes its :class:`FutureWarning` path, subject to the configured warning filter's display policy.
  A module without its own ``__all__`` derives it from the target's exports and the shim's public names. A private
  name counts as public only when ``__all__`` lists it.
* **Mode 3 — parent alias**: use :func:`~deprecate.proxy.deprecated_instance` on the parent package's
  ``__init__.py`` to expose the deprecated module name as an attribute.  No new API needed; documented
  as a usage pattern.

"""

import enum
import sys
import threading
import types
import typing
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from importlib import import_module
from itertools import count
from typing import Any, Callable, Final, Literal, Optional, Union

from deprecate._fatal import DeprecatedError, _resolve_as_exception
from deprecate._frames import _caller_stacklevel
from deprecate._types import (
    _DEPRECATION_CONFIG_ATTR,
    _LEGACY_DEPRECATED_ATTR,
    DeprecationConfig,
    TargetMode,
    _WrapperState,
)
from deprecate.messaging import _consume_warn_budget, _emit, _format_deprecation_message, _validate_message_template
from deprecate.utils import _is_dunder

__all__ = ["deprecated_module"]


@dataclass
class _RedirectResolution:
    """Track a redirect's lifetime across contexts copied while it is being resolved."""

    key: tuple[str, str, int]
    active: bool = True


#: Context-local redirect chain; copied contexts share each resolution's completion flag.
_redirect_guard: ContextVar[Optional[tuple[_RedirectResolution, ...]]] = ContextVar("_redirect_guard", default=None)

#: Default warning template for a deprecated module (no target).
_TEMPLATE_MODULE_NO_TARGET = (
    "The `%(source_name)s` module was deprecated since v%(deprecated_in)s. It will be removed in v%(remove_in)s."
)

#: Default warning template for a deprecated module redirected to a replacement.
_TEMPLATE_MODULE_REDIRECT = (
    "The `%(source_name)s` module was deprecated since v%(deprecated_in)s"
    " in favor of `%(target_name)s`."
    " It will be removed in v%(remove_in)s."
)


def _build_module_warn_msg(
    module_name: str,
    deprecated_in: str,
    remove_in: str,
    target: Optional[types.ModuleType],
    message_template: Optional[str],
) -> str:
    """Build the warning text for a deprecated module: the caller's template, else the redirect or no-target notice.

    Args:
        module_name: ``__name__`` of the deprecated module.
        deprecated_in: Version in which the module was deprecated.
        remove_in: Version in which the module will be removed.
        target: The replacement module, or ``None`` for a warn-only deprecation.
        message_template: Caller-supplied template, which replaces the built-in notice when set.

    Returns:
        The rendered warning message.

    """
    target_name = getattr(target, "__name__", None) if target is not None else None
    # A caller-supplied ``message_template`` replaces the built-in notice (consistent with the other
    # factories); plain text renders verbatim, while ``%``-placeholders are substituted. Otherwise pick the
    # redirect or no-target built-in template.
    args = {
        "source_name": module_name,
        "deprecated_in": deprecated_in,
        "remove_in": remove_in,
        "target_name": target_name or "",
    }
    if message_template:
        return _format_deprecation_message(
            message_template,
            module_name,
            module_name,
            deprecated_in=deprecated_in,
            remove_in=remove_in,
            target_name=target_name or "",
            target_path=target_name or "",
            argument_map="",
        )
    if target is not None and target_name:
        return _TEMPLATE_MODULE_REDIRECT % args
    return _TEMPLATE_MODULE_NO_TARGET % args


def _config_identity(config: DeprecationConfig) -> tuple[Any, ...]:
    """Return the user-facing configuration fields that define a module deprecation's identity.

    Used by the idempotency guard in :func:`deprecated_module` to decide whether a repeat call
    requests the *same* deprecation (a safe silent no-op) or a *different* one (a reconfiguration
    that must be reported rather than silently dropped).  Only fields a caller controls are
    compared: the redirect ``target`` (or the :attr:`~deprecate._types.TargetMode.NOTIFY` sentinel),
    both version strings, the per-attribute mapping, fatal mode, and the fully-rendered warning message (which
    already folds in the caller's ``message_template`` argument).  The runtime ``stream`` callable is
    intentionally excluded — a differing ``stream`` alone does not constitute a configuration
    difference.

    Args:
        config: The :class:`~deprecate._types.DeprecationConfig` attached to a module by a prior call.

    Returns:
        A hashable tuple of the identity-defining fields, comparable with ``==``.

    """
    attrs_mapping = config.attrs_mapping
    # attrs_mapping is a plain dict (unhashable and order-sensitive); freeze to an order-independent
    # form so two configs with the same mapping compare equal regardless of key insertion order.
    # An empty dict normalizes to None (truthiness check, not `is not None`): an empty mapping is
    # semantically identical to no mapping, so `{}` and `None` must not read as a config difference.
    frozen_mapping = frozenset(attrs_mapping.items()) if attrs_mapping else None
    return (
        config.target,
        config.deprecated_in,
        config.remove_in,
        frozen_mapping,
        config.message_template,
        config.as_exception,
    )


def _emit_module_warning(
    config: DeprecationConfig,
    stream: Optional[Callable[..., Any]],
    state: _WrapperState,
    num_warns: int,
) -> None:
    """Emit the module deprecation warning via ``stream`` or :func:`warnings.warn`, honoring the warn budget.

    ``num_warns < 0`` (the default) skips budget accounting entirely — no budget lock is taken and each access is
    delivered to its configured warning path, matching the pre-``num_warns`` behaviour. Normal metadata lookup and
    warning handling still run on every access. A configured budget (``num_warns >= 0``) reuses the exact check-then-act
    sequence ``@deprecated`` uses via :func:`~deprecate.messaging._consume_warn_budget`, gating on a single module-level
    counter (``reason_callable=True``) since a module has only one warning reason, unlike a callable's callable-vs-
    argument split.

    A fatal deprecation (``as_exception=True`` on the wrapper, or the process-wide ``deprecate.AS_EXCEPTIONS``)
    raises :class:`~deprecate._fatal.DeprecatedError` carrying the same rendered message instead of emitting it,
    bypassing the budget so every access to the deprecated module fails rather than only the first.

    Raises:
        DeprecatedError: When the deprecation resolves as fatal.

    """
    warn_msg: str = config.message_template or ""
    # Fatal first: a fatal module deprecation raises on every access, so it never consults the warn budget and
    # does not depend on ``stream``.
    if _resolve_as_exception(config.as_exception):
        raise DeprecatedError(warn_msg)
    if num_warns >= 0:
        should_warn = False
        if state.warned_calls < num_warns:
            with state.lock:
                should_warn = _consume_warn_budget(state, num_warns, reason_callable=True)
        if not should_warn:
            return
    if stream is not None:
        # ``_emit`` passes ``stacklevel`` only when the stream's signature accepts it and never retries, so a
        # ``TypeError`` raised inside the stream propagates.
        _emit(stream, warn_msg)
    else:
        warnings.warn(warn_msg, FutureWarning, stacklevel=_caller_stacklevel())


def _installed_module_config(module_dict: dict[str, Any]) -> Optional[DeprecationConfig]:
    """Read installed metadata without invoking the module's lookup hook."""
    config = module_dict.get(_DEPRECATION_CONFIG_ATTR)
    if isinstance(config, DeprecationConfig):
        return config
    legacy = module_dict.get(_LEGACY_DEPRECATED_ATTR)
    return legacy if isinstance(legacy, DeprecationConfig) else None


def _is_listed_export(module: types.ModuleType, name: str) -> bool:
    """Check an explicit or derived export list, including index-only sequences."""
    exported = getattr(module, "__all__", None)
    if exported is None:
        return False
    try:
        return any(entry == name for entry in _iter_export_names(exported))
    except (KeyError, TypeError):
        return False


def _iter_export_names(exported: Any) -> Iterator[str]:  # noqa: ANN401
    """Traverse the indexed sequence Python uses for star imports."""
    for index in count():
        try:
            yield exported[index]
        except IndexError:
            return


def _target_public_names(target: types.ModuleType) -> list[str]:
    """Return the names a star import of ``target`` would bind: its ``__all__``, else its non-underscore names.

    Args:
        target: The replacement module of a redirect deprecation.

    Returns:
        A new list, so later edits to the target's ``__all__`` do not change the shim's exports.

    Example:
        >>> _demo = types.ModuleType("demo_target")
        >>> _demo.__dict__.update(value=1, _hidden=2)
        >>> _target_public_names(_demo)
        ['value']

    """
    exported = getattr(target, "__all__", None)
    if exported is not None:
        return list(_iter_export_names(exported))
    return [name for name in vars(target) if not name.startswith("_")]


#: Modules whose objects a deprecated module imports as tooling.
_TOOLING_MODULES: Final = frozenset({"__future__", "typing", "typing_extensions"})

#: Sentinel for a name that ``typing`` does not define.
_MISSING_NAME: Final = object()


def _is_tooling_name(name: str, value: Any) -> bool:  # noqa: ANN401
    """Tell whether a name in a deprecated module is a tooling import rather than one of its own exports.

    Imported modules, ``from __future__`` features, ``typing`` objects (including ``TYPE_CHECKING``) and
    pyDeprecate's own functions such as ``deprecated_module`` are tooling. Everything else, a local function, class or
    constant included, is the module's own name.

    Args:
        name: The attribute name in the deprecated module.
        value: The object bound to ``name``.

    Returns:
        ``True`` when the name should stay out of the module's derived ``__all__``.

    Example:
        >>> _is_tooling_name("TYPE_CHECKING", False)
        True
        >>> _is_tooling_name("LIMIT", 5)
        False

    """
    value_type = type(value)
    if issubclass(value_type, types.ModuleType):
        return True
    # Identity with the same name in `typing` catches `TYPE_CHECKING`, a plain bool with no origin module.
    if value is getattr(typing, name, _MISSING_NAME):
        return True
    # Read origins through built-in descriptors so custom object and metaclass hooks never run.
    # A proxy's type origin does not identify it as one of the imported factories.
    is_function = value_type is types.FunctionType or value_type is types.BuiltinFunctionType
    if is_function:
        origin = value.__module__
    else:
        origin_class = value if issubclass(value_type, type) else value_type
        origin = type.__dict__["__module__"].__get__(origin_class)
    if type(origin) is not str:
        return False
    package_name = origin.split(".", 1)[0]
    return package_name in _TOOLING_MODULES or (is_function and package_name == "deprecate")


def _derived_all(
    module_dict: dict[str, Any], target: types.ModuleType, attrs_mapping: Optional[dict[str, Optional[str]]] = None
) -> list[str]:
    """Return the ``__all__`` a redirect module gets: the target's exports, then the module's own public names.

    The module's own names keep their star-import export from before the derivation existed; tooling imports such
    as ``deprecated_module`` or the imported target module are left out (see :func:`_is_tooling_name`).

    Args:
        module_dict: The deprecated module's ``__dict__``.
        target: The replacement module.
        attrs_mapping: Explicit renames and removals on the deprecated module.

    Returns:
        A new list with the target's names first, each name once.

    Example:
        >>> _target = types.ModuleType("demo_new")
        >>> _target.__dict__.update(add=len)
        >>> _derived_all({"legacy": 1, "_target": _target, "deprecate": types}, _target)
        ['add', 'legacy']

    """
    names = _target_public_names(target)
    known = set(names)
    names += [
        name
        for name, value in module_dict.items()
        if not name.startswith("_") and name not in known and not _is_tooling_name(name, value)
    ]
    mapping = attrs_mapping or {}
    return [
        name for name in names if (name in module_dict if _is_dunder(name) else mapping.get(name, name) is not None)
    ]


@contextmanager
def _guard_redirect(module_name: str, name: str) -> Iterator[None]:
    """Keep redirects cycle-safe across nested lookups and copied contexts."""
    active = tuple(entry for entry in (_redirect_guard.get() or ()) if entry.active)
    key = (module_name, name, threading.get_ident())
    if any(entry.key == key for entry in active):
        raise AttributeError(f"module {module_name!r} has no attribute {name!r}") from None
    resolution = _RedirectResolution(key)
    token = _redirect_guard.set((*active, resolution))
    try:
        yield
    finally:
        resolution.active = False
        _redirect_guard.reset(token)


#: Marks an ``AttributeError`` raised inside a child module, so an outer shim does not take it for a missing name.
_CHILD_ERROR_ATTR: Final = "_deprecate_child_error"


def _load_declared_child(target: types.ModuleType, name: str) -> Optional[types.ModuleType]:
    """Load a package child named in the replacement's export list, keeping import errors visible."""
    # Native package star imports also load declared child modules. Keep other misses on the normal fallback path.
    if "__path__" not in object.__getattribute__(target, "__dict__") or not _is_listed_export(target, name):
        return None
    child_name = f"{target.__name__}.{name}"
    try:
        return import_module(child_name)
    except ModuleNotFoundError as error:
        if error.name != child_name:
            raise
    except AttributeError as error:
        setattr(error, _CHILD_ERROR_ATTR, True)
        raise
    return None


def _resolve_missing_attr(
    name: str,
    d: dict[str, Any],
    config: Optional[DeprecationConfig],
) -> Any:  # noqa: ANN401
    """Resolve a public attribute that is absent from the module's ``__dict__``.

    Resolution order:

    1. If ``name`` is in ``attrs_mapping``: apply the mapping (rename or raise ``AttributeError`` for ``None`` values).
    2. If a redirect ``target`` module is set: delegate via :func:`getattr` on the target.  When the target lacks
       the name, fall back to a preserved PEP 562 ``__getattr__`` (step 3) before raising ``AttributeError``.
    3. If a pre-existing PEP 562 ``__getattr__`` was preserved: delegate to it.
    4. Otherwise: raise ``AttributeError``.

    """
    attrs_mapping: Optional[dict[str, Optional[str]]] = config.attrs_mapping if config else None
    # target is types.ModuleType in redirect mode; a TargetMode sentinel in in-place mode.
    target: Optional[types.ModuleType] = (
        config.target if config and isinstance(config.target, types.ModuleType) else None
    )
    module_name: str = config.name if config else d.get("__name__", "?")

    if attrs_mapping is not None and name in attrs_mapping:
        return _resolve_mapped(name, attrs_mapping[name], target, d, module_name)

    existing_getattr: Optional[Callable[[str], Any]] = d.get("__deprecated_existing_getattr__")

    if target is not None:
        with _guard_redirect(module_name, name):
            try:
                return getattr(target, name)
            except AttributeError as error:
                # The target is a shim too, and it found the name: the child it stands for failed to import.
                if hasattr(error, _CHILD_ERROR_ATTR):
                    raise
                # Import the child outside the attribute lookup try block, so its own errors cannot trigger fallback.
                child = _load_declared_child(target, name)
                if child is not None:
                    return child
                # The replacement lacks the name. Give the shim's original module hook a chance to resolve it.
                if existing_getattr is not None:
                    return existing_getattr(name)
                raise AttributeError(f"module {module_name!r} has no attribute {name!r}") from None

    if existing_getattr is not None:
        return existing_getattr(name)

    raise AttributeError(f"module {module_name!r} has no attribute {name!r}")


def _resolve_mapped(
    name: str,
    mapped: Optional[str],
    target: Optional[types.ModuleType],
    d: dict[str, Any],
    module_name: str,
) -> Any:  # noqa: ANN401
    """Resolve a name that appears in ``attrs_mapping``."""
    if mapped is None:
        raise AttributeError(f"module {module_name!r} has no attribute {name!r}")
    if target is not None:
        # Two shims mapping a name onto each other would bounce forever; the guard turns the repeat into AttributeError.
        with _guard_redirect(module_name, name):
            try:
                return getattr(target, mapped)
            except AttributeError as error:
                # A failed replacement import must not fall back to a stale child of the intermediate shim.
                if hasattr(error, _CHILD_ERROR_ATTR):
                    raise
                child = _load_declared_child(target, mapped)
                if child is None:
                    raise
                return child
    # No redirect target: read the new name from this module's dict directly to avoid
    # re-triggering __getattribute__ and double-counting the warning.
    if mapped in d:
        return d[mapped]
    raise AttributeError(f"module {module_name!r} has no attribute {mapped!r}")


def _get_shim_exports(shim: types.ModuleType, d: dict[str, Any]) -> Any:  # noqa: ANN401
    """Resolve a shim's dynamic export list or cache one derived from its target."""
    with _guard_redirect(d.get("__name__", "?"), "__all__"):
        try:
            return types.ModuleType.__getattribute__(shim, "__all__")
        except AttributeError:
            config = _installed_module_config(d)
            if config is None or not isinstance(config.target, types.ModuleType):
                raise
            return d.setdefault("__all__", _derived_all(d, config.target, config.attrs_mapping))


def _is_exported_private(shim: types.ModuleType, d: dict[str, Any], name: str) -> bool:
    """Tell whether a private name participates in deprecation and forwarding."""
    if _is_dunder(name):
        return False
    # A dynamic export hook can read the shim's private storage while computing its list.
    if "__all__" not in d:
        key = (d.get("__name__", "?"), "__all__", threading.get_ident())
        if any(entry.active and entry.key == key for entry in (_redirect_guard.get() or ())):
            return False
    try:
        return _is_listed_export(shim, name)
    except Exception:
        # A lookup hook on the shim or the target can raise anything while the list is read or derived. With no
        # usable list nothing is listed, so the private name keeps ordinary lookup; a star import still reports it.
        return False


class _DeprecatedModuleWrapper(types.ModuleType):
    """Module subclass that invokes its deprecation warning path on every public attribute access.

    Installed via ``mod.__class__ = _DeprecatedModuleWrapper`` in :func:`deprecated_module` so that
    real attributes already in ``__dict__`` (functions, classes, constants) are also covered — Python's
    PEP 562 ``__getattr__`` fires only for names *missing* from ``__dict__``, so changing ``__class__``
    is the only way to intercept accesses to names that exist in the module namespace.
    """

    def __getattribute__(self, name: str) -> Any:  # noqa: ANN401
        """Return a module attribute after applying its deprecation behavior."""
        d = object.__getattribute__(self, "__dict__")
        # Give an explicit export hook priority over synthesis, and run it only when a caller needs exports.
        if name == "__all__" and name not in d:
            return _get_shim_exports(self, d)
        # A private name counts as public only when the module's ``__all__`` lists it (never a dunder): it is then
        # part of the exported surface, so it warns and is forwarded to the redirect target like any public name.
        public = not name.startswith("_") or _is_exported_private(self, d, name)
        config = _installed_module_config(d) if public else None

        # Invoke the warning path for every public attribute access (real or missing).
        if config is not None:
            _emit_module_warning(
                config,
                d.get("__deprecated_stream__"),
                d["__deprecated_state__"],
                d.get("__deprecated_num_warns__", -1),
            )

            # attrs_mapping takes precedence for listed names — BEFORE the __dict__ fast path
            # below. A rename/removal marker must win even when the old body still lives in
            # __dict__ (the normal transition state), otherwise `{"old": "new"}` would silently
            # return the stale local and `{"old": None}` would silently return the real attr
            # instead of raising. The metadata lookup above is skipped for private names not listed in
            # ``__all__``, so every dunder, and any unlisted ``_name`` key, stays outside this routing
            # path. Only names actually in the mapping
            # are rerouted; unmapped real attrs still fall through to the fast path below.
            attrs_mapping = config.attrs_mapping
            if attrs_mapping is not None and name in attrs_mapping:
                target = config.target if isinstance(config.target, types.ModuleType) else None
                return _resolve_mapped(name, attrs_mapping[name], target, d, config.name)

        # Fast path: attribute present in __dict__ (real, unmapped attribute).
        if name in d:
            return d[name]

        # Private names absent from __dict__ and not listed in __all__: delegate to the standard ModuleType
        # resolution (covers class-level attrs like __class__, __doc__, __name__ when not in __dict__).
        if not public:
            return super().__getattribute__(name)

        # Public attribute missing from __dict__: apply redirect / raise logic.
        # Warning already fired above; no second warning needed here.
        return _resolve_missing_attr(name, d, config)


def _resolve_module_name(name: Optional[str], caller_frame: types.FrameType) -> str:
    """Resolve the target module name, auto-detecting from the caller frame when ``name`` is omitted.

    Args:
        name: Explicit ``__name__`` of the module being deprecated, or ``None`` to auto-detect.
        caller_frame: The frame of the direct caller of :func:`deprecated_module` (its ``sys._getframe(1)``),
            passed in so detection is independent of this helper's own call depth.

    Returns:
        The resolved module name.

    Raises:
        TypeError: If ``name`` is omitted and the call is made from inside a function or class body
            (``f_locals`` differs from ``f_globals``) rather than at module top level.
        ValueError: If ``name`` is omitted and the caller frame's ``__name__`` cannot be determined.

    Example:
        >>> _resolve_module_name("pkg.legacy", sys._getframe())
        'pkg.legacy'

    """
    if name is not None:
        return name
    # Auto-detection is only meaningful from a module's top level, where the caller frame's ``f_locals`` IS
    # its ``f_globals`` (both are the module namespace). Inside a function or class body the two are distinct
    # dicts, yet ``f_globals["__name__"]`` still names the ENCLOSING module — so a naive auto-detect from a
    # nested call would silently deprecate that whole module as a side effect. Reject it with a ``TypeError``
    # naming the fix; passing ``name`` explicitly bypasses this guard entirely.
    if caller_frame.f_locals is not caller_frame.f_globals:
        raise TypeError(
            "`deprecated_module()` was called without `name` from inside a function or class body."
            " Call it at module top level, or pass `name` explicitly."
        )
    caller_name: Optional[str] = caller_frame.f_globals.get("__name__")
    if caller_name is None:
        raise ValueError("`deprecated_module()` called without `name` and caller frame `__name__` not found.")
    return caller_name


class _StreamDefault(enum.Enum):
    """Sentinel type for the omitted ``stream`` of :func:`deprecated_module`."""

    WARNINGS = "warnings.warn"

    def __repr__(self) -> str:
        """Render as the behaviour it selects, so signatures read ``stream=<warnings.warn>``."""
        return "<warnings.warn>"


#: Default ``stream`` of :func:`deprecated_module`: deliver through :func:`warnings.warn`.  A distinct sentinel, so
#: an explicit ``stream=None`` can be told apart and announced (it means "silence" on every other entry point).
_STREAM_DEFAULT: Final = _StreamDefault.WARNINGS

#: Announcement emitted at the call site when ``deprecated_module`` receives an explicit ``stream=None``.
_STREAM_NONE_NOTICE: Final = (
    "`deprecated_module(stream=None)` currently delivers the module warning through `warnings.warn`."
    " In v1.0 `stream=None` will silence the module warning, as it does for `@deprecated`, `deprecated_class`"
    " and `deprecated_instance`, and the `num_warns` default will change from -1 to 1."
    " Omit `stream` to keep the current behaviour, and pass `num_warns=-1` explicitly to keep unlimited delivery."
)


def deprecated_module(
    name: Optional[str] = None,
    *,
    target: Optional[types.ModuleType] = None,
    attrs_mapping: Optional[dict[str, Optional[str]]] = None,
    deprecated_in: str = "",
    remove_in: str = "",
    stream: Union[Callable[..., Any], None, Literal[_StreamDefault.WARNINGS]] = _STREAM_DEFAULT,
    message_template: Optional[str] = None,
    num_warns: int = -1,
    as_exception: Optional[bool] = None,
) -> None:
    """Mark a module as deprecated by intercepting all public attribute accesses.

    Call this function once at module level (typically at the bottom of an ``old_module.py``). It changes
    the module's ``__class__`` to :class:`_DeprecatedModuleWrapper` so that every public attribute access
    invokes its :class:`FutureWarning` path — including real attributes already in ``__dict__``; standard warning
    filters can suppress repeated display. It also attaches
    ``__deprecation_config__`` metadata to the module so that :func:`~deprecate.audit.find_deprecation_wrappers`
    can discover it.

    Note:
        This design uses ``__getattribute__`` rather than PEP 562 ``__getattr__`` so real
        ``__dict__`` attributes are covered too. With the default ``num_warns=-1`` (unlimited) and the
        default warnings path, every public access still runs the full warning machinery (stacklevel walk
        plus warning registry/filter checks). That overhead is intentional and not free: it is a
        documented tradeoff, not a bug. In tight loops, repeated reads of a deprecated-module constant can
        dwarf the underlying dictionary fetch by orders of magnitude. Cache the value locally instead of
        reading it in a hot loop, or pass ``num_warns`` to cap warning-path delivery.

    Args:
        name: The ``__name__`` of the module being deprecated.  When omitted (or ``None``), the caller's
            ``__name__`` is detected automatically via ``sys._getframe()``, so calling ``deprecated_module(
            deprecated_in="1.0", remove_in="2.0")`` from inside a module body works without explicitly passing
            ``__name__``.  Auto-detection reads the *direct* caller frame, so it must be called straight from the
            module body — not from a helper function (which would deprecate the helper's module) and not from a
            script run as ``__main__`` (which would deprecate ``"__main__"``).  Pass ``name`` explicitly to
            avoid both pitfalls.
        target: Optional replacement module.  When given, missing-attribute access is forwarded to this module (Mode 2),
            and the default warning names it as the replacement ("in favor of ``new.module``"), even when every
            name is already imported into the deprecated module.  When the deprecated module defines no
            ``__all__``, its derived list combines the target's exports and the deprecated module's public names.
            Target names keep the target's listing, module values included. Among the deprecated module's own
            names it omits names bound to modules, ``typing`` and ``__future__`` names, and pyDeprecate functions;
            imported classes stay listed. Explicit removals and target-only dunders drop from both sides.
            An explicit list supplied by a module lookup hook is preserved. Declared replacement package children
            are imported when requested.
            A listed private name warns and can be forwarded. Other underscore names use ordinary local lookup.
        attrs_mapping: Optional per-attribute mapping ``{"old_name": "new_name"}`` or ``{"old_name": None}`` to
            raise :class:`AttributeError` for that attribute.  The mapping takes precedence for listed names even when
            the old name still exists in the module's ``__dict__`` (the normal transition state where old and new
            bodies coexist): a listed name is always resolved via the mapping, never returned as its stale local
            value.  When supplied alongside ``target``, listed names resolve via the mapping and all other names fall
            through to ``target``.
        deprecated_in: Version string when this module was deprecated (e.g. ``"1.0"``). Defaults to ``""``.
            Omitting it emits a decoration-time :class:`UserWarning` unless a nonempty ``message_template``
            supplies the notice.
        remove_in: Version string when this module will be removed (e.g. ``"2.0"``). Defaults to ``""``.
            Expiry audits enforce an explicit deadline even when ``deprecated_in`` is omitted.
        stream: Callable used to emit the warning instead of :func:`warnings.warn`.  Omit it (the default, which
            :func:`help` and :func:`inspect.signature` show as ``<warnings.warn>``) to use the standard
            :mod:`warnings` machinery.  An explicit ``None`` still selects :func:`warnings.warn` but emits a
            :class:`FutureWarning` at the call: in v1.0 ``stream=None`` will silence the module warning, as on
            every other entry point, and the ``num_warns`` default will change from ``-1`` to ``1``.  Subject to
            the same ``num_warns`` budget as every other emission path: a custom ``stream`` (e.g.
            ``logging.warning``) stops being invoked once the budget is exhausted, exactly like the default
            :func:`warnings.warn` path.  A custom ``stream`` is called once per
            warning, with ``stacklevel=`` only when its signature declares a ``stacklevel`` parameter or ``**kwargs``;
            a C-level callable without an introspectable signature gets the message alone and loses caller attribution.
            The ``stacklevel`` passed is counted from the frame that calls ``stream``, so it points at the caller
            for :func:`warnings.warn` and a C-level :func:`functools.partial` of it; a pure-Python stream, and the
            module-level :func:`logging.warning` before Python 3.11, land one frame short (see
            ``deprecate._frames._caller_stacklevel`` for the full rule).
        message_template: Optional custom warning message.  When supplied it *replaces* the built-in
            redirect/version notice entirely — it is not appended to it.  Plain text without any ``%`` renders
            verbatim; a literal ``%`` must be escaped as ``%%``.  The ``%``-style placeholders ``%(source_name)s``
            (the module name), ``%(deprecated_in)s``, ``%(remove_in)s``, and ``%(target_name)s`` (empty when no
            ``target``) are substituted.  A malformed conversion or an unknown placeholder raises
            :class:`ValueError` at decoration time, matching the other four factories exactly (this call goes
            through the same ``_validate_message_template`` validator).  ``None`` (default) keeps the built-in notice.
        num_warns: Maximum number of warning-path deliveries across ALL public attribute accesses on this module,
            mirroring :func:`~deprecate.deprecated`'s ``num_warns`` semantics exactly: ``-1`` (default) is
            unlimited — every access invokes its warning path, matching this function's behaviour before
            ``num_warns`` existed; ``0`` invokes none; a positive ``N`` invokes exactly ``N`` then goes silent.
            Standard warning filters can suppress repeated display. The counter is
            shared across every attribute name on the module (there is no per-attribute budget, unlike
            ``deprecated_class``'s ``attrs_mapping``-scoped counters) and is thread-safe under concurrent
            access. The default ``-1`` takes no budget lock on the ``__getattribute__`` hot path, but each access
            still performs normal metadata lookup and warning handling. The default becomes ``1`` in v1.0, matching
            the other entry points; pass ``num_warns=-1`` explicitly to keep unlimited delivery.
        as_exception: Promote every access to this module into a raised
            :class:`~deprecate._fatal.DeprecatedError` instead of a warning — see
            :func:`~deprecate.routine.deprecated_callable`'s ``as_exception`` for the full contract. A fatal
            module deprecation ignores ``num_warns`` (every access raises) and does not depend on
            ``stream``. ``None`` (default) follows the open ``as_exceptions()`` scope, else ``deprecate.AS_EXCEPTIONS``.

    Raises:
        ValueError: If the resolved module ``name`` is not found in :data:`sys.modules`; if ``name`` is omitted
            and the caller frame's ``__name__`` cannot be determined; if ``target`` points at the module being
            deprecated itself (a self-redirect would recurse indefinitely on every missing-attribute lookup); or if
            ``message_template`` contains a bare ``%``-conversion or an unknown ``%(name)s`` placeholder.
        TypeError: If ``name`` is omitted and the call is made from inside a function or class body
            rather than at module top level (auto-detection would otherwise deprecate the enclosing module);
            pass ``name`` explicitly to call from a non-module scope.  Also raised if the module's type
            declares ``__slots__`` (incompatible memory layout prevents ``__class__`` reassignment) — wrap in a
            plain :class:`types.ModuleType` first if needed.

    Examples:
        >>> import sys, types
        >>> _m = types.ModuleType("demo_old")
        >>> sys.modules["demo_old"] = _m
        >>> import deprecate
        >>> deprecate.deprecated_module("demo_old", deprecated_in="1.0", remove_in="2.0")
        >>> import warnings
        >>> with warnings.catch_warnings(record=True) as _w:
        ...     warnings.simplefilter("always")
        ...     _ = getattr(sys.modules["demo_old"], "any_attr", None)
        >>> print(len(_w) == 1 and issubclass(_w[0].category, FutureWarning))
        True
        >>> del sys.modules["demo_old"]

    """
    module_name = _resolve_module_name(name, sys._getframe(1))

    if module_name not in sys.modules:
        raise ValueError(f"`deprecated_module()` called with {module_name!r} which is not in `sys.modules`.")

    mod = sys.modules[module_name]

    # Reject a self-target redirect: forwarding the module to itself would make every missing
    # attribute lookup recurse through _resolve_missing_attr -> getattr(target, name) forever.
    if target is mod:
        raise ValueError(f"`deprecated_module()` called with `target` pointing at {module_name!r} itself.")

    # Validate the raw template at decoration time (module deprecation runs once at import), matching the
    # other factories: a bare `%`-conversion or unknown `%(name)s` key raises a clear ValueError here
    # instead of a cryptic TypeError/KeyError (or silent dict-dump corruption) on the first warn emit.
    _validate_message_template(message_template)

    # Announce a missing deprecation version at installation if the built-in notice will need it.
    # A nonempty custom template supplies its own wording. Expiry audits still use an explicit `remove_in`.
    if not deprecated_in and not message_template:
        warnings.warn(
            f"`deprecated_module` on {module_name!r} has no `deprecated_in` set."
            " Deprecation notices and expiry audits will omit the `deprecated_in` version."
            " Pass `deprecated_in` for a meaningful deprecation notice.",
            UserWarning,
            stacklevel=_caller_stacklevel(),
        )

    # `stream=None` is announced before the idempotency guard, so a repeat call warns again; the sentinel and
    # `None` both store `None` and keep delivering through `warnings.warn` until v1.0.
    if stream is None:
        warnings.warn(_STREAM_NONE_NOTICE, FutureWarning, stacklevel=_caller_stacklevel())
    emit_stream: Optional[Callable[..., Any]] = None if stream is _STREAM_DEFAULT else stream

    warn_msg = _build_module_warn_msg(module_name, deprecated_in, remove_in, target, message_template)

    # Build the incoming config first so the idempotency guard can compare it against any config a
    # prior call already installed.
    new_config = DeprecationConfig(
        deprecated_in=deprecated_in,
        remove_in=remove_in,
        name=module_name,
        target=target if target is not None else TargetMode.NOTIFY,
        message_template=warn_msg,
        as_exception=as_exception,
        attrs_mapping=attrs_mapping,
    )

    # Idempotency guard: a module already deprecated must not be silently re-wrapped (handles
    # importlib.reload and accidental double-calls). A repeat call with the *same* user-facing
    # configuration is a safe no-op; a repeat call with a *different* configuration (e.g. switching
    # from in-place warn to a redirect target, or changing versions/message_template/attrs_mapping) is a
    # reconfiguration that would otherwise vanish without trace — emit a UserWarning and keep the
    # original config rather than silently dropping the second call. The `stream` callable is
    # excluded from the comparison (see _config_identity); `num_warns` is excluded for the same
    # reason — it never enters `DeprecationConfig` at all (stored separately, see below) — and a
    # differing `num_warns` alone does not constitute a configuration difference.
    module_dict: dict[str, Any] = object.__getattribute__(mod, "__dict__")
    existing_config = _installed_module_config(module_dict)
    if existing_config is not None:
        if _config_identity(existing_config) != _config_identity(new_config):
            warnings.warn(
                f"`deprecated_module`: module {module_name!r} is already deprecated with a different"
                " configuration; second call ignored. The original deprecation config is retained.",
                UserWarning,
                stacklevel=_caller_stacklevel(),
            )
        return

    # Warn when the module has a custom __class__ (e.g. installed by a lazy-loader like
    # importlib.util.LazyLoader). Overwriting it silently would discard its behaviour.
    # Capture this *before* the reassignment below, while the original class is still installed.
    if type(mod) is not types.ModuleType:
        warnings.warn(
            f"`deprecated_module`: module {module_name!r} already has a custom `__class__`"
            f" ({type(mod).__name__!r}) — overwriting with `_DeprecatedModuleWrapper`;"
            " any behaviour from the prior subclass is lost.",
            UserWarning,
            stacklevel=_caller_stacklevel(),
        )

    existing_getattr = module_dict.get("__getattr__")
    install: dict[str, Any] = {
        "__deprecated_stream__": emit_stream,
        "__deprecated_num_warns__": num_warns,
        "__deprecated_state__": _WrapperState(),
        _DEPRECATION_CONFIG_ATTR: new_config,
        _LEGACY_DEPRECATED_ATTR: warn_msg,
    }
    if existing_getattr is not None:
        warnings.warn(
            f"`deprecated_module`: pre-existing `__getattr__` found on {module_name!r} — chaining.",
            UserWarning,
            stacklevel=_caller_stacklevel(),
        )
        install["__deprecated_existing_getattr__"] = existing_getattr
    # Plain redirects expose the list in vars() at registration. A module hook can supply the export list
    # on either side, so defer those redirects until a caller actually asks for exports.
    if (
        "__all__" not in module_dict
        and existing_getattr is None
        and type(target) is types.ModuleType
        and "__getattr__" not in vars(target)
    ):
        install["__all__"] = _derived_all(module_dict, target, attrs_mapping)

    # Fallible preparation and warning delivery are complete. If the class swap fails (e.g. incompatible
    # slots), no metadata is written. On success, publish the prepared state and PEP 702 notice together.
    mod.__class__ = _DeprecatedModuleWrapper
    module_dict.update(install)
