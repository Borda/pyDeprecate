---
id: getting-started
description: Install pyDeprecate and write your first deprecation in minutes. Covers pip installation, the optional audit extra, a Quick Start example, and the full API at a Glance reference table.
---

# Getting Started

You renamed a function or retired an argument. You need the old name to **keep working**, a **clear deprecation notice** for callers, and a **firm removal date** you can enforce.

pyDeprecate handles all three with a single decorator. You can focus on the new API instead of the plumbing.

## Why pyDeprecate instead of `warnings.warn`?

`warnings.warn` tells callers that something is deprecated — but they still have to update their code *manually* and the old code path keeps running. pyDeprecate adds three things on top:

- **Automatic call forwarding** — every call to the old function is transparently redirected to the replacement; no stale code runs.
- **Argument mapping** — rename or drop arguments across the API boundary with `args_mapping={"old": "new"}` to help callers migrate to the new signature.
- **CI deadline enforcement** — `validate_deprecation_expiry()` returns a message for every wrapper whose removal version has been reached. Install it via `pip install 'pyDeprecate[audit]'`. On any expired wrapper, `pydeprecate expiry` exits `1`, so CI fails and deprecated code cannot quietly outlive its deadline.

If you only need a one-line notice with no forwarding and no deadline tracking, `warnings.warn` is sufficient. Choose pyDeprecate when you need the old name to **keep working** while callers migrate.

## Installation

pyDeprecate requires **Python 3.9 or later** and has zero runtime dependencies. Python 3.9 is past its upstream end of life but is still listed as supported in the package metadata.

<!-- keep this install table in sync with docs/index.md -->

Choose the install that matches the *workflow* you need:

| Workflow                     | Command                            | Includes                                                                                                                                   |
| ---------------------------- | ---------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| Runtime deprecation wrappers | `pip install pyDeprecate`          | `@deprecated`, `@deprecated_class`, `deprecated_instance`, docstring helpers, and most audit metadata helpers                              |
| CI deadline checks           | `pip install 'pyDeprecate[audit]'` | Adds `packaging` for PEP 440 version comparison in `validate_deprecation_expiry()` and `validate_deprecation_policy()`                     |
| Command-line audit workflows | `pip install 'pyDeprecate[audit]'` | Adds `packaging` version support for `pydeprecate expiry`, `pydeprecate policy`, and `pydeprecate all`; the CLI itself needs no dependency |

Base install from PyPI:

```bash
pip install pyDeprecate
```

To install directly from source (for pre-release or development versions):

```bash
pip install https://github.com/Borda/pyDeprecate/archive/main.zip
```

The `audit` extra adds `packaging` for version comparison, needed by the expiry checks and the `min-grace` rule, both in Python ([`validate_deprecation_expiry`](audit/policy.md#enforcing-removal-deadlines), [`validate_deprecation_policy`](audit/policy.md#enforcing-a-deprecation-policy), `audit_deprecations`) and in the `pydeprecate` command. Install it when you want to enforce removal deadlines or a deprecation policy in CI:

```bash
pip install 'pyDeprecate[audit]'
```

For command-line audit workflows:

```bash
pip install 'pyDeprecate[audit]'
```

## Quick start

Here is the most common scenario: you renamed a function and need the old name to keep working during the transition. The decorator handles call forwarding automatically, so the deprecated wrapper needs **no implementation**.

```python
from deprecate import deprecated


# NEW/FUTURE API — renamed to be more explicit about what it computes
def compute_sum(a: int = 0, b: int = 3) -> int:
    return a + b


# DEPRECATED API — `addition` was the original name before the rename
@deprecated(target=compute_sum, deprecated_in="1.0", remove_in="2.0")
def addition(a: int, b: int = 5) -> int:
    pass  # body is not needed — calls are forwarded to compute_sum


# Using the original name still works but emits a deprecation notice
print(addition(1, 2))
```

<details>
  <summary>Output: <code>addition(1, 2)</code></summary>

```
3
```

</details>

Every call to `addition()` forwards to `compute_sum()`. By default, the first call emits a `FutureWarning`. The old function's body is <u>never executed</u>. In a terminal the first call shows the notice before the result:

![Terminal output of the Quick Start: a FutureWarning names addition, its replacement compute_sum and the removal version, then the result 3](assets/images/terminal-quickstart.svg)

!!! tip "Customizing deprecation messages"

    To customize the message template or redirect deprecation output to a logger, see [Customization](usage/customization.md).

## API at a glance

Not sure which API to reach for? This table maps common scenarios to the right tool. For worked examples of each, see [Use Cases](usage/index.md).

**Pick the right decorator:**

| Scenario                                      | API to use                                                               |
| --------------------------------------------- | ------------------------------------------------------------------------ |
| Renaming a function or method                 | `@deprecated(target=new_func)`                                           |
| Renaming an argument within the same function | `@deprecated(target=TargetMode.ARGS_REMAP, args_mapping={"old": "new"})` |
| Notice only — original body still runs        | `@deprecated(target=TargetMode.NOTIFY)`                                  |
| Deprecating a class, Enum, or dataclass name  | `@deprecated_class(target=NewClass)`                                     |
| Renaming an instance field                    | `@deprecated_fields({"zip_code": "postal_code"}, ...)` (since v0.17)     |
| Deprecating a module-level constant or object | `deprecated_instance(obj, ...)`                                          |

**All `@deprecated` parameters:**

| Param              | Default               | Purpose                                                                                                                                                                                                      |
| ------------------ | --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `target`           | `TargetMode.AUTO`     | `Callable` to forward to · `TargetMode.ARGS_REMAP` to remap args · `TargetMode.NOTIFY` warn-only · `TargetMode.AUTO` (default) infers the mode from the other arguments                                      |
| `deprecated_in`    | `""`                  | Version when deprecated (e.g. `"1.0"`); leaving it empty emits a decoration-time `UserWarning` unless `stream=None` or a `message_template` is set (`deprecated_module` honours only the `message_template`) |
| `remove_in`        | `""`                  | Version when removed (e.g. `"2.0"`)                                                                                                                                                                          |
| `stream`           | `deprecation_warning` | Output sink callable (set `None` to silence deprecation messages)                                                                                                                                            |
| `num_warns`        | `1`                   | `0` never · `1` once · `-1` always · `N` exactly N times                                                                                                                                                     |
| `args_mapping`     | `None`                | `{"old": "new"}` rename · `{"old": None}` drop                                                                                                                                                               |
| `message_template` | `None`                | Custom deprecation message template (`%`-style placeholders)                                                                                                                                                 |
| `args_extra`       | `None`                | Fixed kwargs injected into the target call                                                                                                                                                                   |
| `skip_if`          | `False`               | `bool` or `Callable → bool`; deactivate the deprecation machinery when true                                                                                                                                  |
| `as_exception`     | `None`                | Raise `DeprecatedError` instead of warning; `None` follows the global `deprecate.AS_EXCEPTIONS`                                                                                                              |
| `update_docstring` | `False`               | Insert a Sphinx or MkDocs deprecation notice into the docstring, before its first section                                                                                                                    |
| `docstring_style`  | `"auto"`              | Style of the injected notice: `"auto"`, `"rst"`, `"mkdocs"`, `"markdown"`                                                                                                                                    |

*Prefer* passing an explicit `target` (`TargetMode.NOTIFY`, `TargetMode.ARGS_REMAP`, or a callable) so the intent is visible at the call site. `TargetMode.AUTO` is only the front-door default that resolves an omitted `target`. You never write it yourself.

All three decorators (`@deprecated`, `deprecated_callable()`, `deprecated_class()`) share every parameter above; pass them by keyword on `deprecated_class()` and `deprecated_instance()`, which take only `target` or `obj` positionally. They differ as follows:

- `deprecated_class()` adds `attrs_mapping` for attribute-name remapping. Passing it to the other two raises `TypeError`.
- `@deprecated` dispatches a class source to `deprecated_class`. `deprecated_callable()` rejects a class source with `TypeError`.
- `TargetMode.AUTO` is front-door-only. `deprecated_callable()` defaults `target` to `TargetMode.NOTIFY`, while `deprecated_class()` leaves it unset. Both raise `TypeError` when handed `TargetMode.AUTO` explicitly.

`deprecated_instance()` shares `target`, `args_mapping`, `deprecated_in`, `remove_in`, `num_warns`, `stream`, `args_extra`, `message_template`, `skip_if`, and `as_exception`. It takes `attrs_mapping` like `deprecated_class()`. It requires `obj` and adds `name` (display name) and `read_only`.

### Parameter matrix across the API

For [field renames](usage/attributes.md#rename-a-dataclass-field) (since v0.17), `deprecated_fields` takes a required `mapping` of old names to new names. Its only other parameters are keyword-only and have the same defaults as `@deprecated` for `deprecated_in`, `remove_in`, `num_warns`, `stream` and `message_template`.

The matrix lists the parameters and defaults for the other factories.

- 🚫 marks a parameter the factory does **not** accept — passing it raises `TypeError`.
- **required** marks a parameter with no default.

| Parameter          | `@deprecated`         | `deprecated_callable` | `deprecated_class`    | `deprecated_instance` | `deprecated_module` |
| ------------------ | --------------------- | --------------------- | --------------------- | --------------------- | ------------------- |
| `obj`              | 🚫                    | 🚫                    | 🚫                    | **required**          | 🚫                  |
| `name`             | 🚫                    | 🚫                    | 🚫                    | `""`                  | `None`              |
| `target`           | `TargetMode.AUTO`     | `TargetMode.NOTIFY`   | `None`                | `None`                | `None`              |
| `args_mapping`     | `None`                | `None`                | `None`                | `None`                | 🚫                  |
| `attrs_mapping`    | 🚫                    | 🚫                    | `None`                | `None`                | `None`              |
| `args_extra`       | `None`                | `None`                | `None`                | `None`                | 🚫                  |
| `deprecated_in`    | `""`                  | `""`                  | `""`                  | `""`                  | `""`                |
| `remove_in`        | `""`                  | `""`                  | `""`                  | `""`                  | `""`                |
| `num_warns`        | `1`                   | `1`                   | `1`                   | `1`                   | `-1`                |
| `stream`           | `deprecation_warning` | `deprecation_warning` | `deprecation_warning` | `deprecation_warning` | `<warnings.warn>`   |
| `message_template` | `None`                | `None`                | `None`                | `None`                | `None`              |
| `skip_if`          | `False`               | `False`               | `False`               | `False`               | 🚫                  |
| `read_only`        | 🚫                    | 🚫                    | 🚫                    | `False`               | 🚫                  |
| `as_exception`     | `None`                | `None`                | `None`                | `None`                | `None`              |
| `update_docstring` | `False`               | `False`               | `False`               | 🚫                    | 🚫                  |
| `docstring_style`  | `"auto"`              | `"auto"`              | `"auto"`              | 🚫                    | 🚫                  |

!!! note

    - `deprecation_warning` is the default `FutureWarning` sink (`stream=None` silences it).
    - `deprecated_module` is the exception: omit `stream` to warn through `warnings.warn`. An explicit `stream=None` still warns there and emits a `FutureWarning` at the call. Starting in v1.0, an explicit `stream=None` will silence the module warning.
    - On `deprecated_instance`, the keyword-only `target`, `args_mapping` and `attrs_mapping` are available since v0.16.
    - `name` is a display label for `deprecated_instance`. For `deprecated_module`, it is the module's `__name__`, auto-detected from the caller when omitted.
    - `message_template` is the custom-notice override on every factory. On the factories in the table, `template_mgs` is its **deprecated alias** (renamed in v0.12; emits a `FutureWarning`, removed in v1.0). Pass `message_template` instead.
    - The front door `@deprecated` exposes only the parameters common to `deprecated_callable` and `deprecated_class`. The proxy-only `attrs_mapping` is 🚫 there. Use `deprecated_class(attrs_mapping=...)` (or `deprecated_instance(obj, attrs_mapping=...)`) directly.

______________________________________________________________________

## Enforce and automate

![Deprecation lifecycle cycle: old API in blue, new API and decorator in yellow, callers migrate, pre-commit, CI and pytest flag the expired wrapper, delete it and repeat](assets/images/pydeprecate-lifecycle.svg)

- **Fatal deprecations** — `as_exception=True` (or `deprecate.as_exceptions()` / `DEPRECATE_AS_EXCEPTIONS=1`) raises `DeprecatedError` instead of warning, so a test run can refuse deprecated calls. See [Fatal deprecations](usage/functions.md#fatal-deprecations).
- **CLI** — `pydeprecate check`, `expiry`, `policy`, `chains` and `all` audit a package from the shell with CI-friendly exit codes. See the [CLI Reference](audit/cli.md).
- **pre-commit and GitHub Action** — run the same checks as a [pre-commit hook](audit/ci-integration.md#pre-commit-integration) or a [GitHub Action](audit/ci-integration.md#github-action) step.

______________________________________________________________________

Next: [Use Cases](usage/index.md) — overview of all deprecation patterns with links to each topic. See also: [How It Works](how-it-works.md) · [Customization](usage/customization.md) · [Audit Tools](audit/index.md) · [Troubleshooting](troubleshooting.md)
