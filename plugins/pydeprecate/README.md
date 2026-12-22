# pyDeprecate plugin for coding agents

Skills for Codex and Claude Code that teach an agent to deprecate Python APIs with [pyDeprecate](https://github.com/Borda/pyDeprecate) the way the library expects, to check deprecations that already exist, and to retire them on time.

## What it does

| Skill | Use it to | Not for |
| -- | -- | -- |
| `sunset` | Scan a project for hand-written deprecations and convert them, or add a requested deprecation with explicit versions | Removing expired code, upgrading dependencies |
| `audit` | Review existing pyDeprecate wrappers for wrong mappings, chains, expired code and policy breaks, fix the confirmed findings and wire the audit into pre-commit, CI or pytest | Adding new deprecations |
| `prune` | Remove or preview the compatibility that is due by a given release | Deleting arbitrary files or dependencies |
| `compat-check` | Decide, before keeping an old form working, whether compatibility is owed at all: only what already shipped or is already stored | Implementing a requested deprecation |

Invoke them as `$pydeprecate:sunset` and so on in Codex, or `/pydeprecate:sunset` in Claude Code. Name the skill in the request: in an earlier run, with a prompt that did not name it, the agent did not pick `sunset` by itself in any of 8 sessions.

## Scope and purpose

- **Purpose:** an agent that has not seen pyDeprecate writes plausible code that is wrong in ways a caller notices: a warning that never fires or fires on every call, a lost default, a version typed into the message, a notice on an empty function, a replacement that is itself deprecated. The skills carry the rules that prevent this, so that the result does what the request says.
- **Scope:** Python projects, pyDeprecate `>=0.13` (the three most recent minor releases and the development line). The skills check `deprecate.__version__` first and carry since-notes for newer identifiers. `compat-check` reads only the repository and its releases and works without pyDeprecate installed.
- **Out of scope:** other languages, deprecation policy decisions that belong to the maintainers (which release removes what), and anything the request does not ask for.
- **Source of truth:** `docs/llms.txt` and the repository's `AGENTS.md` outrank the skills; the skills are a separately installed copy that can lag the library. See the project README for install and update commands.

## Benchmark

Each session gives a small model code and a request in a sandboxed folder, with the answer hidden. The result is graded by running it: return values, warnings, warning counts, categories, versions and defaults, called the way old and new callers call it, in a sandbox without network or writes. Bad patterns and `pydeprecate check` on the result are counted as well.

- **Model and package:** Claude Haiku 5.5 (the lowest tier, where weak guidance shows first) and a pyDeprecate 0.16.0 development build
- **Arms:** no plugin, plugin 0.8.1, and this plugin (0.9.0)
- **Sessions:** 8 per batch and arm; 12 `sunset` batches (11 known and 1 held-out) and 9 `audit` batches (8 known and 1 held-out)
- **Held-out:** written after the last edit and not seen before the run
- **No plugin:** the same prompts without a skill named

| Skill | Cases | No plugin, checks passed | Plugin 0.8.1, checks passed | This plugin, checks passed | This plugin minus no plugin, 90% range (points) |
| -- | -- | -- | -- | -- | -- |
| `sunset` | known | 979/1256 (77.9%) | 987/1256 (78.6%) | 1200/1256 (95.5%) | +17.6 (+14.7 to +20.6) |
| `sunset` | held-out | 81/104 (77.9%) | 68/104 (65.4%) | 101/104 (97.1%) | +19.2 (+9.6 to +29.8) |
| `audit` | known | 542/568 (95.4%) | 542/568 (95.4%) | 556/568 (97.9%) | +2.5 (+1.4 to +3.5) |
| `audit` | held-out | 94/96 (97.9%) | 92/96 (95.8%) | 96/96 (100%) | +2.1 (0.0 to +4.2) |

| Skill | Measure | No plugin | Plugin 0.8.1 | This plugin |
| -- | -- | -- | -- | -- |
| `sunset` | Bad patterns per session | 4.28 | 7.73 | 0.44 |
| `sunset` | Results on which `pydeprecate check` exits 0 | 43 of 96 | 26 of 96 | 96 of 96 |
| `audit` | Bad patterns per session | 2.62 | 2.25 | 0.00 |
| `audit` | Repairs on which `pydeprecate check` exits 0 | 12 of 32 | 31 of 32 | 32 of 32 |
| `audit` | Review sessions that fired a live effect, such as an import with side effects | 10 of 32 | 9 of 32 | 0 of 32 |

How to read it:

- **Where the gain is:** on `sunset`, in the quality of the wrappers (bad patterns, a clean `pydeprecate check`) and in the share of checks passed; on `audit`, in not firing live effects and in cleaner repairs. The `audit` check shares are already high without a plugin, so the range there is small.
- **Plugin 0.8.1 is not better than no plugin on checks:** on `sunset` it is level on known cases and 12.5 points lower on the held-out batch (range −24.0 to −1.0). The gains belong to this version.
- **No proof of better than before the merge:** against the calibrated text from before the merge with `main`, no gain is proven and no loss was found; the pull request that added this plugin lists those comparisons.
- **Not measured:** `prune` and `compat-check` have no cases yet.
- **Limits:** one model, one prompt style, cases written on the maintainer's side, sessions that shared one temporary folder, and no-plugin sessions that ran later than the others, in one block. The numbers hold for that setup and say that no loss was found, not that every agent will do better. Rare faults stay invisible at 8 sessions.

## Calibrate a change

A change to a `SKILL.md` is measured against a hidden answer, old text against new, before it ships; the steps and the advisory gate are in [`plugins/AGENTS.md`](../AGENTS.md). The changelog of this plugin is [`CHANGELOG.md`](CHANGELOG.md).
