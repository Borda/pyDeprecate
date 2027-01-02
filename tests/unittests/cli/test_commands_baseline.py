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
_GUARDED_STATE = """
from deprecate import deprecated_instance

class GuardedState:
    @property
    def __dict__(self):
        raise AttributeError("__dict__")

state = deprecated_instance(
    GuardedState(), name="state", deprecated_in="1.0", remove_in="3.0", message_template="use current"
)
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
                {"__init__.py": _GUARDED_STATE},
                cmd_policy,
                {},
                ["message-required:gappkg:state"],
                1,
                id="outer-message-checked",
            ),
            pytest.param(
                {"__init__.py": _GUARDED_STATE}, cmd_policy, {}, ["min-grace:gappkg:state"], 0, id="inner-grace-unknown"
            ),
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
                1,
                id="field-rename-static-private-base-in-another-module",
            ),
            pytest.param(
                {
                    "__init__.py": "",
                    "_base.py": _PRIVATE_FIELD_RENAME,
                    "api.py": _PRIVATE_FIELD_SUBCLASS.replace("    pass\n", "    def own(self): return self.mass\n"),
                },
                cmd_expiry,
                {"version": "3.0", "static": True},
                [
                    "expired:gappkg.api:[weight]Parcel.__init__",
                    "expired:gappkg.api:Parcel.weight",
                    "expired:gappkg.api:Parcel.own",  # the team dropped its decorator and the source shows it
                ],
                1,
                id="plain-method-over-private-base-in-another-module",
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
                1,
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
                    "expired:gappkg.api:[weight%FF]Parcel.__init__",  # a hand edit left a byte that is not UTF-8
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
                0,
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
                1,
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
        renamed fields, also when a public name in another module or in a block serves the private class. A name the
        unread class does not declare, such as ``Parcel.removed_method``, may be an old field name, so it stays too. A
        gap that knows no public class name covers only field hooks and the names they list.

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

    @pytest.mark.parametrize(
        ("source", "stale"),
        [
            pytest.param(
                _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="2.0"').replace(
                    '"mass"}', 'str("mass")}'
                ),
                0,
                id="class-named-by-the-gap",
            ),
            pytest.param(
                _PRIVATE_FIELD_RENAME + "\ntry:\n    Parcel = _Parcel\nexcept RuntimeError:\n    Parcel = None\n",
                1,
                id="public-name-unknown",
            ),
        ],
    )
    def test_unlisted_field_name_is_not_advised_away(
        self, source: str, stale: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An old field name accepted without its hooks must not lead to advice that would drop it.

        A team ignores ``Parcel.__init__`` and ``Parcel.__setstate__``, so its baseline lists only the old field name.
        A static scan cannot read the computed mapping, and the entry stays because the gap names its class. When a
        ``try`` block publishes a private class, the gap knows no public name and the entry counts as unmatched. A
        baseline regenerated from this scan would lose it, so the advice is to resolve the gap first.
        """
        pkg = _pkg_with_files(tmp_path / "gappkg", {"__init__.py": source})
        baseline = _write_baseline(tmp_path / "baseline.json", ["expired:gappkg:Parcel.weight"])
        with _record_run() as run:
            assert cmd_expiry(path=str(pkg), version="3.0", static=True, baseline=str(baseline)) == 0
        assert run.baseline_unmatched == stale
        err = capsys.readouterr().err
        assert "from a full-scope run" not in err
        assert ("resolve the gaps affecting accepted baseline entries before regenerating" in err) is bool(stale)

    @pytest.mark.parametrize(
        "mapping",
        [
            pytest.param('{"weight": str("mass")}', id="computed-destination"),
            pytest.param('dict(weight="mass")', id="computed-mapping"),
        ],
    )
    def test_class_level_static_gap_keeps_only_its_hook_ids(self, mapping: str, tmp_path: Path) -> None:
        """An unreadable field mapping skips hook identities for its class without masking other stale IDs.

        A package computes the destination for a field rename. The static scan cannot read it, so a name the class does
        not declare may be an old field and stays. Another class, a second name and a subclass carry no hooks of this
        rename, so their hook ids still count as stale.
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
                "expired:gappkg:Parcel.old_method",  # may be an old field name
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
        assert run.baseline_unmatched == 3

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
        ("readable", "unreadable", "own_method_stale"),
        [
            pytest.param('{"weight": "mass"}', 'dict(weight="mass")', 1, id="computed-mapping"),
            pytest.param("@deprecated_fields", "@_register\n@deprecated_fields", 0, id="class-may-be-replaced"),
            pytest.param("class Parcel:", "class Parcel(_make_base()):", 1, id="gap-without-subject"),
        ],
    )
    def test_ids_of_a_class_static_cannot_read_are_not_stale(
        self, readable: str, unreadable: str, own_method_stale: int, tmp_path: Path
    ) -> None:
        """Accepted ids of every hook and field stay when ``--static`` names only their class as unreadable.

        A team accepts an overdue field rename from an import scan, then gates with ``--static``. The source reader
        cannot follow the class, so none of its ids can match; calling them stale would make the team drop them.
        Entries of a removed function and of a class with a similar name still count as stale. A plain method stays
        readable when only the fields or base are unresolved.

        """
        init = _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="2.0"').replace(readable, unreadable)
        init += "    def own(self): return self.mass\n"
        hooks = [f"expired:gappkg:{symbol}" for symbol in ("[weight]Parcel.__init__", "[weight]Parcel.__setstate__")]
        gone = ["expired:gappkg:removed_fn", "expired:gappkg:[weight]ParcelBox.__init__"]
        ids = [*hooks, "expired:gappkg:Parcel.weight", "expired:gappkg:Parcel.own", *gone]
        pkg = _pkg_with_files(tmp_path / "gappkg", {"__init__.py": init})
        with _record_run() as run:
            result = cmd_expiry(
                str(pkg), version="3.0", static=True, baseline=str(_write_baseline(tmp_path / "b", ids))
            )
        assert result == 0
        assert run.baseline_unmatched == len(gone) + own_method_stale

    @pytest.mark.parametrize(
        ("symbol", "stale"),
        [
            pytest.param("Parcel.old", 1, id="ordinary-method"),
            pytest.param("Parcel.weight.lb", 0, id="literal-dotted-alias"),
            pytest.param("Parcel.opaque", 0, id="opaque-decorator"),
        ],
    )
    def test_inheritance_gap_respects_visible_members(self, tmp_path: Path, symbol: str, stale: int) -> None:
        """A missing base can hide a field alias while a declared ordinary method's retired ID is stale.

        A third case keeps an unread method covered when an opaque decorator might return the original wrapper.
        """
        source = """\
from dataclasses import dataclass
from deprecate import deprecated, deprecated_fields

@deprecated_fields({"weight.lb": "mass"}, deprecated_in="1.0", remove_in="2.0")
@dataclass
class _Base:
    mass: float = 0.0

def make_base():
    return _Base

def keep(function):
    return function

class Parcel(make_base()):
    def old(self):
        return 2

    def weight(self):
        return self.mass

    @keep
    @deprecated(deprecated_in="1.0", remove_in="2.0")
    def opaque(self):
        return 3
"""
        pkg = _pkg_with_files(tmp_path / "gappkg", {"__init__.py": source})
        # the private base lists its own rename, which the team accepted as well
        accepted = [f"expired:gappkg:{name}" for name in ("[weight.lb]_Base.__init__", "[weight.lb]_Base.__setstate__")]
        baseline = _write_baseline(
            tmp_path / "baseline.json", [*accepted, "expired:gappkg:_Base.weight.lb", f"expired:gappkg:{symbol}"]
        )
        with _record_run() as run:
            result = cmd_expiry(str(pkg), version="3.0", static=True, baseline=str(baseline))
        assert result == 0
        assert run.baseline_unmatched == stale

    def test_class_gap_covers_bracketed_field_alias(self, tmp_path: Path) -> None:
        """An alias with brackets remains a property ID when a computed mapping cannot be read.

        A dataclass loaded from table headers can carry a name such as ``weight[lb]``. Its accepted ids hold brackets
        of their own, which must not be taken for the alias prefix of a hook id.
        """
        source = _FIELD_RENAME_INIT.format(versions='deprecated_in="1.0", remove_in="2.0"').replace(
            '{"weight": "mass"}', 'dict([("weight[lb]", "mass")])'
        )
        pkg = _pkg_with_files(tmp_path / "gappkg", {"__init__.py": source})
        ids = [
            "expired:gappkg:Parcel.weight[lb]",
            "expired:gappkg:[weight%5Blb%5D]Parcel.__init__",
            "expired:gappkg:removed_fn",
        ]
        baseline = _write_baseline(tmp_path / "baseline.json", ids)
        with _record_run() as run:
            result = cmd_expiry(str(pkg), version="3.0", static=True, baseline=str(baseline))
        assert result == 0
        assert run.baseline_unmatched == 1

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

    @pytest.mark.parametrize(
        "paths",
        [pytest.param(1, id="one-path"), pytest.param(2, marks=pytest.mark.subprocess, id="isolated-paths")],
    )
    @pytest.mark.parametrize(
        ("setting", "stale"),
        [
            pytest.param("min-grace = {instance = false}", 1, id="kind-off"),
            pytest.param("min-grace = false", 0, id="rule-off"),
        ],
    )
    @pytest.mark.filterwarnings("ignore:.*unparsable:UserWarning")
    def test_ids_of_a_switched_off_window_are_not_stale(
        self, setting: str, stale: int, paths: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An accepted ``min-grace`` id is not stale while the settings exempt its wrapper.

        A team accepted a short window of a deprecated constant and later stopped checking constants. The run cannot
        report that finding any more, so it says nothing about the entry, and advice to regenerate the baseline would
        lose it. The id of a constant that is gone is still stale, unless the whole rule is off. A run over several
        paths scans each one in its own interpreter and must count the same.
        """
        body = (
            "from deprecate import deprecated_instance\n\n"
            "class Deadline:\n    def __bool__(self):\n        raise ValueError('schedule read')\n\n"
            'LIMITS = deprecated_instance({"rows": 5}, deprecated_in="1.0", remove_in=Deadline(), '
            'message_template="gone")\n'
        )
        # An unreadable schedule and an exempt constant must both survive the same baseline update.
        if paths == 1:
            body += _VERSIONED_WRAPPER_INIT.format(versions='deprecated_in="first", remove_in="2.0"')
        pyproject = f"[tool.pydeprecate.policy]\n{setting}\n"
        packages = [
            _project(tmp_path / name, name, pyproject=pyproject, body=body) for name in ("pkg_a", "pkg_b")[:paths]
        ]
        ids = [f"min-grace:{pkg.name}:{symbol}" for pkg in packages for symbol in ("LIMITS", "REMOVED")]
        if paths == 1:
            ids.append("min-grace:pkg_a:old_fn")
        baseline = _write_baseline(tmp_path / "baseline.json", ids)
        with _record_run() as run:
            result = cmd_policy(path=[str(pkg) for pkg in packages], baseline=str(baseline))
        assert result == 0
        assert run.baseline_unmatched == stale * paths
        err = capsys.readouterr().err
        assert ("retain unchecked entries" in err) is bool(stale)
        assert ("resolve the gaps affecting accepted baseline entries" in err) is (bool(stale) and paths == 1)
        assert "regenerate the baseline from a full-scope run" not in err

    def test_ids_of_a_switched_off_message_rule_are_not_stale(self, tmp_path: Path) -> None:
        """An accepted ``message-required`` id says nothing about the baseline while that rule is off.

        A project pauses the rule during a large migration. The ids it accepted earlier have nothing to match, so the
        run must not advise dropping them.
        """
        pkg = _project(tmp_path / "a", "pkg_a", body=_REMOVED_IN_TWO)
        baseline = _write_baseline(tmp_path / "baseline.json", ["message-required:pkg_a:other_fn"])
        with _record_run() as run:
            result = cmd_policy(path=str(pkg), message_required=False, baseline=str(baseline))
        assert result == 0
        assert run.baseline_unmatched == 0

    def test_ids_of_a_class_that_cannot_be_inspected_are_not_stale(self, tmp_path: Path) -> None:
        """The accepted method ids of a class the scan failed to read are not stale, and its neighbour's still are.

        A registry class refuses to list its members until it is configured, which a CI job does not do. The run names
        the class in a gap, so its accepted methods had no chance to match and must stay in the baseline.
        """
        body = (
            "class Meta(type):\n"
            "    def __getattribute__(cls, name):\n"
            "        if name == '__dict__':\n"
            "            raise ValueError('registry is not configured')\n"
            "        return super().__getattribute__(name)\n\n\n"
            "class Registry(metaclass=Meta):\n    pass\n"
        )
        pkg = _project(tmp_path / "a", "pkg_a", body=body)
        ids = ["expired:pkg_a:Registry.old", "expired:pkg_a:RegistryView.old"]
        baseline = _write_baseline(tmp_path / "baseline.json", ids)
        with _record_run() as run:
            result = cmd_expiry(path=str(pkg), version="3.0", baseline=str(baseline))
        assert result == 0
        assert [gap.detail.split(":", 1)[0] for gap in run.gaps] == ["pkg_a.Registry"]
        assert run.baseline_unmatched == 1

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
