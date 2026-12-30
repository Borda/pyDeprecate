---
id: migration
description: Upgrade pyDeprecate safely with source-version checklists, compatibility notes, and executable before-and-after examples.
---

# Migration Guide

The latest release is **v0.17**; every release's changes are listed in the [Changelog](../changelog.md). This guide contains *only* rewrites, deprecations, and observable changes that existing users need to handle when upgrading. New APIs and capabilities belong in the [Changelog](../changelog.md) and topic guides.

## Migrate legacy target values

v0.8 introduced `TargetMode` so deprecation intent no longer depends on the legacy `None`, `True`, and `False` sentinels. These examples show the current form and the caller behavior to preserve during migration.

### `target=None` → `TargetMode.NOTIFY`

`target=None` means "**warn, then run the decorated body**". It still works, but emits `FutureWarning` at decoration time.

For a warn-only migration without `args_mapping` or `attrs_mapping`, prefer an explicit `target=TargetMode.NOTIFY`, as the examples here do. Omitting `target` is the **shortest form** and resolves to the same mode, because the `TargetMode.AUTO` default picks `TargetMode.NOTIFY` when no mapping is present. A decorator that carries a mapping is a different case: see [Misconfigured `TargetMode` combinations](#misconfigured-targetmode-combinations), where choosing the remap mode activates a mapping that `target=None` left inert, and removing the mapping keeps the warn-only behavior.

```diff
- # DEPRECATED API — legacy sentinel
- @deprecated(target=None, deprecated_in="1.0", remove_in="2.0")
+ # DEPRECATED API — current warn-only form
+ @deprecated(target=TargetMode.NOTIFY, deprecated_in="1.0", remove_in="2.0")
```

```python
from deprecate import TargetMode, deprecated


@deprecated(target=TargetMode.NOTIFY, deprecated_in="1.0", remove_in="2.0")
def refresh_cache(cache_key: str) -> str:
    """Refresh one cached value."""
    return f"refreshed:{cache_key}"


print(refresh_cache("products"))  # warns: FutureWarning
```

<details>
  <summary>Output: <code>refresh_cache("products")</code></summary>

```
refreshed:products
```

</details>

The notice respects `num_warns` (once by default); the function body **still executes** normally.

### `target=True` → `TargetMode.ARGS_REMAP`

`target=True` remaps deprecated keyword names *within the same function*. Replace it with `TargetMode.ARGS_REMAP`; existing callers can keep the old keyword during the migration window while new callers use the replacement.

```diff
- target=True,
+ target=TargetMode.ARGS_REMAP,
```

```python
from deprecate import TargetMode, deprecated


@deprecated(
    target=TargetMode.ARGS_REMAP,
    args_mapping={"ttl": "cache_ttl"},
    deprecated_in="1.0",
    remove_in="2.0",
)
def configure_cache(cache_ttl: int = 60) -> int:
    """Return the configured cache lifetime."""
    return cache_ttl


# DEPRECATED API — old callers are remapped and warned.
print(configure_cache(ttl=30))
# NEW API — callers use the replacement keyword directly.
print(configure_cache(cache_ttl=45))
```

<details>
  <summary>Output: <code>configure_cache(...)</code></summary>

```
30
45
```

</details>

### `target=False` → `TargetMode.NOTIFY` or a callable target

`target=False` was **never a valid target**. On a callable it now emits `UserWarning` at decoration time and behaves like warn-only mode.

!!! warning "Proxy compatibility paths"

    `deprecated_class` treats it like an omitted target while marking the configuration as misconfigured, so a supplied mapping may still be inferred. `deprecated_instance` raises `TypeError`. Do **not** rely on either compatibility path.

Choose the behavior you actually need:

```diff
- # DEPRECATED API — invalid legacy sentinel
- @deprecated(target=False, deprecated_in="1.0", remove_in="2.0")
+ # DEPRECATED API — keep running this body after warning
+ @deprecated(target=TargetMode.NOTIFY, deprecated_in="1.0", remove_in="2.0")
```

```python
from deprecate import TargetMode, deprecated


@deprecated(
    target=TargetMode.NOTIFY,
    deprecated_in="1.0",
    remove_in="2.0",
)
def legacy_checksum(payload: str) -> int:
    """Compute the retained legacy checksum."""
    return len(payload)


print(legacy_checksum("abc"))
```

<details>
  <summary>Output: <code>legacy_checksum("abc")</code></summary>

```
3
```

</details>

If the old API should forward to a replacement, pass that callable instead. The deprecated body is then **not executed**:

```python
from deprecate import deprecated


def checksum_v2(payload: bytes) -> int:
    """Compute the replacement checksum."""
    return sum(payload)


@deprecated(
    target=checksum_v2,
    args_mapping={"text": "payload"},
    deprecated_in="1.0",
    remove_in="2.0",
)
def checksum(text: bytes) -> int:
    """Retain the deprecated signature during migration."""
    ...


# DEPRECATED API — forwards to checksum_v2 and warns.
print(checksum(text=b"abc"))
# NEW API — callers move directly to the replacement.
print(checksum_v2(payload=b"abc"))
```

<details>
  <summary>Output: <code>checksum(...)</code> and <code>checksum_v2(...)</code></summary>

```
294
294
```

</details>

The same rule applies to `deprecated_class()` and `deprecated_instance()`: `target=False` is not a valid mode.

### Misconfigured `TargetMode` combinations

Contradictory combinations emit `UserWarning` at decoration time. The warning is a **migration task**: <u>the ignored configuration is scheduled to become an error in v1.0</u>.

| Combination                                                         | Migration                                                                                                |
| ------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- |
| `TargetMode.ARGS_REMAP` without `args_mapping`                      | Add a real mapping, or use `TargetMode.NOTIFY` for warn-only behavior.                                   |
| Explicit `TargetMode.NOTIFY` with `args_mapping`                    | Omit `target` so `AUTO` infers `ARGS_REMAP`, select `ARGS_REMAP` explicitly, or remove the mapping.      |
| Explicit `TargetMode.NOTIFY` with `args_extra`                      | Use a callable `target` if extra kwargs must reach a replacement, or remove `args_extra`.                |
| `deprecated_class(target=TargetMode.NOTIFY, attrs_mapping=...)`     | Omit `target` so the proxy infers `ATTRS_REMAP`, select `ATTRS_REMAP` explicitly, or remove the mapping. |
| `deprecated_class(target=TargetMode.ATTRS_REMAP)` without a mapping | Add `attrs_mapping={"old": "new"}`, or use `NOTIFY` for class-wide warnings.                             |

An explicitly supplied `NOTIFY` is **never rewritten**: its mapping stays inert. Inference happens *only* when `target` is omitted.

`@deprecated(target=TargetMode.ATTRS_REMAP)` is not in this table because it no longer warns: it has raised `TypeError` since v0.12, for function and class sources alike. Use `deprecated_class(attrs_mapping=...)`; the common front door does not expose the proxy-only `attrs_mapping`.

### `DeprecationWrapperInfo` field renames

Two audit fields were renamed in v0.8. The old names still work and will be **removed in v1.0**.

- Reading the old properties emits a `FutureWarning` and raises `DeprecatedError` in fatal mode.
- Passing the old names as constructor or `dataclasses.replace()` keywords emits a `DeprecationWarning`.

```diff
- # DEPRECATED API — compatibility properties
- info.empty_mapping
- info.identity_mapping
- dataclasses.replace(info, empty_mapping=True)
+ # NEW API — stored field names
+ info.empty_args_mapping
+ info.identity_args_mapping
+ dataclasses.replace(info, empty_args_mapping=True)
```

The replacement fields are regular dataclass fields, so introspection and `dataclasses.replace()` use them directly:

```python
from dataclasses import replace

from deprecate.audit import DeprecationWrapperInfo


info = DeprecationWrapperInfo(
    empty_args_mapping=True,
    identity_args_mapping=["timeout"],
)
updated = replace(info, empty_args_mapping=False)

print(info.empty_args_mapping)
print(info.identity_args_mapping)
print(updated.empty_args_mapping)
```

<details>
  <summary>Output: <code>info fields and updated.empty_args_mapping</code></summary>

```
True
['timeout']
False
```

</details>

______________________________________________________________________

## Upgrade to v0.17

All three breaking changes make a problem visible earlier or make a redirect export what you meant.

### A wrong `stream` fails at import

**What you gain:** passing a file object is an easy mistake. It used to pass import and then crash the first caller of your deprecated function. Now your own test run catches it at import, and the message says what to do.

**Who is affected:** code that passes a `stream` which is neither callable nor `None`, such as `sys.stderr` or `False`.

```diff
- # DEPRECATED API — a file object: v0.16 accepts it, then raises TypeError to your caller
- @deprecated(stream=sys.stderr, deprecated_in="1.4", remove_in="2.0")
+ # DEPRECATED API — current form, a callable that writes to that file object
+ @deprecated(stream=functools.partial(print, file=sys.stderr), deprecated_in="1.4", remove_in="2.0")
```

```python
import functools
import sys

from deprecate import deprecated


# DEPRECATED API — `export_report` will be removed; its notice goes to stderr
@deprecated(stream=functools.partial(print, file=sys.stderr), deprecated_in="1.4", remove_in="2.0")
def export_report() -> str:
    return "ok"


print(export_report())
```

<details>
  <summary>Output: <code>export_report()</code></summary>

```
ok
```

</details>

If you used `stream=False`, `0` or `""` to silence warnings, those did work before. Write `stream=None` instead. Both fixes also run on v0.16, so you can apply them before upgrading.

### Async replacements need `async def`

**What you gain:** a mismatch in a wrapper that always forwards now fails at import with the fix in the message; one with a callable `skip_if` fails at its first forwarded call. An `async def` wrapper over an object with `async def __call__` now returns the awaited value, so you can declare it the way your callers use it. Frameworks and test tools that check `inspect.iscoroutinefunction` then treat it correctly.

**Who is affected:** a sync or generator function that forwards to a coroutine target. With an `async def` target every call already failed. Shapes that did work: a `def` function forwarding to an object with `async def __call__`, or to a `functools.partial` subclass with an async `__call__`, awaited by the caller.

```diff
  @deprecated(target=ProfileClient(), deprecated_in="1.4", remove_in="2.0")
- def fetch_profile(user_id):
+ async def fetch_profile(user_id):
      pass
```

```python
import asyncio
import inspect

from deprecate import deprecated


# NEW API — the client callers should move to
class ProfileClient:
    async def __call__(self, user_id: int) -> dict:
        return {"id": user_id}


# DEPRECATED API — `fetch_profile` replaced by `ProfileClient`
@deprecated(target=ProfileClient(), deprecated_in="1.4", remove_in="2.0")
async def fetch_profile(user_id: int) -> dict:
    pass


print(asyncio.run(fetch_profile(7)))  # warns: FutureWarning
print(inspect.iscoroutinefunction(fetch_profile))
```

<details>
  <summary>Output: <code>fetch_profile(7)</code> and the coroutine check</summary>

```
{'id': 7}
True
```

</details>

If callers already **await** the result, change `def` to `async def` in the same step as the upgrade. On v0.16 the `async def` form returns an un-awaited coroutine, so do not ship it before upgrading.

If callers iterate over results, **keep the iteration protocol**. A generator needs a target that returns an iterable. An async generator needs one that returns an async iterable. Adding `async` to a function containing `yield` creates an async generator and still fails with a coroutine target. Generator-based coroutines decorated with `types.coroutine` already support `await`.

### Star imports give the new API

**What you gain:** people still on the old import path now get the replacement's names, and no longer pick up your shim's internal imports.

**Who is affected:** a `deprecated_module(..., target=...)` shim with no `__all__`, whose users star-import it and rely on an imported module name.

```python
# phmdoctest:skip — shim module template; billing is not installed
# payments.py — DEPRECATED API; billing.py defines create_invoice and lists it in __all__
import logging

import billing as _billing
from deprecate import deprecated_module


def legacy_total():
    return 0


deprecated_module(__name__, target=_billing, deprecated_in="1.4", remove_in="2.0")
```

What `from payments import *` binds in caller code:

| Release | Names bound                                    |
| ------- | ---------------------------------------------- |
| v0.16   | `deprecated_module`, `legacy_total`, `logging` |
| v0.17   | `create_invoice`, `legacy_total`               |

To keep a name such as `logging` exported, list what you want in `__all__`. An explicit list of public names binds the same names on v0.16 and v0.17, so you can add it first. One exception: a submodule the replacement has not imported yet raises `AttributeError` on v0.16, or gives the old package's own copy if it has one. Add that name with the upgrade.

```python
# phmdoctest:skip — one line of the shim template above
__all__ = ["create_invoice", "legacy_total", "logging"]
```

______________________________________________________________________

## Pick your upgrade path

Find the section matching the version you are upgrading **from**. Each section aggregates every later migration-relevant compatibility change into two tabs:

1. Apply every item under **Breaking changes**.
2. Review changed warnings, errors, audit scope, and proxy behavior under **Behavior changes**.
3. Run your suite with `FutureWarning` promoted to an error, then run your pyDeprecate audit/expiry CI checks.

This guide works at **minor-line granularity**. `v0.N.x` means the latest available bugfix release in that feature line. The paths assume your dependency constraint allows bugfix updates and that you update within `v0.N.x` before crossing to the next feature line.

Patch and post releases are folded into their minor interval rather than receiving separate sections.

Releases with no migration work are skipped. Where a later release superseded an intermediate behavior, the section describes the final v0.17.x behavior.

### Coming from v0.16.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.15.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.14.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.13.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.13-to-v0.14.md"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.12.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/behavior/v0.13-to-v0.14.md"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.11.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/breaking/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/behavior/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/behavior/v0.13-to-v0.14.md"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.10.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/breaking/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/breaking/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/behavior/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/behavior/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/behavior/v0.13-to-v0.14.md"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.9.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/breaking/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/breaking/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/breaking/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/behavior/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/behavior/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/behavior/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/behavior/v0.13-to-v0.14.md"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.8.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/breaking/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/breaking/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/breaking/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/breaking/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/behavior/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/behavior/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/behavior/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/behavior/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/behavior/v0.13-to-v0.14.md"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.7.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/breaking/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/breaking/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/breaking/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/breaking/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/breaking/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/behavior/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/behavior/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/behavior/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/behavior/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/behavior/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/behavior/v0.13-to-v0.14.md"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.6.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/breaking/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/breaking/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/breaking/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/breaking/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/breaking/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/behavior/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/behavior/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/behavior/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/behavior/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/behavior/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/behavior/v0.13-to-v0.14.md"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.5.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.5-to-v0.6.md"

    --8<-- "migration/_deltas/breaking/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/breaking/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/breaking/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/breaking/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/breaking/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/breaking/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.5-to-v0.6.md"

    --8<-- "migration/_deltas/behavior/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/behavior/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/behavior/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/behavior/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/behavior/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/behavior/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/behavior/v0.13-to-v0.14.md"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.4.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.5-to-v0.6.md"

    --8<-- "migration/_deltas/breaking/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/breaking/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/breaking/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/breaking/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/breaking/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/breaking/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.5-to-v0.6.md"

    --8<-- "migration/_deltas/behavior/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/behavior/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/behavior/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/behavior/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/behavior/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/behavior/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/behavior/v0.13-to-v0.14.md"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.3.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.3-to-v0.4.md"

    --8<-- "migration/_deltas/breaking/v0.5-to-v0.6.md"

    --8<-- "migration/_deltas/breaking/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/breaking/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/breaking/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/breaking/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/breaking/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/breaking/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.3-to-v0.4.md"

    --8<-- "migration/_deltas/behavior/v0.5-to-v0.6.md"

    --8<-- "migration/_deltas/behavior/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/behavior/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/behavior/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/behavior/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/behavior/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/behavior/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/behavior/v0.13-to-v0.14.md"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.2.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.3-to-v0.4.md"

    --8<-- "migration/_deltas/breaking/v0.5-to-v0.6.md"

    --8<-- "migration/_deltas/breaking/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/breaking/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/breaking/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/breaking/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/breaking/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/breaking/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.3-to-v0.4.md"

    --8<-- "migration/_deltas/behavior/v0.5-to-v0.6.md"

    --8<-- "migration/_deltas/behavior/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/behavior/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/behavior/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/behavior/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/behavior/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/behavior/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/behavior/v0.13-to-v0.14.md"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

### Coming from v0.1.x

=== "Breaking changes"

    --8<-- "migration/_deltas/breaking/v0.3-to-v0.4.md"

    --8<-- "migration/_deltas/breaking/v0.5-to-v0.6.md"

    --8<-- "migration/_deltas/breaking/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/breaking/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/breaking/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/breaking/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/breaking/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/breaking/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/breaking/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/breaking/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/breaking/v0.16-to-v0.17.md"

=== "Behavior changes"

    --8<-- "migration/_deltas/behavior/v0.3-to-v0.4.md"

    --8<-- "migration/_deltas/behavior/v0.5-to-v0.6.md"

    --8<-- "migration/_deltas/behavior/v0.7-to-v0.8.md"

    --8<-- "migration/_deltas/behavior/v0.8-to-v0.9.md"

    --8<-- "migration/_deltas/behavior/v0.9-to-v0.10.md"

    --8<-- "migration/_deltas/behavior/v0.10-to-v0.11.md"

    --8<-- "migration/_deltas/behavior/v0.11-to-v0.12.md"

    --8<-- "migration/_deltas/behavior/v0.12-to-v0.13.md"

    --8<-- "migration/_deltas/behavior/v0.13-to-v0.14.md"

    --8<-- "migration/_deltas/behavior/v0.14-to-v0.15.md"

    --8<-- "migration/_deltas/behavior/v0.15-to-v0.16.md"

    --8<-- "migration/_deltas/behavior/v0.16-to-v0.17.md"

______________________________________________________________________

If you hit anything not covered here, [open an issue](https://github.com/Borda/pyDeprecate/issues) — we are happy to help.
