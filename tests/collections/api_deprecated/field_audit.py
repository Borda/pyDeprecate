"""Field schedules with generated, hand-written and inherited members for import scans."""

from dataclasses import dataclass
from types import ModuleType
from typing import Any

from deprecate import TargetMode, deprecated, deprecated_class, deprecated_fields

_DEPRS_CASE_HOOK_ARGS: dict[str, Any] = {"deprecated_in": "1.0", "remove_in": "2.0"}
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


def private_base_models(layout: str) -> ModuleType:
    """Expose an internal record through two public classes and an alias."""

    @deprecated_fields({"amount": "total"}, deprecated_in="1.1", remove_in="2.1")
    class _Record:
        total: int

    module = ModuleType(__name__)
    vars(module)["_Record"] = _Record
    if layout == "nested":

        class Shop:
            class Order(_Record):
                """Expose the internal record through a nested public model."""

        vars(module)["Shop"] = Shop
        return module

    if layout == "retired-nested":

        @deprecated_class(deprecated_in="1.1", remove_in="9.0", stream=None)
        class Store:
            @deprecated_class(deprecated_in="1.1", remove_in="9.0", stream=None)
            class Order(_Record):
                """Expose the internal record through a model that goes away with its container."""

        vars(module)["Store"] = Store
        return module

    if layout in ("shared", "replaced"):

        @deprecated_fields({"amount": "total"}, deprecated_in="1.2", remove_in="3.1")
        class _Other:
            total: int

        class Combined(_Record, _Other):
            """Inherit two schedules for the same keyword."""

        if layout == "replaced":
            setattr(_Other, "amount", property(lambda self: self.total))
        vars(module)["Combined"] = Combined
        return module

    class Order(_Record):
        """Expose a public order model."""

    class Shipment(_Record):
        pass

    if layout in ("retired", "retired-alone"):
        # the class itself is on its way out as well, and nothing replaces it
        retired = deprecated_class(deprecated_in="1.1", remove_in="9.0", stream=None)(Order)
        siblings = {"Shipment": Shipment} if layout == "retired" else {}
        vars(module).update(Order=retired, **siblings)
        return module

    if layout == "shadowed":
        setattr(Order, "amount", 0)
    vars(module).update(Order=Order, Bill=Order, Shipment=Shipment)
    return module


def deprecated_hook_model(*, inherited: bool) -> ModuleType:
    """Install a field migration on a model with three independently deprecated hooks."""

    class Model:
        """Track an existing schedule for each custom hook."""

        total: int

        @deprecated(target=TargetMode.NOTIFY, **_DEPRS_CASE_HOOK_ARGS)
        def __new__(cls) -> "Model":
            return super().__new__(cls)

        @deprecated(target=TargetMode.NOTIFY, **_DEPRS_CASE_HOOK_ARGS)
        def __setstate__(self, state: dict[str, int]) -> None:
            vars(self).update(state)

        @deprecated(target=TargetMode.NOTIFY, stream=None, **_DEPRS_CASE_HOOK_ARGS)
        def __init_subclass__(cls) -> None:
            super().__init_subclass__()

    target = type("Model", (Model,), {"__module__": __name__}) if inherited else Model
    module = ModuleType(__name__)
    vars(module)["Model"] = deprecated_fields({"amount": "total"}, deprecated_in="1.2", remove_in="3.0")(target)
    return module


def bracketed_fields() -> ModuleType:
    """Keep literal bracketed field names alongside an unrelated migration."""

    @deprecated_fields({"x": "total"}, deprecated_in="1.3", remove_in="3.0")
    @deprecated_fields({"__init__[x]": "total", "__setstate__[x]": "total"}, deprecated_in="1.4", remove_in="4.0")
    class Model:
        total: int

    module = ModuleType(__name__)
    vars(module)["Model"] = Model
    return module
