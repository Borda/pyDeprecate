"""Single-wrapper inspection: the :class:`DeprecationWrapperInfo` result and the checks that read one wrapper.

:func:`~deprecate.audit.validate_deprecation_wrapper` judges a wrapper's configuration in isolation;
:func:`~deprecate.audit.validate_deprecation_chains` and :func:`~deprecate.audit.validate_mapping_compatibility` filter
the structured results by the chain and mapping fields recorded here.

Copyright (C) 2020-2026 Jiri Borovec <6035284+Borda@users.noreply.github.com>

"""

import inspect
import os
import types
import warnings
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import cached_property, wraps
from typing import Any, Callable, Optional, Union

from deprecate._frames import _caller_stacklevel
from deprecate._types import DeprecationConfig, TargetMode, _has_deprecation_meta, get_deprecation_config
from deprecate.deprecation import deprecated
from deprecate.proxy import _DeprecatedProxy
from deprecate.proxy.core import _static_type_view
from deprecate.utils import get_func_arguments_types_defaults


class ChainType(Enum):
    """Type of deprecation chain detected by :func:`~deprecate.audit.validate_deprecation_chains`.

    Attributes:
        TARGET: The ``target`` argument is itself deprecated — a callable decorated with :func:`~deprecate.deprecated`
            or a deprecated proxy, including a :func:`~deprecate.proxy.deprecated_instance` data object (a forwarding
            chain). Fix by pointing directly to the final non-deprecated target.
        STACKED: Arg mappings chain and must be composed/collapsed. Two sub-cases:
            (a) Callable ``target`` is itself ``@deprecated(True, args_mapping=...)`` — the
            caller's mapping feeds into the target's self-renaming, so both hops must be
            collapsed into one. (b) Multiple ``@deprecated(True, args_mapping=...)`` decorators
            are stacked on the same function and should be merged into a single decorator.
            Also used when ``attrs_mapping`` values point at another deprecated attribute alias.

    """

    TARGET = "target"
    STACKED = "stacked"


class _ApiType(str, Enum):
    """Closed set of :attr:`DeprecationWrapperInfo.api_type` labels, one per deprecated API shape.

    Internal: classifiers and comparisons use the members, while the public field holds the plain string value.

    """

    CALLABLE = "callable"
    ARGS = "args"
    CLASS = "class"
    DATACLASS = "dataclass"
    DATACLASS_ATTRIBUTES = "dataclass attributes"
    DATA = "data"
    MODULE = "module"
    CLASS_CONSTRUCTOR = "class constructor"
    CLASS_CONSTRUCTOR_ARGS = "class constructor args"
    CLASS_METHOD = "class method"
    CLASS_METHOD_ARGS = "class method args"
    CLASSMETHOD = "classmethod"
    CLASSMETHOD_ARGS = "classmethod args"
    STATICMETHOD = "staticmethod"
    STATICMETHOD_ARGS = "staticmethod args"


@dataclass(frozen=True)
class DeprecationWrapperInfo:
    """Information about a deprecated wrapper and its validation results.

    This dataclass represents a deprecated wrapper (a :func:`~deprecate.deprecated`-decorated function or a
    :func:`~deprecate.proxy.deprecated_class`/:func:`~deprecate.proxy.deprecated_instance` proxy), containing both
    identification info and validation results from :func:`~deprecate.audit.validate_deprecation_wrapper` or
    :func:`~deprecate.audit.find_deprecation_wrappers`.

    Attributes:
        module: Module name where the wrapper is defined (empty for direct validation).
        function: Wrapper name.
        deprecated_info: The ``__deprecation_config__`` attribute from the decorator,
            as a :class:`~deprecate._types.DeprecationConfig`.
        invalid_args: List of ``args_mapping`` keys that don't exist in the wrapper's signature.
        empty_args_mapping: True if ``args_mapping`` is None or empty (no argument remapping).
        identity_args_mapping: List of args where key equals value (e.g., ``{'arg': 'arg'}``).
        self_reference: True if target points to the same wrapper.
        no_effect: True if wrapper has zero impact (combines all checks).
        all_identity: True when every configured mapping is an identity mapping (key == value, non-empty).
        chain_type: The kind of deprecation chain detected, or ``None`` if no chain.
            See :class:`~deprecate.audit.ChainType` for values
            (:attr:`~deprecate.audit.ChainType.TARGET` or :attr:`~deprecate.audit.ChainType.STACKED`).
        misconfigured_target: True when the wrapper has an invalid target configuration:
            ``target=False``, :attr:`~deprecate._types.TargetMode.NOTIFY` with ``args_mapping``, ``args_extra``
            or ``attrs_mapping``, :attr:`~deprecate._types.TargetMode.ARGS_REMAP` with empty ``args_mapping``, or
            ``args_mapping``/``args_extra`` on a served object that is not callable
            (:attr:`~deprecate._types.DeprecationConfig.call_options_inert`).
        empty_deprecated_in: True when ``deprecated_in`` is empty. Missing ``remove_in`` alone is a valid use case
            (many libraries deprecate without a scheduled removal date), so only the absence of ``deprecated_in``
            is treated as a misconfiguration signal. CI pipelines can filter on this field to surface wrappers
            that lack the introductory version metadata without crashing callers.
        api_type: Inferred deprecated API type for report generation.
            Possible values: ``callable``, ``args``, ``class``, ``dataclass``, ``dataclass attributes``,
            ``data``, ``module``, ``class constructor``, ``class constructor args``, ``class method``,
            ``class method args``, ``classmethod``, ``classmethod args``, ``staticmethod``, ``staticmethod args``.
            A row for an object deprecated only with ``warnings.deprecated``/``typing_extensions.deprecated`` gets the
            same shape classification; ``pep702_message`` marks it.
        args_mapping_auto_expanded: ``args_mapping`` keys that were automatically copied from ``attrs_mapping``
            by the dataclass dual-surface expansion at decoration time.  Empty list when no auto-expansion
            occurred.  Read from :attr:`~deprecate._types.DeprecationConfig.args_mapping_auto_expanded`.
        args_mapping_positional_only: ``args_mapping`` old-key names whose remapped target is a POSITIONAL_ONLY
            constructor parameter. A non-empty list identifies mappings whose values the proxy forwards
            positionally to the constructor. Use :func:`~deprecate.audit.validate_mapping_compatibility` to filter
            wrappers by this field. Read from :attr:`~deprecate._types.DeprecationConfig.args_mapping_positional_only`.
        inner_order_property: ``True`` when the wrapper is a plain :class:`property` whose ``fget`` carries
            ``@deprecated`` metadata — the *inner order* ``@property @deprecated`` (``@deprecated`` closer to
            ``def``).  In this order only ``fget`` warns; any setter or deleter added afterwards is built from the
            plain :class:`property` base and is silently unprotected.  The flag fires for every inner-order
            property, including the getter-only shape, because the canonical order is the outer
            ``@deprecated(...) @property`` (which produces a :class:`~deprecate._properties._DeprecatedProperty`
            that re-wraps every rebound accessor).  CI pipelines can filter on this field to reject the silent
            write/delete gap.  ``False`` for outer-order properties, non-property wrappers, and proxies.
        pep702_message: ``None`` for every pyDeprecate wrapper. On a row that
            :func:`~deprecate.audit.find_deprecation_wrappers` reports with ``include_pep702=True`` for an object
            deprecated only with ``warnings.deprecated``/``typing_extensions.deprecated``, the message that decorator
            recorded on ``__deprecated__`` — a string, possibly empty. It is the only metadata such an object carries,
            so ``deprecated_info`` holds no versions or target and ``empty_deprecated_in`` is ``True``.
        source_file: Absolute path of the file that defines the deprecated object, or ``None`` when it has none: a
            :func:`~deprecate.proxy.deprecated_instance` data object, a class built at runtime (a functional ``Enum``
            or a ``type()`` call), or a function compiled from a string. A class built by ``exec`` in a namespace named
            after a real module may be attributed to that module's file (Python 3.13+). For a deprecated module it is
            the module's file.
        source_line: First line of the definition — the line of its first decorator — or ``None`` with no
            ``source_file`` and for a deprecated module. Neither field takes part in equality or ``repr``.

    Example:
        >>> info = DeprecationWrapperInfo(
        ...     module="my_package.module",
        ...     function="old_function",
        ...     deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="2.0"),
        ...     invalid_args=["nonexistent"],
        ...     no_effect=True,
        ... )
        >>> info.function
        'old_function'
        >>> info.invalid_args
        ['nonexistent']

    """

    module: str = ""
    function: str = ""
    deprecated_info: DeprecationConfig = field(default_factory=DeprecationConfig)
    invalid_args: list[str] = field(default_factory=list)
    empty_args_mapping: bool = False
    identity_args_mapping: list[str] = field(default_factory=list)
    self_reference: bool = False
    no_effect: bool = False
    misconfigured_target: bool = False
    all_identity: bool = False
    chain_type: Optional[ChainType] = None
    empty_deprecated_in: bool = field(init=False, default=False)
    api_type: str = field(repr=False, default="")
    args_mapping_auto_expanded: list[str] = field(default_factory=list)
    args_mapping_positional_only: list[str] = field(default_factory=list)
    inner_order_property: bool = False
    pep702_message: Optional[str] = field(repr=False, default=None)
    source_file: Optional[str] = field(default=None, repr=False, compare=False)
    source_line: Optional[int] = field(default=None, repr=False, compare=False)
    # Policy uses the wrapped API shape even when the report labels it as a class member.
    _policy_api_types: tuple[str, ...] = field(default=(), repr=False, compare=False)
    # Each distinct schedule of a deeper stacked layer, outermost first; the expiry and grace-window gates check these
    # after ``deprecated_info`` (see :func:`_schedule_layers`).
    _inner_schedules: tuple[DeprecationConfig, ...] = field(default=(), repr=False, compare=False)
    # A generated constructor or state hook can serve several independent field migrations.
    _field_aliases: tuple[str, ...] = field(default=(), repr=False, compare=False)

    def __post_init__(self) -> None:
        """Derive ``empty_deprecated_in`` from ``deprecated_info`` and keep ``api_type`` a plain string."""
        object.__setattr__(self, "empty_deprecated_in", not self.deprecated_info.deprecated_in)
        # The classifiers hand over an ``_ApiType`` member; the public field stays a plain ``str`` so ``str()`` and
        # f-strings render the label, not the member name (a ``str`` mixin enum formats as ``_ApiType.X`` on 3.11+).
        if isinstance(self.api_type, _ApiType):
            object.__setattr__(self, "api_type", self.api_type.value)

    # Wrapped with pyDeprecate's own decorator (outer order) so the expiry audit of this package lists both
    # aliases and flags them once v1.0 is the current version; `num_warns=-1` keeps a warning on every read.
    # mypy cannot type a decorator above `@property`; pyDeprecate supports that order at runtime.
    @deprecated(  # type: ignore[prop-decorator]
        target=TargetMode.NOTIFY,
        deprecated_in="0.8",
        remove_in="1.0",
        num_warns=-1,
        message_template="'empty_mapping' was renamed to 'empty_args_mapping' in 0.8 and will be removed in 1.0.",
    )
    @property
    def empty_mapping(self) -> bool:
        """Deprecated alias for :attr:`~deprecate.audit.DeprecationWrapperInfo.empty_args_mapping`.

        !!! warning "Deprecated in 0.8"
            Renamed to :attr:`~deprecate.audit.DeprecationWrapperInfo.empty_args_mapping`.
            Will be removed in v1.0.

        Note:
            Every read emits a :class:`FutureWarning` (``num_warns=-1``). Python's default warning filter
            deduplicates per ``(message, category, module, lineno)``, so a loop at one call site shows it once under
            the default filter; under ``"always"`` every read warns.

        """
        return self.empty_args_mapping

    @deprecated(  # type: ignore[prop-decorator]
        target=TargetMode.NOTIFY,
        deprecated_in="0.8",
        remove_in="1.0",
        num_warns=-1,
        message_template=(
            "'identity_mapping' was renamed to 'identity_args_mapping' in 0.8 and will be removed in 1.0."
        ),
    )
    @property
    def identity_mapping(self) -> list[str]:
        """Deprecated alias for :attr:`~deprecate.audit.DeprecationWrapperInfo.identity_args_mapping`.

        !!! warning "Deprecated in 0.8"
            Renamed to :attr:`~deprecate.audit.DeprecationWrapperInfo.identity_args_mapping`.
            Will be removed in v1.0.

        Note:
            Every read emits a :class:`FutureWarning` (``num_warns=-1``). Python's default warning filter
            deduplicates per ``(message, category, module, lineno)``, so a loop at one call site shows it once under
            the default filter; under ``"always"`` every read warns.

        """
        return self.identity_args_mapping


# ---------------------------------------------------------------------------
# Backward-compatible constructor shim for DeprecationWrapperInfo
#
# ``empty_mapping`` and ``identity_mapping`` were renamed to
# ``empty_args_mapping`` / ``identity_args_mapping`` in v0.8.  The
# ``@property`` aliases above cover attribute *reads*; this shim patches
# ``__init__`` so old keyword arguments emit ``DeprecationWarning`` and are
# redirected to the new names rather than raising ``TypeError``.
#
# dataclasses.replace() merges all current field values with the caller's
# changes before calling ``cls(**merged)``.  Passing an old name (e.g.
# ``replace(info, empty_mapping=True)``) injects the old kwarg alongside
# the auto-copied ``empty_args_mapping`` value.  The shim detects that
# conflict and honours the old-name value (discards the auto-injected one).
#
# ADD field → add @property alias above + (old, new) pair in _dwi_compat_init.
# RENAME/REMOVE field → update _dwi_compat_init accordingly.
# ---------------------------------------------------------------------------
_dwi_orig_init = DeprecationWrapperInfo.__init__


@wraps(_dwi_orig_init)
def _dwi_compat_init(self: DeprecationWrapperInfo, *args: object, **kwargs: object) -> None:
    """Wrap the auto-generated ``__init__`` to accept legacy constructor kwargs."""
    for old, new in (
        ("empty_mapping", "empty_args_mapping"),
        ("identity_mapping", "identity_args_mapping"),
    ):
        if old in kwargs:
            warnings.warn(
                f"'{old}' was renamed to '{new}' in 0.8 and will be removed in 1.0."
                " Update your code to use the new name.",
                DeprecationWarning,
                stacklevel=_caller_stacklevel(),
            )
            old_value = kwargs.pop(old)  # always remove old kwarg so it isn't forwarded
            if new in kwargs:
                # Both names present — common via dataclasses.replace() which auto-injects
                # the current field value under the new name.  Honour the old-name value
                # (the caller's explicit intent) and discard the auto-injected value.
                kwargs.pop(new)
            kwargs[new] = old_value
    _dwi_orig_init(self, *args, **kwargs)  # type: ignore[arg-type]


DeprecationWrapperInfo.__init__ = _dwi_compat_init  # type: ignore[method-assign]


def _detect_chain_type(
    dep_info: DeprecationConfig,
    func: Callable,
    target: Any,  # noqa: ANN401
    _is_args_remap: bool,
) -> Optional[ChainType]:
    """Return the chain type when target or attrs_mapping forms a deprecation chain, else None."""
    chain_type: Optional[ChainType] = None
    # A deprecated ``deprecated_instance`` data object is a chain link too, although it is not callable.
    target_config = get_deprecation_config(target) if callable(target) or isinstance(target, _DeprecatedProxy) else None
    if target_config is not None:
        wrp_depr_tgt = target_config.target
        # Stacking composes call-time renames, so it needs a target that is called: a data object whose own config
        # reads ``ARGS_REMAP`` holds an inert ``args_mapping`` and only forwards access, a plain ``TARGET`` link.
        is_stacked = wrp_depr_tgt is TargetMode.ARGS_REMAP and callable(target)
        chain_type = ChainType.STACKED if is_stacked else ChainType.TARGET
    elif _is_args_remap:
        wrapped = getattr(func, "__wrapped__", None)
        # ``target`` is always a ``TargetMode`` (or callable/None) after normalization — the legacy
        # ``target is True`` sentinel can no longer reach here, so only ARGS_REMAP marks a stacked chain.
        wrapped_config = get_deprecation_config(wrapped) if wrapped is not None else None
        if wrapped_config is not None and wrapped_config.target is TargetMode.ARGS_REMAP:
            chain_type = ChainType.STACKED
    attrs_mapping = dep_info.attrs_mapping
    has_chained_attrs = attrs_mapping is not None and any(
        v is not None and v in attrs_mapping for v in attrs_mapping.values()
    )
    if chain_type is None and has_chained_attrs:
        chain_type = ChainType.STACKED
    return chain_type


def _validate_args_mapping(
    func: Callable,
    args_mapping: Optional[dict[str, Optional[str]]],
) -> tuple[list[str], list[str], bool]:
    """Return (invalid_args, identity_args_mapping, all_identity) for the given mapping.

    ``invalid_args`` are mapped names the function's signature does not have (never checked for a proxy), and
    ``identity_args_mapping`` the entries that map a name to itself.

    Examples:
        >>> def old(a, b): ...
        >>> _validate_args_mapping(old, {"a": "a", "x": "b"})
        (['x'], ['a'], False)
        >>> _validate_args_mapping(old, None)
        ([], [], False)

    """
    if not args_mapping:
        return [], [], False
    if isinstance(func, _DeprecatedProxy):
        invalid_args: list[str] = []
    else:
        func_args = [arg[0] for arg in get_func_arguments_types_defaults(func)]
        invalid_args = [arg for arg in args_mapping if arg not in func_args]
    identity_args_mapping = [arg for arg, val in args_mapping.items() if arg == val]
    all_identity = len(identity_args_mapping) == len(args_mapping) > 0
    return invalid_args, identity_args_mapping, all_identity


def _definition_of(obj: Any) -> Any:  # noqa: ANN401
    """Return the class or function whose source defines the deprecated *obj*, or ``None`` when there is none.

    Examples:
        >>> def old(): ...
        >>> _definition_of(staticmethod(old)) is old, _definition_of(property(old)) is old
        (True, True)
        >>> _definition_of(len) is None
        True

    """
    if isinstance(obj, _DeprecatedProxy):
        # a `deprecated_class` proxy is defined by its class, which lies beneath any further proxy stacked over it; a
        # `deprecated_instance` object, callable or not, is bound by an assignment that nothing records, so the
        # function it wraps is not where it was deprecated
        source: Any = obj
        while isinstance(source, _DeprecatedProxy):
            source = source.wrapped
        return source if inspect.isclass(source) else None
    target: Any = obj
    if isinstance(target, property):
        target = target.fget
    elif isinstance(target, cached_property):
        target = target.func
    if isinstance(target, (classmethod, staticmethod)):
        target = target.__func__
    if inspect.isclass(target):
        return target
    # `__wrapped__` leads out of an outer decorator (``functools.lru_cache``, ``functools.wraps``) to the function it
    # wraps, but stops at a proxy: reading through a `deprecated_instance` proxy would reach the object behind it
    unwrapped = inspect.unwrap(target, stop=lambda wrapper: isinstance(wrapper, _DeprecatedProxy))
    if isinstance(unwrapped, _DeprecatedProxy):
        return _definition_of(unwrapped)
    # only Python-level source (a function, method or class) can be located; a builtin or other callable has none
    if inspect.isfunction(unwrapped) or inspect.ismethod(unwrapped) or inspect.isclass(unwrapped):
        return unwrapped
    return None


def _source_location(obj: Any) -> tuple[Optional[str], Optional[int]]:  # noqa: ANN401
    """Return the absolute file and first line that define the deprecated *obj*; never raises.

    A function's line is ``co_firstlineno`` of the undecorated function, which is the line of its first decorator;
    ``__wrapped__`` leads there, also from behind an outer decorator such as :func:`functools.lru_cache`. A
    class (also behind a :func:`~deprecate.proxy.deprecated_class` proxy) uses its own ``__firstlineno__`` where Python
    sets it (3.13+) and :func:`inspect.getsourcelines` before. A :func:`~deprecate.proxy.deprecated_instance` object, a
    class built at runtime (a functional ``Enum`` or a ``type()`` call), a function compiled from a string
    (``<string>``) and anything :mod:`inspect` cannot place give ``(None, None)``. A class built by ``exec`` in a
    namespace named after a real module is placed by that module's file instead (Python 3.13+): its own
    ``__firstlineno__`` and ``__module__`` are all the lookup reads.

    Examples:
        >>> path, line = _source_location(_source_location)
        >>> path.endswith("_wrappers.py"), line > 0
        (True, True)
        >>> _source_location(object())
        (None, None)

    """
    try:
        definition = _definition_of(obj)
        if inspect.isclass(definition):
            file_name = inspect.getsourcefile(definition)
            # the class's own attribute only: an inherited one (Python 3.13+ sets it per ``class`` statement) belongs to
            # a base, so a functional ``Enum`` or a ``type()`` call would be placed at its base's file and line
            line = vars(definition).get("__firstlineno__") or inspect.getsourcelines(definition)[1]
        elif definition is not None and hasattr(definition, "__code__"):
            file_name, line = definition.__code__.co_filename, definition.__code__.co_firstlineno
        else:
            return None, None
    except Exception:
        # the location is optional metadata: whatever `inspect` or a hostile class raises (an unreadable or edited
        # source file, a metaclass that refuses an attribute), it must never fail the audit that asked for it
        return None, None
    if not file_name or file_name.startswith("<"):
        return None, None
    return os.path.abspath(file_name), line


def _scan_module_meta(mod: Any) -> DeprecationWrapperInfo:  # noqa: ANN401
    """Build :class:`~deprecate.audit.DeprecationWrapperInfo` for a deprecated module.

    Called only when the module itself carries ``__deprecation_config__`` metadata (set by
    :func:`~deprecate.module.deprecated_module`).  Bypasses callable introspection entirely because a module is not a
    callable and has no signature to validate.

    Args:
        mod: The module object carrying ``__deprecation_config__`` metadata.  The caller is responsible for
            verifying that :func:`~deprecate._types._has_deprecation_meta` returned ``True`` before calling this
            function.

    Returns:
        A :class:`~deprecate.audit.DeprecationWrapperInfo` with ``api_type="module"`` and all validation fields set
        to safe defaults (no invalid args, no misconfig).

    """
    dep_info = get_deprecation_config(mod)
    if dep_info is None:
        raise ValueError(f"Module {getattr(mod, '__name__', mod)!r} no longer carries valid deprecation metadata.")
    # Read via __dict__ to avoid triggering the PEP 562 __getattr__ hook.
    # str(mod) must be lazy — eager evaluation calls _module_repr which accesses __spec__ via getattr
    # and may trigger the module's own __getattr__ before __spec__ is in __dict__.
    _raw_name = mod.__dict__.get("__name__")
    mod_name: str = _raw_name if _raw_name is not None else str(mod)
    module_file = mod.__dict__.get("__file__")
    # A module has no callable name — its identity lives entirely in ``module``. Leave ``function``
    # empty (never a ``"(module)"`` sentinel): ``_format_report_symbol`` then renders just the module
    # name, and ``_format_subject`` picks the ``Module`` noun from ``api_type``, so no ``(module)`` label
    # can leak into report rows or expiry error messages.
    return DeprecationWrapperInfo(
        function="",
        module=mod_name,
        deprecated_info=dep_info,
        invalid_args=[],
        empty_args_mapping=True,
        identity_args_mapping=[],
        self_reference=False,
        no_effect=False,
        misconfigured_target=False,
        all_identity=False,
        chain_type=None,
        api_type=_ApiType.MODULE,
        args_mapping_auto_expanded=[],
        args_mapping_positional_only=[],
        source_file=os.path.abspath(module_file) if isinstance(module_file, str) else None,
    )


# Validation only inspects the wrapper, so its type checks must not run a user's ``skip_if`` condition.
@_static_type_view
def validate_deprecation_wrapper(func: Union[Callable, types.ModuleType]) -> DeprecationWrapperInfo:
    """Validate a deprecated callable or module wrapper and return structured metadata.

    This is a development tool to check if deprecated wrappers are configured correctly and will have the intended
    effect. It examines the ``__deprecation_config__`` attribute set by the :func:`~deprecate.deprecated` decorator
    and identifies
    configurations that would result in zero impact:

    - args_mapping keys that don't exist in the function's signature
    - Empty or None args_mapping (no argument remapping)
    - Identity mappings where key equals value (e.g., {'arg': 'arg'})
    - Target pointing to the same function (self-reference)
    - target=None with no args_mapping (just warns, no forwarding)

    Args:
        func: The deprecated wrapper to validate. Accepts either a callable decorated with ``@deprecated`` or a module
            object passed through :func:`deprecated_module`. Must have a ``__deprecation_config__`` attribute.

    Returns:
        :class:`~deprecate.audit.DeprecationWrapperInfo`: Dataclass with validation results:
            - function: Name of the wrapper being validated
            - deprecated_info: The typed :class:`~deprecate._types.DeprecationConfig` metadata from
              ``__deprecation_config__``
            - invalid_args: List of args_mapping keys not in wrapper signature
            - empty_args_mapping: True if args_mapping is None or empty
            - identity_args_mapping: List of args where key equals value (no effect)
            - self_reference: True if target is the same as the wrapper
            - no_effect: True if wrapper has zero impact (all checks combined)
            - empty_deprecated_in: True when ``deprecated_in`` is absent or empty

    Raises:
        ValueError: If the wrapper has missing or invalid ``__deprecation_config__`` metadata (expected
            :class:`~deprecate._types.DeprecationConfig`).

    Example:
        >>> from deprecate import TargetMode, deprecated, validate_deprecation_wrapper
        >>> def new_implementation(value: int) -> int:
        ...     return value * 2
        >>>
        >>> @deprecated(target=new_implementation, deprecated_in="1.0", args_mapping={"old_val": "value"})
        ... def old_func(old_val: int) -> int:
        ...     pass
        >>>
        >>> # Valid mapping to different function - has effect
        >>> result = validate_deprecation_wrapper(old_func)
        >>> result.no_effect
        False
        >>> result.invalid_args
        []

        >>> @deprecated(target=TargetMode.ARGS_REMAP, deprecated_in="1.0", args_mapping={"arg": "arg"})
        ... def identity_func(arg: int) -> int:
        ...     return arg
        >>>
        >>> # Identity mapping with self-deprecation - no effect
        >>> result = validate_deprecation_wrapper(identity_func)
        >>> result.identity_args_mapping
        ['arg']
        >>> result.no_effect
        True

    Note:
        Use this function during development or in CI to ensure deprecation decorators are configured meaningfully.
        Invalid configurations won't cause runtime errors but will silently have no effect.

    """
    if inspect.ismodule(func):
        if not _has_deprecation_meta(func):
            raise ValueError(
                f"Module {getattr(func, '__name__', func)!r} has missing or invalid `__deprecation_config__` "
                "(or legacy `__deprecated__`) metadata. Ensure `deprecated_module()` was called on it."
            )
        return _scan_module_meta(func)
    if not _has_deprecation_meta(func):
        raise ValueError(
            f"Function {getattr(func, '__name__', func)} has missing or invalid `__deprecation_config__` "
            "(or legacy `__deprecated__`) metadata. Expected `DeprecationConfig`; ensure it is decorated"
            " with `@deprecated`."
        )

    dep_info = get_deprecation_config(func)
    if dep_info is None:
        raise ValueError(f"{getattr(func, '__name__', func)!r} no longer carries valid deprecation metadata.")
    args_mapping = dep_info.args_mapping
    target = dep_info.target
    _is_args_remap = target is TargetMode.ARGS_REMAP
    _is_notify = target is TargetMode.NOTIFY

    # Self-reference: the wrapper forwards to itself. For a proxy the wrapper object is the proxy while its
    # deprecated target is the *wrapped* object, so ``target is func`` never matches — compare against
    # ``func.wrapped`` too. A proxy is self-referential only when there is *no* active remapping:
    # a proxy with non-empty ``args_mapping`` or ``attrs_mapping`` still performs meaningful transformation
    # and must not be flagged as a no-op.
    self_reference = target is not None and (
        target is func
        or (
            isinstance(func, _DeprecatedProxy)
            and target is func.wrapped
            and not dep_info.args_mapping
            and not dep_info.attrs_mapping
        )
    )
    empty_args_mapping = not args_mapping
    chain_type = _detect_chain_type(dep_info, func, target, _is_args_remap)
    invalid_args, identity_args_mapping, all_identity = _validate_args_mapping(func, args_mapping)

    # NOTIFY (target=None) is NOT no_effect — it still emits deprecation warnings.
    # When target is a different function, there's ALWAYS an effect (forwarding).
    is_self_deprecation = _is_args_remap or self_reference
    no_effect = self_reference or (is_self_deprecation and (empty_args_mapping or all_identity))

    # Construction-time `target=False` is captured in DeprecationConfig.misconfigured by the
    # decorator/proxy before normalisation; NOTIFY ignores args_mapping; ARGS_REMAP needs args_mapping.
    misconfigured_target = (
        bool(getattr(dep_info, "misconfigured", False))
        or (_is_notify and bool(args_mapping))
        or (_is_args_remap and empty_args_mapping)
    )

    function = dep_info.name or getattr(func, "__name__", str(func))
    source_file, source_line = _source_location(func)

    return DeprecationWrapperInfo(
        function=function,
        deprecated_info=dep_info,
        invalid_args=invalid_args,
        empty_args_mapping=empty_args_mapping,
        identity_args_mapping=identity_args_mapping,
        self_reference=self_reference,
        no_effect=no_effect,
        misconfigured_target=misconfigured_target,
        all_identity=all_identity,
        chain_type=chain_type,
        args_mapping_auto_expanded=list(getattr(dep_info, "args_mapping_auto_expanded", ())),
        args_mapping_positional_only=list(getattr(dep_info, "args_mapping_positional_only", ())),
        source_file=source_file,
        source_line=source_line,
    )


def _format_report_symbol(info: DeprecationWrapperInfo) -> str:
    """Return a stable fully-qualified label for report rows and error messages.

    Modules carry their name in :attr:`~deprecate.audit.DeprecationWrapperInfo.module` and leave
    ``function`` empty, so a plain ``module.function`` join would append a trailing dot. Guard against
    an empty ``function`` (or an empty ``module``) so the rendered label is always clean — e.g.
    ``tests.collections.modules.old_math`` for a deprecated module, never ``...old_math.`` or ``...(module)``.

    Examples:
        >>> _format_report_symbol(DeprecationWrapperInfo(module="pkg", function="Old.method"))
        'pkg.Old.method'
        >>> _format_report_symbol(DeprecationWrapperInfo(module="pkg", function=""))
        'pkg'

    """
    if info.module and info.function:
        return f"{info.module}.{info.function}"
    return info.module or info.function


#: Subject noun per ``api_type`` for wrappers that are not callables; every other kind reads as *Callable*.
_SUBJECT_NOUNS: dict[str, str] = {_ApiType.MODULE: "Module", _ApiType.DATA: "Instance"}


def _format_subject(info: DeprecationWrapperInfo) -> str:
    """Return the backticked subject phrase used in expiry error messages.

    Renders the noun for the wrapper's ``api_type`` followed by the backtick-quoted fully-qualified label from
    :func:`_format_report_symbol`. The noun is *Module* for a deprecated module, *Instance* for a
    :func:`~deprecate.proxy.deprecated_instance` proxy (``api_type="data"`` -- the wrapped object is not called), and
    *Callable* for everything else. Centralising this here means no expiry site inlines ``info.function`` directly
    (which is empty for modules), so an empty or sentinel module label can never leak into the text.

    Examples:
        >>> _format_subject(DeprecationWrapperInfo(module="pkg", function="old"))
        'Callable `pkg.old`'
        >>> _format_subject(DeprecationWrapperInfo(module="pkg", function="", api_type=_ApiType.MODULE.value))
        'Module `pkg`'

    """
    noun = _SUBJECT_NOUNS.get(info.api_type, "Callable")
    return f"{noun} `{_format_report_symbol(info)}`"


def _schedule_layers(info: DeprecationWrapperInfo) -> list[tuple[DeprecationWrapperInfo, str]]:
    """Return the wrapper's own schedule, then each inner schedule of a stacked layer, with the subject naming it.

    An inner view is *info* with only ``deprecated_in`` and ``remove_in`` taken from that layer, so the schedule gates
    judge it under the wrapper's own identity (and finding id) while every other setting stays the outer one.

    Examples:
        >>> inner = DeprecationConfig(deprecated_in="1.0", remove_in="2.0")
        >>> info = DeprecationWrapperInfo(
        ...     module="pkg",
        ...     function="old",
        ...     deprecated_info=DeprecationConfig(deprecated_in="3.0", remove_in="4.0"),
        ...     _inner_schedules=(inner,),
        ... )
        >>> [(view.deprecated_info.remove_in, subject) for view, subject in _schedule_layers(info)]
        [('4.0', 'Callable `pkg.old`'), ('2.0', 'Callable `pkg.old` (inner deprecation)')]

    """
    subject = _format_subject(info)
    layers = [(info, subject)]
    for config in info._inner_schedules:
        schedule = replace(info.deprecated_info, deprecated_in=config.deprecated_in, remove_in=config.remove_in)
        layers.append((replace(info, deprecated_info=schedule), f"{subject} (inner deprecation)"))
    return layers


#: Class-member ``api_type`` labels per member kind, as ``(plain, with args_mapping)``; a constructor is keyed by
#: ``"__init__"``, any other member by its descriptor kind, and an unlisted kind is a plain method.
_MEMBER_API_TYPES: dict[Optional[str], tuple[_ApiType, _ApiType]] = {
    "__init__": (_ApiType.CLASS_CONSTRUCTOR, _ApiType.CLASS_CONSTRUCTOR_ARGS),
    "classmethod": (_ApiType.CLASSMETHOD, _ApiType.CLASSMETHOD_ARGS),
    "staticmethod": (_ApiType.STATICMETHOD, _ApiType.STATICMETHOD_ARGS),
}
_METHOD_API_TYPES = (_ApiType.CLASS_METHOD, _ApiType.CLASS_METHOD_ARGS)


def _classify_member_api_type(member_name: str, descriptor_kind: Optional[str], has_mapping: bool) -> _ApiType:
    """Classify the API type for a deprecated class member (method, constructor, descriptor).

    Examples:
        >>> _classify_member_api_type("__init__", None, False).value
        'class constructor'
        >>> _classify_member_api_type("create", "classmethod", True).value
        'classmethod args'
        >>> _classify_member_api_type("run", None, False).value
        'class method'

    """
    member_kind = "__init__" if member_name == "__init__" else descriptor_kind
    plain, mapped = _MEMBER_API_TYPES.get(member_kind, _METHOD_API_TYPES)
    return mapped if has_mapping else plain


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


def _classify_class_api_type(cls: type, has_mapping: bool) -> _ApiType:
    """Classify a deprecated class: a dataclass (its attributes when remapped) or any other class.

    Examples:
        >>> from dataclasses import dataclass
        >>> @dataclass
        ... class Point:
        ...     x: int
        >>> _classify_class_api_type(Point, False).value, _classify_class_api_type(dict, False).value
        ('dataclass', 'class')

    """
    # `is_dataclass` by stored attributes, so no attribute hook of a metaclass runs
    if _type_entry(cls, "__dataclass_fields__") is not _MISSING:
        return _ApiType.DATACLASS_ATTRIBUTES if has_mapping else _ApiType.DATACLASS
    return _ApiType.CLASS


def _classify_wrapper_api_type(
    wrapped_obj: Any,  # noqa: ANN401
    info: DeprecationWrapperInfo,
    *,
    member_name: Optional[str] = None,
    descriptor_kind: Optional[str] = None,
) -> _ApiType:
    """Classify wrapper kind for markdown report rows."""
    has_mapping = bool(info.deprecated_info.args_mapping)

    if member_name is not None:
        return _classify_member_api_type(member_name, descriptor_kind, has_mapping)

    if inspect.ismodule(wrapped_obj):
        return _ApiType.MODULE

    # by the real type: `isinstance` also reads `__class__`, which a metaclass of the audited package can refuse
    if issubclass(type(wrapped_obj), _DeprecatedProxy):
        while issubclass(type(wrapped_obj), _DeprecatedProxy):
            wrapped_obj = wrapped_obj.wrapped
        # a proxy around a class reads as that class; around anything else it is a deprecated data instance
        return _classify_class_api_type(wrapped_obj, has_mapping) if inspect.isclass(wrapped_obj) else _ApiType.DATA

    if inspect.isclass(wrapped_obj):
        return _classify_class_api_type(wrapped_obj, has_mapping)

    return _ApiType.ARGS if has_mapping else _ApiType.CALLABLE
