"""Import audits of independent field rename declarations."""

import inspect
import json
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pytest

from deprecate import get_deprecation_config
from deprecate._cli import cli
from deprecate.audit import (
    find_deprecation_wrappers,
    validate_deprecation_chains,
    validate_deprecation_expiry,
    validate_deprecation_policy,
)
from deprecate.audit._findings import _wrapper_findings
from tests.collections.api_deprecated import field_audit


def test_declarations_survive_constructor_preparation() -> None:
    """Keep each field schedule on its declaring class, even before first construction.

    An application imports the invoice models for a release check. Instantiating a subclass then prepares both
    initializers, but must not change the inventory or claim the parent's properties for the subclass.
    """
    before = find_deprecation_wrappers(field_audit)
    field_audit.Receipt(total=42, currency="EUR")
    assert find_deprecation_wrappers(field_audit) == before
    assert find_deprecation_wrappers(field_audit, include_members=False) == []
    # Count duplicates as well as schedules so a repeated inherited binding cannot disappear into a set.
    schedules = Counter(
        (row.function, row.deprecated_info.deprecated_in, row.deprecated_info.remove_in) for row in before
    )
    assert schedules == {
        ("Invoice.__init__", "1.0", "3.0"): 1,
        ("Invoice.__setstate__", "1.0", "3.0"): 1,
        ("Invoice.amount", "1.0", "3.0"): 1,
        ("Invoice.cost", "1.0", "3.0"): 1,
        ("Invoice.__init__", "1.1", "2.0"): 1,
        ("Invoice.__setstate__", "1.1", "2.0"): 1,
        ("Invoice.code", "1.1", "2.0"): 1,
        ("Invoice.display", "1.0", "3.0"): 1,
        ("Receipt.display", "1.0", "3.0"): 1,
        ("Receipt.__init__", "2.0", "4.0"): 1,
        ("Receipt.__setstate__", "2.0", "4.0"): 1,
        ("Receipt.number", "2.0", "4.0"): 1,
    }


def test_generated_locations_and_existing_property_metadata() -> None:
    """Locate synthetic members at the class and preserve the original property's metadata.

    A developer opening a finding needs to reach the invoice declaration or the custom getter that computes cents,
    even though the compatibility code itself lives in the library.
    """
    rows = find_deprecation_wrappers(field_audit)
    getter = vars(field_audit.Invoice)["amount"].fget
    (existing,) = [row for row in rows if row.function == "Invoice.amount"]
    assert existing.deprecated_info is get_deprecation_config(getter)
    assert existing.source_line == inspect.getsourcelines(getter)[1]
    # Keep only aliases and hooks installed on the invoice itself.
    generated_names = {"Invoice.__init__", "Invoice.__setstate__", "Invoice.cost", "Invoice.code"}
    generated = [row for row in rows if row.function in generated_names]
    assert len(generated) == 6
    assert {(row.source_file, row.source_line) for row in generated} == {
        (inspect.getsourcefile(field_audit.Invoice), inspect.getsourcelines(field_audit.Invoice)[1])
    }
    assert {row.api_type for row in generated if row.function == "Invoice.cost"} == {existing.api_type}


@patch.object(field_audit, "Bill", new=field_audit.Invoice, create=True)
def test_second_class_binding_keeps_only_ordinary_members() -> None:
    """Keep the original declaration as the sole owner when a module offers a shorter class name.

    An application imports the same invoice class as either Bill or Invoice. The ordinary method keeps its row
    on each public binding while the field schedule appears only under the declaration.
    """
    symbols = [row.function for row in find_deprecation_wrappers(field_audit)]
    assert [name for name in symbols if name.startswith("Bill.")] == ["Bill.display"]
    assert symbols.count("Invoice.amount") == 1
    assert symbols.count("Invoice.__init__") == 2


@patch.object(field_audit.Invoice, "cost", new=0)
def test_replaced_alias_leaves_other_members_visible() -> None:
    """Keep the other declarations if a framework replaces a generated property.

    A framework installs a class constant after decoration. Its lack of a getter must not end the scan of the
    invoice class or hide the surviving currency migration.
    """
    symbols = {row.function for row in find_deprecation_wrappers(field_audit)}
    assert "Invoice.cost" not in symbols
    assert {"Invoice.amount", "Invoice.code", "Invoice.__init__", "Invoice.__setstate__"} <= symbols


def test_rename_checks_pass_until_first_deadline() -> None:
    """Treat field mappings as active migration guidance, independent of accessor signatures.

    A release job runs configuration, chain and policy checks before the first removal date. No mapping refers
    to an accessor argument, and the two independent declarations never forward to each other.
    """
    rows = find_deprecation_wrappers(field_audit)
    assert [finding for row in rows for finding in _wrapper_findings(row)] == []
    assert validate_deprecation_chains(field_audit) == []
    assert validate_deprecation_policy(field_audit) == []
    assert validate_deprecation_expiry(field_audit, current_version="1.9") == []


def test_baseline_accepts_only_expired_layer(tmp_path: Path) -> None:
    """Keep constructor and state findings independent under baseline suppression.

    A team accepts the overdue currency migration while the amount aliases are still supported. At the second
    deadline the same baseline must leave the later constructor and state findings active.
    """
    args = ["pydeprecate", "expiry", field_audit.__name__]
    baseline = tmp_path / "baseline.json"
    with patch("sys.argv", [*args, "--version=2.5", f"--report-json={baseline}"]), pytest.raises(SystemExit) as first:
        cli()
    assert first.value.code == 1
    early = json.loads(baseline.read_text(encoding="utf-8"))["findings"]
    assert sorted(item["subject"]["symbol"] for item in early) == [
        "Invoice.__init__",
        "Invoice.__setstate__",
        "Invoice.code",
    ]
    assert {(item["deprecated_in"], item["remove_in"]) for item in early} == {("1.1", "2.0")}
    output = tmp_path / "later.json"
    later = [*args, "--version=3.0", f"--baseline={baseline}", f"--report-json={output}"]
    with patch("sys.argv", later), pytest.raises(SystemExit) as second:
        cli()
    assert second.value.code == 1
    report = json.loads(output.read_text(encoding="utf-8"))
    assert {item["id"] for item in report["suppressed"]} == {item["id"] for item in early}
    active = report["findings"]
    assert {(item["deprecated_in"], item["remove_in"]) for item in active} == {("1.0", "3.0")}
    assert sorted(item["subject"]["symbol"] for item in active) == [
        "Invoice.__init__",
        "Invoice.__setstate__",
        "Invoice.amount",
        "Invoice.cost",
        "Invoice.display",
        "Receipt.display",
    ]
