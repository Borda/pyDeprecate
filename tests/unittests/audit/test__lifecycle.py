"""Unit tests for private helpers in :mod:`deprecate.audit._lifecycle`."""

import importlib
import importlib.metadata
import importlib.util
import types
import warnings
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from deprecate import (
    TargetMode,
    assert_no_warnings,
    deprecated,
    validate_deprecation_expiry,
)
from deprecate._types import DeprecationConfig
from deprecate.audit import (
    DeprecationStatus,
    DeprecationWrapperInfo,
    validate_deprecation_wrapper,
)
from deprecate.audit._lifecycle import (
    _check_expiry_for_callables,
    _expiry_findings,
    _get_deprecation_status,
    _get_package_version,
    _normalize_version_string,
    _parse_version,
)
from tests._helpers import _PACKAGING_AVAILABLE, _requires_packaging
from tests.collections.misconfigured import make_malformed_remove_in_wrapper

# Optional dependency: ``packaging`` ships with the ``[audit]`` extra. Guard the import at module level so
# collection never fails; the tests that use ``Version`` are gated by ``@_requires_packaging``.
if _PACKAGING_AVAILABLE:
    from packaging.version import Version


class TestGetPackageVersion:
    """Tests for _get_package_version — resolves a package version string via two fallback strategies."""

    @patch.object(importlib.metadata, "version", lambda _name: "3.1.4")
    def test_returns_version_from_metadata(self) -> None:
        """Happy path: importlib.metadata.version() returns the version string directly."""
        assert _get_package_version("anything") == "3.1.4"

    @patch.object(importlib.metadata, "version", side_effect=Exception("no meta"))
    def test_falls_back_to_dunder_version(self, mock_version: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
        """When importlib.metadata fails, falls back to reading __version__ from the imported module."""
        fake_module = types.ModuleType("fake_pkg")
        setattr(fake_module, "__version__", "2.3.4")
        monkeypatch.setattr(importlib, "import_module", lambda _name: fake_module)

        assert _get_package_version("fake_pkg") == "2.3.4"

    def test_raises_import_error_when_both_methods_fail(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When both importlib.metadata and import_module fail, raises ImportError with a clear message."""

        def _raise_exc(_name: str) -> None:
            raise Exception("not found")

        monkeypatch.setattr(importlib.metadata, "version", _raise_exc)
        monkeypatch.setattr(importlib, "import_module", _raise_exc)

        with pytest.raises(ImportError, match="Could not determine version"):
            _get_package_version("nonexistent_package_xyz")

    @patch.object(importlib.metadata, "version", side_effect=Exception("no meta"))
    def test_raises_import_error_when_module_has_no_dunder_version(
        self, mock_version: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When importlib.metadata fails and the imported module has no __version__, raises ImportError."""
        bare_module = types.ModuleType("bare_pkg")  # no __version__ attribute
        monkeypatch.setattr(importlib, "import_module", lambda _name: bare_module)

        with pytest.raises(ImportError, match="Could not determine version"):
            _get_package_version("bare_pkg")


@_requires_packaging
class TestParseVersion:
    """Tests for _parse_version — wraps packaging.version.Version with a ValueError on bad input."""

    @pytest.mark.parametrize("version", ["1.0", "2.3.4", "0.5.0a1", "1.0.0.post1", "1.0.0rc1"])
    def test_parses_valid_pep440_strings(self, version: str) -> None:
        """All valid PEP 440 version strings parse without error."""
        parsed = _parse_version(version)
        assert parsed is not None

    def test_invalid_version_raises_value_error(self) -> None:
        """Non-PEP-440 strings raise ValueError with a clear message."""
        with pytest.raises(ValueError, match="Failed to parse version"):
            _parse_version("not-a-version")

    def test_version_ordering_follows_pep440(self) -> None:
        """Pre-release stages order: alpha < beta < rc < stable < post."""
        stages = ["1.0.0a1", "1.0.0b1", "1.0.0rc1", "1.0.0", "1.0.0.post1"]
        parsed = [_parse_version(v) for v in stages]
        assert parsed == sorted(parsed)

    def test_major_minor_comparison(self) -> None:
        """Major and minor version components compare correctly."""
        assert _parse_version("1.0") < _parse_version("2.0")
        assert _parse_version("1.0") < _parse_version("1.1")
        assert _parse_version("1.0.0") == _parse_version("1.0")


class TestGetDeprecationStatus:
    """Tests for _get_deprecation_status lifecycle classification return values."""

    def test_status_no_removal_target_without_current_version_and_remove(self) -> None:
        """Missing current version with no remove_in maps to No Removal Target."""

        @deprecated(target=TargetMode.NOTIFY, deprecated_in="1.0", remove_in=None)  # type: ignore[arg-type]
        def function() -> None:
            pass

        info = validate_deprecation_wrapper(function)
        status = _get_deprecation_status(info, current_version=None)
        assert status is DeprecationStatus.NO_REMOVAL_TARGET
        assert status.value == DeprecationStatus.NO_REMOVAL_TARGET.value

    @_requires_packaging
    @pytest.mark.parametrize(
        ("deprecated_in", "remove_in", "current", "expected"),
        [
            pytest.param(
                "1.0",
                "2.0",
                "1.5",
                DeprecationStatus.ACTIVE_WARNING,
                id="active-warning-with-current-version-and-future-remove-in",
            ),
            pytest.param(
                "1.0", "not-a-version", "1.5", DeprecationStatus.INVALID_REMOVAL_TARGET, id="invalid-removal-target"
            ),
            pytest.param(
                "1.0",
                "9.0",
                "0.5",
                DeprecationStatus.SCHEDULED_DEPRECATION,
                id="scheduled-deprecation-current-below-deprecated-in",
            ),
            # ``0.10.dev0`` parses as a dev pre-release with base ``0.10`` matching remove_in's base.
            pytest.param(
                "0.1",
                "0.10",
                "0.10.dev0",
                DeprecationStatus.REMOVAL_IMMINENT,
                id="removal-imminent-on-prerelease-of-same-base",
            ),
            pytest.param(
                "0.1",
                "0.9",
                "0.9rc1",
                DeprecationStatus.REMOVE_BEFORE_RELEASE,
                id="remove-before-release-on-rc-of-same-base",
            ),
            pytest.param(
                "0.1",
                "0.9",
                "1.0",
                DeprecationStatus.PAST_REMOVAL_DATE,
                id="past-removal-date-when-current-at-or-above-remove-in",
            ),
        ],
    )
    def test_current_version_selects_lifecycle_stage(
        self, deprecated_in: str, remove_in: str, current: str, expected: DeprecationStatus
    ) -> None:
        """The current version, compared with ``deprecated_in`` and ``remove_in``, selects the lifecycle status.

        See ``_get_deprecation_status``. The cases cover:

        - a current version before ``remove_in`` maps to ``ACTIVE_WARNING`` (Deprecation Active);
        - a non-parseable ``remove_in`` maps to ``INVALID_REMOVAL_TARGET``;
        - ``current_version < deprecated_in`` maps to ``SCHEDULED_DEPRECATION``: ``deprecated_in`` parses cleanly
          and the current version is below it, so the symbol is not yet emitting warnings to end users;
        - a pre-release (``dev``/``a``/``b``) of the same base as ``remove_in`` maps to ``REMOVAL_IMMINENT``: the
          current release is a development pre-release of the eventual ``remove_in`` base, so the audit elevates
          the status above plain ``ACTIVE_WARNING`` to flag impending removal;
        - an RC pre-release of the same base as ``remove_in`` maps to ``REMOVE_BEFORE_RELEASE``: the same elevation
          path, but RC pre-releases trip the higher bucket (it inspects ``current_version.pre[0] == "rc"`` after
          confirming ``same_base``);
        - ``current_version >= remove_in`` maps to ``PAST_REMOVAL_DATE``: the symbol should have been deleted before
          this release, so the audit surfaces it as overdue.

        """

        @deprecated(target=TargetMode.NOTIFY, deprecated_in=deprecated_in, remove_in=remove_in)
        def function() -> None:
            pass

        info = validate_deprecation_wrapper(function)
        status = _get_deprecation_status(info, current_version=Version(current))
        assert status is expected
        assert status.value == expected.value

    @pytest.mark.filterwarnings("ignore::UserWarning")
    def test_status_unknown_when_current_version_none_and_remove_in_set(self) -> None:
        """``current_version=None`` with a ``remove_in`` set → ``STATUS_UNKNOWN``.

        Without a current version the audit cannot place the symbol on the lifecycle timeline,
        but the presence of ``remove_in`` distinguishes this from ``NO_REMOVAL_TARGET``.  No
        packaging requirement because the function returns before any version parsing runs.

        """

        @deprecated(target=TargetMode.NOTIFY, deprecated_in="1.0", remove_in="2.0")
        def function() -> None:
            pass

        info = validate_deprecation_wrapper(function)
        status = _get_deprecation_status(info, current_version=None)
        assert status is DeprecationStatus.STATUS_UNKNOWN
        assert status.value == DeprecationStatus.STATUS_UNKNOWN.value


@_requires_packaging
class TestValidateDeprecationExpiryDefaults:
    """validate_deprecation_expiry must cover class members by default — it is the CI enforcement gate."""

    def test_default_includes_expired_class_members(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A deprecated method past its deadline is reported without passing ``include_members``.

        A team wires the documented one-liner ``validate_deprecation_expiry(my_package, __version__)``
        into CI and believes all deprecations are enforced. If the default excluded class members, every
        deprecated method, constructor, classmethod, staticmethod, and property would silently outlive its
        ``remove_in`` deadline while discovery (``find_deprecation_wrappers``) and reporting
        (``generate_deprecation_table``) show them by default.

        """
        mod = types.ModuleType("test_mod_expiry_member_default")

        # one-off mechanical fixture: wrapper belongs to a dynamically-built class attached to types.ModuleType
        class Service:
            @deprecated(deprecated_in="0.1", remove_in="0.5")
            def old_compute(self, x: int) -> int:
                """Deprecated self-deprecation past its removal deadline."""
                return x

        # find_deprecation_wrappers filters by __module__; inline class defaults to test-file module
        monkeypatch.setattr(Service, "__module__", mod.__name__)
        mod.Service = Service  # type: ignore[attr-defined]

        with assert_no_warnings():
            expired = validate_deprecation_expiry(mod, "1.0")

        assert len(expired) == 1
        assert "old_compute" in expired[0]


class TestNormalizeVersionStringLocalSegment:
    """The label-normalizing regex must not touch the PEP 440 local segment, and only one leading v strips."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            pytest.param("1.2.3+cuda", "1.2.3+cuda", id="local-segment-kept"),
            pytest.param("1.0.dev+build.a", "1.0.dev0+build.a", id="public-label-normalized-local-kept"),
            pytest.param("vv1.0", "v1.0", id="single-leading-v-stripped"),
        ],
    )
    def test_normalizes_public_part_only(self, raw: str, expected: str) -> None:
        """Labels in the public version are normalized; the local segment and all but one leading ``v`` survive.

        A legitimate local like ``1.2.3+cuda`` used to become ``1.2.3+cuda0``: the trailing ``a`` of ``cuda`` was
        read as a bare ``a`` pre-release label because the regex ran over the whole string. Splitting off the local
        segment first keeps CUDA/build locals intact while a bare ``dev`` in the public part still gains its ``0``,
        and only one left-anchored ``v`` is removed (``lstrip`` used to strip every leading ``v``).

        """
        assert _normalize_version_string(raw) == expected


class TestBatchExpiryUnparsableVersion:
    """An unparsable ``remove_in`` in a batch scan warns instead of being silently skipped."""

    @_requires_packaging
    def test_error_warning_filter_still_records_skipped_expiry(self) -> None:
        """A CLI gap callback still records an invalid deadline when warnings are errors.

        A scanned package may change the process warning filter before the expiry gate runs. The gate must still
        collect the skipped wrapper so strict mode can reject the incomplete audit.
        """
        info = DeprecationWrapperInfo(function="pkg.broken", deprecated_info=DeprecationConfig(remove_in="invalid"))
        skipped: list[DeprecationWrapperInfo] = []
        with warnings.catch_warnings():
            warnings.simplefilter("error", UserWarning)
            findings = _expiry_findings([info], "2.0", on_unparsable=skipped.append)
        assert findings == []
        assert skipped == [info]

    @_requires_packaging
    def test_custom_warning_hook_error_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An unrelated failure from a custom warning hook is not mistaken for a warning filter.

        An application can install its own warning handler, and an error in that handler must remain visible even
        when the audit caller records skipped checks.
        """
        info = DeprecationWrapperInfo(function="pkg.broken", deprecated_info=DeprecationConfig(remove_in="invalid"))
        skipped: list[DeprecationWrapperInfo] = []

        def _failing_hook(*args: object, **kwargs: object) -> None:
            raise UserWarning("warning hook failed")

        with warnings.catch_warnings():
            warnings.simplefilter("always", UserWarning)
            monkeypatch.setattr(warnings, "showwarning", _failing_hook)
            with pytest.raises(UserWarning, match="warning hook failed"):
                _expiry_findings([info], "2.0", on_unparsable=skipped.append)
        assert skipped == [info]

    @_requires_packaging
    def test_unparsable_remove_in_warns_and_is_not_expired(self) -> None:
        """A typo'd ``remove_in`` emits a UserWarning and is excluded from the expired list, not dropped silently.

        A permanently un-expirable wrapper (broken version string) would otherwise pass the CI expiry gate forever
        with no signal; warning per skip surfaces the misconfiguration while the rest of the batch keeps scanning.
        """
        info = DeprecationWrapperInfo(
            function="pkg.broken",
            deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="not.a.version!!"),
        )
        with pytest.warns(
            UserWarning, match=r"`pkg\.broken` has an unparsable `remove_in` version `not\.a\.version!!`"
        ):
            expired = _check_expiry_for_callables([info], "2.0")
        assert expired == []

    @_requires_packaging
    def test_on_unparsable_called_once_per_skipped_wrapper_before_its_warning(self) -> None:
        """The ``on_unparsable`` callback fires once per unparsable ``remove_in``, in scan order, before its warning.

        The CLI hands in a callback that records a gap on a channel the audited package cannot silence, so it must
        see exactly the wrappers that were skipped: never a wrapper with a parsable ``remove_in`` (expired or not) or
        with no ``remove_in`` at all. Each call precedes the warning of that same wrapper, so even a failing warning
        hook cannot prevent recording the gap and the second skip is reported after the first.
        """
        broken_real = validate_deprecation_wrapper(make_malformed_remove_in_wrapper())
        broken_info = DeprecationWrapperInfo(
            function="pkg.broken",
            deprecated_info=DeprecationConfig(deprecated_in="1.0", remove_in="not.a.version!!"),
        )
        results = [
            DeprecationWrapperInfo(function="pkg.due", deprecated_info=DeprecationConfig(remove_in="1.0")),
            broken_real,
            DeprecationWrapperInfo(function="pkg.open_ended", deprecated_info=DeprecationConfig(deprecated_in="1.0")),
            DeprecationWrapperInfo(function="pkg.later", deprecated_info=DeprecationConfig(remove_in="9.0")),
            broken_info,
        ]
        calls: list[tuple[str, int]] = []

        with pytest.warns(UserWarning, match="unparsable") as warned:
            expired = _expiry_findings(
                results, "2.0", on_unparsable=lambda info: calls.append((info.function, len(warned)))
            )

        assert calls == [(broken_real.function, 0), ("pkg.broken", 1)]
        assert [finding.symbol for finding in expired] == ["pkg.due"]  # the skips are not findings


def _stacked(outer: tuple[str, str], *inner: tuple[str, str]) -> DeprecationWrapperInfo:
    """Return a stacked wrapper row with the ``(deprecated_in, remove_in)`` schedule of each layer, outermost first."""
    return DeprecationWrapperInfo(
        module="pkg",
        function="old",
        deprecated_info=DeprecationConfig(deprecated_in=outer[0], remove_in=outer[1]),
        _inner_schedules=tuple(DeprecationConfig(deprecated_in=start, remove_in=end) for start, end in inner),
    )


class _StrictVersion:
    """Version object of a third-party library that refuses to be compared with any other type."""

    def __eq__(self, other: object) -> bool:
        raise ValueError("not a version")

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return "StrictVersion"


class TestExpiryInnerSchedules:
    """The expiry gate checks every schedule of a stacked wrapper and reports it once, under the wrapper's own id."""

    @_requires_packaging
    @pytest.mark.parametrize(
        ("info", "expected"),
        [
            pytest.param(
                _stacked(("3.0", "4.0"), ("1.0", "2.0")),
                [("expired:pkg:old", "2.0", "Callable `pkg.old` (inner deprecation) was scheduled for removal in")],
                id="inner-expired-outer-future",
            ),
            pytest.param(_stacked(("3.0", "4.0"), ("2.0", "3.5")), [], id="all-future"),
            pytest.param(
                _stacked(("1.0", "2.0"), ("0.5", "1.0")),
                [("expired:pkg:old", "2.0", "Callable `pkg.old` was scheduled for removal in")],
                id="outer-reported-first",
            ),
            pytest.param(
                _stacked(("3.0", "4.0"), ("2.0", "3.5"), ("1.0", "2.0")),
                [("expired:pkg:old", "2.0", "Callable `pkg.old` (inner deprecation) was scheduled for removal in")],
                id="deepest-layer-expired",
            ),
        ],
    )
    def test_reports_earliest_layer_once(
        self, info: DeprecationWrapperInfo, expected: list[tuple[str, str, str]]
    ) -> None:
        """Flag a stacked wrapper whose inner deadline passed even while the outer one is still ahead.

        A library stacked a newer deprecation over a function it had already scheduled for removal. The older layer
        still warns every caller, so release 3.0 must fail on its passed deadline under the wrapper's own finding id.
        """
        skipped: list[DeprecationWrapperInfo] = []
        findings = _expiry_findings([info], "3.0", on_unparsable=skipped.append)

        assert [(f.id, f.remove_in, f.message.partition(" version")[0]) for f in findings] == expected
        assert skipped == []

    @_requires_packaging
    @pytest.mark.parametrize(
        "deadline",
        [
            pytest.param("one", id="typo"),
            pytest.param(1, id="number"),
            pytest.param(0, id="zero"),
            pytest.param(False, id="false"),
            pytest.param(_StrictVersion(), id="foreign-version-object"),
        ],
    )
    def test_expired_outer_preserves_inner_skip(self, deadline: Any) -> None:  # noqa: ANN401
        """Report the outer expiry and the unreadable inner deadline once each.

        A team baselines an expired wrapper. Strict CI still needs to flag a typo, or a number passed where a version
        string belongs, in the older removal schedule.
        """
        info = _stacked(("1.0", "2.0"), ("0.5", deadline))
        skipped: list[DeprecationWrapperInfo] = []
        with pytest.warns(UserWarning, match=f"unparsable `remove_in` version `{deadline}`") as warned:
            findings = _expiry_findings([info], "3.0", on_unparsable=skipped.append)

        assert [(f.id, f.remove_in) for f in findings] == [("expired:pkg:old", "2.0")]
        (layer,) = skipped
        assert layer.deprecated_info.remove_in is deadline
        assert len(warned) == 1

    @_requires_packaging
    def test_unparsable_layer_does_not_hide_expired_one(self) -> None:
        """Keep checking the inner layers when the outer deadline is a typo, and record the skipped layer.

        A maintainer mistyped the outer ``remove_in``; the inner layer's deadline already passed and must still fail the
        gate, while the typo is reported as a skipped check, as for any single-layer wrapper.
        """
        info = _stacked(("3.0", "four"), ("1.0", "2.0"))
        skipped: list[DeprecationWrapperInfo] = []
        with pytest.warns(UserWarning, match="unparsable `remove_in` version `four`"):
            findings = _expiry_findings([info], "3.0", on_unparsable=skipped.append)

        assert [(f.id, f.remove_in) for f in findings] == [("expired:pkg:old", "2.0")]
        assert [(row.function, row.deprecated_info.remove_in) for row in skipped] == [("old", "four")]


# ---------------------------------------------------------------------------
# _check_expiry_for_callables (audit helper)
# ---------------------------------------------------------------------------


class TestCheckExpiryForCallables:
    """Tests for _check_expiry_for_callables helper (from deprecate.audit)."""

    def test_no_remove_in_skipped(self) -> None:
        """Wrappers without remove_in are silently skipped."""
        results = [DeprecationWrapperInfo(module="mod", function="fn")]
        expired = _check_expiry_for_callables(results, "2.0")
        assert expired == []

    def test_not_yet_expired(self) -> None:
        """Wrapper with future remove_in is not expired."""
        config = DeprecationConfig(deprecated_in="1.0", remove_in="3.0")
        results = [DeprecationWrapperInfo(module="mod", function="fn", deprecated_info=config)]
        expired = _check_expiry_for_callables(results, "2.0")
        assert expired == []

    def test_expired(self) -> None:
        """Wrapper with remove_in <= current_version is reported."""
        config = DeprecationConfig(deprecated_in="1.0", remove_in="2.0")
        results = [DeprecationWrapperInfo(module="mod", function="fn", deprecated_info=config)]
        expired = _check_expiry_for_callables(results, "2.0")
        assert len(expired) == 1
        assert "fn" in expired[0]

    def test_invalid_remove_in_skipped(self) -> None:
        """Wrappers with non-PEP-440 remove_in are skipped."""
        config = DeprecationConfig(deprecated_in="1.0", remove_in="not-a-version")
        results = [DeprecationWrapperInfo(module="mod", function="fn", deprecated_info=config)]
        with pytest.warns(UserWarning, match="unparsable"):
            expired = _check_expiry_for_callables(results, "2.0")
        assert expired == []
