# Agent instructions for `plugins/`

These rules add to the root `AGENTS.md`, which wins on any conflict. They cover changes to the skills under `plugins/pydeprecate/`. This file is for contributors and is not part of the installed plugin.

## Calibrate a skill change

A skill is code that a model runs. Reading it shows what it says, not what an agent does with it, so a change to its guidance is measured: a low-tier model gets the plugin and a task, and its result is compared with a known answer.

**When:** a change to the guidance in a `SKILL.md`, or to the part of `docs/llms.txt` a skill relies on. Skip it for typos, formatting, the changelog and version fields.

### Cases

- Take them from `tests/collections/`: the wrappers there are the ground truth, and the test suite says how they must behave.
- Leave out fixtures that are wrong on purpose, such as misconfigured wrappers, call cycles and missing versions. An agent should refuse those, so copying them is no success.
- Build each case from three parts:
  - **Plain source:** the code before the deprecation, with a real body. Remove decorators, `deprecate` imports, helper constants and hints in docstrings, and use neutral names.
  - **Request:** what a maintainer would ask for, in plain words with versions. Never name a pyDeprecate argument or mode.
  - **Reference:** the ground truth under the neutral names. It stays hidden.
- Keep two sets. **Known** cases may guide the wording of a skill. **Held-out** cases are written after the last edit and use other code. Once a held-out result leads to another edit, that batch becomes known and the final text needs a fresh one.

### Shield the answer

- Start every session in its own directory outside the repository, with only the plugin under test loaded. No user settings, no `AGENTS.md` or `CLAUDE.md`, no other plugins.
- Deny reads of the repository, the references, the graded suites and the other transcripts, for the file tools and for the shell. Prove the block with one trial session first.
- Install the package from a clean export (`git archive`), never from the working tree: a leftover `build/` folder ships old modules. Compare the installed files with `src/`.
- Point `PATH` and `VIRTUAL_ENV` at that environment.
- Keep the full transcript of every run and search it for the denied paths. Void a run that saw an answer or could not import the package, say so, and repeat it. Void by this rule only, never because of a low score.

### Compare

- **Arms:** the plugin on the base branch and the changed plugin. Add a run without a plugin when the question is what the plugin is worth.
- Everything else is equal: model, prompt, code, environment, and at least 3 runs per batch and arm. One run proves nothing.
- Use the lowest model tier. Guidance that works there works for stronger models; the reverse does not hold.

### Grade

- **Prove the grader before the first run:** the reference must pass and the plain source must fail. Explain every exception.
- Grade what the request promises: the result, who is warned, how often, the versions, and whether the audit names the replacement. Accept every correct spelling.
- Run the existing tests with the candidate in place as a second signal. Many of them pin wording, so a failure there is a question and not a verdict.
- Sort each miss before changing anything:
  - **Skill gap:** fix the skill with a general rule, and check that rule on every supported release. Never copy a case into the skill.
  - **Unclear request:** fix the request and repeat all arms.
  - **Grader or environment error:** fix it, prove the grader again and regrade all arms.
  - **Package defect:** report it. Do not teach the skill to hide it.

## With every pyDeprecate release

A release can add capabilities, change behaviour or make a workaround needless, so every plugin here and every skill in it is updated and calibrated again before the release ships. This also applies when no skill text has changed since the last one.

1. List what is new or different from the package `CHANGELOG.md` since the release of the last calibration.
2. Update every skill to it, after `docs/llms.txt`: use the new capability where it is the better answer, with its since-note, and drop workarounds and limits that no longer hold.
3. Add a known case for each new capability, and write a new held-out batch.
4. Calibrate every skill on the package that is about to ship. The base is the plugin of the previous release, and the gate below applies.
5. Check each changed rule on the oldest release that `compatible_package_version` still covers.
6. Bump the plugin `version` when a skill changed and `compatible_package_version` as the root `AGENTS.md` says, and put the result table in the release pull request.

So far only `sunset` has cases. `audit`, `prune` and `compat-check` need their own before they can be calibrated; until then say in the release pull request that they were not.

## Gate

The gate is **advisory** until the runner and its cases are in this repository. Until then the author of a skill change reports the result, and a reviewer decides.

A change passes when all of these hold:

1. The grader is proven, and no run that counts is void.
2. On the known cases the changed plugin passes at least as many checks as the base.
3. On a fresh held-out batch it also passes at least as many as the base.
4. No check that passed in every base run fails in two or more runs of the change.
5. No run has a new silent wrong result: a changed value or default that neither a warning nor the agent's report mentions.

Put this table in the pull request, with the model, the runs per arm, the void runs and the misses that remain:

| Arm | Known, passed | Held-out, passed |
| -- | -- | -- |
| No plugin (optional) |  |  |
| Base |  |  |
| Change |  |  |

To make the gate required:

- Move the runner, the cases and the grader to `.github/scripts/`, with tests of the grader in `.github/scripts/_tests/`.
- Start it by hand or by a maintainer's label. It needs a model account and costs money, so it never runs for a pull request from a fork and never on every push.
- Store the base result per plugin version, so only the change has to run.
- Committed held-out cases are no longer unseen. Write the held-out batch new for each change, or keep it outside the repository.
