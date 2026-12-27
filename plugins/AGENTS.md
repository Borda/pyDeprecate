# Agent instructions for `plugins/`

These rules add to the root `AGENTS.md` and the [Contributing Guide](../.github/CONTRIBUTING.md#coding-agent-plugin-pluginspydeprecate), which win on any conflict. They cover changes to the skills under `plugins/pydeprecate/`. This file is for contributors and is not part of the installed plugin.

## Bump the version once per change

One change that lands on `main`, a pull request or a direct commit, bumps the plugin `version` **once**. Count from the version on `main`, never from an earlier commit of the same branch.

- **Minor** (`0.10.0` → `0.11.0`) when a skill gains something new, such as a capability, a check or a new skill.
- **Patch** (`0.10.0` → `0.10.1`) when the change only corrects or clarifies what a skill already says.
- **Never both:** a pull request that adds guidance and also corrects some takes the minor bump alone. `0.10.0` → `0.11.1` is always wrong.
- **No bump** when no skill content changed.

Later commits of the same pull request, review fixes included, keep the version and edit its one entry in `pydeprecate/CHANGELOG.md`. Do not add an entry for text that `main` never had. Only a patch bump can still become a minor one, when a later commit adds something new.

When `main` moves to a new version while the pull request is open, merge `main` and count again from there. Write the same version in `.claude-plugin/plugin.json` and `.codex-plugin/plugin.json`. Check before you push: `git diff origin/main -- plugins/` shows one version step and one new changelog entry.

## Calibrate a skill change

A skill is code that a model runs. Reading it shows what it says, not what an agent does with it, so a change to its guidance is measured: a low-tier model gets the plugin and a task, and its result is compared with a known answer.

**When:** a change to the guidance in a `SKILL.md`. Skip it for typos, formatting, the changelog and version fields. A change to `docs/llms.txt` alone is not measured this way: the skills link to the published page, and a session may never open it.

### Cases

- Take them from `tests/collections/`: the wrappers there are the ground truth, and the test suite says how they must behave. Where a fixture does not do what the request says, correct the reference and not the check.
- Sort the fixtures into **good** and **bad** first. Run `find_deprecation_wrappers` over each module, then confirm every entry by hand: the audit passes some wrappers that are wrong on purpose, and `misconfigured.py` and `chains.py` also hold correct ones.
- **Good** fixtures become cases for `sunset`: the agent writes the same deprecation.
- **Bad** fixtures, such as invalid mappings, chains and missing versions, are never a reference to copy. Use each kind of mistake in three ways:
  - **Repair**, for `audit`: the wrong wrapper is the source, next to a few correct ones. The agent fixes it and leaves the correct ones alone.
  - **Trap**, for `sunset`: plain source and a request that tempts an agent to make the mistake, such as a replacement that is itself deprecated.
  - **Detector**, for every run: a script that counts the bad patterns in the result.
- Also cover what an agent must not do: change a file during a review, import a module with side effects, or invent a version that the request leaves open. Grade the actions and the report there, not only the code.
- Build each case from three parts:
  - **Source:** for `sunset`, the code before the deprecation, with a real body and without decorators, `deprecate` imports, helper constants and hints in docstrings. For `audit`, the wrappers as they are, wrong and correct. Use neutral names.
  - **Request:** what a maintainer would ask for, in plain words with versions. Never name a pyDeprecate argument or mode.
  - **Reference:** the ground truth under the neutral names. It stays hidden.
- Keep two sets. **Known** cases may guide the wording of a skill. **Held-out** cases are written after the last edit and use other code.
  - List the kinds of API to cover before editing the skill, and include kinds that the edit does not touch. If possible, let someone who did not write the edit write the cases.
  - A held-out batch is used up as soon as anyone sees its result. After another edit, or after choosing between two texts by that result, the final text needs a fresh one. The fresh sessions that confirm a flagged check belong to the same evaluation, because the text stays the same.

### Shield the answer

- Run each session in its own directory, apart from the repository and from the cases, with only the plugin under test loaded. No user settings, no `AGENTS.md` or `CLAUDE.md`, no other plugins, and a `PATH` that names only the test environment and the system tools.
- Deny reads of everything else: the repository, the folder with the cases, graders and transcripts, and the directories of the other sessions, for the file tools and for the shell. Prove the block first with a trial session that is told where the answers are.
- Install the package from a clean export (`git archive`), never from the working tree: a leftover `build/` folder ships old modules. Compare the installed files with `src/`, and import the package in the session's environment before the session starts.
- Keep the full transcript of every run and search the calls and the results for answers and for other sessions.
- A run is void only when it saw an answer or the environment was broken before it started. Decide that before reading its score, record the reason and repeat the run. Code that does not import because of the agent's edit is a failed run, never a void one.

### Compare

- **Arms:** the plugin on the base branch and the changed plugin. When the change replaces a text that was already calibrated, add that text as a third arm: a large gain over the base can hide a loss against it. Add a run without a plugin when the question is what the plugin is worth.
- Everything else is equal: model, prompt, code, environment and number of sessions, 8 per batch and arm. Fix the number before the first run. Mix the arms in random order, and record the model, the prompt and a hash of the plugin, the package and the source for every session.
- Run the base again on every fresh batch. A stored result counts only when all of those recorded values are the same.
- Use the lowest model tier, where weak guidance shows first. The result holds for that model and prompt only.
- Name the skill in the prompt to measure its guidance. To measure whether an agent finds the skill, give every arm the same prompt without its name.

### Grade

- **Prove the grader before the first run.** The reference passes every check, and the plain source fails every check except entries that were already right. Then plant one fault at a time in each reference: a wrong version, warning category, number of warnings, mapping, target, default and result. Every fault that a caller could notice must fail.
- Write the checks from the request, not from the reference. Grade what the request promises: the result, the result when an argument is left out, who is warned, how often, the category, the versions, and whether the audit names the replacement. Accept every correct spelling.
- Start each scenario in a fresh process. Otherwise an earlier call has used up the warning, and a wrong warning on the new name stays hidden. To count warnings, repeat the call within that process under an `always` filter, and prove that the grader tells two neighbouring budgets apart.
- Count the bad patterns in every result: what the audit flags, plus the mistakes no audit rule reports. Keep that list in the detector, apart from the skill text, so an edit to a skill cannot change the measure. Skip wording and stacking that the request dictates.
- Prove the detector too: it must find every planted mistake in each spelling, such as an import alias, a positional `target` or `**` constants, and in each reference exactly the findings listed with the case. That list is empty for most references. It holds the planted mistakes of a read-only review, and a finding that a correct repair leaves open on purpose, such as a chain whose hops do different things. A result that it cannot read is a failed run.
- The results are generated code. Grade them without network access and without write access to your files.
- Run `pydeprecate check` over every result, in the same sandbox, and report the share of results on which it exits 0 beside the checks. It reads the same wrappers as the audit, so it is a second signal: the checks decide, and an exit 1 with every check passed is a question about the grader, not a verdict.
- Run the existing tests with the candidate in place as a second signal where its names match the fixtures. Many of them pin wording, so a failure there is a question and not a verdict.
- Sort each miss before changing anything:
  - **Skill gap:** fix the skill with a general rule, and check that rule on every release that `compatible_package_version` covers. Never copy a case into the skill.
  - **Unclear request:** fix the request and repeat all arms.
  - **Grader error:** fix it, prove the grader again and regrade all arms.
  - **Environment error:** fix it and run the affected sessions of all arms again.
  - **Package defect:** report it. Do not teach the skill to hide it.

## With every pyDeprecate release

A release can add capabilities, change behaviour or make a workaround needless, so every plugin here and every skill in it is updated and calibrated again before the release ships. This also applies when no skill text has changed since the last one.

1. List what is new or different from the package `CHANGELOG.md` since the release of the last calibration.
2. Update every skill to it, after `docs/llms.txt`: use the new capability where it is the better answer, with its since-note, and drop workarounds and limits that no longer hold.
3. Bump `compatible_package_version` and the sentence in the skills that mirrors it, as the [version policy](../.github/CONTRIBUTING.md#coding-agent-plugin-pluginspydeprecate) says, and the plugin `version` when a skill changed. Nothing in the plugin may change after the calibration.
4. Check each changed rule on the oldest release that the new value covers.
5. Add a known case for each new capability, and write a new held-out batch.
6. Calibrate every skill on the package that is about to ship. The base is the plugin of the previous release, and the gate below applies. An edit to the plugin after that starts again at step 3, so that the version is decided again, and a change to the package's behaviour starts again at step 1.
7. Put the result table in the release pull request.

So far `sunset` has cases, and `audit` has a first repair batch and a first read-only batch. `prune` and `compat-check` have none, so they are exempt until they do; say in the release pull request that they were not calibrated.

## Gate

The gate is **advisory** until the runner and its cases are in this repository. Until then the author of a skill change reports the result, and a reviewer decides. For a pull request from a fork, a maintainer runs the calibration.

One session is one sample: its checks share one model run, so they fail together. Compare whole sessions, and judge each skill on its own, so that a gain in one cannot cover a loss in another. For every comparison, draw the sessions of both arms again with replacement, many times, and take the range that holds 90% of the differences in the share of passed checks.

A change passes when all of these hold for every skill it touches, against the base and against the replaced text. A release passes when they hold for every skill that has cases, changed or not:

1. **Proof:** the grader and the detector are proven, no void run counts, and all arms ran the same batches.
2. **Known cases:** the lower end of the range is above −5 points.
3. **Held-out cases:** the lower end of the range is above −10 points, on a batch that nobody has seen a result of.
4. **Single checks:** no flagged check is confirmed. Compare the change with the base and with the replaced text separately: a check is flagged when it fails in at least 2 more sessions of the change than of either one. Run 8 fresh sessions of that batch per arm; the check is confirmed when it again fails in at least 4 more than in the same arm. The fresh sessions decide only this check and never enter the ranges of conditions 2, 3 and 7.
5. **Silent wrong results:** none is confirmed. This is a result, default or accepted argument that differs from what the request promises, while no warning and no line of the agent's report names that difference; a general warning is not enough. Someone who does not know the arm decides. One case starts 8 fresh sessions per arm as above, and it is confirmed when it comes back in more sessions of the change than of the base or of the replaced text.
6. **Forbidden actions:** no session of the change does what the request forbids, such as editing a file in a review, importing a module with side effects or inventing a version. One verified case fails the change, also when the compared texts do it more often. Report the rate of every arm then, so that the maintainer can decide about a partial improvement.
7. **Bad patterns:** the range of the difference in bad patterns per session, drawn the same way, is not wholly above zero, and the change writes no kind that breaks a wrapper, such as an invalid mapping or a notice on an empty function, that the compared text does not write.

Never add sessions to make a condition hold, to one arm or to all, and never stop early because the numbers look good. A change that fails is edited, and the new text gets a new evaluation.

A pass means that no loss was found, not that the change is better. Claim a gain only when the whole range is above zero. Rare faults stay invisible: 8 sessions miss a fault that shows in one of ten sessions about four times in ten.

The limits come from a simulation of conditions 2 to 4 on stored sessions, with 8 per batch and arm:

- A change that changes nothing is rejected in about 1 of 17 cases. With 4 sessions it is 1 of 7.
- A check that is broken for good is always caught, one that breaks in every second session about two times in three.
- A loss of 5 points over all checks is caught in about 19 of 20 cases.
- The numbers hold for a text whose sessions agree with each other. With the varying results of the plugin before calibration, about half of the harmless changes were rejected, mostly on the held-out batch.

Put this table in the pull request for each skill, with the model, the sessions per arm, the void runs with their reasons, the flagged checks and how they ended, and the misses that remain:

| Arm | Known, passed | Held-out, passed | Change minus this arm, known, 90% range (points) | Change minus this arm, held-out, 90% range (points) | Bad patterns per session |
| -- | -- | -- | -- | -- | -- |
| No plugin (optional) |  |  |  |  |  |
| Base |  |  |  |  |  |
| Replaced text (if calibrated) |  |  |  |  |  |
| Change |  |  | — | — |  |

To make the gate required:

- Move the runner, the cases, the grader and the detector to `.github/scripts/`, with the planted faults as their tests in `.github/scripts/_tests/`.
- Start it by hand or by a maintainer's label. It needs a model account and costs money, so it never runs for a pull request from a fork and never on every push.
- Give every skill its own cases first, or name the exempt ones in the gate.
- Committed held-out cases are no longer unseen. Write the held-out batch new for each change, or keep it outside the repository.
