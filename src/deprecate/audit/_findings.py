"""Findings: one record per problem an audit check finds in a deprecated wrapper.

The ``validate_*`` functions of :mod:`deprecate.audit` return message strings.
:func:`~deprecate.audit.audit_deprecations` returns these records instead, and the CLI gates on them, so the exit code
of every subcommand is computed in one place from the rule each finding belongs to. One finding covers one rule on one
wrapper: a wrapper with three invalid argument names is one ``invalid-args`` finding with three ``details``.

Copyright (C) 2020-2026 Jiri Borovec <6035284+Borda@users.noreply.github.com>

"""

import enum
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import quote

from deprecate._types import TargetMode
from deprecate.audit._wrappers import DeprecationWrapperInfo, _format_subject

_MIN_GRACE_SLUG = "min-grace"
_MESSAGE_REQUIRED_SLUG = "message-required"


class FindingRule(str, enum.Enum):
    """What a :class:`~deprecate.audit.Finding` is about; the value is the slug finding ids and reports show.

    The values are stable, and a new rule may be added in a minor release. ``MIN_GRACE`` and ``MESSAGE_REQUIRED`` equal
    the members of :class:`~deprecate.audit.PolicyRule`.

    Examples:
        >>> FindingRule("expired") is FindingRule.EXPIRED
        True

    """

    INVALID_ARGS = "invalid-args"
    MISCONFIGURED_TARGET = "misconfigured-target"
    INNER_ORDER_PROPERTY = "inner-order-property"
    IDENTITY_MAPPING = "identity-mapping"
    NO_EFFECT = "no-effect"
    POSITIONAL_ONLY_MAPPING = "positional-only-mapping"
    CHAIN = "chain"
    EXPIRED = "expired"
    #: The two policy rules keep the slugs of :class:`~deprecate.audit.PolicyRule`.
    MIN_GRACE = _MIN_GRACE_SLUG
    MESSAGE_REQUIRED = _MESSAGE_REQUIRED_SLUG

    # the plain value in text on every Python version, which differ for a ``str`` enum
    __str__ = str.__str__


#: The name the CLI and the check modules use.
_Rule = FindingRule


class _Check(str, enum.Enum):
    """The check family that derives a finding."""

    CHECK = "check"
    EXPIRY = "expiry"
    POLICY = "policy"
    CHAINS = "chains"

    __str__ = str.__str__


#: The check that owns each rule, shared by audit findings and CLI gates.
_RULE_CHECKS: dict[_Rule, _Check] = {
    _Rule.INVALID_ARGS: _Check.CHECK,
    _Rule.MISCONFIGURED_TARGET: _Check.CHECK,
    _Rule.INNER_ORDER_PROPERTY: _Check.CHECK,
    _Rule.IDENTITY_MAPPING: _Check.CHECK,
    _Rule.NO_EFFECT: _Check.CHECK,
    _Rule.POSITIONAL_ONLY_MAPPING: _Check.CHECK,
    _Rule.CHAIN: _Check.CHAINS,
    _Rule.EXPIRED: _Check.EXPIRY,
    _Rule.MIN_GRACE: _Check.POLICY,
    _Rule.MESSAGE_REQUIRED: _Check.POLICY,
}


def _id_symbol(symbol: str, field_aliases: Sequence[str]) -> str:
    """Name a wrapper as its finding ids do, so a gap that skips the wrapper matches the ids it kept from being derived.

    Examples:
        >>> _id_symbol("Parcel.old", ())
        'Parcel.old'
        >>> _id_symbol("Parcel.__init__", ("size", "weight"))
        '[size,weight]Parcel.__init__'

    """
    if not field_aliases:
        return symbol
    # Qualify the entire symbol so a literal alias such as "__init__[x]" cannot impersonate a hook.
    # Quote punctuation and preserve lone surrogates so distinct aliases keep distinct IDs.
    names = ",".join(quote(str.encode(name, errors="surrogatepass"), safe="") for name in field_aliases)
    return f"[{names}]{symbol}"


@dataclass(frozen=True)
class Finding:
    """One problem found in one deprecated wrapper; the library builds it, so the constructor is no stable API.

    :attr:`id`, the values of ``rule`` and the attribute names are stable. The wording of ``message``, ``label`` and
    ``details`` is not, so match findings on ``id`` or ``rule``, never on text.

    Attributes:
        rule: What the finding is about.
        check: The ``pydeprecate`` subcommand that derives the rule: ``"check"``, ``"expiry"``, ``"policy"`` or
            ``"chains"``.
        module: Module the wrapper is reported under.
        symbol: Wrapper name (empty for a deprecated module).
        api_type: The wrapper's :attr:`~deprecate.audit.DeprecationWrapperInfo.api_type`.
        label: Backticked subject phrase, such as a callable's qualified name.
        message: Human-readable text; for ``expired`` and the policy rules, the message the Python API returns.
        details: Rule-specific items, such as the invalid argument names or the chain kind.
        deprecated_in: The wrapper's ``deprecated_in``, ``None`` when empty or not a string.
        remove_in: The wrapper's ``remove_in``, ``None`` when empty or not a string.
        source_file: Absolute path of the file defining the wrapper, ``None`` when it cannot be located.
        source_line: First line of the wrapper's definition, ``None`` when unknown.

    """

    rule: FindingRule
    check: str
    module: str
    symbol: str
    api_type: str
    label: str
    message: str
    details: tuple[str, ...] = ()
    deprecated_in: Optional[str] = None
    remove_in: Optional[str] = None
    source_file: Optional[str] = None
    source_line: Optional[int] = None
    _field_aliases: tuple[str, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        """Drop a version that is not a string: the decorator accepts any value, a report or a caller does not."""
        for name in ("deprecated_in", "remove_in"):
            # the type itself, since ``isinstance`` would read a ``__class__`` the audited package defines
            if not issubclass(type(getattr(self, name)), str):
                object.__setattr__(self, name, None)

    @property
    def id(self) -> str:
        """Identify a finding by rule, module and symbol, qualifying shared field hooks by their aliases.

        The CLI writes the same string to its report and matches baselines on it. It is a property, so
        :func:`dataclasses.asdict` leaves it out.

        """
        return f"{self.rule.value}:{self.module}:{_id_symbol(self.symbol, self._field_aliases)}"


#: The name the CLI and the check modules use.
_Finding = Finding


def _make_finding(
    info: DeprecationWrapperInfo, rule: _Rule, check: _Check, message: str, details: tuple[str, ...] = ()
) -> _Finding:
    """Build a finding for *info*, copying the wrapper's identity and schedule.

    Examples:
        >>> from deprecate._types import DeprecationConfig
        >>> config = DeprecationConfig(deprecated_in="1.0")
        >>> info = DeprecationWrapperInfo(module="pkg", function="old", deprecated_info=config)
        >>> finding = _make_finding(info, _Rule.EXPIRED, _Check.EXPIRY, "gone")
        >>> finding.id, finding.deprecated_in, finding.remove_in
        ('expired:pkg:old', '1.0', None)

    """
    config = info.deprecated_info
    return _Finding(
        rule=rule,
        check=check,
        module=info.module,
        symbol=info.function,
        api_type=info.api_type,
        label=_format_subject(info),
        message=message,
        details=details,
        deprecated_in=config.deprecated_in or None,
        remove_in=config.remove_in or None,
        source_file=info.source_file,
        source_line=info.source_line,
        _field_aliases=info._field_aliases,
    )


def _misconfiguration(info: DeprecationWrapperInfo) -> str:
    """Name the contradictory target configuration that makes *info* a ``misconfigured-target`` finding.

    Examples:
        >>> from deprecate._types import DeprecationConfig
        >>> config = DeprecationConfig(target=None, args_extra={"bias": 1}, misconfigured=True, call_options_inert=True)
        >>> _misconfiguration(DeprecationWrapperInfo(module="pkg", function="OLD", deprecated_info=config))
        '`args_extra` on a served object that is not callable'
        >>> config = DeprecationConfig(target=TargetMode.ARGS_REMAP, args_mapping={}, misconfigured=True)
        >>> _misconfiguration(DeprecationWrapperInfo(module="pkg", function="OLD", deprecated_info=config))
        '`TargetMode.ARGS_REMAP` with an empty `args_mapping`'

    """
    config = info.deprecated_info
    if config.call_options_inert:
        # Checked first: for an object that is never called the stored target reads as ``ARGS_REMAP`` (an
        # ``args_mapping`` without a replacement), ``None`` (``args_extra`` alone) or the replacement itself, and none
        # of the target-based labels below would name the real problem.
        options = " and ".join(f"`{name}`" for name in ("args_mapping", "args_extra") if getattr(config, name))
        return f"{options or 'call-time options'} on a served object that is not callable"
    if config.target is TargetMode.ARGS_REMAP:
        if not config.args_mapping:
            return "`TargetMode.ARGS_REMAP` with an empty `args_mapping`"
        if config.attrs_mapping:
            return "`TargetMode.ARGS_REMAP` with both mappings (attribute redirects remain active)"
        return "misconfigured `TargetMode.ARGS_REMAP`"
    if config.target is TargetMode.ATTRS_REMAP:
        # ``ATTRS_REMAP`` needs an ``attrs_mapping`` and ignores call-time options such as ``args_mapping``
        if not config.attrs_mapping:
            return "`TargetMode.ATTRS_REMAP` without an `attrs_mapping`"
        ignored = next((name for name in ("args_mapping", "args_extra") if getattr(config, name)), None)
        if ignored is not None:
            return f"`TargetMode.ATTRS_REMAP` with `{ignored}`"
        # Legacy target normalization can preserve the misconfiguration flag without any call-time options.
        return "misconfigured `TargetMode.ATTRS_REMAP` (for example, normalized from `target=False`)"
    for field_name in ("args_mapping", "attrs_mapping", "args_extra"):
        if getattr(config, field_name):
            return f"`TargetMode.NOTIFY` with `{field_name}`"
    return "`target=False`"


def _no_effect_reasons(info: DeprecationWrapperInfo) -> tuple[str, ...]:
    """Return why *info* has no effect on its callers, in report order.

    Examples:
        >>> info = DeprecationWrapperInfo(module="pkg", function="old", empty_args_mapping=True, self_reference=True)
        >>> _no_effect_reasons(info)
        ('Empty mapping', 'Self reference')

    """
    reasons = (
        (info.empty_args_mapping, "Empty mapping"),
        (info.self_reference, "Self reference"),
        (info.all_identity, "All identity mappings"),
    )
    return tuple(reason for flagged, reason in reasons if flagged)


def _wrapper_findings(info: DeprecationWrapperInfo) -> list[_Finding]:
    """Derive the configuration findings of one wrapper, the ``check`` and ``chains`` families.

    The order is fixed: ``invalid-args``, ``misconfigured-target``, ``inner-order-property``, ``identity-mapping``,
    ``no-effect``, ``positional-only-mapping``, ``chain``.

    Examples:
        >>> info = DeprecationWrapperInfo(module="pkg", function="old", invalid_args=["a", "b"], no_effect=True)
        >>> [(finding.rule.value, finding.details) for finding in _wrapper_findings(info)]
        [('invalid-args', ('a', 'b')), ('no-effect', ())]

    """
    label = _format_subject(info)
    findings: list[_Finding] = []
    if info.invalid_args:
        # a mapping key may be any object, which only the text form can join
        names = tuple(map(str, info.invalid_args))
        message = f"{label} maps argument(s) its signature does not have: {', '.join(names)}"
        findings.append(_make_finding(info, _Rule.INVALID_ARGS, _Check.CHECK, message, names))
    if info.misconfigured_target:
        case = _misconfiguration(info)
        message = f"{label} has a contradictory target configuration: {case}"
        findings.append(_make_finding(info, _Rule.MISCONFIGURED_TARGET, _Check.CHECK, message, (case,)))
    if info.inner_order_property:
        message = f"{label} is an inner-order `@property @deprecated`; its setter and deleter are unprotected"
        findings.append(_make_finding(info, _Rule.INNER_ORDER_PROPERTY, _Check.CHECK, message))
    if info.identity_args_mapping:
        names = tuple(map(str, info.identity_args_mapping))
        message = f"{label} maps argument(s) to themselves: {', '.join(names)}"
        findings.append(_make_finding(info, _Rule.IDENTITY_MAPPING, _Check.CHECK, message, names))
    if info.no_effect:
        reasons = _no_effect_reasons(info)
        message = f"{label} has no effect on its callers" + (f": {', '.join(reasons)}" if reasons else "")
        findings.append(_make_finding(info, _Rule.NO_EFFECT, _Check.CHECK, message, reasons))
    if info.args_mapping_positional_only:
        names = tuple(map(str, info.args_mapping_positional_only))
        message = f"{label} maps argument(s) to positional-only constructor parameters: {', '.join(names)}"
        findings.append(_make_finding(info, _Rule.POSITIONAL_ONLY_MAPPING, _Check.CHECK, message, names))
    if info.chain_type is not None:
        kind = info.chain_type.value
        message = f"{label} forms a `{kind}` deprecation chain"
        findings.append(_make_finding(info, _Rule.CHAIN, _Check.CHAINS, message, (kind,)))
    return findings
