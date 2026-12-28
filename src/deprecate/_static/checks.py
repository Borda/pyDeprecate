"""The rules' view of static rows: which settings the source settled, and the policy findings over those rows.

Shared by the public validators in :mod:`deprecate.audit` and the CLI's checks layer; nothing here prints. A rule judges
only the rows whose settings it reads were settled by the source.

"""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Optional

from deprecate._static.consts import _EXPIRY_KEYWORDS, _GRACE_KEYWORDS, _GUIDANCE_KEYWORDS, _INNER_START
from deprecate._static.model import _StaticWrapperInfo
from deprecate.audit._findings import _Finding, _Rule
from deprecate.audit._policy import _OnUnparsableVersion, _policy_findings, _PolicySpec
from deprecate.audit._wrappers import DeprecationWrapperInfo


def _unresolved(info: DeprecationWrapperInfo) -> Mapping[str, str]:
    """Return the settings of *info* the source did not settle, each with its gap detail (none for an imported wrapper).

    Examples:
        >>> _unresolved(DeprecationWrapperInfo())
        {}
        >>> _unresolved(_StaticWrapperInfo(unresolved={"remove_in": "`remove_in` is `VERSION`, not a literal"}))
        {'remove_in': '`remove_in` is `VERSION`, not a literal'}

    """
    return info.unresolved if isinstance(info, _StaticWrapperInfo) else {}


def _resolved(wrappers: Sequence[DeprecationWrapperInfo], keywords: Sequence[str]) -> list[DeprecationWrapperInfo]:
    """Return the wrappers whose settings among *keywords* the source settled, so a rule never judges a guessed value.

    Examples:
        >>> unsettled = _StaticWrapperInfo(unresolved={"remove_in": "not a literal"})
        >>> len(_resolved([unsettled, DeprecationWrapperInfo()], ["remove_in"]))
        1
        >>> len(_resolved([unsettled], ["target"]))
        1

    """
    # Schedule rules skip unset outer dates but still inspect readable inner layers.
    schedule = tuple(keywords) in (_EXPIRY_KEYWORDS, _GRACE_KEYWORDS)
    return [
        info
        for info in wrappers
        if (schedule and info._inner_schedules) or not any(key in _unresolved(info) for key in keywords)
    ]


def _unresolved_grace_kind(info: DeprecationWrapperInfo, spec: _PolicySpec) -> bool:
    """Check whether an unresolved wrapper kind prevents choosing a window that some layer of the wrapper needs."""
    if not spec.kind_is_unresolved(info):
        return False
    unresolved = _unresolved(info)
    own = info.deprecated_info
    # a layer needs the window once it has both dates, a date the source does not settle included
    needs_window = [
        bool(own.deprecated_in or "deprecated_in" in unresolved) and bool(own.remove_in or "remove_in" in unresolved)
    ]
    needs_window += [
        bool(layer.deprecated_in or _INNER_START in unresolved) and bool(layer.remove_in)
        for layer in info._inner_schedules
    ]
    return any(needs_window)


def _static_policy_findings(
    wrappers: list[DeprecationWrapperInfo],
    spec: _PolicySpec,
    *,
    on_unparsable: Optional[_OnUnparsableVersion] = None,
) -> list[_Finding]:
    """Evaluate each policy rule on its resolved rows, preserving import-scan finding order.

    An unresolved version does not hide a provable guidance violation, and an unresolved target does not hide a provable
    grace-window violation. Parsing and optional dependency failures propagate without printing anything.

    """
    findings: list[_Finding] = []
    if spec.checks_grace:
        findings += _policy_findings(
            _resolved(wrappers, _GRACE_KEYWORDS), replace(spec, message_required=False), on_unparsable=on_unparsable
        )
    if spec.message_required:
        findings += _policy_findings(_resolved(wrappers, _GUIDANCE_KEYWORDS), spec.without_grace())
    order = {(info.module, info.function): index for index, info in enumerate(wrappers)}
    return sorted(findings, key=lambda f: (order.get((f.module, f.symbol), 0), f.rule is _Rule.MESSAGE_REQUIRED))
