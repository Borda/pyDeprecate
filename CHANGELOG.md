# Changelog

## [UnReleased] - 2027-MM-DD

### Changed

**Audit API**

- **The audit lists deprecated wrappers that only have a private module-level name.** Both scans skipped `_helper` or `_Old` silently, so an expired one passed `pydeprecate expiry`. A project with such wrappers can see new findings, also in `policy`. ([#312](https://github.com/Borda/pyDeprecate/pull/312))
  - A public name anywhere in the scan still wins, so existing finding ids stay the same.
  - Deprecated methods and renamed fields of a private module-level class are listed under it, unless a public subclass or proxy lists them. Classes nested under a private name are not covered yet. Classes with a public name nested in a private class are covered only when a module-level proxy wraps that private class.
  - A wrapper imported privately from another package is left to that package, except a `deprecated_instance` object in import mode; when the import scan cannot tell which package made it, that is a gap.
  - `--static` reports a private class under a decorator it cannot read, and a deprecated class under a private name inside a public class whose members it cannot audit, as a gap, as it does for public ones, so `--static --strict` can fail on them.

## [0.17.0] — 2026-12-30 — Field renames, one-call audits, & earlier errors

### Breaking changes

Most projects need no change. The [migration guide](https://borda.github.io/pyDeprecate/stable/migration/#coming-from-v016x) shows each step with code.

- **A wrong `stream` fails at import, not at your caller.** `@deprecated`, `deprecated_callable`, `deprecated_class` and `deprecated_instance` raise `TypeError` for a `stream` that is neither callable nor `None`; `deprecated_module` does not check it yet. If you used `stream=False` to silence warnings, write `stream=None`. ([#294](https://github.com/Borda/pyDeprecate/pull/294))
- **An async replacement needs an `async def` wrapper.** A sync or generator function that always forwards to a coroutine target, including an object or `functools.partial` subclass with an async `__call__`, raises `TypeError` at import. Declare a sync function `async def`, and give a generator a target that returns an iterable (an async iterable for an async generator). ([#283](https://github.com/Borda/pyDeprecate/pull/283), [#310](https://github.com/Borda/pyDeprecate/pull/310))
- **`from old_module import *` on a redirect gives the new API.** A redirect module without `__all__` derives it from the replacement's exports and the shim's own public names, without the modules the shim imports, `typing` and `__future__` names or pyDeprecate functions. To keep such a name exported, list your names in `__all__`. ([#282](https://github.com/Borda/pyDeprecate/pull/282))

### Added

**Call forwarding & decoration**

- **`deprecated_fields` renames an instance field on a real class.** Placed above `@dataclass` or on a plain class, it keeps the class type and signature. ([#303](https://github.com/Borda/pyDeprecate/pull/303), [#304](https://github.com/Borda/pyDeprecate/pull/304), [#306](https://github.com/Borda/pyDeprecate/pull/306), [#307](https://github.com/Borda/pyDeprecate/pull/307), [#310](https://github.com/Borda/pyDeprecate/pull/310), [#311](https://github.com/Borda/pyDeprecate/pull/311))
  - The old constructor keyword and the old attribute warn and reach the new field.
  - `dataclasses.replace` accepts the old name, subclasses inherit the rename and old pickles load silently under the new name.
  - Import and `--static` audits list each rename with its own deadline, also one that a deprecated class inherits from a private base, and report a gap where they cannot settle one.

**Audit API**

- **`audit_deprecations` runs the whole audit from Python.** `deprecate.audit.audit_deprecations` evaluates every rule of `pydeprecate all` in one import scan and returns an `AuditResult`: typed `Finding` records with the `id` the CLI report and baselines use, and gaps for what it failed to read, such as a submodule that fails to import in a package that silences warnings. `FindingRule` lists the rules. ([#307](https://github.com/Borda/pyDeprecate/pull/307))
- **`pydeprecate status --include-pep702` lists symbols deprecated only with PEP 702.** The inventory table then also shows functions and classes marked with `warnings.deprecated` or `typing_extensions.deprecated`, with no version schedule, including runs over several paths and inventories that contain only PEP 702 rows. The gating subcommands do not take the flag, because they evaluate a schedule those symbols lack. ([#283](https://github.com/Borda/pyDeprecate/pull/283))
- **`min-grace` takes a window per kind of deprecated API.** `pydeprecate policy` and `validate_deprecation_policy(min_grace=...)` accept a table keyed by `function`, `class`, `instance` or `module`, such as `min-grace = { module = "1.0", class = "0.5" }`, so a module removal can need a longer window than a function removal. ([#281](https://github.com/Borda/pyDeprecate/pull/281), [#310](https://github.com/Borda/pyDeprecate/pull/310))
  - A kind left out keeps the `0.3` default.
  - `false` (`None` in Python) switches that kind off, and accepted baseline IDs of that kind are not called stale.
  - Any other key raises `ValueError`.
  - The single-window spelling and the `--min-grace` flag are unchanged.

**Docs**

- **Typed redirect shims.** The module guide covers typed re-exports, copied and forwarded bindings, how to patch the binding a caller uses, and old-path pickles under warnings-as-errors. The `target` docstring now says it also names the replacement in the warning. ([#282](https://github.com/Borda/pyDeprecate/pull/282))

### Changed

**Proxies**

- **A `read_only=True` replacement proxy now also protects warn-only names from deletion.** `del proxy.name` raises `AttributeError` for a name that `attrs_mapping` only warns about, as it already did for other names. ([#295](https://github.com/Borda/pyDeprecate/pull/295))

**Audit API**

- **Import and static audits find deprecated methods one class level deeper.** A public nested class such as `Catalog.Product` now contributes its own and inherited methods. Use `include_members=False` or `--no-include-members` for a module-only scan. ([#296](https://github.com/Borda/pyDeprecate/pull/296), [#297](https://github.com/Borda/pyDeprecate/pull/297))
- **Audits report more kinds of gap, and they fail `--strict`.** ([#296](https://github.com/Borda/pyDeprecate/pull/296), [#297](https://github.com/Borda/pyDeprecate/pull/297), [#299](https://github.com/Borda/pyDeprecate/pull/299), [#310](https://github.com/Borda/pyDeprecate/pull/310))
  - Incomplete member inspection, unreadable package paths and namespace children.
  - Names a module copied from its package before they were rebound.
  - Inner deprecations that cannot be read, and a deprecated object with its own `__dict__` hook.
  - Stacked class proxies that combine a replacement with renames in another layer, in import and `--static` audits.
- **A strict `--static` run can now fail on code it used to skip silently.** It now reports: ([#296](https://github.com/Borda/pyDeprecate/pull/296), [#297](https://github.com/Borda/pyDeprecate/pull/297), [#299](https://github.com/Borda/pyDeprecate/pull/299), [#310](https://github.com/Borda/pyDeprecate/pull/310), [#311](https://github.com/Borda/pyDeprecate/pull/311))
  - a wrapper passed to an unknown call, or a copy of a deprecated method off an instance;
  - a wrapped object picked at runtime or read from a container with `[...]`;
  - a star import inside `if` or `try`, or another module that may change an `__all__` list;
  - a module that changes its namespace in ways the scan does not follow;
  - a package below a folder without `__init__.py`, or an unreadable startup import that `--exclude` or `--no-recursive` leaves out.
- **Stacked deprecations are audited layer by layer.** ([#296](https://github.com/Borda/pyDeprecate/pull/296), [#297](https://github.com/Borda/pyDeprecate/pull/297), [#310](https://github.com/Borda/pyDeprecate/pull/310))
  - The expiry and `min-grace` checks each report the first violation among distinct schedules under the public wrapper’s finding id, and still report a later layer whose version cannot be read.
  - Static expiry still checks readable removal dates when another date is computed.
  - An `inner deprecation not audited` gap marks a layer the scan cannot read: a `--static` scan on non-literal versions or an unknown decorator between the layers, an import scan when reading it would run the object's own code, such as a `__dict__` hook or a computed `__wrapped__` or schedule property.
- **`pydeprecate status` and `generate_deprecation_table` show the most urgent status of a stacked deprecation.** A symbol whose inner layer is past its removal date no longer reads as merely scheduled. ([#310](https://github.com/Borda/pyDeprecate/pull/310))
- **`--static` audits are much faster on packages that rely on star imports.** Each star-imported module's export list and deletion analysis are now read once per scan. Against v0.16.0, `pydeprecate expiry --static` went from 146 s to 10 s on numpy 2.5.4 and from 4.6 s to 0.9 s on pyparsing 3.3.3 (Apple M4 Max under other load, Python 3.13.16). ([#306](https://github.com/Borda/pyDeprecate/pull/306))

**Modules**

- **A private name listed in `__all__` warns and is forwarded like a public name.** On a deprecated module, `_name` takes the warning path, `attrs_mapping` and `target` forwarding only when the module's `__all__` lists it; other underscore names keep normal module lookup, and dunders never warn. ([#282](https://github.com/Borda/pyDeprecate/pull/282))
- **A redirect module reaches a submodule the replacement has not imported yet.** A child listed in the replacement's `__all__` loads when a caller asks for it, also through two redirects. Before, the old package served its own stale copy or raised `AttributeError`. If the new child fails to import, callers get its error, usually `ImportError`, also from `hasattr`. ([#282](https://github.com/Borda/pyDeprecate/pull/282), [#310](https://github.com/Borda/pyDeprecate/pull/310), [#311](https://github.com/Borda/pyDeprecate/pull/311))

### Fixed

**Call forwarding & decoration**

- **Renamed arguments bind as in a direct Python call.**
  - **A positional-only parameter passed by keyword to a renaming wrapper raises `TypeError`, as in Python.** For `def pos(x=1, /, b=2, old=None)` renaming `old` to `b`, `pos(x=5, old=3)` used to return a result. ([#294](https://github.com/Borda/pyDeprecate/pull/294))
  - **A kept keyword that shares its name with a positional-only parameter reaches `**kwargs`.** With `args_mapping={"a": ""}`, the value is no longer lost or bound to the parameter, matching a direct call. ([#294](https://github.com/Borda/pyDeprecate/pull/294), [#310](https://github.com/Borda/pyDeprecate/pull/310))
  - **Positional renames keep their value before a variadic tail, and genuine duplicate arguments raise.** The `TypeError` names the called function, as Python's own message does. A remap stacked over another remap still passes positional arguments on unchanged. ([#294](https://github.com/Borda/pyDeprecate/pull/294))
  - **An ignored old keyword no longer moves the new one.** When a caller passes both names, the new keyword keeps its own position in `**kwargs`. ([#310](https://github.com/Borda/pyDeprecate/pull/310))
- **An `async def` function forwarding to an object with `async def __call__`, or to a `functools.partial` subclass with one, returns the awaited value.** An ordinary synchronous target still passes its result through, including an awaitable value. ([#283](https://github.com/Borda/pyDeprecate/pull/283), [#310](https://github.com/Borda/pyDeprecate/pull/310))
- **Enum members using standard by-value reduction pickle after in-place deprecation.** They load back as the same member, across pickle protocols, without a warning. Custom reducers in place at decoration continue to receive the requested protocol. ([#283](https://github.com/Borda/pyDeprecate/pull/283))
- **An empty callable warning collector receives warnings.** ([#294](https://github.com/Borda/pyDeprecate/pull/294))

**Proxies & modules**

- **A `with` block on a proxy leaves the object it entered.** If a callable `skip_if` changed inside the block, exit reached the other object and a lock stayed locked. This covers `async with`, nested blocks, overlapping tasks and generators closed elsewhere. ([#295](https://github.com/Borda/pyDeprecate/pull/295), [#310](https://github.com/Borda/pyDeprecate/pull/310))
- **Proxies keep the right object.** Warn-only attributes follow the active replacement through nested proxies and fall back to the source only when the attribute is missing. A refused deletion leaves the source intact, and one attribute read, write or deletion evaluates each layer's `skip_if` once, except a `__class__` read whose `skip_if` raises `AttributeError`. ([#295](https://github.com/Borda/pyDeprecate/pull/295))
- **A write through nested proxies looks up a computed attribute once.** A value that answers only once no longer sends a warn-only write to the retired object. ([#295](https://github.com/Borda/pyDeprecate/pull/295), [#310](https://github.com/Borda/pyDeprecate/pull/310))
- **A renamed-attribute warning names the class that serves the name.** With an inner proxy switched off by `skip_if`, it used to point at the unused replacement. ([#310](https://github.com/Borda/pyDeprecate/pull/310))
- **Two deprecated modules whose `attrs_mapping` sends a name to each other raise `AttributeError`.** A mapped redirect now goes through the same cycle guard as an unmapped one, so the lookup stops after one round trip instead of recursing until `RecursionError`. ([#282](https://github.com/Borda/pyDeprecate/pull/282))

**Audit API**

- **Unusual objects and values no longer stop an audit.**
  - **A class whose metaclass `__dict__` raises no longer aborts the audit or hides its deprecated methods.** ([#296](https://github.com/Borda/pyDeprecate/pull/296))
  - **A metaclass that raises on `__module__` or `__name__` no longer stops the package scan.** ([#310](https://github.com/Borda/pyDeprecate/pull/310))
  - **A dead `weakref.proxy` in a module no longer aborts the audit.** ([#296](https://github.com/Borda/pyDeprecate/pull/296))
  - **A non-string `args_mapping` key is reported as an invalid argument.** A mapping such as `{1: "amount"}` used to end `pydeprecate check` and `all` with an internal error. ([#310](https://github.com/Borda/pyDeprecate/pull/310))
  - **A `remove_in` that is not a string no longer stops `pydeprecate status` or `expiry`.** A value such as `remove_in=3` raised an internal `TypeError`, which also left the `--report-json` table empty. ([#296](https://github.com/Borda/pyDeprecate/pull/296), [#297](https://github.com/Borda/pyDeprecate/pull/297), [#310](https://github.com/Borda/pyDeprecate/pull/310))
    - The table now shows the value as written, and `expiry` reports a gap.
    - Once the current version reaches `deprecated_in`, its status reads `⚪ Invalid Removal Target`, also for `0` and `False`, which used to read as `ℹ️ No Removal Target`.
    - A `--static` gap names such a value as not a string, not as not a literal.
  - **A name that UTF-8 cannot encode no longer stops the JSON and SARIF reports or the status table.** ([#306](https://github.com/Borda/pyDeprecate/pull/306))
- **A wrong scan argument no longer reads as a clean audit.**
  - **Audits refuse a function passed as the module.** `find_deprecation_wrappers`, `generate_deprecation_table` and the `validate_deprecation_*` scans raise `TypeError`. Before, an ordinary function gave an empty result that read as clean, a deprecated one gave a misnamed row, and the table could import a script that shared the function's name. ([#307](https://github.com/Borda/pyDeprecate/pull/307), [#310](https://github.com/Borda/pyDeprecate/pull/310))
  - **A single string is one `exclude` pattern** in `find_deprecation_wrappers`, `find_deprecation_wrappers_static`, `generate_deprecation_table` and the `validate_*` functions. Before, it was read letter by letter, so `"*.tests"` left out the whole package and the audit looked clean. ([#307](https://github.com/Borda/pyDeprecate/pull/307))
- **Fewer baseline entries are called stale by mistake.**
  - **A possibly inherited ID is no longer reported stale when a static gap could hide it.** The CLI indexes gaps once per baseline comparison. A new report still omits skipped accepted IDs, so keep those when refreshing a baseline. ([#307](https://github.com/Borda/pyDeprecate/pull/307))
  - **Baseline entries your settings rule out are no longer called stale**, such as a `min-grace` ID with `min-grace = false` or a `message-required` ID with that rule off. ([#310](https://github.com/Borda/pyDeprecate/pull/310))
- **Audits no longer pass silently over code they missed.** Both modes report public re-exports of private wrappers and original methods still available through a proxy, including warn-only fallbacks. ([#296](https://github.com/Borda/pyDeprecate/pull/296), [#297](https://github.com/Borda/pyDeprecate/pull/297))
- **Static audits read more settings, and report what they cannot settle.**
  - **Static audits follow the object wrapped after a star import.** For imports within the scanned package, the scanner uses the name bound at the call, including private names listed in a literal `__all__`. It reports a gap when the object cannot be resolved or an inner deprecation cannot be read. ([#297](https://github.com/Borda/pyDeprecate/pull/297))
  - **Static audits read string constants defined in the same module** as keys in `**` dictionaries, `args_mapping` and `attrs_mapping`. Imported and re-exported settings stay unresolved. ([#302](https://github.com/Borda/pyDeprecate/pull/302))
  - **Static audits report a gap when a star import may override a setting or `target`** needed by a check. This prevents a stale local deadline from hiding an expired wrapper. ([#302](https://github.com/Borda/pyDeprecate/pull/302))
- **`cli()` called inside your own process gives stdout and stderr back** with their own encoding and error handling. ([#306](https://github.com/Borda/pyDeprecate/pull/306))
- **An invalid version is reported as written.** `--version=not-a-version` no longer shows `not-a0-version` in the error. ([#307](https://github.com/Borda/pyDeprecate/pull/307))

## [0.16.0] — 2026-11-23 — Import-free static audit, SARIF reports, & multi-path CI gates

### Added

**Proxies**

- **`deprecated_instance` accepts keyword-only `target`, `args_mapping` and `attrs_mapping`.** The old name can now serve a replacement object, rename keyword arguments when the object is called, and deprecate selected attributes, as `deprecated_class` does. `TargetMode.AUTO`, `True`, `False` and a module as `target` raise `TypeError`. ([#263](https://github.com/Borda/pyDeprecate/pull/263))
- **`DeprecationConfig.call_options_inert` tells an inert `args_mapping` from other misconfiguration.** The field is `True` when a proxy sets `args_mapping` or `args_extra` although the object it serves is not callable, so the call-time options can never apply; it is always set together with `misconfigured`. `TargetMode.NOTIFY` and `TargetMode.ATTRS_REMAP` ignore both options whatever the object is, so those misconfigurations are reported on their own and leave the field `False`. It defaults to `False` and is the last field of the config, so the positional order of earlier fields is unchanged. ([#263](https://github.com/Borda/pyDeprecate/pull/263))

**CLI & CI**

- **`--static` mode for `pydeprecate expiry` and `pydeprecate policy`, and the `pydeprecate-expiry-static` / `pydeprecate-policy-static` pre-commit hooks.** `--static` reads the package source with `ast` and imports nothing from it, so a package can be audited without its runtime dependencies installed. Recognized wrappers with resolvable settings are checked; recognized unresolved forms produce a `pydeprecate gap: not statically resolvable` line without changing the exit code unless `--strict` is set. Some forms are invisible without a gap, including wrappers created in loops or through `getattr`, `importlib` or `exec`; bare target names imported from outside the package can also be misclassified. See the CLI guide for the full limitations. The two `-static` hooks run the same checks from the shipped `.pre-commit-hooks.yaml`, and the `--report-json` record carries a new `mode` field, `"static"` or `"import"`. `check`, `chains`, `all` and `status` have no static mode and exit `2` with `--static`. ([#264](https://github.com/Borda/pyDeprecate/pull/264), [#267](https://github.com/Borda/pyDeprecate/pull/267))
- **`--strict` fails a run that recorded a gap.** `--strict`, or `strict = true` in `[tool.pydeprecate]`, makes any `pydeprecate gap:` line exit `1` on every subcommand but `status`. A typed `--strict` with `--exit-zero` exits `2`; a typed `--exit-zero` overrides a `strict = true` that only `pyproject.toml` sets. In a multi-path run each path uses its own `strict` setting, so a gap on a path that is not strict does not fail the run. `policy` also reports a `min-grace` window it could not check, because of an invalid version field or a forward epoch change, as a gap. ([#265](https://github.com/Borda/pyDeprecate/pull/265))
- **`--ignore` and `--baseline` accept known findings.** `--ignore` takes `module:symbol` or `rule:module:symbol` globs and `--baseline` a `--report-json` file with a `findings` list; matched findings are not printed, counted or gated on, and only ids a baseline itself suppressed carry over when it is regenerated. ([#265](https://github.com/Borda/pyDeprecate/pull/265))
- **`--report-json` records every finding, plus `gate` and `mode`.** Each finding has an `id`, `rule`, `level`, `message` and `location`. The report layout stays `schema` 1: the new keys are additive, so a v0.15 reader still reads the file. ([#264](https://github.com/Borda/pyDeprecate/pull/264), [#265](https://github.com/Borda/pyDeprecate/pull/265), [#266](https://github.com/Borda/pyDeprecate/pull/266))
- **Every CLI subcommand audits several paths in one run.** `pydeprecate check src/ lib/` takes any number of paths, and importing scans of several paths run in isolated worker processes; the GitHub Action `path` input takes one path per line. ([#266](https://github.com/Borda/pyDeprecate/pull/266))
- **`pydeprecate all --gate=policy` fails on policy violations.** `--gate` (or `gate = ["policy"]` in `[tool.pydeprecate]`) takes a comma-separated list over `check`, `expiry`, `policy` and `chains`; only `policy` changes the exit code, and it counts the violations of the same scan. An unknown check exits `2`. Without it `all` keeps reporting policy violations without failing on them. ([#266](https://github.com/Borda/pyDeprecate/pull/266))
- **`--report-sarif FILE` writes SARIF 2.1.0 for code scanning.** One result per active finding, keyed by finding id; suppressed findings are omitted and gaps become tool notifications. Available on every subcommand except `status`. ([#266](https://github.com/Borda/pyDeprecate/pull/266), [#267](https://github.com/Borda/pyDeprecate/pull/267))
- **The GitHub Action gains `fail-on-gap` and `sarif` inputs, step outputs and finding annotations.** `fail-on-gap` maps to `--strict` and `sarif` to `--report-sarif`; the step outputs are `exit-code`, `findings`, `errors`, `warnings`, `gaps`, `suppressed`, `report-json` and `sarif-file`. Each finding becomes an annotation, on its wrapper's line when the report records a location, at most 10 per level per step, with the rest counted in one notice. ([#265](https://github.com/Borda/pyDeprecate/pull/265), [#266](https://github.com/Borda/pyDeprecate/pull/266))
- **`docs/schemas/report-1.schema.json` describes the `--report-json` layout.** It is a JSON Schema (draft 2020-12) for `schema` 1; readers must ignore keys they do not know, because adding a key never bumps `schema`. ([#265](https://github.com/Borda/pyDeprecate/pull/265))

**Audit API**

- **`find_deprecation_wrappers_static()` audits a package from source without importing it.** It reads the source with `ast`, as `--static` does, and returns a frozen `StaticScanResult` with `wrappers`, `gaps` and the version resolved without imports. `validate_deprecation_expiry`, `validate_deprecation_policy` and `generate_deprecation_table` accept the result in place of a module, so a script or docs build can audit a package whose dependencies are missing. Rows are read from source and carry stand-in targets, so read `.gaps` before treating a result as clean. ([#268](https://github.com/Borda/pyDeprecate/pull/268))
- **`DeprecationWrapperInfo` carries `source_file` and `source_line`.** Both default to `None` and are left out of `repr` and equality; audit uses them to place a finding on its wrapper's line. ([#265](https://github.com/Borda/pyDeprecate/pull/265))

### Changed

**Proxies**

- **`args_mapping` / `args_extra` on a non-callable object emit `UserWarning` and mark the config misconfigured.** The warning announces a `TypeError` in v1.0. The mapping is inert at runtime and audit reports the proxy with `misconfigured_target=True`. ([#263](https://github.com/Borda/pyDeprecate/pull/263))
- **Misconfiguration warnings name the factory.** The message says whether `deprecated_instance` or `deprecated_class` was called. ([#263](https://github.com/Borda/pyDeprecate/pull/263))
- **`copy.copy` of a proxy shallow-copies a replacement object.** A replacement `target` that is not a class or a `TargetMode`, callable objects included, is shallow-copied, so top-level writes through the copy do not reach the original replacement. A function, an object whose own `__copy__` returns itself, and an object that cannot be copied stay shared, and nested mutable values stay shared. ([#263](https://github.com/Borda/pyDeprecate/pull/263))
- **Audit treats a deprecated data proxy target as a `TARGET` chain and reports data targets by type; callable `ARGS_REMAP` targets are `STACKED` chains.** ([#263](https://github.com/Borda/pyDeprecate/pull/263))
- **A callable-target proxy with `args_mapping` draws on one call-level warning budget.** `deprecated_class` and `deprecated_instance` with a callable `target` and `args_mapping` now count one call-level warning per call, within the usual `num_warns` limit, instead of one per renamed keyword, and its message names the replacement rather than each renamed keyword; dataclass auto-expanded aliases keep a separate budget for each deprecated keyword. ([#273](https://github.com/Borda/pyDeprecate/pull/273))
- **`read_only=True` proxies also block `sort`, `reverse`, `popitem`, `difference_update`, `intersection_update` and `symmetric_difference_update`.** They raise `AttributeError` instead of changing the wrapped list, dict or set, which brings the guarded method names from 10 to 16; a custom method with one of these names is blocked too. ([#273](https://github.com/Borda/pyDeprecate/pull/273))

**CLI**

- **Version detection stops at the nearest project.** For a path scan, the nearest `pyproject.toml` with a `[project]` table owns version detection even when its version cannot be resolved; an ancestor project's version is not used, and a `pyproject.toml` with no `[project]` table, or an empty one, is skipped. A `dynamic` version is read from the checkout's own package by its import name ahead of stale installed distribution metadata. If the remaining metadata and package-version sources also fail, expiry reports a `version not resolved` gap. ([#264](https://github.com/Borda/pyDeprecate/pull/264), [#267](https://github.com/Borda/pyDeprecate/pull/267))
- **An operand after `--` is always a path, never the legacy positional version.** `pydeprecate expiry -- src/pkg 2.0` now treats `2.0` as a second path instead of reading it as `--version 2.0`, and exits `2` when no such path exists; pass `--version 2.0`. ([#266](https://github.com/Borda/pyDeprecate/pull/266))

**Modules**

- **`deprecated_module` with a `message_template` no longer warns about a missing `deprecated_in`.** The template writes the whole message, as it does for `@deprecated`; `stream=None` still warns. ([#273](https://github.com/Borda/pyDeprecate/pull/273))

**Audit**

- **A wrapper bound under several public names is reported under the binding named like itself.** An alias (`old = new`-style) no longer decides the row or the finding id by sorting first; a wrapper with no such binding keeps the first name scanned. `--ignore` globs, baselines and snapshots that named an alias which used to sort first change. ([#265](https://github.com/Borda/pyDeprecate/pull/265))

### Deprecated

- **A second positional argument on `expiry`, `all` and `status` is a path first; read as a version it is deprecated.** With two positionals, the second is read as the version only when it names no path or findable module and parses as a version; that spelling prints a stderr notice and is removed in `1.0`. Pass `--version` instead; passing both exits `2`. ([#266](https://github.com/Borda/pyDeprecate/pull/266))

### Fixed

- **A keyword named like a positional-only parameter stays a keyword when a call is rewritten.** For a callable declaring `**kwargs`, such as `def f(x=1, /, flag=None, **kwargs)`, a renamed or forwarded call like `f(old_flag=1, x=99)` now passes `x=99` into `kwargs` and keeps the default `x`, as the undecorated call does, instead of moving it into the positional slot. Applies to `@deprecated` and to `deprecated_class` / `deprecated_instance` proxies with `args_mapping`. ([#263](https://github.com/Borda/pyDeprecate/pull/263))
- **Matrix audit tables have one column per release.** `generate_deprecation_table(..., style="matrix")` and the CLI matrix output merge the spellings `1.0`, `v1.0` and `1.0.0` of one release into a single column, headed by the shortest spelling. Without `packaging` only spellings that differ by the `v` prefix merge. ([#262](https://github.com/Borda/pyDeprecate/pull/262))
- **`validate_deprecation_expiry(<module path>)` without a version surfaces the package's real import error.** The module path is now imported before the version lookup, so a package whose own import fails raises its actual exception instead of "Could not determine version". A degenerate module path such as an empty name raises importlib's own error. ([#262](https://github.com/Borda/pyDeprecate/pull/262))
- **Unparsed matrix columns are ordered by their displayed header text.** Version strings that are not PEP 440 releases come after the parsed releases, now sorted by the `v`-prefixed header as rendered instead of the raw string, so columns such as `next` and `vlegacy` swap order (`vlegacy | vnext`). A committed matrix table that contains such columns re-renders with the new order. ([#262](https://github.com/Borda/pyDeprecate/pull/262))
- **Audit names `ATTRS_REMAP` and `ARGS_REMAP` misconfigurations correctly.** The `misconfigured-target` finding text and `details` now say which contradiction the wrapper has, such as an `ATTRS_REMAP` without `attrs_mapping` or one with an ignored `args_mapping`; rule, level and exit code are unchanged. ([#273](https://github.com/Borda/pyDeprecate/pull/273))
- **Audit no longer flags a self-targeting `deprecated_class` rename alias as `self_reference` or `no_effect`.** A class proxy published only under a different name than the class it wraps does have an effect, so the finding is cleared; an alias of an in-place proxy keeps it. ([#273](https://github.com/Borda/pyDeprecate/pull/273))
- **The audit's own inspection no longer evaluates `skip_if`.** Report formatting and nested proxy construction no longer call a configured `skip_if`, and scans and validation keep clear of it. An import-mode scan still runs the package's own module code, so a module that consults a proxy while it imports, a module `__dir__` that tests one, a proxy used as a `functools.partial` replacement target and a nested callable proxy with `args_mapping` can still evaluate it. Outside an audit, `skip_if` is honoured across a proxy chain for `__class__`, `__mro_entries__`, `isinstance`, `issubclass` and operands. ([#267](https://github.com/Borda/pyDeprecate/pull/267))
- **A callable instance without `__name__` is rejected with the plain-object `TypeError`.** `@deprecated` and `deprecated_callable` raise `` cannot deprecate a plain object with `@deprecated` — use `deprecated_instance(obj, ...)`  `` at decoration; `deprecated_callable` raised `AttributeError` on v0.15.0. ([#267](https://github.com/Borda/pyDeprecate/pull/267))

### Removed

- **The empty `cli` extra is removed.** The `pydeprecate` command has needed no dependency since v0.15, so `pip install 'pyDeprecate[audit]'` now covers every command. `pip install 'pyDeprecate[cli]'` still installs the package, with pip's warning that the extra does not exist; the hooks manifest and the GitHub Action install `pyDeprecate[audit]`. ([#269](https://github.com/Borda/pyDeprecate/pull/269))

## [0.15.0] — 2026-11-09 — Scoped fatal deprecations, a dependency-free CLI, & CI integrations

### Added

**Fatal deprecations**

- **Scoped fatal deprecations — `as_exceptions()` context manager.** `with deprecate.as_exceptions():` makes deprecations fatal for one block and restores the previous setting on exit, including when the block raises, so nested scopes compose; `as_exceptions(False)` exempts a block from a strict run, while a wrapper's own `as_exception=True` stays fatal. The scope is held in a `ContextVar`, so it is local to the current thread and asyncio task, and the global `deprecate.AS_EXCEPTIONS` is not modified. Also usable as a decorator on synchronous functions; `async def`, generator and async-generator functions are rejected with `TypeError` at decoration, and a non-`bool` flag (including a bare `@as_exceptions`) raises `TypeError` at the call. ([#240](https://github.com/Borda/pyDeprecate/pull/240), [#253](https://github.com/Borda/pyDeprecate/pull/253))

**CLI & CI**

- **pre-commit hooks.** The repository now ships `.pre-commit-hooks.yaml`, so other projects can run the CLI as a hook (`repo: https://github.com/Borda/pyDeprecate`) without wrapping it in a `repo: local` entry. There is one hook id per subcommand — `pydeprecate-check`, `pydeprecate-policy`, `pydeprecate-expiry`, `pydeprecate-chains`, `pydeprecate-all`, plus `pydeprecate` as an alias of `pydeprecate-check` — so `args` only carries flags, plus the package path when it is not under `src/`. The scan imports the audited package, so packages with runtime dependencies should keep a local hook; the audit guide covers both recipes. ([#243](https://github.com/Borda/pyDeprecate/pull/243))
- **Composite GitHub Action.** Run the audit CLI as a single workflow step in the job's own Python, with inputs for the subcommand, package path, extra flags, advisory mode (`exit-zero`), installation, and an optional deprecation status table in the job summary. By default, the action installs `pyDeprecate[cli,audit]` from the action ref; `install: false` keeps the version already installed by the job. Set up Python and install the audited package's dependencies before running the action. ([#245](https://github.com/Borda/pyDeprecate/pull/245))
- **Scan output files.**
  - **`--report-json FILE` on every CLI subcommand.** Writes the run's machine-readable record — the deprecation table of the scan that ran, plus every audit gap with its kind, detail and a remedy hint — on exit `0` or `1`; a usage error writes none, and a failed write never changes the exit code. The GitHub Action builds its gap annotations and job summary from it, so a single-gate summary now covers exactly the gate's scan. ([#245](https://github.com/Borda/pyDeprecate/pull/245))
  - **`pydeprecate all --output FILE`.** `all` can now also save the deprecation table it appends, as `status --output` does; a failure to write the file is reported but never changes the exit code. ([#245](https://github.com/Borda/pyDeprecate/pull/245))
- **`include_members` on every audit validator and CLI gate.** `validate_deprecation_chains` and `validate_mapping_compatibility` accept `include_members: bool = True`, the switch `find_deprecation_wrappers` already had, and `check`, `expiry`, `policy`, `chains` and `all` accept `--no-include-members` (previously `status` only) to skip class members. ([#249](https://github.com/Borda/pyDeprecate/pull/249), [#252](https://github.com/Borda/pyDeprecate/pull/252))

### Changed

**Call forwarding & decoration**

- **`functools.partial`, `partialmethod` and `singledispatchmethod` sources are rejected at decoration.** `@deprecated` and `deprecated_callable()` raise `TypeError` for these objects, including a named partial (one given a `__name__` through `functools.update_wrapper`) that earlier releases accepted and forwarded with a wrong result. Wrap the object in a plain `def` that calls it and decorate that `def`. ([#250](https://github.com/Borda/pyDeprecate/pull/250))
- **An empty-string `args_mapping` value keeps the old argument name under `@deprecated`.** `args_mapping={"old_arg": ""}` now passes `old_arg` through under its original name (the notice still fires), matching `deprecated_class`; only `None` drops an argument. On v0.14 `@deprecated` dropped an argument mapped to `""` like one mapped to `None` — map it to `None` if you relied on that. ([#251](https://github.com/Borda/pyDeprecate/pull/251))
- **Forwarding to a `classmethod` accepts any receiver name.** The source no longer needs a first parameter named `cls`: `klass`, `mcs` or a target receiver such as `kls` forward the same way, and a source with no leading positional parameter, or a later parameter named like the target's receiver, is rejected with `TypeError` at decoration. A static or plain source that is given a non-class first argument now raises `TypeError` before the warning is emitted or the `num_warns` budget is spent. ([#257](https://github.com/Borda/pyDeprecate/pull/257))
- **Generator and async-generator wrappers preserve their callable kind and defer deprecation handling until iteration.** `inspect.isgeneratorfunction(wrapper)` and `inspect.isasyncgenfunction(wrapper)` now match the source, so frameworks such as pytest recognise deprecated yield fixtures. Unlike the eager call-time warnings introduced in v0.9.0, the warning, `num_warns` budget, `skip_if` evaluation, argument binding and an `as_exception` / `as_exceptions()` error now resolve on the first `next()` / `__anext__()` step; a generator that is never iterated never warns or spends the budget. Move `pytest.warns()` and `pytest.raises()` assertions around the first iteration, and keep `as_exceptions()` active at that step rather than only around generator creation. ([#256](https://github.com/Borda/pyDeprecate/pull/256))
- **Warnings that reported a `deprecate` frame now point at the caller.** Call-time warnings already named the user's call site; the remaining ones, notably the inner warning of a stacked deprecation chain, now carry the caller's line and module too. A warning filter keyed on `module="deprecate"` that matched those warnings no longer does, so they surface — and raise under `-W error` — so key filters on the calling code's module instead. ([#250](https://github.com/Borda/pyDeprecate/pull/250))
- **A custom `stream` is called exactly once.** pyDeprecate reads its signature before the call and never retries after a `TypeError`. A stream that declares `**kwargs` receives `stacklevel=` and must accept or drop it: forward it to `warnings.warn` or `logging.warning`, not to `print(msg, **kwargs)`, which raises `TypeError`; declare `def sink(msg)` to receive the message alone. A bare `(*args, **kwargs)` `functools.wraps` pass-through is classified by the callable it wraps, and a stream whose only parameter is named `stacklevel` receives the message alone. ([#250](https://github.com/Borda/pyDeprecate/pull/250))
- **Multi-argument rename warnings name only the arguments still within their budget.** With `num_warns=1`, a call using `old_a` and then a call using `old_a` and `old_b` no longer re-lists `old_a` in the second message. ([#251](https://github.com/Borda/pyDeprecate/pull/251))
- **A class decorated with `@deprecated` gets its dispatch notice once under concurrent decoration.** The one-time notice is claimed under a lock, and the set of remembered classes is capped at 4096 keys, evicting the oldest, so an evicted class may warn again. ([#251](https://github.com/Borda/pyDeprecate/pull/251))

**Proxies**

- **Function proxies bind like methods, and only plain functions do.** A `deprecated_instance` over a plain function or a `@deprecated` wrapper stored as a class attribute passes the instance as `self`, so `Model().scale(2)` reaches the function with the instance; use `staticmethod(deprecated_instance(...))` for static-style access. Any other callable — `functools.partial`, a bound method, a builtin or a Cython binding callable — is served unbound and silent on every Python version, so a deprecated `partial` class attribute no longer warns through Python's own binding. ([#250](https://github.com/Borda/pyDeprecate/pull/250))
- **Proxies carry only the protocols of the wrapped object or its replacement.** A `deprecated_instance` or `deprecated_class` proxy now allocates a cached subclass with only the optional dunders the served object supports, so a deprecated `dict` is no longer `callable()`, an `Iterator`, `os.PathLike`, `Awaitable` or `AsyncIterable`, and a protocol the object disables (`__iter__ = None`, `__contains__ = None`) stays disabled instead of falling back. The set is fixed when the proxy is created. Visible differences: a missing-protocol error names `_DeprecatedProxy`; `in` and `reversed()` that fall back through `__iter__` now warn; `type(proxy) is _DeprecatedProxy` is `False`, so use `isinstance(proxy, DeprecationProxy)`; and the generated proxy subclasses cannot be pickled by reference. ([#257](https://github.com/Borda/pyDeprecate/pull/257))
- **When a proxy warns or refuses.**
  - **Fatal mode refuses reads before they run.** Under `as_exception=True` or strict mode, a subscript, iteration, `round()`, a unary operator or a mapped attribute read raises `DeprecatedError` before touching the wrapped object, so a missing key adds no `defaultdict` entry and a mapped getter or user `__iter__` never runs. ([#250](https://github.com/Borda/pyDeprecate/pull/250))
  - **`next()` warns before advancing.** The warning is delivered before the wrapped iterator moves, so a `FutureWarning` raised as an error, or a failing `stream`, no longer consumes an item. The call that raises `StopIteration` now counts as a use and spends the `num_warns` budget when it is the first. In-place operators and `defaultdict` subscripts still warn after they run, so their effect stays if delivery fails. ([#250](https://github.com/Borda/pyDeprecate/pull/250))
  - **Async operations warn when the awaitable is obtained.** `__await__` and `__anext__` deliver the warning when they hand out the underlying awaitable, so a later failure or exhaustion inside `await` or `async for` still consumes the warning budget. When the warning itself fails (an error filter, a raising `stream`), the coroutine the proxy created is closed instead of being left un-awaited, and an async generator stays usable. ([#250](https://github.com/Borda/pyDeprecate/pull/250))
  - **Context entry unwinds when warning delivery fails.** If the warning raises on `with proxy:` or `async with proxy:`, the acquired sync or async context is exited, with the delivery error preserved even when the exit returns a suppression value. ([#250](https://github.com/Borda/pyDeprecate/pull/250))
- **Item writes and in-place writes honour `skip_if`.** With `skip_if` active, `proxy[key] = value`, `del proxy[key]` and in-place operators write to the wrapped object and the read-only guard does not apply; item writes never warn. ([#250](https://github.com/Borda/pyDeprecate/pull/250))
- **`%(source_path)s` in proxy message templates is module-qualified.** For `deprecated_class` and `deprecated_instance` a custom `message_template` now receives `<module>.<name>` when the proxy wraps a class or a plain function, and `<source_path>.<attr>` for attribute warnings; the default messages are unchanged. ([#251](https://github.com/Borda/pyDeprecate/pull/251))

**CLI**

- **Argument parsing.**
  - **CLI built on `argparse`, without `fire` or `rich`.** The `pydeprecate` command uses only the standard library, so `pip install pyDeprecate` is enough to run it; the `cli` extra is kept, empty, so `pip install 'pyDeprecate[cli]'` keeps working. Option values are always strings, boolean flags are negated with `--no-flag` (the older `--noflag` spelling still works, unlisted in `--help`), options may be spelled with dashes or underscores but never abbreviated, arguments after `--` are always operands, and `pydeprecate <subcommand> --help` lists each subcommand's options. Spellings only Fire accepted now exit `2` with argparse's message: a quoted literal such as `--version '"0.10"'`, a list literal in `--exclude` (pass comma-separated patterns), a table in `--min-grace` (write it in `pyproject.toml`), `--path=pkg`, short flags such as `-r`, an empty `--report-json=`, and the version given both as the second argument and as `--version`. ([#252](https://github.com/Borda/pyDeprecate/pull/252))
  - **Stricter validation.** A boolean flag now accepts only `true`, `false`, `1` or `0` (case-insensitive) in both `--flag value` and `--flag=value` forms, and any other value exits `2`; a second positional path for `check`, `policy` or `chains`, and private `--_*` options such as `--_advisory`, exit `2` as well. Scanning a directory that holds several top-level packages (for example a repository root with `mypkg/` and `tests/`) now fails with a non-zero exit and a "contains multiple packages" error instead of passing silently on an empty scan; src-layout and single-package roots resolve as before. ([#243](https://github.com/Borda/pyDeprecate/pull/243))
- **CLI exit codes.** `check` and `all` now exit `1` on misconfigured targets (`target=False`, `TargetMode.NOTIFY` with an `args_mapping`, `attrs_mapping` or `args_extra` it ignores, `TargetMode.ARGS_REMAP` without an `args_mapping`) and on inner-order `@property @deprecated` wrappers, which they used to pass. Exit `3` is new: `pydeprecate: scan error: …` when the scanned package itself cannot be imported or its module-level code calls `sys.exit()`, and `pydeprecate: internal error: …` for a bug in the CLI; both used to exit `1`, like findings. `--exit-zero` masks neither `2` nor `3`, and neither writes a `--report-json` file. A name that is neither an existing path nor an importable module, a single `.py` file and a directory holding several packages exit `2`. `status` exits `2` for an invalid `--version` (was a raw error, exit `1`) and an unknown `--style` (was a silent fallback, exit `0`). The GitHub Action annotates exit `3` as a scan or internal error. ([#252](https://github.com/Borda/pyDeprecate/pull/252))
- **Audit gaps on stderr.** When part of the audit did not run, the CLI now prints an unwrapped stderr line starting with `pydeprecate gap: <kind>:` — one `pydeprecate gap: module not audited: <module>: <error>` line per submodule that failed to import (printed whatever warnings filters the audited package installs, unlike the `audit: skipped` warning), plus `version not resolved`, `version not PEP 440`, `packaging missing` and `nested files not audited`. These lines replace the earlier free-form `Skipping …` / `Could not scan …` / version and `packaging` advisories; tooling reads the same gaps from `--report-json`. ([#245](https://github.com/Borda/pyDeprecate/pull/245))

**Modules, imports & packaging**

- **`import deprecate` no longer loads the audit tooling.** The audit names, including the legacy aliases, resolve lazily on first access, which roughly halves import time, and calls whose warning budget is spent take a cheaper path. `deprecate.proxy` is now a package; its public import paths and pickle identity are unchanged, but `inspect.getsource` on the proxy classes no longer finds their source. ([#251](https://github.com/Borda/pyDeprecate/pull/251))
- **Star-import surface follows `__all__`.** `deprecate.utils`, `deprecate.routine`, `deprecate.messaging`, `deprecate.module`, `deprecate.deprecation`, the `deprecate.proxy` package with its submodules and the `deprecate.docstring` modules now define `__all__`, so `from deprecate.<module> import *` pulls in only the listed public names. Import the public API from the top-level `deprecate` package. ([#253](https://github.com/Borda/pyDeprecate/pull/253))
- **`deprecated_module(stream=None)` now warns at the call.** The `stream` default is a separate sentinel, so omitting it keeps delivering through `warnings.warn` silently, while an explicit `stream=None` still delivers through `warnings.warn` but raises a `FutureWarning` at the `deprecated_module(...)` call: from v1.0 it silences the module warning like every other entry point, and the `num_warns` default changes from `-1` to `1`. The v0.14.0 docstring ("Pass `None` (default)") described the old default. ([#253](https://github.com/Borda/pyDeprecate/pull/253))
- **`DeprecationWrapperInfo.empty_mapping` and `identity_mapping` warn with `FutureWarning`.** The deprecated aliases are wrapped with pyDeprecate's own `@deprecated`, so reading them emits a `FutureWarning` on every access instead of a `DeprecationWarning`; update any filter keyed on the old category. Removal stays at v1.0. ([#253](https://github.com/Borda/pyDeprecate/pull/253))
- **Package metadata in `pyproject.toml`.** Static metadata moved from `setup.py` into `[project]`; setuptools stays the build backend and `setup.py` only renders the PyPI long description. The wheel metadata drops the author email, states the license as `License-Expression: Apache-2.0` with its `License-File`, and lists the homepage as `Project-URL: Homepage` instead of `Home-page`. ([#252](https://github.com/Borda/pyDeprecate/pull/252))

### Deprecated

- **`DeprecationConfig` call-time cache fields.** `target_positional_only`, `target_positional_only_order`, `source_positional_only`, `source_positional_only_order`, `source_var_positional_prefix`, `target_all_param_names`, `target_accepts_var_positional` and `target_accepts_var_keyword` are internal and leave `DeprecationConfig` in v1.0; read the public fields through `get_deprecation_config(obj)`. Announced in the docs only; reading them emits no warning. ([#253](https://github.com/Borda/pyDeprecate/pull/253))
- **Internal helpers with public-looking names.** `deprecate.utils.get_func_arguments_types_defaults` and the names in `deprecate.docstring.inject` are internal (left out of each module's `__all__`) and gain a leading underscore in v1.0; reading them emits no warning. Use `inspect.signature` and `update_docstring=True` instead. ([#253](https://github.com/Borda/pyDeprecate/pull/253))

### Fixed

**Call forwarding & signatures**

- **Callable forwarding and proxy edge cases.** Calls that need no forwarding reach the source with the caller's own positional and keyword arguments, and warning state is cleaned up if a custom stream raises. A warning that fails to deliver no longer spends the proxy's warn budget, reads and other warning data-use proxy operations evaluate `skip_if` once (calls and writes may still consult it more than once), and a deprecated `functools.partial` class attribute is no longer bound or warned about by Python. Audit tables and `--report-json` name `functools.partial` and callable-instance targets the way the runtime warning does instead of printing an address-bearing repr. ([#250](https://github.com/Borda/pyDeprecate/pull/250))
- **`*args` sources.**
  - **Explicit new argument name wins.** When a source declares `*args` and a call passes both the deprecated and the new name, the new-name value is forwarded whatever the keyword order, as the collision warning says. ([#251](https://github.com/Borda/pyDeprecate/pull/251))
  - **`args_extra` is injected.** `TargetMode.ARGS_REMAP` with `args_extra` on a source declaring `*args` now injects `args_extra` for a caller who already uses the new argument names. ([#251](https://github.com/Borda/pyDeprecate/pull/251))
- **Forwarding keeps the target's own signature error, and docless classes stay docless.** When forwarded keywords need validating, the original introspection error is raised instead of a misleading keyword error, and a deprecated class without a docstring no longer exposes internal proxy text as its `__doc__`. ([#251](https://github.com/Borda/pyDeprecate/pull/251))
- **Decorated callables can be garbage-collected.** A signature cache kept every decorated callable alive; it is gone, and a source default whose `__ne__` misbehaves (for example an array) no longer crashes a forwarded call. ([#251](https://github.com/Borda/pyDeprecate/pull/251))

**Proxies & concurrency**

- **Instances of a class deprecated in place pickle and load as the original class.** `deprecated_class` registers a `copyreg` reducer so `pickle`, `copy` and `deepcopy` of an instance no longer fail on the proxy bound to the class name; loading rebuilds the original class without a warning. A class that defines or inherits its own `__reduce_ex__`, a redirect and a stacked deprecation keep their own reduction, and the class object itself still cannot be pickled. ([#257](https://github.com/Borda/pyDeprecate/pull/257))
- **One misconfiguration notice under threads.** The one-time `UserWarning` for a misconfigured wrapper is claimed under the wrapper's lock, so concurrent first calls emit it exactly once. ([#251](https://github.com/Borda/pyDeprecate/pull/251))
- **Module redirect guard no longer reports false cycles.** Concurrent asyncio tasks keep separate guards, a thread started in a copy of a resolving context no longer mistakes its own lookup of the same name for a cycle, and the guard expires when the original lookup finishes, so later work in a copied context resolves the name normally. A real cycle on the same thread still raises `AttributeError`. ([#251](https://github.com/Borda/pyDeprecate/pull/251))

**CLI & audit**

- **Version resolution.**
  - **One resolver for every gate.** `expiry`, `all`, `status` and the JSON table resolve the version the same way (local `pyproject.toml`, installed metadata, distribution mapping, then `__version__`), so `all` and `status` no longer report `version not resolved` for a package that only declares `__version__`, and `validate_deprecation_expiry` / `generate_deprecation_table` resolve packages whose distribution name differs from the import name. ([#246](https://github.com/Borda/pyDeprecate/pull/246))
  - **Standalone `pydeprecate expiry`.** It retains the top-level package's `__version__` fallback when project and installed metadata cannot resolve a version, so overdue wrappers in uninstalled checkouts still exit `1`. A genuinely unresolved version now prints one `version not resolved` gap instead of two, and an auto-detected version that is not PEP 440 skips the check with a gap (exit `0`) instead of crashing with `ValueError`, as `pydeprecate all` already did. ([#245](https://github.com/Borda/pyDeprecate/pull/245), [#246](https://github.com/Borda/pyDeprecate/pull/246))
- **Every subcommand scans a plain directory of modules.** `expiry` and `chains` raised `ValueError` on a directory of top-level modules that `check` already scanned; the scanned package no longer sees the CLI's own `sys.argv`, the scan header names the file it imported from, and an import resolved outside the scanned directory is reported as an `other copy audited` gap. ([#248](https://github.com/Borda/pyDeprecate/pull/248))
- **Boolean flags before the path.** A boolean flag placed before the path (`pydeprecate check --exit-zero src/mypackage`) no longer swallows the path, and `policy --message-required` / `--no-message-required` now work before the path too instead of exiting `2`. ([#243](https://github.com/Borda/pyDeprecate/pull/243), [#252](https://github.com/Borda/pyDeprecate/pull/252))
- **`--version 0.10` keeps its trailing zero.** The CLI read it as the number `0.1`, so `expiry`, `all` and `status` compared against the wrong release and could pass overdue wrappers. ([#252](https://github.com/Borda/pyDeprecate/pull/252))
- **A submodule that calls `sys.exit()` no longer ends a recursive audit scan.** `find_deprecation_wrappers` skips it with the `audit: skipped <module>` warning, as for any other import failure, and the CLI reports a `module not audited` gap; an unguarded `__main__.py` used to end the scan with the module's own exit code. ([#252](https://github.com/Borda/pyDeprecate/pull/252))

______________________________________________________________________

## [0.14.0] — 2026-10-06 — Fatal deprecations, PEP 702 static-checker support, & module warning budgets

### Added

- **Opt-in audit discovery for PEP 702-only deprecations.** `find_deprecation_wrappers(..., include_pep702=True)` lists symbols marked only with `warnings.deprecated` or `typing_extensions.deprecated`. Each row keeps a shape `api_type` (`callable`, `class`, `class method`, `staticmethod`, ...) like any other row, and carries the decorator's message in the new `DeprecationWrapperInfo.pep702_message` field, which is `None` on every pyDeprecate row. Only symbols the scanned package defines are listed: no inherited class members, no `__new__`/`__init_subclass__` hooks the decorator installs, no instances of a deprecated class, a class bound under a second name lists its PEP 702 member rows once, under the binding named like the class (its pyDeprecate member rows still appear under each name), and no imports from other top-level packages. The default scan and existing audit gates remain unchanged. ([#237](https://github.com/Borda/pyDeprecate/pull/237))
- **Static callable typing for deprecation decorators.** `@deprecated` and `deprecated_callable()` now reject non-callable inputs in static checks while preserving supported callable and descriptor types. ([#237](https://github.com/Borda/pyDeprecate/pull/237))
- **Fatal deprecations — `as_exception=True` and process-wide strict mode.** All deprecation entry points can raise `DeprecatedError` instead of warning; `deprecate.AS_EXCEPTIONS` and the import-time `DEPRECATE_AS_EXCEPTIONS` environment setting enable strict mode globally. Fatal warning paths ignore `num_warns` and `stream=None`, respect `skip_if`, and stop callable execution or forwarding. Proxy operations that never warn remain silent; ordinary descriptor getters can execute before the fatal error. `as_exception` is keyword-only and the last parameter on every public entry point (`deprecated`, `deprecated_callable`, `deprecated_class`, `deprecated_instance`, `deprecated_module`), so future additions never shift existing positional usage. ([#236](https://github.com/Borda/pyDeprecate/pull/236))
- **Module warning budgets — `deprecated_module(..., num_warns=...)`.** Module deprecations can now cap warning delivery across all public attribute accesses: `0` delivers none, a positive `N` delivers exactly `N`, and the default `-1` preserves unlimited delivery without taking the budget lock. ([#233](https://github.com/Borda/pyDeprecate/pull/233))

### Changed

- **The package ships type information (`py.typed`); decorated callables and classes keep their own static type.** Type checkers previously saw every pyDeprecate object as `Any`. Now `@deprecated` / `deprecated_callable()` keep the decorated callable's or descriptor's type, and a `deprecated_class(...)` call-form alias is typed as the class it forwards to — `type[New]` for `deprecated_class(target=New, ...)(Cls)`, `type[Cls]` when there is no class `target` (the `@deprecated_class(...)` decorator form stays the class statement in mypy, while pyright applies the decorator's return type, so it is `type[New]` there when a class `target` is given) — while remaining a proxy at runtime, so `isinstance`/`issubclass` against the alias, construction, and attribute access type-check. The `Old: DeprecationProxy[New] = deprecated_class(...)(Cls)` annotation recipe no longer type-checks; `DeprecationProxy[T]` stays the annotation for `deprecated_instance()` proxies. Call-form aliases now report old names accepted only through `args_mapping` / `attrs_mapping` (`call-arg` / `attr-defined`), as the decorator form already did. ([#237](https://github.com/Borda/pyDeprecate/pull/237))

### Fixed

- **Setting or deleting PEP 702 metadata on a deprecated proxy stays local to the proxy.** Assigning `__deprecated__` keeps the marker on the proxy, and deleting it no longer forwards deletion to the wrapped object, including read-only proxies with `skip_if` enabled. After deletion, reading `__deprecated__` raises `AttributeError` instead of returning the wrapped object's marker, and `copy.copy`, `copy.deepcopy`, and `pickle` keep a PEP 702 message written onto the proxy instead of re-rendering pyDeprecate's own. ([#237](https://github.com/Borda/pyDeprecate/pull/237))

______________________________________________________________________

## [0.13.0] — 2026-09-18 — PEP 702 metadata, deprecation policy lint, & the coding-agent plugin

### Added

- **Deprecation policy governance lint — `validate_deprecation_policy()` and `pydeprecate policy`.** Checks whether each deprecation was scheduled responsibly against two independently disable-able rules: `min_grace` (`remove_in` must be one clean single-component bump beyond `deprecated_in`, at least a version-shaped delta away — `"0.3"` three minors by default, `"1.0"` one major, `"0.0.2"` two patches, or a one-key unit table `{"major": 1}`; a bare `"1"` is rejected as ambiguous; every spelling is converted up front into the strict `deprecate.audit.GraceWindow(count, unit)`, which may also be passed directly; a mixed bump such as `1.2` → `2.3` never passes) and `message_required` (warning must name a replacement). Exports `validate_deprecation_policy`, `PolicyRule`, `GraceWindow`, and `VersionBump`. The `pydeprecate policy` CLI subcommand takes no `--version`, exits `1` on violations, `2` on a malformed `--min-grace`, and `0` with an install hint when the `[audit]` extra (`packaging`) is absent and `message_required` finds nothing to flag — `message_required` runs without `packaging` and can still exit `1` on its own. `pydeprecate all` runs the check in advisory-only mode — violations are printed as a `[WARNING]` but never change `all`'s exit status. The CLI resolves each rule as flag → `[tool.pydeprecate.policy]` table in the nearest `pyproject.toml` (keys are the rule slugs; `min-grace = { minor = 3 }` or a quoted dotted delta; `min-grace = false` disables the window) → built-in default, prints a `Policy:` header naming each value's source, exits `2` on a malformed file value or an unreadable `pyproject.toml` (in `policy` and `all` alike), and warns on unknown keys. ([#231](https://github.com/Borda/pyDeprecate/pull/231))
- **`exclude` for every audit scan.** `find_deprecation_wrappers()`, `validate_deprecation_expiry()`, `validate_deprecation_policy()`, `validate_deprecation_chains()`, `validate_mapping_compatibility()` and `generate_deprecation_table()` take a keyword-only `exclude` list of `fnmatch` globs over full dotted module names; the scan itself never imports a matching package nor descends into it, and no wrapper reported under a matching module is returned. Every CLI subcommand takes `--exclude` (one pattern, comma-separated, or a list), defaulting to the `exclude` list of `[tool.pydeprecate]` in the nearest `pyproject.toml`, prints an `Exclude:` header naming the source, and exits `2` on a non-string value. The recursive walk replaces `pkgutil.walk_packages` (which imports a package before it can be skipped) with an `iter_modules` walk that checks exclusion first. ([#231](https://github.com/Borda/pyDeprecate/pull/231))
- **Public `get_deprecation_config(obj)` metadata accessor.** Reads the v0.13 `__deprecation_config__` object and falls back to the pre-v0.13 `__deprecated__` configuration layout for mixed-version applications. ([#230](https://github.com/Borda/pyDeprecate/pull/230))
- **`pydeprecate` coding-agent plugin for Codex and Claude Code.** Ships shared `sunset` and `prune` skills under `plugins/pydeprecate/`, with dual-host manifests and marketplace catalogs (`.claude-plugin/`, `.codex-plugin/`), separate from the `pyDeprecate` pip package. ([#232](https://github.com/Borda/pyDeprecate/pull/232))

### Changed

- **`__deprecated__` now follows PEP 702 and stores a rendered message string.** pyDeprecate's configuration moved to `__deprecation_config__`; audit and documentation integrations use `get_deprecation_config()` so legacy wrappers remain discoverable during migration. Griffe's `RuntimeDocstrings` extension now scopes its docstring-replacement guard to `get_deprecation_config(obj) is not None` instead of a bare `__deprecated__` truthiness check, so a foreign object decorated only with `warnings.deprecated`/`typing_extensions.deprecated` is no longer mistaken for a pyDeprecate wrapper. ([#230](https://github.com/Borda/pyDeprecate/pull/230))

### Fixed

- **Custom `message_template` placeholders that don't apply to the current target mode no longer raise `KeyError`.** Message rendering now probes the full public placeholder vocabulary up front and substitutes an empty string for any placeholder the target mode doesn't populate, instead of failing when a template references one. ([#230](https://github.com/Borda/pyDeprecate/pull/230))

______________________________________________________________________

## [0.12.0] — 2026-08-25 — Module deprecation, a strict callable form, & the `AUTO` front door

### Added

**Entry points**

- **`deprecated_module()` — PEP-562-inspired module-level deprecation.** Call `deprecated_module(__name__, deprecated_in=..., remove_in=...)` once at the bottom of a module to install a `__class__` reassignment to a wrapper type that emits `FutureWarning` on every public attribute access (including real attributes already in `__dict__`). Three modes: in-place warn (Mode 1), redirect to replacement module with optional `attrs_mapping` (Mode 2), and parent alias via `deprecated_instance()` (Mode 3). `find_deprecation_wrappers()` discovers deprecated modules via the `__deprecated__` attribute; `validate_deprecation_wrapper()` accepts module objects directly. Double-call is idempotent (returns early); pre-existing `__getattr__` is chained with a `UserWarning`. ([#203](https://github.com/Borda/pyDeprecate/pull/203))
- **`deprecated_callable()` — strict callable-only form of `@deprecated`.** Shares every `@deprecated` parameter and raises `TypeError` at decoration time when applied to a class. Accepts functions, methods, lambdas, and descriptors (`classmethod` / `staticmethod` / `property`); parallels the `deprecated_class` / `deprecated_instance` / `deprecated_module` family and is exported from the package. ([#221](https://github.com/Borda/pyDeprecate/pull/221))
- **`TargetMode.AUTO` — decoration-time inference default for the `@deprecated` front door.** `@deprecated` now defaults `target=TargetMode.AUTO` (was `TargetMode.NOTIFY`): an omitted target resolves from the rest of the configuration — a non-empty `args_mapping` resolves to `TargetMode.ARGS_REMAP` on functions and methods (an empty `{}` counts as no mapping) (previously this fell into the `NOTIFY` default and was flagged as a misconfiguration); a class source forwards the unset target so the proxy auto-resolve applies (`args_mapping` → `ARGS_REMAP`); no mapping resolves to warn-only (`TargetMode.NOTIFY` on callables, `target=None` recorded on class proxies). `AUTO` is never stored in `DeprecationConfig`; the strict forms `deprecated_callable()` and `deprecated_class()` reject `target=TargetMode.AUTO` with `TypeError`. ([#222](https://github.com/Borda/pyDeprecate/pull/222))

**Proxies**

- **`skip_if` on `deprecated_class()` and `deprecated_instance()`.** The proxies gained the conditional-skip option previously available only on the callable decorators: while the `bool` (or zero-argument callable returning strict `bool`) evaluates `True` at access time, the proxy transparently serves the wrapped source — no warning, no `attrs_mapping` redirect, no `args_mapping`/`args_extra` handling, no target forwarding, and no `read_only` enforcement. A non-`bool` return raises the same `TypeError` as the callable form. ([#222](https://github.com/Borda/pyDeprecate/pull/222))
- **Public `DeprecationProxy` protocol for annotating proxies.** `from deprecate import DeprecationProxy` replaces annotating against the private `_DeprecatedProxy`. It is `@runtime_checkable`, so `isinstance(obj, DeprecationProxy)` works; being a data protocol, `issubclass()` raises `TypeError`. `DeprecationProxy[T]` is generic in the type produced by calling the proxy — `deprecated_class` and `deprecated_instance` return the concrete `_DeprecatedProxy` type in every call shape, which is what keeps the proxy's forwarded dunders (`int()`, `with`, `await`) visible to type checkers; annotate the assignment explicitly where the target type should flow into call sites. ([#226](https://github.com/Borda/pyDeprecate/pull/226), [#228](https://github.com/Borda/pyDeprecate/pull/228))
- **AST breadcrumbs on every proxy.** `deprecated_class` and `deprecated_instance` proxies now carry `__wrapped__` (the source object) and `__signature__` (the source's signature), so `inspect.unwrap`, `inspect.signature`, Sphinx autodoc, griffe/mkdocstrings, and IDEs resolve through the proxy to the original. Reading either attribute emits no deprecation warning. Sources with no introspectable signature (a plain `dict`, C-level types) get `__signature__ = None` rather than an error — wrapping stays infallible. ([#226](https://github.com/Borda/pyDeprecate/pull/226))

### Changed

**Decoration & dispatch**

- **`@deprecated` on a class is now first-class and permanent.** Applying `@deprecated` directly to a class dispatches to `deprecated_class` (full `_DeprecatedProxy` — `isinstance`/`__class__` transparency, forwarding, budget semantics) and emits a one-time (per module-qualified class name, notice only — removed in `1.0`) informational `UserWarning` — `` `@deprecated` on class `<Name>` now dispatches to `@deprecated_class`. `` — suppressed with `stream=None`. This replaces the v0.6 "will become a `TypeError`" warning; the threatened `TypeError` never ships. `@deprecated_class` stays the explicit, preferred form for classes. ([#222](https://github.com/Borda/pyDeprecate/pull/222))
- **Explicit `TargetMode.NOTIFY` + a mapping stays flagged; auto-resolve applies only to an omitted `target`.** Passing `target=TargetMode.NOTIFY` explicitly together with `args_mapping` (callables and proxies) or `attrs_mapping` (proxies) emits `UserWarning` at decoration time (`TypeError` in v1.0); the mode stays `NOTIFY` and the mapping is inert at runtime, preserved in audit metadata with `misconfigured=True` — explicit configuration is never silently rewritten. This flagging is unchanged from v0.11.0; what is new is that it no longer also applies to an *omitted* `target`, which now auto-resolves. Legacy proxy sentinels `target=True` (without a mapping) and `target=False` now resolve to an unset target and follow the same auto-resolve as an omitted `target`; warn-only proxies record `DeprecationConfig.target=None`. ([#222](https://github.com/Borda/pyDeprecate/pull/222))
- **Non-callable sources raise a clear `TypeError`.** Applying `@deprecated` to a plain object, a `__call__` instance without `__name__`, or `functools.partial` of a class now raises `TypeError` naming `deprecated_instance`, instead of crashing later on `__name__` access. ([#222](https://github.com/Borda/pyDeprecate/pull/222))
- **`deprecated()` front door documented as the arguments common to both dispatch shapes** (`target`, `deprecated_in`, `remove_in`, `stream`, `num_warns`, `message_template`, `args_mapping`, `args_extra`, `skip_if`, `update_docstring`, `docstring_style`). The class-only `attrs_mapping` is not among them and never has been — `deprecated(attrs_mapping=...)` raises `TypeError` (unexpected keyword argument) in v0.11.0 and v0.12.0 alike; use `deprecated_class(attrs_mapping=...)` directly. `message_template` and `skip_if` passed through `@deprecated` on a class are now forwarded to the proxy (`message_template` was previously dropped silently on the class-dispatch path). ([#222](https://github.com/Borda/pyDeprecate/pull/222))
- **`@deprecated(target=TargetMode.ATTRS_REMAP)` now raises `TypeError` for a class source too.** The mode needs `attrs_mapping`, which the front door does not expose, so it can never redirect anything through `@deprecated`; a class source previously built a no-op proxy — not silently: v0.11.0 emitted the class-dispatch notice plus a second `UserWarning` naming `attrs_mapping` and pre-announcing this `TypeError`. The callable path already raised as proxy-only. The error points to `deprecated_class(attrs_mapping=...)`. ([#222](https://github.com/Borda/pyDeprecate/pull/222))

**Packaging**

- **Source builds now require `setuptools>=82`.** The `[build-system] requires` floor moved from `>=70` (via `>=80` in [#225](https://github.com/Borda/pyDeprecate/pull/225)); installing from an sdist on a build environment pinned below that will fail to bootstrap. Wheel installs are unaffected, and the package still declares zero runtime dependencies. ([#227](https://github.com/Borda/pyDeprecate/pull/227))

### Deprecated

- **`template_mgs` renamed to `message_template`.** The custom-notice parameter on `@deprecated`, `deprecated_callable`, `deprecated_class`, and `deprecated_instance` was a typo (`mgs` for `msg`); it is now `message_template`. `template_mgs` stays as a deprecated keyword alias that emits a `FutureWarning` and forwards its value (passing both raises `TypeError`); it will be removed in `v1.0`. Audit code reading `DeprecationConfig.template_mgs` keeps working through a read-only property alias — the stored field is now `message_template`. ([#223](https://github.com/Borda/pyDeprecate/pull/223))

______________________________________________________________________

## [0.11.0] — 2026-07-15 — Operator forwarding, PEP 560 subclassing, & proxy identity fixes

### Added

- **Deprecated proxies now forward operator and protocol dunders to the wrapped object.** Arithmetic (`proxy + 1`), comparison/ordering, context managers (`with proxy:`), iteration (`next`, `reversed`), numeric conversion (`int`/`float`/`round`/`abs`), `os.fspath`, `format`, and the async protocols (`async with`, `async for`, `await`) now delegate to the active object instead of raising `TypeError`. Binary operators preserve `NotImplemented` semantics, so unsupported-operand errors surface normally. The warn-policy contract is documented in the `_DeprecatedProxy` docstring: data use warns (within the `num_warns` budget), cheap probes stay silent. **Caveat**: in-place operators (`+=`, `-=`, `*=`, …) return the active object's result rather than a re-wrapped proxy — after `x += 1`, the name `x` is rebound to a plain `int` and all subsequent uses are silent even if the deprecation window has not closed. ([#214](https://github.com/Borda/pyDeprecate/pull/214))
- **Subclassing a deprecated class alias now works (PEP 560).** `class Child(OldName)` on a `deprecated_class` alias previously raised a confusing metaclass arity `TypeError`; `__mro_entries__` now resolves the alias to the active class and emits the deprecation warning (subclassing is a use of the deprecated name), respecting the warn budget and staying silent for `attrs_mapping`-only and `args_mapping`-only proxies. ([#214](https://github.com/Borda/pyDeprecate/pull/214))

### Changed

**Performance**

- **Call forwarding is ~2.4× faster.** Decoration-time-stable signature facts are now precomputed onto `DeprecationConfig` instead of re-derived on every call (uncached `inspect.getfullargspec` removed from the hot path); forwarded-call overhead drops from ~10.4 µs to ~4.3 µs with no behavior change. ([#214](https://github.com/Borda/pyDeprecate/pull/214))

**Proxy identity**

- **`proxy.__class__` now reports the wrapped object's type for `isinstance` transparency.** `_DeprecatedProxy` exposes a `__class__` property returning the active object's type, so type checks in downstream code (JSON encoders, validators, `functools.singledispatch`) keep working when an object is wrapped; `type(proxy)` still reveals the proxy. Code that previously detected the proxy via `obj.__class__ is _DeprecatedProxy` should use `type(obj) is _DeprecatedProxy` instead. ([#210](https://github.com/Borda/pyDeprecate/pull/210))
- **Proxy identity operations now reflect the served (active) object.** `repr()`, `str()`, `==`, and `hash()` on a target-forwarding proxy previously used the deprecated source while attribute/item/call access used the active target, so a proxy could compare equal to an object it never served; all four now route through the active object for consistency. ([#216](https://github.com/Borda/pyDeprecate/pull/216))
- **`isinstance` / `issubclass` with an *instance* proxy as the second argument now raise `TypeError`.** Using a `deprecated_instance` proxy (one wrapping a value rather than a class) as the second argument to `isinstance`/`issubclass` previously returned `False` silently, hiding the misuse; it now raises the same `TypeError` the builtins raise. Class-alias proxies are unaffected. ([#216](https://github.com/Borda/pyDeprecate/pull/216))

**Audit & expiry**

- **`validate_deprecation_expiry()` now scans class members by default (`include_members=True`).** Previously the expiry gate defaulted to `include_members=False` while `find_deprecation_wrappers()` defaulted to `True`, so CI gates silently skipped expired deprecated methods, constructors, classmethods, staticmethods, and properties. The flip can only surface additional expired wrappers — pass `include_members=False` explicitly to restore the old scope. ([#210](https://github.com/Borda/pyDeprecate/pull/210))
- **Batch expiry now warns on an unparsable `remove_in` instead of skipping it silently.** `validate_deprecation_expiry()` (and the CLI expiry gate) previously dropped wrappers whose `remove_in` version could not be parsed, leaving them permanently un-expirable with no signal; such wrappers now emit a `UserWarning` naming the callable while the rest of the scan continues. ([#216](https://github.com/Borda/pyDeprecate/pull/216))

### Fixed

**Audit**

- **Audit scans no longer double-count re-exported wrappers.** Recursive `find_deprecation_wrappers` previously reported a wrapper once per importing module (e.g. once under the package root re-export and once under its defining submodule), inflating expiry counts and table rows; wrappers are now attributed to their defining module and deduplicated by identity across the scan. ([#215](https://github.com/Borda/pyDeprecate/pull/215))
- **Audit report formatting no longer triggers chained proxies.** Formatting a report for a wrapper whose `target` is itself a deprecated proxy previously emitted a spurious `FutureWarning` from inside the audit tooling, consumed the proxy's warn budget, and printed a fabricated module path; proxy targets are now read via static metadata access. ([#215](https://github.com/Borda/pyDeprecate/pull/215))
- **Audit scans survive submodules that fail to import.** `find_deprecation_wrappers(recursive=True)` previously aborted the whole scan when any submodule raised a non-`ImportError` at import time (e.g. `RuntimeError` from an optional dependency); such submodules are now skipped with a `warnings.warn` naming the module and error. ([#210](https://github.com/Borda/pyDeprecate/pull/210))
- **Audit tools now surface deprecated private and dunder members.** `_scan_class` skipped every `_`-prefixed member except `__init__`, so a deprecated private method or dunder could never be flagged as expired; private/dunder members that carry deprecation metadata are now included. ([#216](https://github.com/Borda/pyDeprecate/pull/216))
- **Audit now detects proxy self-reference.** A `deprecated_instance`/`deprecated_class` proxy whose target is its own wrapped object was reported as effective because the self-reference check compared against the proxy rather than the wrapped object; it is now flagged as a no-op self-reference. ([#216](https://github.com/Borda/pyDeprecate/pull/216))
- **Recursive audit scans tolerate foreign objects that raise on attribute access.** Probing a scanned object for deprecation metadata used `getattr(..., default)`, which only suppresses `AttributeError`; a third-party object whose `__getattr__` raised something else (e.g. a lazy proxy raising `RuntimeError`) aborted the whole scan. Such failures are now treated as "no metadata". ([#216](https://github.com/Borda/pyDeprecate/pull/216))

**CLI**

- **`all` and `status` no longer fail on plain directories.** Scanning a directory without `__init__.py` exited 1 from the status-table step even when every check passed; module-name resolution is now lazy and a status-rendering failure cannot change the aggregate exit code. ([#215](https://github.com/Borda/pyDeprecate/pull/215))
- **Version auto-detection.**
  - **Resolves distributions whose name differs from the import name.** `importlib.metadata` lookup previously failed for packages like pyDeprecate itself (import `deprecate`, distribution `pyDeprecate`); the import name is now mapped via `packages_distributions()`, and expiry prints an explicit note when it runs without a resolved version. ([#215](https://github.com/Borda/pyDeprecate/pull/215))
  - **No longer picks up an unrelated project's `pyproject.toml`.** When the scan path is an importable module name rather than a filesystem path, `expiry`/`status` previously walked up from the current directory and could gate against whatever project the shell happened to be in; filesystem-based detection now runs only for real paths. ([#210](https://github.com/Borda/pyDeprecate/pull/210))
- **Unknown or misspelled flags now exit with an error instead of being silently ignored.** `sys.exit` inside the Fire invocation previously preempted Fire's unconsumed-argument check, so a typo such as `--verison` was dropped and the command ran with defaults; the CLI now lets Fire report the unconsumed flag and exits non-zero. ([#210](https://github.com/Borda/pyDeprecate/pull/210))
- **A stream whose `encoding` is `None` no longer crashes UTF-8 setup.** `_ensure_utf8_streams` called `.lower()` on a possibly-`None` `encoding` attribute, raising `AttributeError` for some redirected streams; a `None` encoding is now tolerated. ([#216](https://github.com/Borda/pyDeprecate/pull/216))
- **An exception carrying no message now exits with a non-blank stderr line.** The top-level handler called `sys.exit(str(exc))`, which printed nothing (exit 1) for a message-less exception; the exception type now prefixes the exit message so CI shows what failed. ([#216](https://github.com/Borda/pyDeprecate/pull/216))

**Call forwarding & signatures**

- **Positional-only parameters.**
  - **Sources no longer raise `TypeError` on every call.** `@deprecated` on `def f(a, /, b=2)` previously failed at call time in the default notify mode and `TargetMode.ARGS_REMAP` because positional-only arguments were re-passed as keywords; they are now split back out positionally for both sync and async sources. ([#210](https://github.com/Borda/pyDeprecate/pull/210))
  - **Forwarding no longer misbinds values when an earlier parameter is absent.** The positional split previously appended present values in declaration order, sliding a later parameter's value into an earlier defaulted slot; gaps now stop the split and conflicting later values raise `TypeError`. The same signature-order dispatch replaces the `setattr` fallback in `deprecated_class(args_mapping=...)`, which also failed for required positional-only parameters and frozen dataclasses. ([#210](https://github.com/Borda/pyDeprecate/pull/210))
- **Surplus `*args` are now forwarded to callable targets instead of being silently dropped.** A `*args`-declaring source forwarding to a target previously discarded everything past the named positionals (`old_sum(1, 2, 3)` returned `1`); the positional tail is now forwarded, and incompatible targets raise the curated mapping `TypeError`. ([#210](https://github.com/Borda/pyDeprecate/pull/210))
- **Cross-class forwarding guard.**
  - **No spurious `TypeError` between staticmethods.** The cross-class guard exists to prevent `self` carrying the wrong type, but staticmethods have no `self`; `@deprecated(target=NewCls.compute)` on a staticmethod forwarding to another class's staticmethod is now allowed. ([#214](https://github.com/Borda/pyDeprecate/pull/214))
  - **Now fires for descriptor-decorated methods.** The guard read the enclosing class name from a fixed stack depth, which the extra frames of `@property`/`@classmethod`/`@staticmethod` wrapping pushed out of reach — silently disabling the check; a bounded frame walk now locates the class body regardless of descriptor frames. ([#216](https://github.com/Borda/pyDeprecate/pull/216))
- **Argument validation against a `**kwargs`/`*args` target yields the curated message again.** The internal signature helper leaked `*args`/`**kwargs` names into caller-argument validation, producing a raw `TypeError` instead of the "argument not accepted by target" message; the variadic names are now excluded as documented. ([#216](https://github.com/Borda/pyDeprecate/pull/216))

**Proxy, decoration & config**

- **`num_warns` quota is now thread-safe.** Concurrent first calls to a shared wrapper could each pass the quota check before any counter increment, emitting up to one warning per thread instead of the configured budget; the warn path now synchronizes on a per-wrapper lock, so exactly `num_warns` warnings are emitted under concurrency. ([#214](https://github.com/Borda/pyDeprecate/pull/214))
- **Instantiating an `attrs_mapping`-only deprecated class no longer emits a class-level warning.** `TargetMode.ATTRS_REMAP` scopes the deprecation to the listed attributes, yet plain instantiation fired the blanket `FutureWarning` and consumed the warn budget; construction is now silent and only deprecated-attribute access warns. ([#214](https://github.com/Borda/pyDeprecate/pull/214))
- **Deprecated proxies now support `copy.copy`, `copy.deepcopy`, and `pickle`.** Copying or pickling any `deprecated_class`/`deprecated_instance` proxy previously crashed with `RecursionError` — the `_cfg` property and `__getattr__` fell into infinite mutual recursion on half-initialized instances. Proxies now implement the copy/pickle protocol and reconstruct a functional proxy. Note: `deprecated_instance` proxies wrapping plain objects (dicts, lists) are fully picklable; `deprecated_class` proxies may raise `PicklingError` when the decorated class name is replaced by the proxy (the common alias pattern), because pickle cannot find the original class by reference. ([#212](https://github.com/Borda/pyDeprecate/pull/212))
- **Proxy introspection no longer consumes the warning budget.** `hasattr()` probes on missing attributes, `copy.deepcopy` protocol lookups, and dunder access (e.g. `__mro__` reads by doc tools) previously emitted the deprecation warning and exhausted the default `num_warns=1` budget before any real usage. Warnings now fire only on successful non-dunder attribute access. ([#210](https://github.com/Borda/pyDeprecate/pull/210))
- **Bare `@deprecated` (no parentheses) now raises a clear `TypeError` when the first argument is not callable.** Forgetting the call parentheses previously surfaced as a cryptic `AttributeError: 'int' object has no attribute '__name__'` on the first call; the decorator now explains that it must be called with arguments. ([#216](https://github.com/Borda/pyDeprecate/pull/216))
- **Custom `template_mgs` with a bare `%`-conversion is now rejected at decoration time.** A template containing `%s`/`%d` (rather than a `%(name)s` mapping key) silently rendered the whole substitution dict into the warning; such templates now raise `ValueError` when the decorator is applied. ([#216](https://github.com/Borda/pyDeprecate/pull/216))
- **`args_mapping`, `args_extra`, and `attrs_mapping` are defensively copied at decoration time.** The frozen configuration previously aliased the caller's dict, so mutating it after decoration could silently change forwarding behavior (or introduce a redirect cycle that validation had already rejected); the mappings are now copied. ([#216](https://github.com/Borda/pyDeprecate/pull/216))
- **A warning stream that raises `TypeError` internally is no longer invoked twice.** Both the decorator and proxy warning paths called the stream with `stacklevel` and caught `TypeError` to retry without it — which also swallowed a `TypeError` raised *inside* a stacklevel-accepting stream and re-ran it (duplicate log/print). The paths now decide once, via a cached signature probe, whether the stream accepts `stacklevel`. ([#216](https://github.com/Borda/pyDeprecate/pull/216))
- **Version normalization preserves PEP 440 local segments.** `_normalize_version_string` ran its pre/post/dev label rule over the whole string, mangling a legitimate local version such as `1.2.3+cuda` into `1.2.3+cuda0`; the local segment (after `+`) is now split off and re-attached verbatim, and only a single leading `v`/`V` is stripped. ([#216](https://github.com/Borda/pyDeprecate/pull/216))

______________________________________________________________________

## [0.10.1] — 2026-07-03 — Cycle detection, strict property, & inner-order audit flag

### Added

- **`DeprecationWrapperInfo.inner_order_property` flag.** `find_deprecation_wrappers()` now sets `inner_order_property=True` when a plain `property` (not `_DeprecatedProperty`) has a `@deprecated`-wrapped `fget` — the inner-order `@property @deprecated` shape where only the getter warns; setters and deleters added via `@value.setter` / `@value.deleter` remain silently unprotected. CI pipelines can filter on this field to reject the pattern. ([#201](https://github.com/Borda/pyDeprecate/pull/201))
- **Opt-in strict `property` replacement.** `from deprecate import property` now exports `_StrictProperty`, a `property` subclass that raises `TypeError` at class-definition time when handed an already-`@deprecated` getter (inner-order detection). Import it in modules that want compile-time enforcement; star imports (`from deprecate import *`) are unaffected. ([#201](https://github.com/Borda/pyDeprecate/pull/201))

### Fixed

- **Circular deprecation chains now raise `RuntimeError` at call time.** Callable `target` chains that form a cycle (A → B → A) previously caused unbounded recursion and a `RecursionError`. The decorator now detects the cycle via a `ContextVar` re-entrancy guard and raises a clear `RuntimeError` naming the circular path. Async deprecation cycle detection was also improved to avoid false positives from concurrent tasks sharing a threading-local guard. ([#200](https://github.com/Borda/pyDeprecate/pull/200))
- **`_StrictProperty` `TypeError` message now references the correct module path.** The error previously pointed to `deprecate._StrictProperty`; corrected to `deprecate.deprecation._StrictProperty`, which is the actual import path. ([#201](https://github.com/Borda/pyDeprecate/pull/201))

## [0.10.0] — 2026-06-21 — Property accessors, class attribute mapping & descriptor targets

### Added

**Class attribute & dataclass mapping**

- **`deprecated_class(attrs_mapping={...})` for selective attribute deprecation.** Deprecated attribute names emit `FutureWarning` on read, write, and delete with per-attribute warning budgets. `None` as the redirect value means warn-only (no rename). `TargetMode.ATTRS_REMAP` is the corresponding mode — can be combined with a callable `target` to redirect attribute access across class boundaries. Multi-hop chains and fan-in renames allowed; cycles raise `ValueError` at decoration time. ([#191](https://github.com/Borda/pyDeprecate/pull/191))
- **Dataclass `attrs_mapping` auto-expand.** When the wrapped class is a `@dataclass`, a single `deprecated_class(attrs_mapping={"old_field": "new_field"})` call automatically generates the corresponding `args_mapping` entry so both class-level access through the proxy (`DC.old_field`) and constructor kwargs (`DC(old_field=5)`) emit `FutureWarning` from one decorator. Explicitly-provided `args_mapping` keys always win over auto-expanded entries. For non-dataclass targets, `attrs_mapping` covers attribute access only. ([#193](https://github.com/Borda/pyDeprecate/pull/193))

**Descriptors & property accessors**

- **`target=` now accepts raw `staticmethod` / `classmethod` descriptors directly.** Inside a class body the new method is still a raw descriptor (not yet bound); passing it as `target=new_method` no longer requires the explicit `.__func__` suffix. `_normalize_target` unwraps the descriptor automatically. For `classmethod` descriptors the symmetric same-class pattern is supported (both deprecated and replacement are classmethods); asymmetric usage raises `TypeError` at decoration time. ([#192](https://github.com/Borda/pyDeprecate/pull/192))
- **`@deprecated @property` now wraps `fset` and `fdel` with `FutureWarning`.** Applying `@deprecated` on the outside of `@property` (outer order, or explicit `deprecated(...)(property(fget, fset, fdel))`) now wraps all three accessors. Previously, only `fget` emitted a warning; `fset` and `fdel` were silently passed through. Consumers running `filterwarnings=error::FutureWarning` that wrote to or deleted a deprecated property will now see `FutureWarning` errors — use inner-order (`@property @deprecated`) or decorate only `fget` directly if you want a silent setter/deleter. Chain-style rebinding via `@value.setter` / `@value.deleter` is fully supported through the new `_DeprecatedProperty` subclass. ([#190](https://github.com/Borda/pyDeprecate/pull/190))

**Stacking & audit**

- **`deprecated_class` stacking is now supported.** Two `@deprecated_class` decorators applied to the same class (each with its own `attrs_mapping` and version pair) now work correctly: `isinstance()` resolves through the proxy chain, instantiation emits at most one warning instead of two, and the type annotation accepts `_DeprecatedProxy` without a `cast`. Stacking ATTRS_REMAP outer + ARGS_REMAP inner is also supported: the inner proxy no longer emits a spurious global warning on attribute access — `TargetMode.ARGS_REMAP` now correctly restricts its warnings to call-time argument remapping only. No-target two-layer stacking (both layers deprecating the class in-place without forwarding to a different type) is also supported: the outer `ATTRS_REMAP` proxy delegates `__call__` to the inner `ARGS_REMAP` proxy without firing a second global warning. ([#193](https://github.com/Borda/pyDeprecate/pull/193))
- **`validate_mapping_compatibility()` audit function.** Returns `list[DeprecationWrapperInfo]` for all `deprecated_class` proxies whose `args_mapping` remaps deprecated names to `POSITIONAL_ONLY` constructor parameters — those proxies fall back to `setattr` at call time instead of forwarding via kwargs. Use in CI to detect configurations that silently degrade to attribute assignment. ([#193](https://github.com/Borda/pyDeprecate/pull/193))

### Fixed

- **`@deprecated` now correctly forwards calls to targets with POSITIONAL_ONLY parameters.** When a callable `target` declares any parameter as positional-only (`def new_fn(x, /): ...`), the decorator previously raised `TypeError` at call time because all arguments were forwarded as kwargs. The decorator now detects POSITIONAL_ONLY params at decoration time, emits a `UserWarning` naming the affected parameters, and splits the call-time dispatch so those values are forwarded positionally. `args_mapping` remaps applied before the split — remapped names that land on a POSITIONAL_ONLY target param are handled correctly. The thin-adapter pattern (`def new_fn_compat(x): return new_fn(x)` as `target`) remains valid and suppresses the `UserWarning`. ([#194](https://github.com/Borda/pyDeprecate/pull/194))
- **`args_mapping` precedence: explicit new-name always wins when both old and new kwargs passed.** When a caller passed both the deprecated old argument name and the new name simultaneously (e.g. `fn(val=5, new_val=6)`), the remapped old-name value previously overwrote the explicit new-name value due to dict-comprehension last-write-wins ordering. The explicit new-name value now always wins, regardless of argument order at the call site. Affects `@deprecated` with `target=TargetMode.ARGS_REMAP` or a callable target, and `deprecated_class()` with `args_mapping`. ([#198](https://github.com/Borda/pyDeprecate/pull/198))

______________________________________________________________________

## [0.9.0] — 2026-06-05 — Generators, async, & markdown audit tables

### Added

**Async & callable shapes**

- **Generator function support for `@deprecated`.** Decorating a generator function now emits the deprecation warning eagerly at call time — before the first `next()` — consistent with regular function behavior. The generator body executes lazily as normal when iterated. All three `TargetMode` variants (`NOTIFY`, `ARGS_REMAP`, callable target) work transparently; no `isgeneratorfunction` check is required. ([#176](https://github.com/Borda/pyDeprecate/pull/176))
- **`async def` coroutine wrapper support for `@deprecated`.** Decorating an `async def` function now produces an `async def` wrapper — `inspect.iscoroutinefunction(wrapper)` returns `True`. All three `TargetMode` variants (`NOTIFY`, `ARGS_REMAP`, callable target) work with async sources and async targets. The deprecation warning fires when the coroutine is awaited, not when the wrapper is called. `pytest-asyncio` is required in the test suite to run the async integration tests. ([#180](https://github.com/Borda/pyDeprecate/pull/180))
- **Async generator function support for `@deprecated`.** Decorating an `async def` + `yield` function no longer emits a `UserWarning` at decoration time. The wrapper is a sync callable that fires the deprecation warning eagerly at call time and returns the async generator object; callers iterate with `async for`. All three `TargetMode` variants work. Because the wrapper is sync, `inspect.isasyncgenfunction(wrapper)` returns `False` — frameworks that branch on that flag may need a thin async generator passthrough. ([#181](https://github.com/Borda/pyDeprecate/pull/181))
- **Order-agnostic `@classmethod` / `@staticmethod`.** Both `@classmethod @deprecated` and `@deprecated @classmethod` (and the equivalent for `@staticmethod`) now produce `classmethod(deprecated_wrapper)` — the descriptor is unwrapped at decoration time, the inner function is deprecated, and the result is re-wrapped. `FutureWarning` fires at call time in either order; no `UserWarning` is emitted. ([#178](https://github.com/Borda/pyDeprecate/pull/178))

**Stacking**

- **Stacked `@deprecated` — `ARGS_REMAP + NOTIFY` combination.** Lifecycle pattern: rename arguments first, deprecate the whole function later. The outer `ARGS_REMAP` remaps kwargs, then the inner `NOTIFY` warns and runs the source body. Six other stacking shapes (e.g. callable-over-callable, callable-over-`ARGS_REMAP`) now emit `UserWarning` at decoration time naming the specific shape and will become `TypeError` in v1.0. ([#172](https://github.com/Borda/pyDeprecate/pull/172))

**Audit & CLI tables**

- **Markdown deprecation tables — `generate_deprecation_table()` + `pydeprecate status` CLI subcommand.** Renders compact or matrix-style Markdown reports grouped by module and API-type (function, method, classmethod, staticmethod, property, class, instance). Two new public enums: `DeprecationStatus` (lifecycle classification — active, expired, plus dev/alpha/beta/rc removal windows) and `TableStyle` (`compact` / `matrix`). New `--style` and `--output` CLI flags. Integrated into `pydeprecate all`. Auto-detects package version from `pyproject.toml` or installed metadata. ([#133](https://github.com/Borda/pyDeprecate/pull/133))
- **`ChainType` enum now exported as public API.** Previously documented and returned by `validate_deprecation_chains()`; now listed in `deprecate.__all__`.
- **Audit discovery extended to class descriptors.** `find_deprecation_wrappers()` now inspects `classmethod` and `staticmethod` descriptors on class members so `@deprecated`-wrapped descriptors are found during scans. ([#178](https://github.com/Borda/pyDeprecate/pull/178))

### Changed

**CLI**

- **Renamed `--skip_errors` to `--exit-zero`** across all four subcommands (`check`, `expiry`, `chains`, `all`). ([#187](https://github.com/Borda/pyDeprecate/pull/187)) **Breaking change for existing scripts** — `--skip_errors` no longer accepted; update calls to `--exit-zero`. The new name matches the established linter convention (ruff, pylint, shellcheck) and accurately describes the behaviour: exit-code override only, no exception suppression. The canonical spelling is `--exit-zero` (dash); the CLI framework also accepts `--exit_zero` (underscore) as an alias.
- **CLI warning suppression narrowed to `deprecate.*` warnings only.** Third-party warnings emitted during a scan are no longer silenced. ([#133](https://github.com/Borda/pyDeprecate/pull/133))

**Stacking**

- **Misconfigured stacking combinations warn at decoration time.** Six previously-undefined `@deprecated` stacking shapes (e.g. callable-over-callable, callable-over-`ARGS_REMAP`) now emit `UserWarning` at decoration time naming the specific shape. Scheduled to become `TypeError` in v1.0. The new module-level `_V1_BREAK_VERSION = "v1.0"` constant centralises the "Will be TypeError in v1.0" wording across these warnings. ([#172](https://github.com/Borda/pyDeprecate/pull/172))

**Audit tables**

- **Audit chain classification — `ARGS_REMAP + NOTIFY` is now classified as `STACKED`** rather than `TARGET`. Fixes audit reports for the supported new stacking shape. ([#172](https://github.com/Borda/pyDeprecate/pull/172))
- **`generate_deprecation_table()` gains `include_members` parameter** for scanning descriptor members; `validate_deprecation_expiry()` default unchanged at `include_members=False` to preserve existing scan scope. ([#133](https://github.com/Borda/pyDeprecate/pull/133))

### Fixed

- **`stacklevel` attribution on Python 3.12+.** `inspect.signature(warnings.warn)` raises `ValueError` on Python 3.12+ because the C builtin lacks an introspectable signature. This caused every `@deprecated` warning to point to `deprecation.py` instead of the caller's file. Fixed by replacing the `inspect.signature` probe with a try/except at call site: `stream(msg, stacklevel=N)` is tried first; if `TypeError` is raised (stream does not accept `stacklevel`), retried as `stream(msg)`. ([#176](https://github.com/Borda/pyDeprecate/pull/176))
- **`find_deprecation_wrappers()` no longer aborts on PEP 702 `typing_extensions.deprecated` objects.** The scanner previously checked `callable(obj) and hasattr(obj, "__deprecated__")`, which matched PEP 702 wrappers (whose `__deprecated__` is a string), causing `validate_deprecation_wrapper` to raise `ValueError` and abort the scan. Replaced with `_has_deprecation_meta(obj)`, which checks `isinstance(..., DeprecationConfig)`. ([#178](https://github.com/Borda/pyDeprecate/pull/178))
- **Short-circuit forwarding for `*args` sources now preserves extra positional arguments.** Previously, when forwarding from a `*args` source, extra positional arguments past the named parameters were silently dropped. ([#180](https://github.com/Borda/pyDeprecate/pull/180))

______________________________________________________________________

## [0.8.0] — 2026-05-21 — Default `TargetMode` enum & CLI audit tools

### Added

**Core API & config**

- **`TargetMode` enum exported from `deprecate`.** `TargetMode.NOTIFY` replaces `target=None` and `TargetMode.ARGS_REMAP` replaces `target=True`. Both are public API. ([#150](https://github.com/Borda/pyDeprecate/pull/150))
- **`args_extra` parameter for `deprecated_class()` and `deprecated_instance()`.** Injects fixed keyword arguments into forwarded calls after `args_mapping` has been applied, matching the same semantics as `@deprecated(args_extra=...)`. Ignored (with a construction-time `UserWarning`) when `target` is `TargetMode.NOTIFY`. ([#150](https://github.com/Borda/pyDeprecate/pull/150))
- **`template_mgs`.**
  - **Parameter for `deprecated_class()` and `deprecated_instance()`.** Overrides the built-in warning message template with a `%`-style format string, matching the same semantics as `@deprecated(template_mgs=...)`. Available placeholders: `%(source_name)s`, `%(deprecated_in)s`, `%(remove_in)s`, `%(target_name)s` (callable target only), `%(target_path)s` (callable target only), `%(argument_map)s` (`args_mapping` warnings only). ([#150](https://github.com/Borda/pyDeprecate/pull/150))
  - **Validated at decoration time.** Malformed `%`-style format strings now raise `ValueError` immediately at decoration time — not silently at call time. Applies to `@deprecated` and the `deprecated_class()`/`deprecated_instance()` proxy factories. ([#169](https://github.com/Borda/pyDeprecate/pull/169))
- **`DeprecationConfig.misconfigured` field.** Boolean field on the shared metadata dataclass; `True` when an invalid raw target sentinel (`False`) was passed at decoration time. Audit tools surface this via `DeprecationWrapperInfo.misconfigured_target`. ([#150](https://github.com/Borda/pyDeprecate/pull/150))
- **Stacked-callable-target guard.** Applying `@deprecated(target=fn_a)` on a callable whose target is itself a callable-target `@deprecated` wrapper now emits `UserWarning` at decoration time instead of crashing with `TypeError` at call time. ([#169](https://github.com/Borda/pyDeprecate/pull/169))

**CLI & audit**

- **`pydeprecate` CLI command.** Run `pydeprecate <subcommand> path/to/your/package` to scan any package or module for misconfigured `@deprecated` wrappers — reports invalid argument mappings, identity mappings, and no-effect wrappers with rich-formatted output when `rich` is available. Also available as `python -m deprecate`. ([#76](https://github.com/Borda/pyDeprecate/pull/76))
- **Four CLI subcommands: `check`, `expiry`, `chains`, `all`.** `check` validates wrapper configuration; `expiry` reports wrappers past their `remove_in` deadline (requires `pip install 'pyDeprecate[audit]'`); `chains` detects deprecated-to-deprecated forwarding chains; `all` runs all three in a single scan pass. Flags: `--norecursive`, `--skip_errors`. ([#149](https://github.com/Borda/pyDeprecate/pull/149))
- **New `DeprecationWrapperInfo.empty_deprecated_in` field.** `True` when `deprecated_in` is absent on a wrapper; intended for CI pipeline introspection. `dataclasses.asdict()` output and `repr()` now include this field. ([#166](https://github.com/Borda/pyDeprecate/pull/166))

**Docs**

- **Multi-page topic documentation site.** Replaced the monolithic README-copy home page with a curated 7-page MkDocs Material site: Home, Getting Started, User Guide (Use Cases / void() Helper / Audit Tools), Troubleshooting, and demo links. Switched theme to Material, added Open Graph tags, JSON-LD structured data (SoftwareApplication / FAQPage / TechArticle per page), spec-compliant `llms.txt`, and `git-revision-date-localized` plugin. README is unchanged (still the PyPI cover page). ([#146](https://github.com/Borda/pyDeprecate/pull/146))

### Deprecated

- **Legacy `target` sentinels.**
  - **`target=None` — use `TargetMode.NOTIFY`.** Passing `target=None` now emits a `FutureWarning` at decoration time. The sentinel remains accepted but will be removed in v1.0. Migrate to `target=TargetMode.NOTIFY`. ([#150](https://github.com/Borda/pyDeprecate/pull/150))
  - **`target=True` — use `TargetMode.ARGS_REMAP`.** Passing `target=True` now emits a `FutureWarning` at decoration time. The sentinel remains accepted but will be removed in v1.0. Migrate to `target=TargetMode.ARGS_REMAP`. ([#150](https://github.com/Borda/pyDeprecate/pull/150))
- **`DeprecationWrapperInfo` attributes `empty_mapping` → `empty_args_mapping` and `identity_mapping` → `identity_args_mapping`.** Old names are kept as deprecated `@property` aliases that emit `DeprecationWarning` on access and will be removed in v1.0. ([#166](https://github.com/Borda/pyDeprecate/pull/166))

### Changed

**Config & API**

- **Misconfiguration warnings.**
  - **`TargetMode` combinations warn at construction time.** `TargetMode.ARGS_REMAP` without `args_mapping`, `TargetMode.NOTIFY` with `args_mapping`, and `TargetMode.NOTIFY` with `args_extra` all surface a `UserWarning` immediately. ([#150](https://github.com/Borda/pyDeprecate/pull/150))
  - **`deprecated_class()` with `TargetMode.NOTIFY` warns at decoration time when `args_mapping` or `args_extra` is supplied.** These parameters are ignored in `NOTIFY` mode; passing them has always been a misconfiguration. The warning will become `TypeError` in v1.0. ([#150](https://github.com/Borda/pyDeprecate/pull/150))
- **`DeprecationConfig.target` always stores a normalised `TargetMode` or callable.** Legacy boolean sentinels (`True` / `False`) are now normalised at decoration time and are never stored verbatim in `DeprecationConfig.target`. Code that inspects `__deprecated__.target` must compare against `TargetMode.NOTIFY`, `TargetMode.ARGS_REMAP`, a callable, or `None` — never against `True` or `False`. ([#150](https://github.com/Borda/pyDeprecate/pull/150))
- **`target` parameter of `@deprecated` now defaults to `TargetMode.NOTIFY`.** Callers can omit `target` entirely for warn-only deprecation: `@deprecated(deprecated_in="1.0", remove_in="2.0")` is now the canonical form. Passing `target=TargetMode.NOTIFY` explicitly remains valid. This default is permanent and will not change in future releases. ([#162](https://github.com/Borda/pyDeprecate/pull/162))
- **Decoration-time `UserWarning` when `@deprecated` omits `deprecated_in`.** When `deprecated_in` is absent a `UserWarning` is emitted immediately at decoration time (not at call time) regardless of `target` shape (`TargetMode.NOTIFY`, callable, or `ARGS_REMAP`), even if `remove_in` is set. Applies to functions and methods (not classes). Suppressed when `stream=None` or when a custom `template_mgs` is provided. ([#162](https://github.com/Borda/pyDeprecate/pull/162))

**CLI**

- **CLI chains reporting split.** `check` subcommand reports deprecated-to-deprecated chains as warnings (exit 0); `chains` and `all` subcommands report chains as errors (exit 1). ([#149](https://github.com/Borda/pyDeprecate/pull/149))

**Docs**

- **Docs site URL layout is now versioned.** Content is published under `https://borda.github.io/pyDeprecate/stable/` (for the stable alias) and `https://borda.github.io/pyDeprecate/<tag>/` (for release tags). The root URL (`https://borda.github.io/pyDeprecate/`) redirects to `stable/`. External bookmarks to flat paths like `.../pyDeprecate/troubleshooting.html` will break on first deploy — update them to `.../pyDeprecate/stable/troubleshooting.html`. ([#148](https://github.com/Borda/pyDeprecate/pull/148))

### Fixed

**Guards & compatibility**

- **PEP 702 compatibility crash fixed.** When `@deprecated` was stacked under a PEP 702 `@typing.deprecated` decorator, `wrapped_fn` attempted to look up `__deprecated__` on the outer wrapper and raised `AttributeError`. Fixed by capturing `dep_meta` as a closure variable at decoration time instead of re-reading it from the wrapper. ([#169](https://github.com/Borda/pyDeprecate/pull/169))
- **Cross-class guard false positives resolved; `TypeError` semantics preserved.** Two previously documented "irresolvable" false-positive scenarios are now handled: (1) targets with metaclass/dynamic-class qualnames (e.g. `type("Name", bases, ns)` or manual `fn.__qualname__ = "FakeOwner.method"`) — guard now skips silently when the named class is absent from the target's module globals; (2) pre-applied decorators that rewrite the source's `__qualname__` — guard reads the true enclosing class from the Python class-body frame, which cannot be mutated by user decorators. The guard continues to raise `TypeError` at decoration time for genuine cross-class forwarding. ([#169](https://github.com/Borda/pyDeprecate/pull/169))
- **`target=False` sentinel now emits `UserWarning` at decoration time.** `target=False` was never a valid configuration; previously the behavior was undefined. The sentinel now surfaces a `UserWarning` immediately and will raise `TypeError` in v1.0. ([#150](https://github.com/Borda/pyDeprecate/pull/150))

**Warnings & forwarding**

- **Double `FutureWarning` emission on `deprecated_class()` in NOTIFY mode fixed.** Using `deprecated_class()` with `target=TargetMode.NOTIFY` triggered two `FutureWarning` emissions per construction call. ([#162](https://github.com/Borda/pyDeprecate/pull/162))
- **`args_mapping` rename no longer clobbers source default when both old and new parameter names are present.** Previously, calling a deprecated wrapper with the old argument name while the source also accepted the new name could silently overwrite the new-name value. The remapping now correctly renames `old=X` to `new=X` without discarding a separately supplied `new` value. ([#150](https://github.com/Borda/pyDeprecate/pull/150))

______________________________________________________________________

## [0.7.0] — 2026-03-31 — Docstring Tooling

### Added

**Docstring injection**

- **MkDocs admonition output.** `@deprecated` now accepts `docstring_style="mkdocs"` (alias: `"markdown"`). When `update_docstring=True`, the deprecation notice is injected as a `!!! warning "Deprecated in X"` admonition instead of a Sphinx `.. deprecated::` directive. Use `docstring_style="auto"` to detect style automatically from existing docstring content. ([#134](https://github.com/Borda/pyDeprecate/pull/134))
- **Google / NumPy section-aware docstring injection.** `update_docstring=True` now inserts the deprecation notice *before* the first section (`Args:`, `Returns:`, `Parameters`, …) rather than appending it at the end. ([#134](https://github.com/Borda/pyDeprecate/pull/134))
- **Inline arg deprecation in docstrings.** When `args_mapping` is set and `update_docstring=True`, each renamed or removed argument is annotated directly in the `Args:` / `:param` section of the docstring. ([#136](https://github.com/Borda/pyDeprecate/pull/136))

**Extensions & demos**

- **Griffe extension for mkdocstrings** (`deprecate.docstring.griffe_ext`, beta) and **Sphinx autodoc extension for deprecated classes** (`deprecate.docstring.sphinx_ext`, beta). ([#134](https://github.com/Borda/pyDeprecate/pull/134))
- **Live demo documentation** published to GitHub Pages — MkDocs demo, Sphinx demo, and portal landing page. ([#134](https://github.com/Borda/pyDeprecate/pull/134), [#137](https://github.com/Borda/pyDeprecate/pull/137))

### Fixed

- Fixed `getattr`/`setattr` string-literal calls (B009/B010) replaced with direct attribute access. ([#139](https://github.com/Borda/pyDeprecate/pull/139))
- Fixed proxy swap skipped correctly when `super().import_object()` returns `False` in the Griffe extension; empty `_proxy_doc` now delegates to `super().get_doc()` in the Sphinx extension. ([#139](https://github.com/Borda/pyDeprecate/pull/139))

______________________________________________________________________

## [0.6.0.post0] — 2026-03-14 — Deprecation Proxy for class/instances

### Changed

- **Softer class-deprecation fallback.** `@deprecated` applied directly to a class (Enum, dataclass, or plain class) now emits a `UserWarning` at decoration time and delegates to `deprecated_class()` internally, instead of raising `TypeError`. Code using the old pattern continues to work; the warning points to the recommended API. ([#132](https://github.com/Borda/pyDeprecate/pull/132))

## [0.6.0] — 2026-03-13

### Added

- **`deprecated_class()` and `deprecated_instance()` — full proxy support.** Enum, dataclass, and built-in types can now be wrapped in a transparent proxy. Attribute access, item access, method calls, and class behaviour all forward to the underlying type with a `FutureWarning` emitted on first access. ([#114](https://github.com/Borda/pyDeprecate/pull/114))
- **Correct `isinstance()` / `issubclass()` semantics on proxy classes.** `isinstance(x, proxy)` and `issubclass(Sub, proxy)` now work as expected — previously raised `TypeError`. Type checks do not consume the warning budget. ([#126](https://github.com/Borda/pyDeprecate/pull/126))

### Changed

- **`@deprecated` on a class raises `TypeError`.** Applying `@deprecated` directly to a class now raises `TypeError` at decoration time instead of silently misbehaving. Superseded in `v0.6.0.post0` by a `UserWarning` + delegation to `deprecated_class()`. Use `@deprecated_class()` for class-level deprecation. ([#120](https://github.com/Borda/pyDeprecate/pull/120))

### Deprecated

- **Audit API renamed for consistency.** Old names remain as `@deprecated` shims until v1.0. ([#125](https://github.com/Borda/pyDeprecate/pull/125))

  | Old name                       | New name                       |
  | ------------------------------ | ------------------------------ |
  | `find_deprecated_callables`    | `find_deprecation_wrappers`    |
  | `validate_deprecated_callable` | `validate_deprecation_wrapper` |
  | `DeprecatedCallableInfo`       | `DeprecationWrapperInfo`       |

- **`no_warning_call` renamed to `assert_no_warnings`.** The new name mirrors `assertWarns` / `assertRaises` from the standard library, making test intent immediately obvious. Old name kept as a deprecated alias until v1.0. ([#131](https://github.com/Borda/pyDeprecate/pull/131))

### Fixed

- **Cross-class method forwarding now fails at decoration time.** Passing a class as `target` on a non-`__init__` method previously silently forwarded `self` of the wrong type — always a runtime bug, never a valid pattern. The guard now raises `TypeError` at decoration time so the misconfiguration is caught immediately. ([#121](https://github.com/Borda/pyDeprecate/pull/121))
- **`find_deprecation_wrappers()` no longer reports false `invalid_args` for proxy objects.** The proxy `__call__` catch-all signature previously caused all `args_mapping` keys to be flagged as invalid; signature validation is now skipped for proxy objects. ([#124](https://github.com/Borda/pyDeprecate/pull/124))

______________________________________________________________________

## [0.5.0] — 2026-02-23 — Deprecation Lifecycle Management

### Added

- **`deprecate.audit` module — deprecation lifecycle management.** A dedicated module grouping all inspection and enforcement utilities, designed to be called from pytest or CI scripts. Requires the optional `[audit]` extra: `pip install pyDeprecate[audit]`. ([#111](https://github.com/Borda/pyDeprecate/pull/111))
- **`find_deprecated_callables()` / `validate_deprecated_callable()` — zero-impact wrapper detection.** Scans a module or package for `@deprecated` wrappers that have no real effect: invalid `args_mapping` keys, identity mappings, self-referencing targets, or missing version fields. Returns `DeprecatedCallableInfo` dataclasses. ([#72](https://github.com/Borda/pyDeprecate/pull/72))
- **`validate_deprecation_expiry()` — enforce removal deadlines in CI.** Scans a module or package and returns all wrappers whose `remove_in` version has been reached or passed. Auto-detects the installed package version. Integrate as a pytest fixture or CI step to prevent zombie code from shipping past its scheduled removal. ([#89](https://github.com/Borda/pyDeprecate/pull/89))
- **`validate_deprecation_chains()` — detect deprecated-to-deprecated forwarding.** Identifies wrappers whose `target` is itself a deprecated callable, forming chains that users traverse unnecessarily. Reports two chain kinds via the `ChainType` enum: `TARGET` (forwarding chain) and `STACKED` (composed argument mappings). ([#90](https://github.com/Borda/pyDeprecate/pull/90))

### Fixed

- **`@deprecated` wrappers now correctly handle var-positional Enum signatures.** A subtle edge case where callables with var-positional parameters in their Enum signature caused incorrect argument forwarding is now resolved. ([#104](https://github.com/Borda/pyDeprecate/pull/104))

______________________________________________________________________

## [0.4.0] — 2025-12-03 — Enhanced Documentation & Modernization

### Added

- **`update_docstring` parameter — automatic Sphinx deprecation notices.** Set `update_docstring=True` on `@deprecated` to automatically append a `.. deprecated::` reStructuredText block to the function's docstring. IDE tooltips and Sphinx-generated API docs show the notice without any manual edits. ([#31](https://github.com/Borda/pyDeprecate/pull/31))

### Changed

- **Deprecation warnings now use `FutureWarning` instead of `DeprecationWarning`.** `DeprecationWarning` is silenced by Python's default warning filters outside of test contexts, making it invisible to most end-users. `FutureWarning` is shown by default, ensuring callers actually see the migration message. ([#16](https://github.com/Borda/pyDeprecate/pull/16))
- **Minimum Python version raised to 3.9.** Python 3.8 reached end-of-life in October 2024. ([#73](https://github.com/Borda/pyDeprecate/pull/73))
- **License changed from MIT to Apache-2.0.**
- **Error messages now include the originating class or function name** for easier debugging when a mapping fails. ([#11](https://github.com/Borda/pyDeprecate/pull/11))

______________________________________________________________________

## [0.3.2] — 2021-06-11 — Support containing `kwargs` in target function

### Added

- **`target` functions using `**kwargs` are now supported.** Previously, forwarding to a target that accepted `**kwargs` and accessed them via `kwargs.get(...)` raised `TypeError` for unrecognised argument names. Extra arguments from the deprecated call are now forwarded correctly. ([#6](https://github.com/Borda/pyDeprecate/pull/6))

## [0.3.1] — 2021-05-31 — Fixed `void` typing

### Fixed

- **`void()` type annotation corrected to satisfy mypy.** The return type of `void()` is now properly annotated — IDE and type checker warnings about unused parameters in deprecated function bodies are suppressed correctly.

## [0.3.0] — 2021-04-21 — Conditional skip

### Added

- **`skip_if` parameter — conditional deprecation.** Pass a `bool` or a zero-argument callable returning `bool` to skip the warning and forwarding when a runtime condition is true. Useful for gating deprecation behaviour on package version checks or feature flags. ([#4](https://github.com/Borda/pyDeprecate/pull/4))

______________________________________________________________________

## [0.2.0] — 2021-03-29 — Improved self arg deprecations

### Added

- **`target=True` — self-deprecation mode.** Deprecate and remap arguments within the same function without forwarding to a separate callable. Use with `args_mapping` to rename a parameter while keeping the function body intact. ([#3](https://github.com/Borda/pyDeprecate/pull/3))
- **`void()` helper.** Accepts any arguments and returns `None`. Silences IDE "unused parameter" warnings in deprecated function bodies where the body is never reached.
- **`no_warning_call()` context manager.** Assert that a block of code raises no deprecation warning — useful for verifying that new API paths are clean in tests. Renamed to `assert_no_warnings()` in v0.6.0. ([#2](https://github.com/Borda/pyDeprecate/pull/2))
- **Stacked `@deprecated` decorators.** Multiple `@deprecated(True, ...)` decorators can be stacked on the same function for multi-hop argument migrations across versions, each with independent warning counts and version metadata.

______________________________________________________________________

## [0.1.1] — 2021-03-21 — Allow infinite warning

### Added

- **`num_warns=-1` — always-on warnings.** Setting `num_warns` to `-1` causes the deprecation warning to fire on every call rather than stopping after N times.
- **`target=None` — warn-only mode.** The original function body still executes; `@deprecated` adds only a warning with no call forwarding. Useful when you want to signal deprecation without changing any call behaviour.

## [0.1.0] — 2021-03-20 — Initial release

### Added

**Core decorator & forwarding**

- **`@deprecated(target=callable)` decorator.** Marks a function as deprecated and automatically forwards all calls — including argument mapping — to a replacement function. The deprecated function body is never executed when `target` is a callable.
- **Automatic argument mapping.** Positional arguments are resolved to keyword arguments and forwarded to the target's signature. `args_mapping` renames (`{"old": "new"}`) or drops (`{"old": None}`) individual arguments during forwarding.
- **`args_extra` — inject additional kwargs into the target call.** Pass a `dict` of extra keyword arguments to merge into every forwarded call. Useful for providing default values or adapter arguments that the deprecated API never accepted.

**Warning controls**

- **Configurable warning count (`num_warns`).** Warnings fire once per function by default; set to any positive integer to limit the total count per function lifetime.
- **Custom warning message template (`template_mgs`).** Format string with `%(source_name)s`, `%(target_path)s`, `%(deprecated_in)s`, `%(remove_in)s`, and `%(argument_map)s` placeholders.
- **Custom warning stream (`stream`).** Route warnings to `logging.warning`, `warnings.warn`, or any callable.
