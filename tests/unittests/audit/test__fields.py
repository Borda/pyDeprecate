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
from deprecate.audit._lifecycle import _expiry_findings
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


@patch.object(field_audit, "Bill", new=field_audit.Invoice, create=True)
@patch.object(field_audit.Invoice, "code", new=vars(field_audit.Invoice)["amount"])
def test_replacement_property_keeps_every_public_binding() -> None:
    """Keep an independently deprecated replacement visible on the subclass and the second binding.

    An application reuses its hand-written amount property for a field that previously had a generated getter.
    The replacement follows ordinary property discovery and keeps its own deadline at each public name.
    """
    rows = find_deprecation_wrappers(field_audit)
    getter = vars(field_audit.Invoice)["amount"].fget
    names = [row.function for row in rows if row.deprecated_info is get_deprecation_config(getter)]
    assert sorted(names) == ["Bill.code", "Invoice.amount", "Invoice.code", "Receipt.code"]


@pytest.mark.parametrize(
    ("layout", "owner"),
    [
        pytest.param("public", "Order", id="siblings"),
        pytest.param("nested", "Shop.Order", id="nested"),
        pytest.param("retired-alone", "Order", id="deprecated-class"),
        pytest.param("retired-nested", "Store.Order", id="deprecated-class-inside-deprecated-class"),
        pytest.param("retired", "Shipment", id="sibling-of-deprecated-class"),
    ],
)
def test_private_base_schedule_reaches_public_subclass_once(layout: str, owner: str) -> None:
    """Audit a shared schedule even when its declaring class is private.

    The public order models inherit a field from an internal record. A release check must surface the deadline
    exactly once, even with multiple subclasses and a second binding of the first one. It must not disappear when the
    public class is deprecated in place either.
    """
    module = field_audit.private_base_models(layout)
    rows = find_deprecation_wrappers(module)
    expired = _expiry_findings(results=rows, current_version="2.1")
    assert sorted(item.symbol for item in expired) == [f"{owner}.__init__", f"{owner}.__setstate__", f"{owner}.amount"]
    assert {item.source_line for item in expired} == {inspect.getsourcelines(vars(module)["_Record"])[1]}


@pytest.mark.parametrize(
    ("layout", "owner"),
    [
        pytest.param("shadowed", "Shipment", id="sibling-retains-alias"),
        pytest.param("shared", "Combined", id="overlapping-deadlines"),
        pytest.param("replaced", "Combined", id="replaced-on-hidden-base"),
    ],
)
def test_shadowed_private_declaration_reports_gap(layout: str, owner: str) -> None:
    """Report a hidden private declaration without losing the visible schedule.

    A public subclass can shadow a private alias with its own attribute or another base's migration.
    The audit must flag the incomplete binding and still claim the first visible migration.
    """
    module = field_audit.private_base_models(layout)
    with pytest.warns(UserWarning, match="amount"):
        rows = find_deprecation_wrappers(module)
    assert sorted(row.function for row in rows) == [f"{owner}.__init__", f"{owner}.__setstate__", f"{owner}.amount"]


@pytest.mark.parametrize("inherited", [pytest.param(False, id="own"), pytest.param(True, id="inherited")])
def test_original_hook_deadlines_survive_field_installation(inherited: bool) -> None:
    """Retain the original allocator, state and subclass hook deadlines alongside the field migration.

    A framework already warns callers of three lifecycle hooks when its model adopts a later field deadline.
    Release checks must still report the earlier hook deadlines, including the state hook shared with the rename.
    """
    module = field_audit.deprecated_hook_model(inherited=inherited)
    rows = find_deprecation_wrappers(module)
    assert sorted((row.function, row.deprecated_info.remove_in) for row in rows) == [
        ("Model.__init__", "3.0"),
        ("Model.__init_subclass__", "2.0"),
        ("Model.__new__", "2.0"),
        ("Model.__setstate__", "2.0"),
        ("Model.__setstate__", "3.0"),
        ("Model.amount", "3.0"),
    ]


def test_literal_alias_cannot_suppress_shared_hook() -> None:
    """Keep hook finding IDs separate from aliases that look like qualified hooks.

    A model accepts bracketed field names from serialized records. A baseline for those literal names must leave
    the other declaration's initializer and state deadlines active.
    """
    module = field_audit.bracketed_fields()
    findings = _expiry_findings(results=find_deprecation_wrappers(module), current_version="4.0")
    ids = {item.id for item in findings}
    assert len(ids) == 7
    assert {f"expired:{module.__name__}:Model.{name}" for name in ("x", "__init__[x]", "__setstate__[x]")} <= ids


def test_rename_checks_pass_until_first_deadline() -> None:
    """Treat field mappings as active migration guidance, independent of accessor signatures.

    A release job runs configuration, chain and policy checks before the first removal date. No mapping refers
    to an accessor argument, and the two independent declarations never forward to each other. The expiry and policy
    checks do read the field schedules: the currency migration expires at 2.0 and is the only one shorter than two
    major releases.
    """
    rows = find_deprecation_wrappers(field_audit)
    assert [finding for row in rows for finding in _wrapper_findings(row)] == []
    assert validate_deprecation_chains(field_audit) == []
    assert validate_deprecation_policy(field_audit) == []
    assert validate_deprecation_expiry(field_audit, current_version="1.9") == []
    currency = ["Invoice.__init__", "Invoice.__setstate__", "Invoice.code"]
    expired = validate_deprecation_expiry(field_audit, current_version="2.0")
    short_grace = validate_deprecation_policy(field_audit, min_grace="2.0")
    for messages in (expired, short_grace):
        assert len(messages) == len(currency)
        assert all(any(f"{field_audit.__name__}.{name}`" in message for message in messages) for name in currency)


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
