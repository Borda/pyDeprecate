"""Unit tests for :mod:`deprecate._cli.commands`: which accepted ids of a ``--baseline`` a run reports as stale."""

from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from deprecate._cli.commands import cmd_all, cmd_expiry, cmd_policy
from deprecate._cli.report import _record_run
from deprecate._gaps import _GapKind
from tests._helpers import _requires_packaging

# Importing the autouse fixture applies it here too: the packages each test scans from its `tmp_path` are dropped again.
from tests.unittests.cli._helpers import (
    _FIELD_RENAME_INIT,
    _REMOVED_IN_TWO,
    _UNSETTLED_PKG,
    _VERSIONED_WRAPPER_INIT,
    _forget_scanned_tmp_packages,  # noqa: F401
    _pkg_with_files,
    _project,
    _write_baseline,
)

#: Separate field renames with the same invalid version and different hook finding IDs.
_STACKED_FIELD_RENAME_INIT = """\
from dataclasses import dataclass

from deprecate import deprecated_fields


@deprecated_fields({"weight": "mass"}, deprecated_in="first", remove_in="2.0")
@deprecated_fields({"length": "span"}, deprecated_in="first", remove_in="2.0")
@dataclass
class Parcel:
    mass: float = 0.0
    span: float = 0.0
"""
#: The same field rename on a private class, and a public subclass that serves it from another module.
_PRIVATE_FIELD_RENAME = _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="2.0"').replace(
    "class Parcel", "class _Parcel"
)
_PRIVATE_FIELD_SUBCLASS = "from ._base import _Parcel\n\n\nclass Parcel(_Parcel):\n    pass\n"
#: A class whose members the source alone does not settle: a decorator may replace it, or its base is computed.
_FIELD_RENAME_UNKNOWN_DECORATOR = (
    _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="2.0"')
    .replace("@deprecated_fields", "@register\n@deprecated_fields")
    .replace("\n\n\n", "\n\n\ndef register(cls):\n    return cls\n\n\n", 1)
)
_FIELD_RENAME_UNKNOWN_BASE = (
    _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="2.0"')
    .replace("class Parcel:", "class Parcel(Base):")
    .replace("\n\n\n", '\n\nBase = type("Base", (), {})\n\n\n', 1)
)


@_requires_packaging
class TestStaleBaselineScope:
    """A baseline id reads as stale only for a rule the run evaluated in a module the run audited."""

    @pytest.mark.parametrize(
        ("extra_id", "stale"),
        [
            pytest.param("expired:pkg_a:removed_fn", 1, id="gone-from-audited-module"),
            pytest.param("expired:pkg_a.broken:gone_fn", 0, id="module-failed-to-import"),
            pytest.param("expired:other_pkg:old_fn", 0, id="package-not-scanned"),
        ],
    )
    def test_only_audited_modules_count(
        self, extra_id: str, stale: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An id of a module that failed to import, or of a package the run did not scan, is not stale.

        A monorepo shares one baseline across per-package runs, and a module missing a runtime dependency is not
        audited; telling the user to regenerate would drop accepted ids that the next full run fails on again.

        """
        pkg = _project(tmp_path / "a", "pkg_a", body=_REMOVED_IN_TWO, broken=True)
        baseline = _write_baseline(tmp_path / "baseline.json", ["expired:pkg_a:old_fn", extra_id])
        with _record_run() as run:
            result = cmd_expiry(path=str(pkg), version="3.0", baseline=str(baseline))
        assert result == 0
        assert run.baseline_unmatched == stale
        assert ("no finding of this run" in capsys.readouterr().err) is bool(stale)

    @patch("deprecate.audit._scan._walk_submodules", side_effect=OSError("unreadable package directory"))
    def test_ids_below_a_stopped_walk_are_not_stale(self, mock_walk: MagicMock, tmp_path: Path) -> None:
        """Ids of the submodules a stopped walk left unaudited are not stale, while an id of the package itself is.

        A recursive walk that stops early (an unreadable package directory) records ``pkg_a.*``: the package was
        audited, its submodules were not. An accepted ``pkg_a.sub`` finding had no chance to match and must not be
        called stale, but an id of ``pkg_a`` that matched nothing is still a stale entry worth reporting.

        """
        pkg = _project(tmp_path / "a", "pkg_a", body=_REMOVED_IN_TWO)
        ids = ["expired:pkg_a:old_fn", "expired:pkg_a.sub:gone_fn", "expired:pkg_a:removed_fn"]
        baseline = _write_baseline(tmp_path / "baseline.json", ids)
        with pytest.warns(UserWarning, match="stopped early"), _record_run() as run:
            result = cmd_expiry(path=str(pkg), version="3.0", baseline=str(baseline))
        assert result == 0
        assert [gap.detail.split(":", 1)[0] for gap in run.gaps] == ["pkg_a.*"]
        assert run.baseline_unmatched == 1

    @pytest.mark.filterwarnings("ignore:.*unparsable:UserWarning")
    @pytest.mark.filterwarnings("ignore:.*epoch change:UserWarning")
    @pytest.mark.parametrize(
        ("files", "command", "kwargs", "ids", "stale"),
        [
            pytest.param(
                {"__init__.py": _VERSIONED_WRAPPER_INIT.format(versions='deprecated_in="1.0", remove_in="next"')},
                cmd_expiry,
                {"version": "2.0"},
                ["expired:gappkg:old_fn"],
                0,
                id="remove_in-not-pep440",
            ),
            pytest.param(
                {"__init__.py": _VERSIONED_WRAPPER_INIT.format(versions='deprecated_in="first", remove_in="2.0"')},
                cmd_policy,
                {},
                ["min-grace:gappkg:old_fn", "message-required:gappkg:old_fn"],
                1,
                id="deprecated_in-not-pep440",
            ),
            pytest.param(
                {"__init__.py": _VERSIONED_WRAPPER_INIT.format(versions='deprecated_in="1.0", remove_in="1!2.0"')},
                cmd_policy,
                {},
                ["min-grace:gappkg:old_fn", "message-required:gappkg:old_fn"],
                1,
                id="epoch-change",
            ),
            pytest.param(
                {"__init__.py": _UNSETTLED_PKG},
                cmd_expiry,
                {"version": "3.0", "static": True},
                ["expired:gappkg:formatted_removal", "expired:gappkg:looked_up_target"],
                0,
                id="static-unsettled-setting",
            ),
            pytest.param(
                {"__init__.py": "", "a.py": "from .b import old\n", "b.py": "from .a import old\n"},
                cmd_expiry,
                {"version": "3.0", "static": True},
                ["expired:gappkg.a:old"],
                0,
                id="static-binding-in-an-import-cycle",
            ),
            pytest.param(
                {"__init__.py": _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="next"')},
                cmd_expiry,
                {"version": "2.0"},
                [
                    "expired:gappkg:[weight]Parcel.__init__",
                    "expired:gappkg:[weight]Parcel.__setstate__",
                    "expired:gappkg:Parcel.weight",
                ],
                0,
                id="field-rename-remove_in-not-pep440",
            ),
            pytest.param(
                {"__init__.py": _FIELD_RENAME_INIT.format(versions='deprecated_in="first", remove_in="2.0"')},
                cmd_policy,
                {},
                [
                    "min-grace:gappkg:[weight]Parcel.__init__",
                    "min-grace:gappkg:[weight]Parcel.__setstate__",
                    "min-grace:gappkg:Parcel.weight",
                    "message-required:gappkg:[weight]Parcel.__init__",
                ],
                1,
                id="field-rename-deprecated_in-not-pep440",
            ),
            pytest.param(
                {"__init__.py": _STACKED_FIELD_RENAME_INIT},
                cmd_policy,
                {},
                [
                    "min-grace:gappkg:[weight]Parcel.__init__",
                    "min-grace:gappkg:[weight]Parcel.__setstate__",
                    "min-grace:gappkg:Parcel.weight",
                    "min-grace:gappkg:[length]Parcel.__init__",
                    "min-grace:gappkg:[length]Parcel.__setstate__",
                    "min-grace:gappkg:Parcel.length",
                    "min-grace:gappkg:removed_wrapper",
                ],
                1,
                id="stacked-field-renames-same-invalid-version",
            ),
            pytest.param(
                {"__init__.py": _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="1!2.0"')},
                cmd_policy,
                {},
                [
                    "min-grace:gappkg:[weight]Parcel.__init__",
                    "min-grace:gappkg:[weight]Parcel.__setstate__",
                    "min-grace:gappkg:Parcel.weight",
                ],
                0,
                id="field-rename-epoch-change",
            ),
            pytest.param(
                {"__init__.py": _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in=str(2.0)')},
                cmd_expiry,
                {"version": "3.0", "static": True},
                [
                    "expired:gappkg:[weight]Parcel.__init__",
                    "expired:gappkg:[weight]Parcel.__setstate__",
                    "expired:gappkg:Parcel.weight",
                ],
                0,
                id="field-rename-static-unsettled-setting",
            ),
            pytest.param(
                {"__init__.py": "", "_base.py": _PRIVATE_FIELD_RENAME, "api.py": _PRIVATE_FIELD_SUBCLASS},
                cmd_expiry,
                {"version": "3.0", "static": True},
                [
                    "expired:gappkg.api:[weight]Parcel.__init__",
                    "expired:gappkg.api:[weight]Parcel.__setstate__",
                    "expired:gappkg.api:Parcel.weight",
                    "expired:gappkg.api:Parcel.removed_method",
                    "expired:gappkg.api:[weight]Removed.__init__",
                ],
                2,
                id="field-rename-static-private-base-in-another-module",
            ),
            pytest.param(
                {
                    "__init__.py": "",
                    "_base.py": _PRIVATE_FIELD_RENAME.replace('"mass"}', 'str("mass")}'),
                    "api.py": _PRIVATE_FIELD_SUBCLASS,
                },
                cmd_expiry,
                {"version": "3.0", "static": True},
                [
                    "expired:gappkg.api:[weight]Parcel.__init__",
                    "expired:gappkg.api:[weight]Parcel.__setstate__",
                    "expired:gappkg.api:Parcel.weight",
                    "expired:gappkg.api:Parcel.removed_method",
                    "expired:gappkg.api:[weight]Removed.__init__",
                ],
                2,
                id="field-rename-static-unreadable-private-base-in-another-module",
            ),
            pytest.param(
                {
                    "__init__.py": "",
                    "api.py": _PRIVATE_FIELD_RENAME
                    + "\ntry:\n    Parcel = _Parcel\nexcept RuntimeError:\n    Parcel = None\n",
                },
                cmd_expiry,
                {"version": "3.0", "static": True},
                [
                    "expired:gappkg.api:[weight]Parcel.__init__",
                    "expired:gappkg.api:[weight]Parcel.__setstate__",
                    "expired:gappkg.api:Parcel.weight",
                    "expired:gappkg.api:Parcel.removed_method",
                    "expired:gappkg:[weight]Parcel.__init__",
                ],
                2,
                id="field-rename-static-published-in-a-block",
            ),
            pytest.param(
                {"__init__.py": _FIELD_RENAME_UNKNOWN_DECORATOR},
                cmd_expiry,
                {"version": "3.0", "static": True},
                [
                    "expired:gappkg:[weight]Parcel.__init__",
                    "expired:gappkg:[weight]Parcel.__setstate__",
                    "expired:gappkg:Parcel.weight",
                    "expired:gappkg:Parcel.removed_method",
                ],
                1,
                id="field-rename-static-unknown-class-decorator",
            ),
            pytest.param(
                {"__init__.py": _FIELD_RENAME_UNKNOWN_BASE + "\nLegacyParcel = Parcel\n"},
                cmd_expiry,
                {"version": "3.0", "static": True},
                [
                    "expired:gappkg:[weight]Parcel.__init__",
                    "expired:gappkg:[weight]Parcel.__setstate__",
                    "expired:gappkg:Parcel.weight",
                    "expired:gappkg:Parcel.removed_method",
                    "expired:gappkg:[weight]LegacyParcel.__init__",  # the import scan names the hooks once, on `Parcel`
                ],
                2,
                id="field-rename-static-unread-base",
            ),
        ],
    )
    def test_ids_of_a_wrapper_a_gap_skipped_are_not_stale(
        self,
        files: dict[str, str],
        command: Callable[..., int],
        kwargs: dict,
        ids: list[str],
        stale: int,
        tmp_path: Path,
    ) -> None:
        """An id of a rule a gap skipped for its wrapper is not stale, while an id of a rule that ran on it still is.

        A wrapper whose ``remove_in`` or ``deprecated_in`` is not PEP 440, whose grace window spans an epoch change, or
        whose setting or binding ``--static`` cannot read from the source is left out of the rule that needs it; the
        run names it in a gap. Its accepted finding had no chance to match, so telling the team to regenerate the
        baseline would drop an id the next run fails on again. ``message-required`` still runs on a wrapper whose
        version is mistyped, so its unmatched id stays stale. A field rename adds the old field names to the ids of its
        hooks, and the gap must name the hooks the same way. A static gap for a whole class covers its hooks and the
        renamed fields, also when a public name in another module or in a block serves the private class, while an
        ordinary member of it still counts as stale.

        """
        pkg = _pkg_with_files(tmp_path / "gappkg", files)
        baseline = _write_baseline(tmp_path / "baseline.json", ids)
        with _record_run() as run:
            result = command(path=str(pkg), baseline=str(baseline), **kwargs)
        assert result == 0
        assert run.baseline_unmatched == stale

    @pytest.mark.parametrize(
        ("source", "command", "accepted", "stale"),
        [
            pytest.param(
                _STACKED_FIELD_RENAME_INIT,
                cmd_policy,
                "min-grace:gappkg:[weight]Parcel.__init__",
                "min-grace:gappkg:removed_wrapper",
                id="skipped-field-hook",
            ),
            pytest.param(
                _REMOVED_IN_TWO + '\n__version__ = "2024.06-nightly"\n',
                cmd_all,
                "expired:gappkg:old_fn",
                "invalid-args:gappkg:removed_wrapper",
                id="skipped-expiry-check",
            ),
        ],
    )
    def test_regeneration_advice_preserves_skipped_acceptances(
        self,
        source: str,
        command: Callable[..., int],
        accepted: str,
        stale: str,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A real stale entry must not prompt replacing a baseline that still holds unchecked acceptances.

        Invalid schedules can skip individual field hooks. Unparsable package metadata can skip an entire check.
        A report produced by the same gapped scan cannot carry the unchecked IDs forward.
        """
        pkg = _pkg_with_files(tmp_path / "gappkg", {"__init__.py": source})
        baseline = _write_baseline(tmp_path / "baseline.json", [accepted, stale])
        with _record_run() as run:
            result = command(path=str(pkg), baseline=str(baseline))
        assert result == 0
        assert run.baseline_unmatched == 1
        assert "resolve the gaps affecting accepted baseline entries before regenerating" in capsys.readouterr().err

    def test_unlisted_field_name_is_not_advised_away(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """An old field name accepted without its hooks must not lead to advice that would drop it.

        A team ignores ``Parcel.__init__`` and ``Parcel.__setstate__``, so its baseline lists only the old field name.
        A static scan cannot read the computed mapping and cannot tell that name from a removed method. A baseline
        regenerated from this scan would lose the accepted entry.
        """
        source = _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="2.0"')
        pkg = _pkg_with_files(tmp_path / "gappkg", {"__init__.py": source.replace('"mass"}', 'str("mass")}')})
        baseline = _write_baseline(tmp_path / "baseline.json", ["expired:gappkg:Parcel.weight"])
        assert cmd_expiry(path=str(pkg), version="3.0", static=True, baseline=str(baseline)) == 0
        assert "resolve the gaps affecting accepted baseline entries before regenerating" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "mapping",
        [
            pytest.param('{"weight": str("mass")}', id="computed-destination"),
            pytest.param('dict(weight="mass")', id="computed-mapping"),
        ],
    )
    def test_class_level_static_gap_keeps_only_its_hook_ids(self, mapping: str, tmp_path: Path) -> None:
        """An unreadable field mapping skips hook identities for its class without masking other stale IDs.

        A package computes the destination for a field rename. The static scan cannot read it, but a separate
        constructor and an ordinary method of the same class must still count as audited for stale baseline entries.
        A hook id whose alias was damaged in a merge of the baseline file must not stop the audit.
        """
        source = _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="2.0"')
        source = source.replace('{"weight": "mass"}', mapping)
        source += "\nLegacyParcel = Parcel\n\nclass Child(Parcel):\n    pass\n"
        pkg = _pkg_with_files(tmp_path / "gappkg", {"__init__.py": source})
        baseline = _write_baseline(
            tmp_path / "baseline.json",
            [
                "expired:gappkg:[weight]Parcel.__init__",
                "expired:gappkg:[weight]Parcel.__setstate__",
                "expired:gappkg:Parcel.weight",
                "expired:gappkg:Parcel.__init__",
                "expired:gappkg:Parcel.old_method",
                "expired:gappkg:[weight]Other.__init__",
                "expired:gappkg:[weight]LegacyParcel.__init__",
                "expired:gappkg:[weight]Child.__init__",
                "expired:gappkg:[weight%FF]Parcel.__init__",  # damaged by hand: `%FF` is no UTF-8 text
            ],
        )
        with _record_run() as run:
            result = cmd_expiry(path=str(pkg), version="3.0", static=True, baseline=str(baseline))
        assert result == 0
        assert any(gap.subject == ("gappkg", "Parcel") for gap in run.gaps)
        assert run.baseline_unmatched == 5

    def test_all_records_one_gap_per_stacked_hook(self, tmp_path: Path) -> None:
        """A combined audit records each stacked hook once even when both schedule checks skip it.

        Distinct field layers share the constructor and pickle hook. Both checks see the same invalid removal
        deadline and need to agree on which gap was already recorded without suppressing the other layer's gap.
        """
        source = _STACKED_FIELD_RENAME_INIT.replace(
            'deprecated_in="first", remove_in="2.0"', 'deprecated_in="1.0", remove_in="next"'
        )
        pkg = _pkg_with_files(tmp_path / "gappkg", {"__init__.py": source})
        with _record_run() as run:
            result = cmd_all(path=str(pkg), version="3.0")
        assert result == 0
        hooks = [
            gap.subject[1]
            for gap in run.gaps
            if gap.kind is _GapKind.REMOVE_IN_INVALID and gap.subject is not None and gap.subject[1].startswith("[")
        ]
        assert sorted(hooks) == [
            "[length]Parcel.__init__",
            "[length]Parcel.__setstate__",
            "[weight]Parcel.__init__",
            "[weight]Parcel.__setstate__",
        ]

    @pytest.mark.parametrize(
        ("static", "remove_in"),
        [
            pytest.param(False, '"next"', id="import-invalid-removal"),
            pytest.param(True, "str(2.0)", id="static-unresolved-removal"),
        ],
    )
    def test_expiry_keeps_overdue_sibling_with_surrogate_alias(
        self, static: bool, remove_in: str, tmp_path: Path
    ) -> None:
        """A skipped field alias with a lone surrogate leaves unrelated expiry findings intact.

        A package using an escaped alias has a field removal deadline the audit cannot check. A separate function
        is already overdue, so the audit must still report it and return a failing exit code.

        """
        field_rename = _FIELD_RENAME_INIT.format(versions=f'deprecated_in="1.0", remove_in={remove_in}')
        pkg = _pkg_with_files(
            tmp_path / "gappkg", {"__init__.py": field_rename.replace('"weight"', r'"weight\udcff"') + _REMOVED_IN_TWO}
        )
        with _record_run() as run:
            result = cmd_expiry(path=str(pkg), version="3.0", static=static)
        assert result == 1
        assert [finding.id for finding in run.findings] == ["expired:gappkg:old_fn"]
        assert ("gappkg", "[weight%ED%B3%BF]Parcel.__init__") in {gap.subject for gap in run.gaps}

    def test_skipped_check_of_one_path_keeps_its_ids(self, tmp_path: Path) -> None:
        """Ids of a path whose expiry check was skipped stay expected-free, although another path ran the check.

        ``pkg_a`` has no resolvable version, so its expiry check is skipped; ``pkg_b`` at 3.0 runs it. The shared
        baseline's ``pkg_a`` id must not be counted as stale through ``pkg_b``'s copy of the same baseline.

        """
        pkg_a = _project(tmp_path / "a", "pkg_a", body=_REMOVED_IN_TWO)
        pkg_b = _project(tmp_path / "b", "pkg_b", pyproject='[project]\nversion = "3.0"\n', body=_REMOVED_IN_TWO)
        baseline = _write_baseline(tmp_path / "baseline.json", ["expired:pkg_a:old_fn", "expired:pkg_b:old_fn"])
        with _record_run() as run:
            result = cmd_expiry(path=[str(pkg_a), str(pkg_b)], baseline=str(baseline))
        assert result == 0
        assert run.baseline_unmatched == 0
