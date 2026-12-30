# Changelog

All notable changes to the `pydeprecate` coding-agent plugin (the `sunset`, `audit`, `prune` and `compat-check` skills) are listed here. The plugin `version` follows its own cadence, independent of the `pyDeprecate` package version. The plugin is installed from the repository and has no release tags, so each entry carries the date it landed on `main`. `compatible_package_version` is the package support window the skills are verified against.

## [0.12.1] - 2026-12-29

### Fixed

- `compat-check` searches released tags and the default branch across the whole repository, from any directory.
- `sunset`: which releases take `attrs_mapping` on a wrapped object, with a deprecated property before v0.16, and that a `__setstate__` override that references `super().__setstate__` receives the new field names.

### Changed

- The README has the calibration scores of this version on pyDeprecate v0.17.0, with the two rare faults that keep `sunset` and `audit` from passing the advisory gate.

## [0.12.0] - 2026-12-29

### Added

- `sunset` checks whether imports are safe. `prune` checks nested classes and star imports before removing a name.

### Changed

- The skills support pyDeprecate since v0.14 and document the v0.17 audit and migration behavior.

## [0.11.0] - 2026-12-28

### Added

- `audit` names `audit_deprecations` (since pyDeprecate v0.17) as the one-call Python audit and as the pytest gate, with `pydeprecate all` for older releases.

## [0.10.0] - 2026-12-24

### Added

- `sunset` recommends `deprecated_fields` for renamed instance fields since pyDeprecate v0.17 and keeps the separate steps for older releases.
- `audit` groups constructor, pickle and attribute findings by field declaration. `prune` asks about stored pickles and picks the due decorator in a stack before retiring it.

## [0.9.0] - 2026-12-22

### Added

- A `README.md` with the purpose, scope and a benchmark against no plugin.
- `sunset`:
  - A section on declaring a deprecation instead of imitating a warning: what to wrap, where versions live, what a custom template must say and which target to name.
  - `pydeprecate check` after every conversion.
- `audit`:
  - A decision on import safety before the first scan, with exclusions since v0.16 and no import in case of doubt.
  - A list of mistakes that no audit rule reports, and the number of hand-written deprecations outside the audit.
  - A comparison of calls around every repair.

### Changed

- `sunset`, choosing the form:
  - Forwarding stubs repeat the old signature instead of `*args, **kwargs`.
  - The rule on old defaults is corrected for renamed arguments and replaced classes.
  - A default that differs from the replacement's keeps `target=` for an argument that keeps its name.
  - Guidance for properties, generators, methods, warn-only classes, fixed arguments, renamed attributes and replaced constants.
- `sunset`, scanning and planning:
  - A scan covers the project's own deprecation helpers and the contributor guides that prescribe them.
  - Conditions that no wrapper can express are reported as `keep`.
  - When a request needs no further confirmation.
  - Versions: which removal release to pick without a documented cadence, and which versions a converted deprecation keeps.
- `audit`:
  - A repaired argument mapping brings the dropped name back, so that old calls bind again.
  - The install check looks at `deprecate` only and never imports the scanned package before the import decision.
  - A plain data `target` sends reads to the replacement's values, so a replacement with other values keeps the old object and gets a `message_template`.
- `prune`:
  - Callers moved off a wrapper keep the values that reached the target.
  - A request that already confirms the removal set is not asked again.

## [0.8.1] - 2026-12-21

### Changed

- `audit`: cross-check public aliases of private definitions, members omitted from custom directory listings, methods of classes deprecated in place, nested classes, subdirectories without package initializers and inner schedules in decorator stacks; an outer deadline never proves an inner layer passed.
- `audit`, `sunset`: check star-imported wrapped objects at the call, and note that development builds scan one level of public nested plain classes.
- `sunset`: per-kind `min-grace` windows are marked unreleased, with the allowed kinds, defaults and the instance opt-out.
- `sunset`: list surviving exports in `__all__` for in-place module removals.
- Test guidance: rename checks, deletion refused by a descriptor, constant `skip_if` inside context-manager blocks, warning-counter semantics and empty callable collectors.

## [0.8.0] - 2026-12-11

### Added

- `compat-check` skill: before an agent changes a signature or data format, or adds a shim, alias, fallback or type coercion, it checks that the old form is in a release. Code that never shipped is changed in place.

### Changed

- `sunset`: confirm the old API shipped before deprecating it; a scan candidate that is in no release is reported as `needs decision`.
- `audit`: a wrapper whose old name is not found in any release is listed with a question about outside use.

## [0.7.3] - 2026-12-03

### Changed

- `sunset`: how to move a module with typed re-exports and `deprecated_module(target=...)`, when to keep the star import for type checkers only, and when to define `__all__` by hand.

## [0.7.2] - 2026-12-02

### Changed

- `audit`: `min-grace` takes a table of windows per kind since pyDeprecate v0.17, and one window for every kind before.

## [0.7.1] - 2026-11-30

### Fixed

- `audit`: `--report-json FILE` is marked as available since v0.15, with console findings and gap lines as the fallback before v0.15.

## [0.7.0] - 2026-11-29

### Added

- `audit` skill: audit a project's existing pyDeprecate wrappers for misconfiguration, chains, expired code and policy violations, fix the findings the user confirms, and wire the audit into pre-commit, GitHub Actions or pytest. It runs the import-mode and `--static` CLI audits, reads gaps and the `--report-json` record, and never turns a gap or a finding green with `--exit-zero`, `--ignore`, `--baseline` or a changed deadline.

## [0.6.7] - 2026-11-19

### Changed

- `sunset`: `as_exceptions()` carries a since-note for v0.15 instead of the "UnReleased helper" wording, now that the release is out.
- `sunset` and `prune`: long paragraphs and numbered steps are split into short bullet lines with one idea each, so the steps read as a checklist. The layout and wording change; the steps keep their order.
- `sunset` and `prune`: release references carry a `v` prefix and read "since vX" for availability that continues and "before vX" for older releases.
- `sunset` and `prune`: the CLI, policy and status commands need `pyDeprecate[audit]`.

## [0.6.1] - 2026-11-12

### Changed

- `sunset`: describe the static policy fallback and its coverage limits when the consumer package cannot be imported, and gate the fallback on `pydeprecate policy --help` listing `--static`.

## [0.6.0] - 2026-11-11

### Added

- `sunset` (the skill that deprecates an API) now covers deprecating an object or constant with `deprecated_instance(old_obj, target=new_obj, ...)`: the old name keeps warning while it serves the replacement. This needs pyDeprecate v0.16; on older releases the skill tells the agent to wrap the replacement itself. Its `message-required` note now says a data replacement needs a `message_template` (or an `attrs_mapping`).

## [0.5.3] - 2026-11-09

### Changed

- `compatible_package_version` raised from `>=0.11` to `>=0.12` for the pyDeprecate v0.15 release; the `message_template` since-note is dropped, and the `as_exception` and static-checker notes now name v0.12-v0.13 as the releases without an equivalent.

## [0.5.1] - 2026-10-29

### Fixed

- `sunset`: block-scoped fatal handling no longer describes `as_exceptions()` as enabling the process-wide switch; it now says the call makes deprecations fatal for the block and restores the previous setting on exit, matching the per-thread and per-task scope.

## [0.5.0] - 2026-10-16

### Added

- `sunset`: guidance for the scoped `deprecate.as_exceptions()` context manager, with a `hasattr` fallback to `AS_EXCEPTIONS` for installed releases that lack it.

## [0.4.0] - 2026-10-02

### Added

- `sunset`: note that type checkers and IDEs flag a deprecation only through `warnings.deprecated` or `typing_extensions.deprecated`, and how to add editor support alongside pyDeprecate's decorators.

## [0.3.0] - 2026-09-30

### Added

- `sunset`: opt-in fatal deprecations with `as_exception=True` (since pyDeprecate v0.14) for the final release before removal.

### Changed

- `compatible_package_version` raised from `>=0.10` to `>=0.11`; the `message_template` guidance gained a since-note (`template_mgs` on v0.11).

## [0.2.0] - 2026-09-18

### Added

- `sunset`: read the project's `[tool.pydeprecate.policy]` table before choosing `deprecated_in` and `remove_in`, present the derived versions for confirmation, and verify with `pydeprecate policy`.

## [0.1.0] - 2026-09-17

### Added

- Initial release for Claude Code and Codex: the `sunset` skill (add a deprecation) and the `prune` skill (retire compatibility due by a given release).
