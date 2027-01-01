---
id: index
description: >-
  pyDeprecate — zero-dependency Python library for deprecating functions and
  classes with call forwarding, argument mapping, and CI/CD audit tools.
  Python 3.9+.
---

<h1 style="position: absolute; width: 1px; height: 1px; margin: -1px; padding: 0; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0">pyDeprecate</h1>

![pyDeprecate — seamless API migration](assets/brand/banner-light.svg#only-light) ![pyDeprecate — seamless API migration](assets/brand/banner-dark.svg#only-dark)

**Author:** [Jiri Borovec](https://github.com/Borda) · **License:** Apache 2.0 · **Python:** 3.9+ · **Install:** `pip install pyDeprecate` · **Import:** `from deprecate import deprecated` · **PyPI:** https://pypi.org/project/pyDeprecate/

Renaming a function or retiring an argument often means writing a wrapper and manual forwarding. You must also configure the warning category and `stacklevel`, then *enforce* the removal deadline. **pyDeprecate** replaces that boilerplate with a decorator and CI checks for overdue removals.

<video controls preload="metadata" width="100%" aria-label="pyDeprecate explainer video">
  <source src="https://github.com/user-attachments/assets/5c1807a7-6a66-4c63-91e1-b3086a4c818b" type="video/mp4">
</video>

[Watch the pyDeprecate explainer on GitHub](https://github.com/user-attachments/assets/5c1807a7-6a66-4c63-91e1-b3086a4c818b).

!!! note "Usage and background"

    **pyDeprecate has broad PyPI usage**. For current download statistics, see [pepy.tech](https://pepy.tech/project/pyDeprecate).

    Read [Mastering API Deprecation in Python — the pain points and how pyDeprecate can help](https://medium.com/codex/mastering-api-deprecation-in-python-the-pain-points-and-how-pydeprecate-can-help-1dbfd90e2b62) on CodeX / Medium.

```python
from deprecate import deprecated


# NEW API — compute a sum with the current implementation.
def compute_sum(a: int, b: int) -> int:
    return a + b


# DEPRECATED API — addition forwards to compute_sum.
@deprecated(target=compute_sum, deprecated_in="1.0", remove_in="2.0")
def addition(a: int, b: int) -> int:
    return a + b


print(addition(1, 2))  # warns: FutureWarning
```

<details>
  <summary>Output: <code>addition(1, 2)</code></summary>

```
3
```

</details>

Calling `addition(1, 2)` now **emits a `FutureWarning`** and transparently **forwards** to `compute_sum`.

![pyDeprecate call flow: an old call hits the @deprecated wrapper, which warns and forwards to the new API](assets/images/pydeprecate-flow.svg)

## Features

- **Automatic call forwarding:** The decorator routes positional and keyword arguments to the replacement. You need no manual `*args/**kwargs` plumbing.
- **Generator and async support:** Wrappers support generator functions (`def fn(): yield`), `async def` coroutines, and async generators (`async def fn(): yield`). They preserve the source's `iscoroutinefunction`, `isgeneratorfunction`, or `isasyncgenfunction` introspection. Functions warn *at call time*, coroutines *on `await`*, and generators on their first `next()` or `async for` step.
- **Argument mapping:** `args_mapping={"old": "new"}` handles renames across the API boundary. Map to `None` to drop an argument entirely.
- **Argument deprecation:** `TargetMode.ARGS_REMAP` warns *only* when callers pass the old argument name. Migrated callers see no noise.
- **Class and Enum support:** `@deprecated_class` wraps classes, Enums, and dataclasses in a transparent proxy. It supports `isinstance` and `issubclass`.
- **Instance / constant proxy:** `deprecated_instance(obj, ...)` wraps module-level dicts, lists, and custom objects. It provides transparent attribute/item access and optional `read_only` enforcement.
- **Module deprecation:** [`deprecated_module(__name__, ...)`](usage/modules.md) retires a module, warning on every public attribute access. This includes names already in `__dict__` and star-imports, which PEP 562's `__getattr__` cannot reach. Warn in place, redirect to a replacement, or alias from the parent package.
- **Strict callable-only form:** `@deprecated_callable()` shares every `@deprecated` parameter. It raises `TypeError` at decoration time on a class source when implicit class dispatch should be an error.
- **Mode inference:** `@deprecated` defaults to `TargetMode.AUTO`. Configuration resolves the mode at decoration time. Audit tools see the concrete mode, never `AUTO`.
- **Public proxy protocol:** Annotate against [`DeprecationProxy`](api-reference.md) instead of private `_DeprecatedProxy`. Proxies carry `__wrapped__` / `__signature__` breadcrumbs. These let `inspect`, Sphinx, griffe, and IDEs resolve the source.
- **Configurable frequency:** `num_warns=1` defaults to one warning per function. Set `-1` for always or `N` for exactly N times.
- **Docstring injection:** `update_docstring=True` automatically inserts a Sphinx `.. deprecated::` or MkDocs admonition notice before the first docstring section. This keeps rendered API docs accurate.
- **Sphinx Plugin:** `deprecate.docstring.sphinx_ext` renders `_DeprecatedProxy` objects with their injected deprecation notices in Sphinx autodoc.
- **MkDocs Plugin:** `deprecate.docstring.griffe_ext` exposes runtime-injected `!!! warning` admonitions in mkdocstrings-generated API docs.
- **Decorator stacking:** Stack `@deprecated` decorators for multi-version migrations. Rename arguments across releases (`ARGS_REMAP + ARGS_REMAP`), then deprecate the function when a replacement arrives (`ARGS_REMAP + NOTIFY`). Unsupported combinations warn at decoration time.
- **Custom streams:** The `stream` parameter routes warnings to `logging`, standard `warnings`, or any callable. `stream=None` silences output while forwarding continues.
- **Custom message templates:** `message_template` overrides the default message with `%`-style placeholders. Available placeholders include `source_name`, `target_path`, `deprecated_in`, `remove_in`, and `argument_map`.
- **Conditional skip:** `skip_if=callable` suppresses deprecation machinery when a runtime condition holds, such as callers adopting a newer dependency. It works on decorators and proxies.
- **CI audit tools:** [`validate_deprecation_expiry()`](audit/policy.md#enforcing-removal-deadlines) catches overdue removals. [`validate_deprecation_policy()`](audit/policy.md#enforcing-a-deprecation-policy) checks your release policy. [`validate_deprecation_chains()`](audit/index.md#detecting-deprecation-chains) detects double-deprecation chains.
- **Wrapper validation:** [`find_deprecation_wrappers()`](audit/index.md#validating-wrapper-configuration) surfaces misconfigured `args_mapping` keys before they silently do nothing.
- **Static type-checker signals:** Native PEP 702 diagnostics come from `warnings.deprecated`, which type checkers recognise by name. For static hints with runtime forwarding, stack `@warnings.deprecated("literal message", category=None)` directly above `@deprecated(...)`. See [Static type checkers](usage/functions.md#static-type-checkers-pep-702).
- **CLI:** `pydeprecate check src/` scans for misconfigured wrappers and chains. `pydeprecate all src/` also checks expiry and policy, then appends a deprecation table. See [CLI Reference](audit/cli.md).
- **CI integration:** Ready-made [pre-commit hooks](audit/ci-integration.md#pre-commit-integration) and a [GitHub Action](audit/ci-integration.md#github-action) run the checks in CI.
- **Fatal mode:** `as_exception=True` or `deprecate.as_exceptions()` raises `DeprecatedError` instead of warning. Test runs can refuse deprecated calls. See [Fatal deprecations](usage/functions.md#fatal-deprecations).
- **Testing helpers:** The `assert_no_warnings()` context manager checks that no warnings of a given type escape a block. `no_warning_call` remains a legacy alias.
- **Zero runtime dependencies:** Nothing is added to `install_requires`.
- **Python compatibility:** Python 3.9+ is supported.

![pyDeprecate — navigate API transitions smoothly without the chaos or crashes](assets/images/path-illustration.webp)

## Installation

<!-- keep this install table in sync with docs/getting-started.md -->

Choose the install that matches *your workflow*.

| Workflow                     | Command                            | Includes                                                                                                                                   |
| ---------------------------- | ---------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| Runtime deprecation wrappers | `pip install pyDeprecate`          | `@deprecated`, `@deprecated_class`, `deprecated_instance`, docstring helpers, and most audit metadata helpers                              |
| CI deadline checks           | `pip install 'pyDeprecate[audit]'` | Adds `packaging` for PEP 440 version comparison in `validate_deprecation_expiry()` and `validate_deprecation_policy()`                     |
| Command-line audit workflows | `pip install 'pyDeprecate[audit]'` | Adds `packaging` version support for `pydeprecate expiry`, `pydeprecate policy`, and `pydeprecate all`; the CLI itself needs no dependency |

```bash
pip install pyDeprecate
```

Install the audit extra for CI checks that compare version strings.

```bash
pip install 'pyDeprecate[audit]'
```

!!! tip "When you need the `[audit]` extra"

    In Python, `validate_deprecation_expiry()` and `validate_deprecation_policy()` use `packaging` for PEP 440 version comparisons. The base install can still generate a deprecation table. Without `packaging`, its compact table shows <u>Status Unknown</u> for entries with a removal target.

    The `pydeprecate` command itself needs no extra, but `pydeprecate expiry`, `pydeprecate policy`, and the expiry/policy phases of `pydeprecate all` need `[audit]` too.

## Comparison with other tools

Choose pyDeprecate for call forwarding, argument mapping, proxies, and CI audits. Use PEP 702 with `category=None` for static checker visibility without per-call wrapper overhead. See the [canonical tool comparison](adoption/compare-python-deprecation-tools.md) for alternatives, migration examples, and testing guidance.

<a id="where-to-go-next"></a>

## See also

- [Getting Started](getting-started.md) — install, write your first deprecation, see the full API at a glance.
- [How It Works](how-it-works.md) — what the decorator builds, what a call does, and how the audit discovers wrappers.
- [Use Cases](usage/index.md) — overview of all deprecation patterns with links to each topic page.
- [Customization](usage/customization.md) — custom message templates and output redirection to loggers.
- [void() Helper](usage/void-helper.md) — sentinel function for self-documenting deprecated stubs.
- [Audit Tools](audit/index.md) — enforce removal deadlines and catch deprecation chains in CI.
- [Compare Python Deprecation Tools](adoption/compare-python-deprecation-tools.md) — compare `warnings.warn`, `deprecation`, `Deprecated`, and `warnings.deprecated`.
- [Convert Existing Deprecations](adoption/convert-existing.md) — replace hand-written warnings, shims and subclasses.
- [Agent Recipes](adoption/agent-recipes.md) — copy-paste patterns for AI coding assistants.
- [Community](community.md) — ask on GitHub Discussions and see which projects use pyDeprecate.
- [Troubleshooting](troubleshooting.md) — common errors and how to fix them.
- [Brand](brand.md) — logos, colors, banners, and the "API migration by pyDeprecate" badge.
- [Docs Integration](integrations/docs-integration.md) — [Sphinx demo](demo-sphinx/api.html) · [MkDocs demo](demo-mkdocs/api.html), live rendered output.

## Show that you use pyDeprecate

Show callers your project's deprecation path with a README badge. They receive a warning, a forwarded call, and a removal deadline instead of a sudden break.

[![API migration by pyDeprecate](https://img.shields.io/badge/API%20migration%20by-pyDeprecate-EAA238?labelColor=%232E6893)](https://github.com/Borda/pyDeprecate)

```markdown
[![API migration by pyDeprecate](https://img.shields.io/badge/API%20migration%20by-pyDeprecate-EAA238?labelColor=%232E6893)](https://github.com/Borda/pyDeprecate)
```

## Compatibility and fit

Recent PyPI download statistics show broad production use; see pepy.tech for current numbers.

![Weekly GitHub stars, dependent repositories and PyPI downloads of pyDeprecate](https://raw.githubusercontent.com/Borda/pyDeprecate/repo-stats/repo-stats.svg)

| Topic                        | Status                                                                                                                                                            |
| ---------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Python versions              | Project metadata currently supports Python 3.9+; Borda-maintained development policy targets Python 3.10+ because Python 3.9 reached end of life in October 2025. |
| Runtime dependencies         | None.                                                                                                                                                             |
| Optional audit extra         | `packaging` (plus `tomli` on Python < 3.11 for `pyproject.toml` version detection).                                                                               |
| Docs engines                 | Sphinx and MkDocs compatible.                                                                                                                                     |
| Type checker static warnings | Prefer `warnings.deprecated` for Python 3.13+ static-checker-only cases.                                                                                          |

### When not to use pyDeprecate

- Use `warnings.warn` for one-off internal warnings that do not need compatibility behavior.
- Use `warnings.deprecated` for static-checker-only visibility on Python 3.13+.
- Use pyDeprecate when callers need forwarding, argument mapping, class or object aliases, warning frequency control, or CI audit checks.
