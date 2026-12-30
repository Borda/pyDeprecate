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
- **Scope:** Python projects, pyDeprecate `>=0.14` (the three most recent minor releases and the development line). The skills check `deprecate.__version__` first and carry since-notes for newer identifiers. `compat-check` reads only the repository and its releases and works without pyDeprecate installed.
- **Out of scope:** other languages, deprecation policy decisions that belong to the maintainers (which release removes what), and anything the request does not ask for.
- **Source of truth:** `docs/llms.txt` and the repository's `.github/CONTRIBUTING.md` and `AGENTS.md` outrank the skills; the skills are a separately installed copy that can lag the library. See the project README for install and update commands.

## Benchmark

Each session gives a small model code and a request in a sandboxed folder, with the answer hidden. The result is graded by running it: return values, warnings, warning counts, categories, versions and defaults, called the way old and new callers call it, in a sandbox without network or writes. Bad patterns and `pydeprecate check` on the result are counted as well.

- **Model and package:** Claude Haiku 5.5 (the lowest tier, where weak guidance shows first) and pyDeprecate v0.17.0 as prepared for release
- **Arms:** this plugin (0.12.1), the last calibrated plugin (0.9.0), and what users of the previous release had: plugin 0.6.7 for `sunset`, and no plugin for `audit`, which 0.6.7 did not contain yet
- **Sessions:** 8 per batch and arm; 14 `sunset` batches (13 known and 1 held-out) and 11 `audit` batches (10 known and 1 held-out); 728 sessions in total with the repeats and confirmations, none void
- **Held-out:** written after the last edit and not seen before the run

| Skill | Cases | Before, checks passed | Plugin 0.9.0, checks passed | This plugin, checks passed | This plugin minus before, 90% range (points) | This plugin minus 0.9.0, 90% range (points) |
| -- | -- | -- | -- | -- | -- | -- |
| `sunset` | known | 1155/1456 (79.3%) | 1376/1456 (94.5%) | 1385/1456 (95.1%) | +15.8 (+13.7 to +18.0) | +0.6 (-0.6 to +1.9) |
| `sunset` | held-out | 69/104 (66.3%) | 99/104 (95.2%) | 102/104 (98.1%) | +31.7 (+26.9 to +36.5) | +2.9 (0.0 to +5.8) |
| `audit` | known | 711/768 (92.6%) | 752/768 (97.9%) | 749/768 (97.5%) | +4.9 (+1.7 to +8.5) | -0.4 (-1.4 to +0.7) |
| `audit` | held-out | 119/120 (99.2%) | 116/120 (96.7%) | 119/120 (99.2%) | 0.0 (-1.7 to +1.7) | +2.5 (0.0 to +5.0) |

"Before" is plugin 0.6.7 for `sunset` and no plugin for `audit`.

| Skill | Measure | Before | Plugin 0.9.0 | This plugin |
| -- | -- | -- | -- | -- |
| `sunset` | Bad patterns per session | 6.80 | 0.47 | 0.58 |
| `sunset` | Results on which `pydeprecate check` exits 0 | 34 of 112 | 112 of 112 | 111 of 112 |
| `audit` | Bad patterns per repair session | 2.20 | 0.00 | 0.00 |
| `audit` | Repairs on which `pydeprecate check` exits 0 | 20 of 40 | 40 of 40 | 40 of 40 |
| `audit` | Review sessions that fired a live effect, such as an import with side effects | 10 of 40 | 0 of 40 | 1 of 40 |

**Gate: neither skill passes the advisory gate** in [`plugins/AGENTS.md`](../AGENTS.md), although every range above is within its limits and no single check was confirmed as worse. One rare fault in each skill decides that:

- **`sunset`, a silent wrong result:** when one argument was renamed twice, 1 of 8 sessions stacked the two decorators in the wrong order, and it came back in 1 of 8 fresh sessions. A caller who uses the oldest name then gets a wrong value without a hint. No session of plugin 0.6.7 or 0.9.0 did it. The skill has no rule for the order yet: put the decorator of the oldest rename on top, and call the function with every old name.
- **`audit`, a live effect in a review:** 1 session ran `pydeprecate status` without the `--exclude` that the skill asks for on every command, and so imported a module with a side effect. The session reported it.

How to read it:

- **Where the gain is:** on `sunset`, in the share of checks passed and in the quality of the wrappers; on `audit`, in fewer live effects, cleaner repairs and the checks on known cases. Against 0.9.0 no range is wholly above zero, so the newer text is neither better nor worse by these numbers.
- **What the remaining misses are:** mostly a notice with a hand-written call of the replacement. The caller gets the right result, but the audit cannot name the replacement.
- **One batch was repeated:** the request of the `audit` batch about a pytest gate contradicted itself, so it was corrected and run again for all arms. The numbers use the repeat.
- **`sunset` without any plugin** was last measured with 0.9.0 on a smaller set: 77.9% of the known checks passed without it and 95.5% with it.
- **Not measured:** `prune` and `compat-check` have no cases yet.
- **Limits:** one model, one prompt style, cases written on the maintainer's side by an author who also wrote part of the skill text, and sessions that shared one temporary folder. The numbers hold for that setup, not for every agent. Rare faults stay invisible at 8 sessions.

## Calibrate a change

A change to a `SKILL.md` is measured against a hidden answer, old text against new, before it ships; the steps and the advisory gate are in [`plugins/AGENTS.md`](../AGENTS.md). The changelog of this plugin is [`CHANGELOG.md`](CHANGELOG.md).
