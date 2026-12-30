---
id: modules
description: Deprecating an entire Python module — in-place warn intercepting all public attribute access, redirect to a replacement module, and parent alias patterns with their limitations.
---

# Modules

`deprecated_module()` marks an entire Python module as deprecated by replacing its `__class__` with an intercepting wrapper. Every public attribute access on the old module name invokes its `FutureWarning` path. Standard warning filters can suppress repeated display.

Three patterns are supported:

- **Mode 1** warns in place without moving any code.
- **Mode 2** redirects attribute access to a replacement module.
- **Mode 3** exposes a deprecated module name as a package attribute.

For deprecating individual functions see [Functions](../usage/functions.md); for classes see [Classes](../usage/classes.md).

![Module deprecation. Mode 1 warns on public access and serves the value from the old module. Mode 2 also looks up missing attributes in the replacement module. Explicit mappings take precedence over existing attributes.](../assets/images/pydeprecate-module.svg)

## When to use `deprecated_module()`

Reach for `deprecated_module()` when a module is being replaced or renamed. **Every attribute access** on the old name invokes the configured warning path automatically.

Place the call **at the bottom** of the file being deprecated. It reassigns the module's `__class__` to an intercepting wrapper and attaches `__deprecation_config__` metadata. This lets [`find_deprecation_wrappers()`](../audit/index.md) discover it.

## Mode 1 — in-place warn

Use this when you want to keep the module in place and invoke its warning path on every attribute access. Call `deprecated_module(__name__, ...)` at the bottom of `old_calculator.py`:

```python
# phmdoctest:skip — old_calculator.py in-place warn template
# old_calculator.py — DEPRECATED API; use new_calculator instead
# NEW API — same functions now live in new_calculator.py

from deprecate import deprecated_module


def add(a: float, b: float) -> float:
    """Add two numbers. Prefer new_calculator.add."""
    return a + b


def multiply(a: float, b: float) -> float:
    """Multiply two numbers. Prefer new_calculator.multiply."""
    return a * b


# Mark this module deprecated — call once at the bottom.
# name is optional; when omitted it is auto-detected from the caller's __name__.
# Without message_template, the warning reads:
#   FutureWarning: The `old_calculator` module was deprecated since v2.0. It will be removed in v3.0.
# With message_template (as below), it replaces the built-in notice entirely:
#   FutureWarning: Use `new_calculator` instead.
deprecated_module(
    deprecated_in="2.0",
    remove_in="3.0",
    message_template="Use `new_calculator` instead.",
)
```

`import old_calculator; old_calculator.add(1, 2)` invokes the `FutureWarning` path and returns the result. Every public attribute access — real functions, classes, constants — takes that path because `deprecated_module()` replaces the module's `__class__` with an intercepting wrapper. Standard filters can suppress repeated display.

`attrs_mapping` also works here without a `target`. `{"old_name": "new_name"}` serves the module's own `new_name` for `old_name`, even when `old_name` still exists in the module, and `{"gone": None}` makes `gone` raise `AttributeError`. Use it to rename or remove a module attribute in place.

**Call it at module top level when omitting `name`.** Auto-detection reads the caller frame's `__name__`. This only names the intended module when the call sits directly in the module body. Calling without `name` from a function or class body (e.g. a `_setup_deprecations()` helper) raises `TypeError`. The frame's `__name__` would point at the enclosing module and silently deprecate all of it. Pass `name` explicitly to call from any other scope.

## Mode 2 — redirect to a replacement module

Use this when you rename an entire module. Attribute lookups missing from the old module's `__dict__` are forwarded to `new_calculator`, so callers get both a warning and the correct value. Dunders and underscore names are not forwarded, except a private name listed in the old module's `__all__` (since v0.17). Real attributes already defined in the old module (functions, constants) are served from its `__dict__` directly; they warn but are **not forwarded**.

Redirect cycle detection uses context-local state and restores the prior state when the outer lookup finishes. Cyclic redirects raise `AttributeError` rather than recursing indefinitely. Contexts copied during a lookup can resolve the same name again after that lookup finishes. This applies whether it returned a value or raised an exception.

```python
# phmdoctest:skip — CI template; new_calculator is not installed
# old_calculator.py — DEPRECATED API — redirect to new_calculator
# NEW API — same functions live in new_calculator.py

from deprecate import deprecated_module

# Load the replacement module to attach as redirect target
import new_calculator as _new_calculator


deprecated_module(
    __name__,
    target=_new_calculator,  # every unknown attr forwarded here
    deprecated_in="2.0",
    remove_in="3.0",
    message_template="Use `new_calculator` instead.",
)
```

Now `import old_calculator; old_calculator.add(1, 2)` invokes the `FutureWarning` path and returns the result from `new_calculator.add`; standard warning filters can suppress repeated display. The `attrs_mapping` parameter lets you rename specific attributes during the redirect:

```python
# phmdoctest:skip — attrs_mapping continuation; requires new_calculator
# Map old attr name to new attr name, or to None to raise AttributeError.
# Keys are the names callers use today (the original API names).
from deprecate import deprecated_module

deprecated_module(
    __name__,
    target=_new_calculator,
    attrs_mapping={"compute": "add", "beta_feature": None},
    deprecated_in="2.0",
    remove_in="3.0",
)
```

`old_calculator.compute` invokes the warning path and forwards to `new_calculator.add` (the function was renamed). `old_calculator.beta_feature` invokes it and raises `AttributeError` (no replacement). Standard filters can suppress repeated display; all other names fall through to `new_calculator`.

## Typed redirect shims

A type checker does not run `deprecated_module()`, so it cannot discover names supplied solely by runtime forwarding. To expose types to callers, *re-export* the new module with a star import and keep `target=`:

```python
# phmdoctest:skip — CI template; new_calculator is not installed
# old_calculator.py — DEPRECATED API — typed redirect to new_calculator
# NEW API — same functions live in new_calculator.py

import new_calculator as _new_calculator
from new_calculator import *  # noqa: F403

from deprecate import deprecated_module

deprecated_module(__name__, target=_new_calculator, deprecated_in="2.0", remove_in="3.0")
```

Each part has one job:

- **The star import gives types.** It exposes the replacement's exported names to type checkers. With no mapping overriding a copied name, the old binding points to the *same object* as the new one, so identity checks and pickles saved under the old path keep working.
- **`target=` names the replacement and forwards eligible missing names.** The default warning reads "deprecated since v2.0 in favor of `new_calculator`". Missing public names and explicitly exported private names can be forwarded. An explicit `attrs_mapping` takes precedence over a copied binding.
- **`__all__` can come from the target.** A shim without its own list derives it from the target's `__all__`, or from its public names if it has no list, followed by the shim's own public names. *Target* names keep the target's listing, module-valued names included. Among the shim's *own* names, the derived list leaves out every name bound to a module (an imported module, but also a public submodule alias that belongs to the old API), `typing` and `__future__` names, and pyDeprecate functions such as `deprecated_module`. Names removed by a mapping drop from both sides, and a dunder the target lists stays only when the shim defines it. Imported classes stay in the list. **Define `__all__` yourself** to keep a module-valued shim name or to drop an imported class. Explicit lists supplied by a module lookup hook also count. A declared package child loads on demand, but a runtime `from ... import *` imports every child named in `__all__` at once; put the star import under `if TYPE_CHECKING:` to keep them lazy. When a listed child exists but its import fails, the error is raised, also from `hasattr`, and the old copy is not served. An `AttributeError` inside the child becomes an `ImportError`. A listed name that the replacement cannot supply is an ordinary miss, so `hasattr` is `False`.

Ruff reports `F403` for the star import; the `# noqa: F403` comment silences it. A fixture shim built this way:

```python
from tests.collections.modules import new_sinks, old_sinks

print(old_sinks.CSVSink is new_sinks.CSVSink)  # warns: FutureWarning
print(old_sinks.__all__)
```

<details>
  <summary>Output: <code>old_sinks.__all__</code></summary>

```
True
['BASE_HEADER', 'CSVSink', '_format_row']
```

</details>

!!! info "Changed in v0.17"

    A redirect shim without its own `__all__` now gets one from its target, and a private name listed in `__all__` is forwarded and warns like a public name. Before this change, `from old_module import *` on such a shim bound all of the shim's own names, including `deprecated_module`, and missed every forwarded name.

### What the shim exports

- **Give the new module an `__all__`.** Without one, the star import copies every name without a leading underscore, including modules the new module imported, and the shim re-exports them too.
- **The star import exposes the target's declared exports to type checkers.** A missing public name outside the list can still be forwarded at runtime. To re-export that name for type checkers, use an explicit alias such as `from new_calculator import subtract as subtract`.
- **Private names are forwarded only when the shim's `__all__` lists them.** Listed private names warn and participate in `attrs_mapping`, so `{"_old": "_new"}` applies when the list includes `_old`. An unlisted private name can resolve silently through a local binding or the shim's original module lookup hook. It raises `AttributeError` when neither supplies it. Dunder names such as `__name__` and `__file__` always describe the shim itself.

### Copies, patches and pickles

**The star import copies each value once.** If the new module rebinds a module-level name after import, such as a cache or a setting, the shim keeps the old value. Putting the star import under `if TYPE_CHECKING:` (imported from `typing`) exposes the names to type checkers and lets eligible runtime lookups get current values through forwarding. Forwarded names remain absent from `dir(old_calculator)` and `vars(old_calculator)` until bound locally.

!!! warning "Patch the binding the caller reads"

    Patch `old_calculator.add` when the caller reads a name copied onto the shim. Patch `new_calculator.add` when the caller reads the replacement directly or through live forwarding. If the caller already used `from ... import add`, patch its own `add` binding.

**Old pickles load but warn.** A pickle saved before the move names the class by its old path, for example `old_calculator.Result`. Loading it imports the shim and reads `Result` from it, so it loads as `new_calculator.Result`. That read is a use of the old path, so it emits the `FutureWarning`, and under warnings-as-errors (`pytest -W error`, or `filterwarnings = ["error"]`) the load <u>raises instead of loading</u>. Ignore that `FutureWarning` around such loads, or save the data again under the new path.

## Mode 3 — parent alias via `deprecated_instance`

When reorganising a package, use [`deprecated_instance()`](../usage/classes.md#constants-and-instances) in the parent `__init__.py` to keep the old sub-module name accessible as a parent-package attribute. This does not require a new API; it reuses the existing proxy mechanism.

```python
# phmdoctest:skip — CI template; my_package is not installed
# my_package/__init__.py

import my_package.new_calculator as _new_calculator
from deprecate import deprecated_instance

# DEPRECATED API — expose `old_utils` as a package attribute pointing to new_calculator
old_utils = deprecated_instance(
    _new_calculator,
    name="old_utils",
    deprecated_in="2.0",
    remove_in="3.0",
    message_template="Use `my_package.new_calculator` instead.",
)
```

`import my_package; my_package.old_utils.add(1, 2)` invokes the `FutureWarning` path on the first attribute access and forwards to `new_calculator`; standard filters can suppress display.

## Limiting warning volume with `num_warns`

By default `deprecated_module()` delivers a warning on **every** public attribute access, matching its behavior before `num_warns` existed. Standard warning filters can still suppress repeated *display* at the same location.

Pass `num_warns` to cap deliveries with the same semantics as `@deprecated`'s `num_warns`. The default is `-1` (unlimited) instead of `1` until v1.0. It then becomes `1` like everywhere else (see the box below).

```python
# phmdoctest:skip — old_calculator.py in-place warn template, budgeted variant
from deprecate import deprecated_module

deprecated_module(
    deprecated_in="2.0",
    remove_in="3.0",
    num_warns=1,  # warn once per process, then stay silent
)
```

| `num_warns`        | Deliveries                        |
| ------------------ | --------------------------------- |
| `0`                | It never delivers a warning.      |
| A positive `N`     | It delivers exactly `N` warnings. |
| `-1` (the default) | It delivers on every access.      |

The counter is **one budget shared** across every attribute name on the module. There is no per-attribute counter the way `deprecated_class`'s `attrs_mapping` gets one.

`-1` avoids budget locking but still performs metadata lookup and warning handling. Use a finite budget for a worker service whose custom stream or warning filter would otherwise record repeated accesses.

!!! info "Changes in v1.0"

    Omit `stream` to deliver the module warning through `warnings.warn` (the default; `help(deprecated_module)` shows it as `<warnings.warn>`). An explicit `stream=None` does the same today, but emits a `FutureWarning` at the `deprecated_module(...)` call.

    In v1.0 `stream=None` will silence the module warning, as it already does for `@deprecated`, `deprecated_class` and `deprecated_instance`. In the same release the `num_warns` default changes from `-1` to `1`. Pass `num_warns=-1` explicitly to keep a warning on every access.

**A missing `deprecated_in` warns at install time.** `deprecated_module` emits a `UserWarning` ("has no `deprecated_in` set") when `deprecated_in` is empty. A `message_template` silences it, as for `@deprecated`, `deprecated_class` and `deprecated_instance`; `stream=None` does not yet, because the module keeps delivering its warning until v1.0. Otherwise pass `deprecated_in`.

## Existing module hooks and repeat calls

The install itself can emit three more `UserWarning` notices:

- **Existing `__getattr__`.** A module that already defines a PEP 562 `__getattr__` keeps it: lookups the wrapper cannot serve are chained to it, and the install warns that it is chaining.
- **Repeat call.** An identical repeat call is silent. A repeat with a different configuration is ignored with a warning, and the original configuration stays.
- **Custom `__class__`.** A module whose `__class__` is already custom, for example one installed by a lazy loader, is overwritten with the wrapper and its prior behaviour is lost; the install warns about it.

## Star imports also warn

Star imports (`from old_calculator import *`) **still trigger** the deprecation warning. CPython's `IMPORT_STAR` bytecode calls `getattr(module, name)` for each public name being pulled in. That call routes through the same `__getattribute__` interception installed by `deprecated_module()`.

A `FutureWarning` therefore fires once per pulled-in public name of a module, and twice per name of a package, where Python looks each name up twice. A PEP 562 module-level `__getattr__` hook fires only for missing names. Star imports can invoke it for dynamic names listed in `__all__`, but not for existing attributes.

For an **in-place removal**, explicitly list the surviving exports. For example, with `attrs_mapping={"subtract": None}` and no `target`, set `__all__ = ["add"]` if `add` is the only remaining export. Otherwise Python can still find `subtract` in the module dictionary and raise `AttributeError` while importing it.

For a redirect shim without its own `__all__`, star import uses the derived replacement exports and the shim's eligible public names. See [Typed redirect shims](#typed-redirect-shims).

## Audit integration

`find_deprecation_wrappers()` discovers modules marked with `deprecated_module()` the same way it discovers function and class wrappers — by reading the `__deprecation_config__` attribute attached to the module object:

```python
# phmdoctest:skip — CI template: replace my_package with your actual package
import my_package
from deprecate import find_deprecation_wrappers

deprecated_items = find_deprecation_wrappers(my_package)
module_items = [r for r in deprecated_items if r.api_type == "module"]
```

## Fatal deprecations

`deprecated_module(..., as_exception=True)` turns every public attribute access on the module into a raised `DeprecatedError` — see [Fatal deprecations](../usage/functions.md#fatal-deprecations) for the full contract, including the process-wide `DEPRECATE_AS_EXCEPTIONS` switch. It ignores `num_warns` (every access raises, not just the first) and does not depend on `stream`.

!!! note "Tools that walk module attributes"

    A module is the broadest surface this feature covers, so expect the blast radius to match. Tools that walk module attributes <u>stop at a fatal module</u> rather than skipping it. This includes pytest collection, Sphinx autodoc, `pickle`, and `copy`.

pyDeprecate's own audit is **unaffected**. `find_deprecation_wrappers()` and the `pydeprecate` CLI read the module's `__dict__` rather than going through attribute access. A fatal module therefore still appears in discovery and reports like any other.

## See also

- Start with [Use Cases overview](../usage/index.md) for a guided tour of all deprecation patterns.
- [Functions](../usage/functions.md) covers deprecating individual functions and methods.
- [Classes](../usage/classes.md) covers class, Enum, dataclass, and instance deprecation.
- Use [Audit Tools](../audit/index.md) to enforce removal deadlines and detect deprecation chains in CI.
- [Troubleshooting](../troubleshooting.md) covers common errors and fixes.

______________________________________________________________________

Next: [Advanced](../usage/advanced.md) — docstring updates, `args_extra`, testing helpers, class/static methods, generators.
