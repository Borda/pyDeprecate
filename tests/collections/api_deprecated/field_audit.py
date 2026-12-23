"""Field schedules with generated, hand-written and inherited members for import scans."""

from dataclasses import dataclass
from typing import Any

from deprecate import TargetMode, deprecated
from deprecate._fields import deprecated_fields

_DEPRS_CASE_INVOICE_ARGS: dict[str, Any] = {"deprecated_in": "1.0", "remove_in": "3.0"}


@deprecated_fields({"amount": "total", "cost": "total"}, **_DEPRS_CASE_INVOICE_ARGS)
@deprecated_fields({"code": "currency"}, deprecated_in="1.1", remove_in="2.0")
@dataclass
class Invoice:
    """Keep two spellings for one amount and retire the currency code separately."""

    total: int
    currency: str

    @deprecated(target=TargetMode.NOTIFY, message_template="Read total", **_DEPRS_CASE_INVOICE_ARGS)  # type: ignore[prop-decorator]
    @property
    def amount(self) -> int:
        """Return the amount in cents."""
        return self.total * 100

    @deprecated(target=TargetMode.NOTIFY, message_template="Use str", **_DEPRS_CASE_INVOICE_ARGS)
    def display(self) -> str:
        """Format the invoice for display."""
        return str(self)


@deprecated_fields({"number": "reference"}, deprecated_in="2.0", remove_in="4.0")
@dataclass
class Receipt(Invoice):
    """Add a separate migration to the inherited aliases and generate a fresh constructor."""

    reference: str = ""
