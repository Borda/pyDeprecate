---
description: Coding-agent guide for pyDeprecate imports, migration recipes, anti-patterns, and links to llms.txt and llms-full.txt.
---

<a id="coding-agent-recipes"></a>

# Agent recipes

This page is for coding assistants that need to add a correct deprecation cycle to Python code.

## Install the coding-agent plugin

The repository contains a `pydeprecate` plugin with the same skills for Codex and Claude Code. It is available from the repository's default branch (early, pre-1.0). It is separate from the `pyDeprecate` library, and `pip` does not install agent skills.

Install from GitHub:

```bash
# Codex
codex plugin marketplace add Borda/pyDeprecate
codex plugin add pydeprecate@pydeprecate

# Claude Code
claude plugin marketplace add Borda/pyDeprecate
claude plugin install pydeprecate@pydeprecate
```

For local development or unpublished changes, run these commands from the repository root with `.` instead of `Borda/pyDeprecate` in the marketplace-add command. The plugin-install command stays the same.

The plugin provides `$pydeprecate:sunset`, `$pydeprecate:audit`, `$pydeprecate:prune` and `$pydeprecate:compat-check` in Codex, and `/pydeprecate:sunset`, `/pydeprecate:audit`, `/pydeprecate:prune` and `/pydeprecate:compat-check` in Claude Code.

You rarely need to call `compat-check` yourself. The agent can pick it up when a request changes a signature or data format, so it **does not add backward compatibility for code that never shipped**.

| Request                            | Required inputs                                                           | Example                                                                      |
| ---------------------------------- | ------------------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| `sunset` implements a deprecation. | It requires package or module scope plus `deprecated_in` and `remove_in`. | “Sunset `parse_config` in `acme.parsers`, deprecated_in=1.4, remove_in=2.0.” |
| `audit` checks existing wrappers.  | It requires package or module scope only.                                 | “Audit the deprecations in `acme.parsers` and list what is misconfigured.”   |
| `prune` removes compatibility.     | It requires scope plus the target release only.                           | “Prune compatibility due by target release 2.0 from `acme.parsers`.”         |
| `compat-check` guards a change.    | It needs no inputs; it compares with your supported releases.             | “Change the model spec format in `acme.models`.”                             |

Preview remains read-only. A removal plan requires an explicit release deadline: `remove_in <= target release` under PEP 440.

!!! note "Release-candidate preparation"

    A plan also includes a `remove_in` whose base release equals an explicitly requested RC target (`2.0rc1` for `remove_in="2.0"`). This applies only when the user is preparing that final release.

The plan keeps surviving functions or classes available for argument and attribute compatibility, and leaves incomplete scans unresolved. Use the consumer project's installed `pyDeprecate` with `[audit]` for expiry and version-based policy checks. On Python 3.9–3.10, any audit that reads project settings from TOML also needs `tomli`, which `[audit]` supplies.

The plugin source lives under `plugins/pydeprecate/`: `.codex-plugin/plugin.json`, `.claude-plugin/plugin.json`, `skills/sunset/SKILL.md`, `skills/audit/SKILL.md`, `skills/prune/SKILL.md`, and `skills/compat-check/SKILL.md`.

The two main skills are measured with a small model, Claude Haiku 5.5, on tasks with a hidden answer. For the v0.17.0 release, results written with `sunset` pass **95% of the known checks** and 98% of the checks on unseen tasks; with the plugin of the previous release it was 79% and 66%. Results written with `audit` pass 98% and 99%, against 93% and 99% without a plugin. An agent still makes a rare mistake, so review its change as you would any other: when one argument was renamed twice, call the function once with *every* old name. The [benchmark section of the plugin README](https://github.com/Borda/pyDeprecate/blob/main/plugins/pydeprecate/README.md#benchmark) has the full tables, the faults that were found and the limits of the method.

For adoption scans, ask:

> “Scan `src/acme` for deprecation decorators, warnings, aliases, and shims; suggest supported pyDeprecate conversions without editing.”

The scan verifies installed or explicitly identified release support and returns `convert`, `keep`, or `needs decision`. It does not force dependencies or convert operational warnings. PEP 702 static-checker behavior is not equivalent merely because runtime metadata looks similar.

For audits of deprecations a project already declares, ask:

> “Audit `src/acme` with pyDeprecate and list what is misconfigured, chained, expired or badly scheduled; do not edit.”

The audit skill runs the CLI audits, reads every gap, and returns findings by rule, with their source location where one exists (`deprecated_instance` objects have none). It edits only after you confirm a fix list, and it adds pre-commit, GitHub Action or pytest gates only when asked. Run the following command only when it is safe to execute the package and submodule initializers. The temporary directory holds the report, while import-time code runs in the current environment. The command uses options available since v0.16.

```bash
report_dir="$(mktemp -d)" &&
    pydeprecate all src/acme --version 2.0 --gate=policy --strict --report-json "$report_dir/audit.json"
```

Verify the current run produced a parseable report before reading it. Check active and suppressed findings as well as gaps. Since v0.16, when imports are unsafe or dependencies are unavailable, `pydeprecate expiry --static` and `pydeprecate policy --static` read source without running initializers. Report that wrapper configuration and chains still need the import-mode `check` and `chains` commands. On older releases, report unavailable checks and describe any source-only coverage as incomplete. See [CLI static mode](../audit/cli.md#static-mode).

## Add pyDeprecate to your project's agent instructions

Paste this block into the project's `AGENTS.md`, `CLAUDE.md` or the equivalent file, so every coding assistant that works on the repository deprecates the same way.

```markdown
## Deprecations

- Keep backward compatibility only for what already shipped in a release we still support (fetch tags first). If there are signs that stored data or a deployment uses the old form, or you cannot tell whether it was released, ask. Otherwise, if no supported release contains it, change it in place: no shim, alias, fallback or type coercion.
- Deprecate public APIs with pyDeprecate (`pip install pyDeprecate`, `from deprecate import deprecated`). Do not hand-write `warnings.warn` forwarding shims.
- Always pass `deprecated_in`, `remove_in` and an explicit `target`. For a function, that is the replacement callable, `TargetMode.NOTIFY` or `TargetMode.ARGS_REMAP`; for a module move, it is the replacement module. The exception is `deprecated_fields` (since v0.17), which takes no `target` because its mapping names the new field.
- Pick the decorator for each case from https://borda.github.io/pyDeprecate/llms.txt.
- After a change that touches deprecations, run `pydeprecate all src/acme --gate=policy --strict` and fix every finding. Never suppress one with `--exit-zero` or `--ignore`. The command imports the package and runs its module-level code; if imports are unsafe, first check the installed version with `python -m pip show pyDeprecate`. Only on v0.16 or later, run `pydeprecate expiry src/acme --static` and `pydeprecate policy src/acme --static`. On older or unknown versions, inspect source files only. Report which checks you could not run.
```

Replace `src/acme` with your package path. The last line needs `pip install 'pyDeprecate[audit]'` in the environment where the agent runs.

## Rules for agents

- Install package: `pyDeprecate`.
- Import package: `deprecate`.
- Prefer `@deprecated(target=new_callable)` for callable renames.
- Prefer `TargetMode.ARGS_REMAP` for argument renames or removals.
- Prefer `deprecated_class` for class renames.
- Prefer `deprecated_instance` for object aliases.
- Always include `deprecated_in`, `remove_in`, and a migration message when available.

## Function rename

```python
from deprecate import deprecated


def detect_objects(value: int) -> int:
    return value + 1


@deprecated(target=detect_objects, deprecated_in="1.2", remove_in="2.0")
def detect(value: int) -> int:
    pass  # body never runs — pyDeprecate intercepts all calls before reaching here
```

## Argument rename

```python
from deprecate import TargetMode, deprecated


@deprecated(
    target=TargetMode.ARGS_REMAP,
    args_mapping={"old": "new"},
    deprecated_in="1.2",
    remove_in="2.0",
)
def api(*, new: str) -> str:
    return new


print(api(old="demo"))
```

<details>
  <summary>Output: <code>api(old="demo")</code></summary>

```
demo
```

</details>

## Anti-patterns

- Do not write `import pydeprecate` in Python code.
- Do not use `target=True` for argument remapping.
- Do not use `target=None` for warning-only behavior.
- Do not call the replacement function manually inside the deprecated function body when pyDeprecate is already forwarding.

## Agent context files

- [llms.txt](https://borda.github.io/pyDeprecate/llms.txt)
- [llms-full.txt](https://borda.github.io/pyDeprecate/llms-full.txt)
