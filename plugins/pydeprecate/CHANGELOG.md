# Changelog

All notable changes to the `pydeprecate` coding-agent plugin (the `sunset`, `audit`, `prune` and `compat-check` skills) are listed here. The plugin `version` follows its own cadence, independent of the `pyDeprecate` package version. The plugin is installed from the repository and has no release tags, so each entry carries the date it landed on `main`. `compatible_package_version` is the package support window the skills are verified against.

## [0.8.1] - 2026-12-16

### Changed

- `sunset`: new section on declaring a deprecation on the API callers use. Versions live only in `deprecated_in` and `remove_in`, templates use placeholders, and empty functions or placeholder objects are not wrapped to act as notices.
- `sunset`: templates keep the deprecated name and the removal release, targets are names callers may import, stubs repeat the old signature with an empty body, a renamed argument stays in the signature, and `message_template` is spelled so the static scan can read it.
- `sunset`: `pydeprecate check` runs after every conversion.
- `sunset`: a scan also covers the project's own deprecation helpers and the contributor guides that prescribe them.
- `sunset`: a warning that depends on an argument's value or type, the current instance's state or an omitted default is reported as `keep`, because no wrapper can express it; a condition on global state uses `skip_if`.
- `sunset`: states the decorator order for properties, the warn-only form for a class, when to keep the old data of a replaced constant, which removal release to pick without a documented cadence, and that a converted deprecation keeps its announced versions.
- `sunset`: says which constructor default applies when a class is replaced, how to keep the old one, which form covers each use of a renamed attribute, when a generator or method can forward, how to fix an argument's value, and to name a wrapped object.
- `sunset`: corrects the rule on old defaults, which a renamed argument does not keep when the replacement has its own.
- `prune`: callers moved off a forwarding wrapper keep the defaults that wrapper passed.
- `sunset`, `prune`: a request that already confirms the set no longer needs a second confirmation.
- `audit`: lists mistakes no audit rule reports: versions typed into `message_template`, templates without the name or the removal release, notice-only wrappers, private targets shown to callers and catch-all stubs. It also counts hand-written deprecations that stay outside the audit.

## [0.8.0] - 2026-12-10

### Added

- `compat-check` skill: before an agent changes a signature or data format, or adds a shim, alias, fallback or type coercion, it checks that the old form is in a release. Code that never shipped is changed in place.

### Changed

- `sunset`: confirm the old API shipped before deprecating it; a scan candidate that is in no release is reported as `needs decision`.
- `audit`: a wrapper whose old name is not found in any release is listed with a question about outside use.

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

- `sunset` (the skill that deprecates an API) now covers deprecating an object or constant with `deprecated_instance(old_obj, target=new_obj, ...)`: the old name keeps warning while it serves the replacement. This needs pyDeprecate 0.16; on older releases the skill tells the agent to wrap the replacement itself. Its `message-required` note now says a data replacement needs a `message_template` (or an `attrs_mapping`).

## [0.5.3] - 2026-11-09

### Changed

- `compatible_package_version` raised from `>=0.11` to `>=0.12` for the pyDeprecate 0.15 release; the `message_template` since-note is dropped, and the `as_exception` and static-checker notes now name 0.12-0.13 as the releases without an equivalent.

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

- `sunset`: opt-in fatal deprecations with `as_exception=True` (since pyDeprecate 0.14) for the final release before removal.

### Changed

- `compatible_package_version` raised from `>=0.10` to `>=0.11`; the `message_template` guidance gained a since-note (`template_mgs` on 0.11).

## [0.2.0] - 2026-09-18

### Added

- `sunset`: read the project's `[tool.pydeprecate.policy]` table before choosing `deprecated_in` and `remove_in`, present the derived versions for confirmation, and verify with `pydeprecate policy`.

## [0.1.0] - 2026-09-17

### Added

- Initial release for Claude Code and Codex: the `sunset` skill (add a deprecation) and the `prune` skill (retire compatibility due by a given release).
