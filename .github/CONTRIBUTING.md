# Contributing Guide

Thank you for your interest in contributing to pyDeprecate! We appreciate all contributions and welcome everyone, regardless of experience level. Your help makes this project better for everyone.

> [!TIP]
>
> **First time contributing to open source?** Check out [First Contributions](https://github.com/firstcontributions/first-contributions) for a beginner-friendly guide that walks you through the entire process.

> [!NOTE]
>
> **Configuration files are the source of truth.** If you notice this documentation contradicts actual configuration files (`pyproject.toml`, `.pre-commit-config.yaml`, etc.), please open an issue! The config files are always correct, and the documentation should be updated to match.

> [!NOTE]
>
> **This guide is the master document for project rules.** [`AGENTS.md`](../AGENTS.md) loads into every coding-agent session, so it states the main rules as one line each and links here for the details, exceptions and further rules. Change a rule here first, then update its line there when the meaning changes. If the two disagree, this guide wins.

## 📖 Code of Conduct

Please read and follow our [Code of Conduct](CODE_OF_CONDUCT.md). We expect all contributors to be respectful, considerate, and help create a welcoming environment for everyone. This ensures our community remains inclusive and supportive for people from all backgrounds.

## 🎯 Ways to Contribute

There are many ways to contribute beyond writing code. Every contribution, no matter how small, makes a difference:

| Contribution            | Description                                                                                                                     |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| 🐛 Report bugs          | Found an issue? Let us know! Detailed bug reports help us fix problems faster.                                                  |
| 🔧 Fix bugs             | Implement fixes for reported issues. Great way to start contributing!                                                           |
| 💡 Suggest improvements | Propose enhancements, optimizations, or better approaches to existing functionality                                             |
| ✨ Build features       | Implement new features after getting maintainer approval                                                                        |
| 📚 Improve docs         | Fix typos, clarify explanations, or add examples. Good documentation makes the project accessible to more people.               |
| 👀 Review PRs           | Provide feedback on pull requests. Code reviews help maintain quality and catch potential issues early.                         |
| 💬 Answer questions     | Help others in discussions and issues. Your knowledge can help someone overcome a problem.                                      |
| ⭐ Spread the word      | Star the repo, share it with others, or write about your experience. This helps the project grow and attract more contributors. |

## 💭 Before You Start

### Read First

Taking time to understand the project first helps you contribute more effectively:

- **Documentation** — Learn how the project works and its key concepts. This prevents misunderstandings and ensures your contributions align with project goals.
- **Existing issues** — Your idea might already be discussed or even implemented. Searching first saves you time and effort.
- **Codebase** — Familiarize yourself with the code structure and style. This makes it easier to make changes that fit well with the existing code.

### Ask Questions

Don't hesitate to ask! Open an issue or use discussions to:

- Clarify project goals and scope — Make sure your contributions are aligned with the project's direction
- Understand implementation details — Get help with specific technical questions
- Get guidance on where to contribute — Find areas where your skills and interests can make the biggest impact

> [!TIP]
>
> Asking questions shows you're thoughtful and helps everyone learn together.

## 🐛 Reporting Bugs

When reporting a bug, providing clear and detailed information helps us fix it faster. Here's how:

1. **Search existing issues** — The bug might already be reported and being worked on.
2. **Create a minimal reproduction** — Provide a simple example that demonstrates the bug. This makes it easier for us to reproduce and fix the issue.
3. **Include environment details** — Tell us your operating system, Python version, and pyDeprecate version.
4. **Describe expected vs actual behavior** — Be specific about what you expected to happen and what actually occurred.

## 🔧 Fixing Bugs

Bug fixing is a great way to contribute! Here's how to get started:

1. **Find a bug to fix** — Look for issues labeled `bug` or `help wanted` in the issue tracker.
   - Check if the issue is already assigned to someone
   - If it's assigned but has no activity for a while, comment to ask if you can take it over
2. **Understand the problem** — Read the issue carefully and try to reproduce the bug.
3. **Write a failing test first (TDD)** — Before fixing the bug, write a test that reproduces the issue. This ensures:
   - You understand the problem correctly
   - The fix actually resolves the issue
   - The bug won't silently reappear in the future
4. **Implement the fix** — Now that you have a failing test, implement the fix to make it pass. Keep your changes focused on the specific issue.
5. **Verify the test passes** — Run the test suite to ensure your fix resolves the issue without breaking anything else.
6. **Submit a PR** — Create a pull request with your fix, linking to the issue it addresses.

> [!IMPORTANT]
>
> **Test-Driven Development (TDD) for bugs:** Always reproduce the bug in a test *before* implementing the fix. This is the most reliable way to ensure the bug is actually fixed and won't regress.

## 💡 Suggesting Improvements

Improvements are enhancements to existing functionality that make the project better. They could be:

- Performance optimizations
- Code refactoring for better maintainability
- User experience enhancements
- Documentation improvements
- Process or workflow improvements

Here's how to suggest and implement improvements:

1. **Open an issue** — Describe the improvement you're suggesting. Explain the current situation, why it needs improvement, and your proposed solution.
2. **Provide context** — Include examples, use cases, or data to support your suggestion.
3. **Discuss and refine** — Engage in the issue discussion to clarify requirements and explore alternatives.
4. **Get feedback** — Wait for input from maintainers and the community. For small improvements, you may get rapid approval.
5. **Implement if approved** — If your suggestion is accepted, follow the standard development process.

## ✨ Building Features with Consensus

**Before implementing any new feature:**

1. **Open an issue first** — Clearly describe your idea, use case, and how it benefits the project.
   - Check if the issue is already assigned to someone
   - If it's assigned but has no activity for a while, comment to ask if you can take it over
2. **Wait for maintainer approval** — Look for a **👍 "go-ahead" reaction** or explicit approval from a maintainer.
3. **Discuss and refine** — Engage in the issue discussion to clarify requirements and explore alternatives.
4. **Get consensus** — Ensure there's general agreement from the community before starting implementation.

> [!CAUTION]
>
> Always get maintainer approval before implementing new features! This ensures your work aligns with project direction and won't be wasted effort. Features implemented without prior approval may be rejected.

**When you have approval:**

1. **Implement the feature** — Build the feature following the project's coding style and guidelines.
2. **Add comprehensive tests** — Every new feature **must** have tests covering:
   - **Happy path** — The feature works correctly with valid inputs
   - **Failure path** — The feature handles errors gracefully and raises appropriate exceptions
   - **Edge cases** — the ones a user can plausibly reach, such as None values, empty inputs, boundary conditions, circular chains or missing arguments
3. **Update documentation** — Document how to use the new feature.
4. **Submit a PR** — Create a pull request, linking to the approved issue.

> [!IMPORTANT]
>
> **Test coverage is mandatory for new features.** Untested features will not be merged. Tests ensure reliability and prevent regressions.

## 📬 Pull Requests

### Before Opening a PR

Complete this checklist before opening a pull request to ensure quality and smooth review:

- [ ] Followed existing code style (pre-commit hooks enforce this automatically)
- [ ] Added tests for new functionality (happy path, failure path, plausible edge cases)
- [ ] Ran tests locally and they pass (`pytest .`); for a change to `src/` or `tests/`, on the oldest and the newest Python version of the CI matrix (see [Running Tests](#running-tests))
- [ ] Updated documentation if needed (README, docs topic pages, docstrings, inline comments)
- [ ] Updated `docs/llms.txt` if public API behavior, patterns, or anti-patterns changed
- [ ] No sensitive information in the diff (`.env` files, API keys)
- [ ] Self-reviewed my code
- [ ] Linked to related issue(s)

### Right After Opening the PR

Open the pull request as a draft, finish these steps, then mark it ready for review:

- [ ] Updated `CHANGELOG.md` under `[UnReleased]`, now that the PR number is known.
  - Put new features under `Added`, fixes under `Fixed` and behavior changes under `Changed`.
  - Include `(#N)` PR link.
  - Exclude docs-only, test-only, CI, and internal refactoring changes.
  - Re-assess the entry against the final diff before the merge, not after each commit.
- [ ] CI is green on the current commit. When a job fails for a reason outside the change, name the job and the reason in the PR.

### Linking Issues

**Every PR should reference an issue.** This provides context and helps track progress. Use keywords like:

- `Fixes #123` — Closes the issue when PR is merged
- `Relates to #456` — Links without auto-closing

If no issue exists, open one first to discuss the change before implementing it.

### Keep PRs Focused

- **One PR = one logical change** — This makes your PR easier to review and understand
- **Smaller PRs are easier to review** — Large PRs can be overwhelming and take longer to merge
- **Split large changes into multiple PRs** — Break complex features into smaller, manageable pieces
- **Split audit follow-ups by area** — Fixes from a release audit or a review sweep go into one PR per area, such as the static scan, the proxies or the docs, not into one collective PR
- **Keep one leg on the ground** — A refactor changes source or tests, never both in one PR, so the unchanged side proves the other
  - When a refactor uncovers a bug, fix the code in the same PR, with a test that fails without the fix. This is the one case where a refactor changes both sides; describe the bug in the PR
  - A fix or feature first extends the existing tests, usually with a new parametrized case, and adds a new test only for what they cannot cover
  - What an existing test asserts changes only when that behaviour is what the PR changes

### Reviewing PRs

Use the [code-review skill](skills/code-review/SKILL.md) for specialist checks, evidence validation, and actionable findings. Reviews are read-only; this guide holds the implementation standards. Review recommendations are advisory, not GitHub approval actions. Every review checks that new code is reachable from the package and not only from tests, and that the change keeps to [Module and Helper Structure](#module-and-helper-structure).

### Addressing Review Findings

A review finding, from a person or a tool, is a claim to check and not an order. Its severity label is the reviewer's opinion. For each finding:

1. **Check the trigger first.** Reproduce it, then ask whether a real project would contain that code: documented usage, an existing fixture, a reported case or a common idiom.
2. **Choose one answer:**
   - **Fix it** when the trigger is plausible. Check the sibling cases in the same commit: functions, classes, instances and modules, and the other scan mode.
   - **Widen the gap rule or document the limit** when the trigger is real but the shape is outside the declared scope.
   - **Decline it with a reason** in the thread when the trigger is contrived or the behaviour is documented. A declined finding needs no branch and no test.
3. **Compare with the base branch after the fix.** Review fixes add new defects as often as they remove old ones.

**Stop after the second round.** When the second review round on the same area still finds new shapes, do not start a third round of fixes for them. Land the conservative part, and move the rest to a follow-up as a documented limit or gap.

Two kinds of findings are always resolved before the merge, in any round: a security exposure or data loss, and a regression that the pull request itself introduced. When a fix for a regression keeps failing, revert the change that caused it.

**This section takes precedence over the review loop of any external tool, plugin or agent setup**, such as one that repeats until a reviewer reports nothing or that resolves every finding.

### Preparing a Release

When you prepare a release, recalibrate the coding-agent plugin before the tag, even when no skill text changed. The skills are a separate copy of what the package does, so this is the fixed point where an accidental divergence is found and closed:

1. **Bring the codebase to the shape of the next release first** — every feature and behaviour change that ships is merged, and `__version__`, `CHANGELOG.md` and `docs/llms.txt` describe that release.
2. **Compare every skill with that codebase** — look for new capabilities it does not use, behaviour it describes wrongly and workarounds that are no longer needed, and update it.
3. **Calibrate on a package built from that commit**, never on the last published release — the steps and the gate are in [plugins/AGENTS.md](../plugins/AGENTS.md#with-every-pydeprecate-release).
4. **Repeat after a late change** — a change to the package's behaviour or to a skill after the calibration makes its result stale.
5. **Put the result in the release pull request** — the table, the skills without calibration cases, and every gap that stays open. A skill without calibration cases is exempt until it has them. If the calibration was not run, say so there.

## ✅ Tests and Quality Assurance

Tests and quality improvements are **always welcome**! These contributions are highly valuable because they:

- Improve project stability — Well-tested code is more reliable for everyone
- Help catch future regressions — Tests prevent issues from reoccurring
- Reduce maintainer burden — Comprehensive tests require less ongoing debugging

### Running Tests

Run the commands below inside the virtual environment from [Quick Start](#-quick-start) (`uv venv`, then activate it); `uv pip install` installs into that environment.

```bash
# Install in development mode
uv pip install -e ".[audit]" "pre-commit" --group tests
pre-commit install

# Run linting and formatting first (optional - runs automatically on commit)
pre-commit run --all-files

# Generate tests from README and all docs pages
make docs-tests

# Run the full test suite (including doctests if configured in pytest)
pytest .

# Fast local loop: skip the tests that start a child interpreter (CLI and GitHub Action runs)
pytest . -m "not subprocess"
```

Before you ask for a review of a change to `src/` or `tests/`, run the suite on the oldest and the newest Python version of the matrix in `.github/workflows/ci_testing.yml`. Most version failures show up on one of these two. Each version gets its own environment next to your `.venv`:

```bash
# once per version; repeat with the newest version of the matrix, as `3.14+gil` for example,
# because uv may otherwise pick a free-threaded build, which CI does not run
uv venv --python 3.9 .venv-3.9
uv pip install --python .venv-3.9 -e ".[audit]" --group tests

# before each review request, after `make docs-tests`
.venv-3.9/bin/python -m pytest          # Linux and macOS
.venv-3.9/Scripts/python.exe -m pytest  # Windows
```

A test that starts a Python interpreter or an external CLI as a child process carries `@pytest.mark.subprocess`. This applies whether it starts the process directly or through the action runner. Put the marker on the test, or on its class when every test in the class does.

The marker states an execution requirement, not a speed tier; CI always runs the full suite. A process a third-party library starts for its own bookkeeping does not count. For example, Griffe probing `git` while it loads a module does not count.

Under `--cov`, `run.patch = ["subprocess"]` starts coverage in every child interpreter. Stripping the `COVERAGE_*` variables is not enough on coverage 7.10.x, the newest release that installs on Python 3.9. That release imports coverage, and with it `json`, from a site `.pth` file.

A test that reads a child's `sys.modules` therefore starts it with `_run_isolated_python` from `tests/_helpers.py`. It carries the `without_coverage` marker (`tests/integration/package/test_import_cost.py`). CI runs these commands in order:

1. Run `pytest . --cov=deprecate -m "not without_coverage"`.
2. Then run `pytest . -m without_coverage` without `--cov`.

> [!TIP]
>
> Pre-commit hooks run **automatically** on every commit, handling all linting and formatting (ruff, mypy). You only need to run `pre-commit run --all-files` manually if you want to check before committing.

> [!NOTE]
>
> When updating code examples in README.md, use `phmdoctest` to extract them as runnable tests. This ensures examples stay accurate and working as the codebase evolves.
>
> Code blocks paired with an output block must produce exactly that output when executed. This sometimes requires mocking external state (e.g. `unittest.mock.patch`).
>
> Illustrative patterns that can't run standalone (like CI fixtures) are wrapped in nested functions marked `# Caution- no assertions.`. This makes phmdoctest skip their execution.

> [!IMPORTANT]
>
> **`make docs-tests` is the only supported way to (re)generate the docs example tests** under `tests/docs/` (and `tests/integration/test_readme.py`). It runs `.github/scripts/generate_docs_tests.py`, which also runs in CI. It generates every page before writing the tests and removes obsolete generated tests after page moves.
>
> These files are gitignored local artifacts. Running `pytest tests/docs/` against an out-of-date checkout otherwise produces confusing failures. Examples include `ModuleNotFoundError` for placeholder imports, or assertion drift against reprs that have since changed.
>
> A `tests/docs/conftest.py` guard fails collection when any generated file is older than the `docs/*.md` source it came from. It reports a `regenerate via make docs-tests` message. The default `pytest .` run collects `tests/docs/` too, so the guard applies there as well.
>
> On a fresh clone no generated file exists yet: `pytest .` still passes. However, `tests/conftest.py` adds a `PytestWarning` to the summary saying the documentation examples were not run. Run `make docs-tests` once after cloning.
>
> The generated tests check printed output only. Therefore, `tests/conftest.py` ignores the `DeprecationWarning`, `FutureWarning` and `UserWarning` their examples demonstrate (each marked `# warns:` in the Markdown). The rest of the suite keeps the configured filters.

## 💎 Quality Expectations

> [!IMPORTANT]
>
> **Always do your best — that's the essential spirit of OSS contributions.**

We value all levels of contribution and want to encourage everyone, regardless of skill level or time available. What matters is being reasonable and meaningful about what you can deliver:

- **Start small and iterate** — Better to do smaller tasks piece by piece than take too much and leave it unfinished. Small contributions add up over time.
- **Break work into steps** — This allows others to take over and continue if needed. It also makes your work more approachable for reviewers.
- **Avoid abandoned PRs** — Forked PRs are difficult to carry over except by maintainers, creating significant burden. If you can't complete a PR, let us know.
- **Be meaningful and reasonable** — Contribute what you can realistically complete. Even small improvements make a difference.

We don't expect perfection. We expect genuine effort.

If you're unsure about something, ask! The community is here to help.

## 🌿 Branch Naming Convention

Follow this pattern for branch names to keep the repository organized:

```
{type}/{issue-number}-description
```

**Types:**

- `fix/` — Bug fixes (e.g., `fix/123-deprecation-warning-crash`)
- `feat/` — New features (e.g., `feat/45-add-class-deprecation`)
- `docs/` — Documentation changes (e.g., `docs/update-readme-examples`)
- `refactor/` — Code refactoring (e.g., `refactor/simplify-validation`)
- `test/` — Test additions or improvements (e.g., `test/edge-cases-for-chains`)
- `chore/` — Maintenance tasks (e.g., `chore/update-dependencies`)

> [!TIP]
>
> Always include the issue number when one exists. If there's no issue, use a descriptive name: `fix/typo-in-readme`

## 🚀 Quick Start

```bash
# 1. Fork the repository

# 2. Clone your fork
git clone https://github.com/YOUR-USERNAME/pyDeprecate.git
cd pyDeprecate

# 3. Create a feature branch (following naming convention)
git checkout -b fix/123-your-bug-description
# or: git checkout -b feat/456-your-feature-description

# 4. Install in development mode
# Install uv first: https://docs.astral.sh/uv/getting-started/installation/
[ -d .venv ] || uv venv
source .venv/bin/activate
uv pip install -e ".[audit]" "pre-commit" --group tests
pre-commit install

# 5. Make your changes

# 6. Run linting & tests
pre-commit run --all-files  # Run linter first (optional - runs on commit anyway)
pytest tests/  # Run test suite

# 7. Commit your changes (pre-commit hooks run automatically)
git add -A        # Stage all modified and new files
git commit -m "Add amazing feature"  # Pre-commit runs linting/formatting automatically

# 8. Push to your fork
git push origin fix/123-your-bug-description

# 9. Open a Pull Request
```

## 📋 Coding Standards

### Design Principles

- **Simplicity**: the API surface must be learnable in minutes. A single decorator covers the common case, with no config files required. Prefer patterns users already know. Do not introduce a new concept unless it solves a real gap that existing primitives cannot address.
- **Robustness**: deprecated code is on the removal path. Correctness must hold regardless of call order or framework integration. Audit tools surface every live deprecation in a supported shape and report a gap for any other shape they recognise, so that they are not forgotten at a breaking release. A dynamic form that the tools cannot recognise can stay silent; such blind spots are documented in [Limitations](../docs/limitations.md) and are not a reason to add a handler per shape (see [Module and Helper Structure](#module-and-helper-structure)).
- **Flexibility**: work with any Python callable — functions, class methods, async, properties, dataclasses, enums — without special-casing the caller. The library adapts to the user's code, not the other way around.

When a proposed feature conflicts with simplicity, complexity wins only when robustness or flexibility requires it.

### Style & Formatting

- Follow [PEP 8](https://pep8.org/) style guidelines — enforced automatically by `ruff` via pre-commit hooks
- Write clear, descriptive docstrings (Google-style convention) for all public **and** private functions, methods, and classes:
  - **Private functions** (name starts with `_`): minimum one-line summary — callers and reviewers must be able to understand the function contract without reading the body
  - **Public functions**: use full Google-style sections.
    - Include `Args:` for every parameter: its name, type if not already in the signature, and what it means.
    - Include `Returns:` describing the return value and its type when non-obvious.
    - Include `Raises:` listing every exception the function intentionally raises, with the condition that triggers it.
    - Omit a section only when it genuinely does not apply (e.g. no parameters, returns `None`, raises nothing).
  - Include an `Examples:` section for non-trivial behavior. Omit it only when an example literally cannot run (e.g., requires an external service or produces non-deterministic output).
    - Showing the call without output (`>>> result = fn(x)` with no output line) is fine and still counts as a runnable doctest.
    - `# doctest: +SKIP` and `# phmdoctest:skip` are highly discouraged — each instance degrades testability. If you must use one, explain why in a comment on the same line.
  - **If a function has no dedicated test**, it must have at least one runnable `Examples:` doctest — the doctest is the minimum proof that the function works as documented
- In docstrings, always reference project symbols with their full import path using Sphinx cross-reference syntax. For example, use `` :func:`~deprecate.deprecation.deprecated` `` rather than just `` :func:`deprecated` ``. Standard library symbols (e.g., `FutureWarning`) do not need a module prefix.
- Use **MkDocs admonition syntax** for docstring notices in `src/deprecate/` by default — `!!! note`, `!!! warning "Deprecated in X.Y"`, etc. Do not use RST directives (`.. note::`, `.. deprecated::`) in package source docstrings unless the module specifically exists to integrate with Sphinx/RST docstrings (for example, `src/deprecate/docstring/sphinx_ext.py` and `src/deprecate/docstring/griffe_ext.py`). For demos, `demo-docs/sphinx/` follows RST conventions and `demo-docs/mkdocs/` follows MkDocs conventions — each demo matches its own renderer.
- Keep functions focused and modular — a function should do one thing; if it needs a long comment to explain what it does, it probably needs to be split. Do not split a one-line rule into its own function; see [Module and Helper Structure](#module-and-helper-structure)
- Add type hints to all function signatures, including return types
- Align type hint syntax with the **minimum supported Python version** (check `requires-python` in `pyproject.toml`)
- If unsure about syntax compatibility, consult the official Python documentation for that version or search for the relevant PEP
- Write meaningful variable and function names — prefer `expired_callables` over `lst`, `source_func` over `f`
- Write Python code that is readable on its own — good names and structure are the primary documentation. Add an inline comment only when it carries context the code cannot:
  - Explain **why** a non-obvious choice was made, a hidden constraint, a subtle invariant, or a workaround for a specific external behaviour.
  - Keep it to one short line; apart from the complex statements below, never restate what the code does.
  - **Complex statements always get a comment** — an `if` condition, `return` statement or assignment that typically spans several lines or combines several tests carries a compact plain-English comment on the line above it, saying what it decides, returns or builds (for example `# keep public wrappers whose removal version is already reached`). Write it for a reader who has not yet parsed the expression; a short one-line statement needs none.
  - **Parenthesised sub-expressions get their own inline comment** — when such a statement holds a sub-group in `(...)` (a grouped condition, a computed argument, a nested call), add a short `# ...` comment on that line or the line above it saying what that group means, in addition to the comment on the whole statement.
- **Positional or keyword arguments** — pass a simple, obvious call positionally, and use keywords whenever they cost no extra line; a positional-only parameter always stays positional:
  - keywords that do not increase the line count under the configured formatter (`ruff format`, settings in `pyproject.toml`) → use keywords: `_row(module=owner, function=name, wrapper=wrapper)`
  - keywords that would add lines → keep a simple, obvious call positional, such as `_is_excluded(module, exclude)`; a call with a bare `None`, `True` or number, or with a computed value, is not obvious and uses keywords anyway
  - a call with one obvious argument stays positional: `len(rows)`
  - apply this to the calls a change touches; never rewrite other calls or files only for this rule
- When changing existing behavior, scan changed files for stale inline comments — update or remove them (stale comments mislead more than none)
- No bare `except:` — always catch specific exceptions (e.g., `except ValueError:`, `except ImportError:`)
- To ignore an expected exception use `with contextlib.suppress(SomeError):` instead of a `try`/`except` whose body is only `pass`; put the reason in a comment on the line above the `with`

> [!TIP]
>
> **All linting and formatting is automatically handled by pre-commit hooks** on every commit. Tools include `ruff` (formatting/linting) and `mypy` (type checking).
>
> Configs live in `pyproject.toml` and `.pre-commit-config.yaml`. The hooks will prevent commits with style violations.

### Architecture Constraints

- **Zero runtime dependencies** — pyDeprecate has no runtime dependencies. Do not add any.
- **Fast imports / low overhead** — avoid expensive computations or premature imports in module-level code or wrapper setup.
- **Circular imports** — when editing `src/deprecate/`, verify new imports don't create cycles. Use `if TYPE_CHECKING:` blocks for type-only imports.
- **Deprecation chains** — if modifying chain validation logic, handle infinite loops (A deprecates B, B deprecates A) gracefully without crashing.

### Module and Helper Structure

These rules keep the codebase from growing faster than what it does for users.

- **Helpers must earn their name.** Each helper costs a docstring, a doctest or test, and a jump for the reader. Add one only when at least one of these holds; otherwise inline it:
  - it shields a multi-line or error-prone rule;
  - it is called from three or more places;
  - it is a required callback or protocol hook;
  - its name must survive for compatibility, such as a function that old pickles name.
- **Generalise before adding.** Look first for an existing function that a small change (a parameter, a predicate argument, a shared table) would let cover both cases. For example, `is_file(path)` and `is_directory(path)` that differ only in the `stat` test they apply are one function that takes the test. Two functions with the same body in different modules become one, imported.
- **Module size is a soft limit.** Source modules stay under 1800 lines and test files under 2600, counted as physical lines with docstrings.
  - At the limit, reconsider the layout: move a cohesive section to a new module, or rebalance into smaller existing ones.
  - Do not go too small either. A module under about 150 lines, or with a single function or class, is suspicious unless that definition is oversized or a host requires the file (`__main__`, a Sphinx or griffe extension, a subprocess worker).
- **Code must be reachable from the package.** Every definition in `src/deprecate/` has a production caller chain to a public name, a dispatch string such as `cmd_*`, or an entry point. To check, search `src/` without `tests/`. A symbol that only tests use is dead: delete it, or move it into `tests/`.
- **Declare the scope, report the rest.** Code that reads or emulates something open-ended, such as Python semantics or the shapes of user code, states the shapes it supports. It reports everything else as a gap or refuses it, and does not grow a handler per shape. A fix that adds more code than the rule it protects is a sign to widen the gap rule instead.
- **A branch needs a case.** A new branch, helper or option names the case it serves in one sentence: a real report, a documented contract or a plausible user scenario. "A reviewer could bypass it" and "a test needs it" are not cases.
- **One rule, one implementation.** When two modules answer the same question, such as the static scan and the import scan, they share one predicate, or a differential test pins that they agree.
- **Stop review loops early.** When a second review round on the same area still finds new shapes, land the conservative part and move the rest to a follow-up as a documented limit or gap. See [Addressing Review Findings](#addressing-review-findings).

These rules come from defects that were found in the audit code.

- **Never answer "clean" without looking.** A check that gets an input it cannot judge raises or reports a gap. For example, a scan that was handed a function instead of its module returned an empty list, and the test calling it passed.
- **Errors quote the user's own value.** Show the input as it was written, not the normalised form the code works on. Do not append an inner error that saw that form: `not-a-version` was reported as `not-a0-version`.
- **Read a module once per scan.** A loop over names must not read or walk a whole module again for each name; keep the result on the reader. The test fixtures are too small to show the cost, so time a change to `--static` on a large real package such as numpy.
- **A move keeps the pickle path.** A function named in pickles keeps its old `__module__` and stays importable from there. Load payloads both ways with the last releases before you merge.

### Project Structure

Understanding the codebase layout helps you navigate and contribute effectively:

```
pyDeprecate/
├── src/deprecate/              # Core library code
│   ├── __about__.py            # Version and metadata
│   ├── __init__.py             # Public API exports
│   ├── __main__.py             # python -m deprecate entry point
│   ├── _cli/                   # Internal CLI package (public Python API is deprecate.audit)
│   │   ├── __init__.py         # cli() entry point (import-light): runs the parsed subcommand, exit 3 on a crash
│   │   ├── _pkg.py             # [tool.pydeprecate] config reading, package-directory and module-name helpers
│   │   ├── _worker.py          # Isolated per-path scan and result generation
│   │   ├── argv.py             # UTF-8 streams and the argparse parser built from the cmd_* signatures
│   │   ├── commands.py         # Subcommands: check, expiry, policy, chains, all, status
│   │   ├── config.py           # [tool.pydeprecate] pyproject.toml config and flag-default resolution
│   │   ├── findings.py         # Level of each finding per subcommand and the one exit-code function
│   │   ├── report.py           # _print(), the _Reporter finding sections and the --report-json writer
│   │   ├── sarif.py            # SARIF 2.1.0 writer of --report-sarif
│   │   ├── scan.py             # Path scanning: file, package, plain directory or module name -> wrappers
│   │   ├── static.py           # The checks' view of static rows: settings a rule needs, gaps, policy findings
│   │   └── suppress.py         # Ignore entries and the --baseline report that accept known findings
│   ├── _gaps.py                # Shared audit gap kinds, discovered gap data and nested-files detection
│   ├── _static/                # Import-free source reader shared by audit tooling and the CLI
│   │   ├── __init__.py         # What static mode reads and reports; imports go to the defining submodule, no re-exports
│   │   ├── analyzer.py         # One module's wrappers: factory calls and decorators in a parsed module body
│   │   ├── consts.py           # Fixed names and tables: recognized factories, routes, limits
│   │   ├── discovery.py        # Locate the source: package directory, namespace package or module file; shared plain-directory walk
│   │   ├── model.py            # Values the reader builds: wrappers, per-module facts, one read setting
│   │   ├── reader.py           # A tree of modules: parse once, follow imports and star exports, merge bases
│   │   ├── rows.py             # Rows handed to the checks, named and ordered as the import scan does
│   │   ├── scope.py            # How a source binds names: factory aliases, scope events, rebinding
│   │   └── targets.py          # Turn a `target` expression into what the factory of its route stores
│   ├── _types.py               # Shared type definitions: DeprecationConfig, _ProxyConfig
│   ├── deprecation.py          # Front door: deprecated() dispatcher (functions/methods -> routine, classes -> proxy)
│   ├── routine.py              # Function/method decorator: deprecated_callable() (strict) + packing descriptors
│   ├── _dispatch.py            # Call-facts precomputation + call-plan engine (call-time forwarding)
│   ├── _validate.py            # Decoration-time target resolution, source guards, mode and stacking validation
│   ├── _fields.py              # Instance field renames: deprecated_fields() for keywords, attributes and pickles
│   ├── _frames.py              # Caller-frame walk: _caller_stacklevel() points every warning at user code
│   ├── _fatal.py               # Fatal deprecations: DeprecatedError, AS_EXCEPTIONS resolution, as_exceptions() scope
│   ├── messaging.py            # Warning message templates + emitters (shared with proxy/core.py)
│   ├── _properties.py          # property descriptors: _DeprecatedProperty, _StrictProperty
│   ├── proxy/                  # Public instance/class proxy package
│   │   ├── __init__.py         # Public and compatibility exports; installs protocol forwarders
│   │   ├── factories.py        # deprecated_class(), deprecated_instance(), and typing contracts
│   │   ├── core.py             # Runtime proxy, call forwarding, warning rendering, copy/pickle reconstruction
│   │   ├── pickling.py         # Pickling of instances of a class deprecated in place
│   │   ├── resolve.py          # Target resolution, dataclass expansion, static attribute-mapping validation
│   │   └── dunders.py          # Operator and context/async protocol forwarding + acquisition cleanup
│   ├── module.py               # Module-level deprecation: deprecated_module()
│   ├── audit/                  # Audit tools subpackage — public surface re-exported from __init__.py
│   │   ├── _wrappers.py        # DeprecationWrapperInfo, validate_deprecation_wrapper(), subject formatters
│   │   ├── _findings.py        # FindingRule, Finding: the typed records behind audit_deprecations() and the CLI gates
│   │   ├── _scan.py            # find_deprecation_wrappers() walk + chain/mapping filters
│   │   ├── _lifecycle.py       # PEP 440 parsing, package version, DeprecationStatus, validate_deprecation_expiry()
│   │   ├── _policy.py          # PolicyRule, VersionBump, GraceWindow, GraceWindowSpec, validate_deprecation_policy()
│   │   ├── _evaluate.py        # audit_deprecations(), AuditResult; expiry and policy evaluation shared with the CLI
│   │   ├── _version.py         # Package version resolution shared with the CLI (pyproject, metadata, __version__)
│   │   └── _report.py          # TableStyle, generate_deprecation_table()
│   ├── utils.py                # Low-level helpers: void(), assert_no_warnings()
│   └── docstring/              # Docstring utilities subpackage
│       ├── inject.py           # Runtime injection helpers: TEMPLATE_DOC_*, _update_docstring_*()
│       ├── griffe_ext.py       # Griffe extension for mkdocstrings / MkDocs (beta)
│       └── sphinx_ext.py       # Sphinx autodoc extension (beta)
├── .agents/plugins/marketplace.json       # Codex local marketplace catalog
├── .claude-plugin/marketplace.json        # Claude Code local marketplace catalog
├── plugins/
│   ├── AGENTS.md                          # Contributor rules for skill changes: calibration and its gate
│   ├── CLAUDE.md                          # Imports AGENTS.md for Claude Code
│   └── pydeprecate/                       # Dual-host Codex/Claude Code plugin, early pre-1.0
│       ├── .codex-plugin/plugin.json      # Codex plugin manifest
│       ├── .claude-plugin/plugin.json     # Claude Code plugin manifest
│       └── skills/                        # Shared sunset, audit, prune and compat-check skills
├── docs/
│   ├── index.md                # Curated site home page (not a copy of README.md)
│   ├── getting-started.md      # Install, first deprecation, parameter table
│   ├── how-it-works.md         # Decoration time, call time, wrapper kinds, how the audit finds wrappers
│   ├── troubleshooting.md      # Q&A grouped by topic H2; each H3 question + first prose paragraph feeds the FAQ JSON-LD
│   ├── limitations.md          # Known limitations and non-goals
│   ├── community.md            # GitHub Discussions links and the adopters table
│   ├── try-it.md               # In-browser example runner (Pyodide); its script is javascripts/try-it.js
│   ├── api-reference.md        # mkdocstrings reference pages
│   ├── brand.md, changelog.md  # Brand guide; changelog page
│   ├── llms.txt                # Authoritative agent contract; llms-full.txt (gitignored) is generated from it plus an __all__ API map at docs build by .github/scripts/generate_llms_full.py (make llms-full)
│   ├── robots.txt              # AI crawler access policy
│   ├── root-sitemap.xml        # Root sitemap that the docs workflow publishes as sitemap.xml on gh-pages
│   ├── javascripts/            # Site scripts (try-it.js drives the in-browser example runner)
│   ├── schemas/                # JSON Schema of the CLI's `--report-json` file (report-1.schema.json)
│   ├── mkdocs_hooks.py         # MkDocs build hooks (Markdown mirrors, sitemap)
│   ├── overrides/              # Jinja2 templates: main.html (JSON-LD), mike_redirect.html
│   ├── stylesheets/            # Site CSS
│   ├── demo-mkdocs/, demo-sphinx/  # Local placeholders (index.html, api.html) that the docs build replaces with the rendered docs-integration demos
│   ├── assets/
│   │   ├── brand/              # Curated brand subset (logos, icons, PNG touch icon, banners, social card) used by the site and README; full kit lives in the wiki
│   │   └── images/             # README and docs screenshots, path illustration, animated flow, lifecycle and per-case SVG diagrams, static concept diagrams (decision map, attributes, module, policy timeline, chains) and terminal-output cards (terminal-*.svg, real output, abridged)
│   ├── usage/                  # How to deprecate: index.md (use-case map), lifecycle, functions, classes, attributes, modules, properties, async, advanced, customization, void-helper
│   ├── audit/                  # Enforce and automate: index.md (audit tools), policy, ci-integration, cli
│   ├── integrations/           # testing, docs-integration (Sphinx and MkDocs)
│   ├── adoption/               # compare-python-deprecation-tools, convert-existing, agent-recipes
│   └── migration/              # index.md (source-version upgrade paths assembled from compatibility deltas)
│       └── _deltas/
│           ├── breaking/       # Required rewrites in v0.N-to-v0.M.md snippets
│           └── behavior/       # Observable changes in v0.N-to-v0.M.md snippets
├── tests/                               # Test suite
│   ├── _helpers.py                      # Helpers shared across test packages: _captured_warnings, _write_pkg, _run_isolated_python
│   ├── collections/                     # Shared current and deprecated APIs for tests and examples
│   │   ├── api_current/                 # Target functions and classes (new implementations)
│   │   │   ├── core.py                  # Core targets and call-shape characterization fixtures
│   │   │   └── forwarding.py            # Generator, async, iterator and protocol-forwarding targets
│   │   ├── api_deprecated/              # Deprecated wrappers forwarding to api_current
│   │   │   ├── core.py                  # Shared constants, core wrappers and stable audit/docs examples
│   │   │   ├── forwarding.py            # Argument/proxy forwarding, descriptors and async wrappers
│   │   │   ├── regressions.py           # Dispatch, fatal errors and behavior regression wrappers
│   │   │   └── legacy.py                # Legacy sentinel examples
│   │   ├── streams.py                   # Stand-ins for the stream= callables passed to the decorators
│   │   ├── conditional.py               # Proxies whose skip_if raises or counts calls, for audits that must not run it
│   │   ├── misconfigured.py             # Invalid configs for validation
│   │   ├── chains.py                    # Chained deprecation patterns
│   │   ├── policy.py                    # Wrappers breaking one governance policy rule each
│   │   ├── pep702.py                    # PEP 702 stacked with pyDeprecate and PEP 702-only symbols
│   │   ├── static_forms.py              # Every source shape the CLI's --static reader handles, or reports
│   │   ├── docstrings.py                # Examples for update_docstring=True behaviour
│   │   └── modules/                     # Modules for deprecated_module() integration tests
│   ├── docs/                            # Gitignored generated Python examples and their freshness guard
│   ├── integration/                     # End-to-end tests via the public API
│   │   ├── calls/                       # Deprecated functions and callables: call shapes, callable kinds and target modes
│   │   │   ├── test_call_transparency.py # Positional/keyword forwarding and warning behavior for wrapped callables
│   │   │   ├── test_callable_kinds.py   # Generator and async callable kinds
│   │   │   ├── test_deprecated_callable.py # The strict callable-only deprecated_callable()
│   │   │   ├── test_functions.py        # Deprecated functions
│   │   │   ├── test_regressions.py      # Regression tests for @deprecated call-path fixes
│   │   │   └── test_target_mode.py      # TargetMode contract and misconfiguration guards
│   │   ├── classes/                     # Deprecated classes and instances: proxies, dispatch and pickling
│   │   │   ├── test_classes.py          # Deprecated classes and methods
│   │   │   ├── test_dispatch_class_route.py # Callable-kind dispatch and rejection of unsupported source objects
│   │   │   ├── test_instance.py         # deprecated_instance()
│   │   │   └── test_pickle_compat.py    # Proxy pickle round-trips and compatibility boundaries
│   │   ├── audit/                       # Audit tooling end to end: Python API, CLI and GitHub Action; _helpers.py runs the CLI
│   │   │   ├── test_action.py           # GitHub Action: runner subprocess runs and action.yml parity
│   │   │   ├── test_audit.py            # Audit functions end to end
│   │   │   ├── test_audit_deprecations.py # audit_deprecations(): parity with the CLI report, gaps and invalid calls
│   │   │   ├── test_cli.py              # CLI via real subprocess invocations: subcommands, options and exit codes
│   │   │   ├── test_cli_report.py       # CLI subprocess runs: --report-json and the findings it records
│   │   │   ├── test_cli_scan.py         # CLI subprocess runs: scan targets, several paths and --static
│   │   │   └── test_static_api.py       # Import-free discovery and validators consuming its result
│   │   ├── package/                     # The distributed package: public names, import cost, packaging metadata and the agent plugin
│   │   │   ├── test_agent_plugin.py     # Claude plugin validation; SKILL.md API references and code fences
│   │   │   ├── test_import_cost.py      # Modules loaded by `import deprecate` and by the audit tooling
│   │   │   ├── test_public_api.py       # __all__ is well formed in every module
│   │   │   └── test_setup.py            # pyproject.toml / setup.py shim packaging consistency
│   │   ├── test_as_exception.py         # Fatal deprecations, the global switch and the scoped as_exceptions()
│   │   ├── test_docs.py                 # Deprecation notices injected into docstrings
│   │   ├── test_module_deprecation.py   # deprecated_module()
│   │   ├── test_readme.py               # Generated by `make docs-tests` from README.md (gitignored)
│   │   ├── test_sphinx_ext.py           # deprecate.docstring.sphinx_ext
│   │   ├── test_utils.py                # Utility helpers
│   │   └── test_warning_locations.py    # User-facing warning locations and filter behavior
│   └── unittests/                       # Focused tests for private/internal helpers
│       ├── test_fields_typing.py        # Static typing contract for renamed fields on real classes
│       ├── audit/                       # One test__<module>.py per audit submodule (_wrappers, _scan, _lifecycle, _policy, _report)
│       ├── cli/                         # One test_<module>.py per _cli submodule; test_cli.py covers cli() in __init__.py; conftest.py
│       ├── static/                      # Private _static source reader, discovery, rows and model tests; _helpers.py
│       ├── docstring/                   # Mirrors docstring/: test_inject.py, test_griffe_ext.py; extension imports in test___init__.py
│       └── proxy/                       # Mirrors proxy submodules; core tests split by runtime, attributes, calls, and warnings
├── .github/
│   ├── scripts/                # Helpers including generate_docs_tests.py, plugin compat-floor, GitHub Action and call benchmark
│   │   └── _tests/             # Tests of the scripts and the docs site; run with `pytest .github/scripts/_tests`
│   ├── skills/code-review/     # Shared specialist review process for GitHub-hosted and local agents
│   ├── workflows/              # CI/CD pipelines; ci_repo-stats pushes the stats chart of the docs home page to the `repo-stats` branch, never delete it
│   └── *.md                    # Documentation and guidelines
├── .pre-commit-hooks.yaml      # pre-commit hook manifest: one hook id per CLI subcommand (`pydeprecate-check`, …)
├── action.yml                  # Composite GitHub Action running the CLI; logic in `.github/scripts/action_runner.py`
├── pyproject.toml              # Package metadata, extras, entry point and tool config (ruff, mypy, pytest)
└── setup.py                    # Shim that only builds the PyPI long description from README.md
```

**Circular import prevention example:**

When editing `src/deprecate/`, use `if TYPE_CHECKING:` blocks to avoid circular dependencies:

```python
from __future__ import annotations
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from deprecate.deprecation import SomeType


def my_function(arg: SomeType) -> None:
    # Implementation here
    pass
```

### Test Organization

`tests/` holds only tests of the package, its integrations and its core offering. Tests of a CI or repository script under `.github/scripts/`, and of the docs site (`docs/mkdocs_hooks.py` and `docs/javascripts/`), live in `.github/scripts/_tests/`. The default `pytest` run skips them; run them with `pytest .github/scripts/_tests` and `node --test .github/scripts/_tests/test_try_it.cjs`, as the `scripts` job of `ci_makefile.yml` does.

Tests live in `tests/` and follow a **three-layer separation**:

| File/Folder                   | Purpose                                                                                                                                                                                                                                                                                                                                                                  |
| ----------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `api_current/`                | Target functions and classes (the "new" implementations that deprecated code forwards to): core targets in `core.py`, generator, async and protocol-forwarding targets in `forwarding.py`                                                                                                                                                                                |
| `api_deprecated/`             | Deprecated wrappers: core/audit/docs in `core.py`, forwarding/async in `forwarding.py`, behavior regressions in `regressions.py`, legacy sentinels in `legacy.py`                                                                                                                                                                                                        |
| `streams.py`                  | Stand-ins for the `stream=` callables, including recording streams that count every invocation                                                                                                                                                                                                                                                                           |
| `conditional.py`              | Proxies whose `skip_if` raises or counts its evaluations, proving audits and warning rendering never run the condition                                                                                                                                                                                                                                                   |
| `misconfigured.py`            | Intentionally invalid/ineffective deprecation configurations for validation testing                                                                                                                                                                                                                                                                                      |
| `chains.py`                   | Multi-hop deprecation chains (deprecated → deprecated → target) for chain-detection tests                                                                                                                                                                                                                                                                                |
| `policy.py`                   | Correctly configured wrappers scheduled against project policy — one broken governance rule each, for `validate_deprecation_policy`                                                                                                                                                                                                                                      |
| `pep702.py`                   | `typing_extensions.deprecated` stacked over pyDeprecate wrappers (static-checker pattern) plus PEP 702-only symbols, for `include_pep702` audit and mypy `deprecated` checks                                                                                                                                                                                             |
| `static_forms.py`             | Wrappers spelled in every source shape the CLI's `--static` reader recognizes, plus each form it reports as a `not statically resolvable` gap, scanned both ways by the static-mode parity tests                                                                                                                                                                         |
| `docstrings.py`               | Fixtures for `update_docstring=True` behaviour — new and deprecated callables whose generated docstrings are compared in tests                                                                                                                                                                                                                                           |
| `modules/`                    | Fixture modules for `deprecated_module()` tests — the deprecated module targets themselves plus their replacement modules                                                                                                                                                                                                                                                |
| `integration/`                | End-to-end tests exercising the **public API** via the collection modules (plus the GitHub Action runner in `audit/test_action.py`)                                                                                                                                                                                                                                      |
| `unittests/`                  | Focused tests for **private/internal helpers**, each file mirroring one source module                                                                                                                                                                                                                                                                                    |
| `unittests/test__gaps.py`     | Shared gap data and plain-directory nested-files detection for `_gaps.py`                                                                                                                                                                                                                                                                                                |
| `test_fields_typing.py`       | Mypy checks in `unittests/` for the public class, field and constructor types preserved by `deprecated_fields`                                                                                                                                                                                                                                                           |
| `unittests/test__validate.py` | Decoration-time target resolution, source guards, mode validation, and stacking compatibility for `_validate.py`                                                                                                                                                                                                                                                         |
| `unittests/proxy/`            | Mirrors `src/deprecate/proxy/`: factories and typing in `test_factories.py` (for `factories.py`), runtime in `test_core.py` plus `test_core_attrs.py`, `test_core_calls.py`, and `test_core_warnings.py`, resolution in `test_resolve.py`, protocols in `test_dunders.py`, `pickling.py` in `integration/classes/test_pickle_compat.py`; shared helpers in `_helpers.py` |
| `unittests/static/`           | Tests the private `src/deprecate/_static/` source reader in `test_reader.py`, the module analyzer and its scope helpers in `test_analyzer.py`, source discovery in `test_discovery.py`, class and proxy member rows in `test_rows.py`, and placeholder targets in `test_model.py`; shared source fixtures and row helpers in `_helpers.py`                               |
| `unittests/docstring/`        | Mirrors `src/deprecate/docstring/`: `test_inject.py` and `test_griffe_ext.py`, with the extension imports in `test___init__.py`; the Sphinx tests stay in `integration/test_sphinx_ext.py`                                                                                                                                                                               |
| `_helpers.py`                 | Helpers shared across test packages: `_captured_warnings`, `_Collector`, `_write_pkg` and `_run_isolated_python`                                                                                                                                                                                                                                                         |

#### Integration tests

**`integration/`** — Each file covers one area of the public surface. Three or more files on one topic share a subfolder (`calls/`, `classes/`, `audit/`, `package/`); a topic with one or two files stays at the top level, without a subfolder of its own. These areas include functions, classes, audit, utils, docstrings, README examples, agent-plugin manifests, or the GitHub Action runner. Tests call `@deprecated`-decorated code as a user would and assert on warnings, return values, and forwarded types.

- `test_readme.py` is generated by `phmdoctest` from README code blocks.
- `test_agent_plugin.py` verifies that both host catalogs resolve the same local plugin skills and aligned manifests.
- `test_action.py` runs the action runner as a subprocess and checks `action.yml` parity with the runner and CLI.

The integration suite also keeps characterization for positional and keyword forwarding, callable-kind dispatch, warning frame/filter behavior, and proxy pickle compatibility. The optional call-overhead benchmark lives in `.github/scripts/bench_call_overhead.py`; it is not a pytest test.

#### Runnable examples in README and docs

> [!IMPORTANT]
>
> **README examples must be runnable.** Every Python code block in `README.md` is extracted by `phmdoctest` and executed as a test. Follow these rules when writing README examples:
>
> - Use `print()` for values you want to verify, paired with a `<details><summary>Output: <code>expression</code></summary>` block immediately after the code block. The `<summary>` label shows the **expression** being evaluated (e.g. `cfg.timeout`), not the `print()` wrapper.
>
> - Only import and use `pytest.raises` when an example intentionally raises an exception — this prevents the extracted test from crashing. Do **not** use `pytest.warns`; deprecation warnings are emitted to stderr and do not cause test failures.
>
> - **Never use `with warnings.catch_warnings(...)`** in any `.md` code block (README, docs, docstrings) in any form, neither `simplefilter("always")` to capture nor `simplefilter("ignore", ...)` to suppress. Use direct calls annotated with `# warns: FutureWarning`, `# warns: UserWarning` or `# silent` instead. Output blocks show only return values — not warning counts or `w[0].category.__name__`.
>
> - Do **not** use bare `assert` statements in top-level example code. They crash the test with an unhelpful `AssertionError` if the value changes.
>
>   **Exception:** bare `assert` statements inside `def test_...` function bodies shown as pytest integration examples are allowed and idiomatic. The test function itself is the test.
>
> - Regenerate `test_readme.py` after any README change: `make docs-tests`

> [!IMPORTANT]
>
> **Docs examples must use `print()` + output blocks — no `assert`.** For all `docs/**/*.md` blocks that execute code:
>
> - Use `print()` to display values; follow immediately with a `<details><summary>Output: <code>expression</code></summary>` block showing expected output.
>
> - Do **not** use bare `assert` statements in top-level example code (e.g. `assert pt.x == 1.0`, `assert isinstance(obj, MyClass)`). Use `print()` instead so the value is visible rather than crashing with `AssertionError`.
>
>   **Exception:** bare `assert` statements inside `def test_...` function bodies shown as pytest integration examples are allowed and idiomatic.
>
> - Avoid placeholders that do not validate behavior.
>
> - **Never import a fictional package name** in runnable examples, in `README.md` and `docs/` alike. Executable examples must import from actual test collection modules. Use `from tests.collections.api_deprecated import ...` for `core`, `forwarding` or `regressions`, and `from tests.collections import ...` for `misconfigured`, `chains`, `policy` or `pep702`.
>
>   For CI-template snippets that intentionally show a placeholder import, add `# phmdoctest:skip — CI template: replace my_package with your actual package` as the first line of the code block. This makes phmdoctest skip execution.

> [!NOTE]
>
> **Several docs examples import a `tests/collections/` module and print hardcoded counts from it** (currently: `README.md`, `docs/audit/index.md`, `docs/troubleshooting.md`). When you add or remove entries from a collection module:
>
> - Update every doc example's expected-count code block that scans the changed module — check `README.md`, every docs topic page, and `docs/troubleshooting.md`, not just one of them.
> - Regenerate the affected test files: `make docs-tests`
>
> Failing to do this causes the corresponding generated test file(s) under `tests/docs/` or `tests/integration/test_readme.py` to fail in CI. Enumerating specific files here goes stale as soon as a new doc example is added — grep for the fixture module's import if in doubt.

#### Unit tests

**`unittests/`** — Tests import private symbols directly (e.g. `_raise_warn`, `_parse_version`) and use mocking/monkeypatching to stay isolated from external state.

Each file mirrors a source module (`deprecation.py`, `docstring/inject.py` in `unittests/docstring/test_inject.py`, `utils.py`). A source subpackage becomes a test subpackage with one file per submodule — `unittests/audit/test__policy.py` for `deprecate/audit/_policy.py`. Import private symbols of the `audit/` subpackage from their defining submodule (`deprecate.audit._policy`), never from the package root.

- The internal `_cli/` package maps to `unittests/cli/`. `test_commands.py` covers `_cli/commands.py`, with runs over several paths in `test_commands_multipath.py` and stale `--baseline` ids in `test_commands_baseline.py`, and `test_cli.py` covers the `cli()` entry point in `_cli/__init__.py`. Wrapper fixtures shared by several of those files stay in `cli/_helpers.py`.
- `cli/conftest.py` holds one autouse fixture that lets the path preflight accept the stand-in module name `some_module`. Those tests scan it with `find_deprecation_wrappers` mocked; every other name is still looked up for real.
- The private `_static/` reader maps to `unittests/static/`. Source-reading tests stay in `test_reader.py`, the module analyzer and its scope helpers in `test_analyzer.py`, discovery in `test_discovery.py`, class and proxy member rows in `test_rows.py`, and placeholder targets in `test_model.py`. Shared source fixtures and row helpers stay in `static/_helpers.py`.
- `cli/test_static.py` keeps the CLI gap output, `_cli/static.py` tests and parity with the import scan.

Each file imports private symbols from their defining submodule. It follows the same import rule. A `patch()` targets the submodule that looks the name up at call time (`deprecate._cli.scan.find_deprecation_wrappers`, not `deprecate._cli.find_deprecation_wrappers`).

`cli()` looks the `cmd_*` subcommands up in `deprecate._cli.commands` when it runs. A test of its dispatch therefore patches `deprecate._cli.commands.cmd_check` with `autospec=True`; the parser is built from the signature it sees. A test that runs the real `cmd_all` with a stubbed table (`deprecate._cli.commands._status_table`) does the same.

A patch on another binding may leave the test green while it runs the real code.

#### Three-layer rule

> [!IMPORTANT]
>
> **Three-layer rule**: do not define target objects or deprecated wrappers directly inside `test_*.py` files. Place targets in `api_current/`, deprecated wrappers in `api_deprecated/`, then import them in tests.
>
> Package `__init__.py` files hold only a docstring; declarations go in a named submodule such as `core.py`. This includes class definitions — do not define classes inside test functions; define them in the appropriate collection module instead.
>
> Exceptions:
>
> - **Unit-level mechanical fixtures:** a test under `tests/unittests/` may define a tiny class or function inline when it exists only to drive the code under test. Examples include a stand-in owner or operand, a source whose attributes the test inspects, or a fresh wrapper for one private helper.
> - **A fresh definition is the behaviour under test:** in any layer, keep the definition inside the test in these cases:
>   - The test asserts a decoration-time warning or error at the definition itself.
>   - The test creates the class inside `pytest.warns` or `pytest.raises`.
>   - The test asserts a warning location that is the definition line.
> - **One-off inline fixtures:** allowed inside a test function when all of the following hold. If in doubt, extract: move the fixture to a collection module when it is shared across tests, models real migration behavior, or represents a reusable deprecated wrapper or target.
>   - **Single use** — used by exactly one test and not reused elsewhere.
>   - **Non-representational** — does not model real API migration behavior or a named deprecation pattern.
>   - **Purely mechanical** — exists only to drive a protocol or edge case (for example a malformed `remove_in` string, or a tiny local class used solely for `isinstance`/`issubclass` behavior).

#### Imports and names in tests

> [!IMPORTANT]
>
> **No local imports inside test functions.** All `import` and `from … import` statements must appear at module level, not inside test methods or helper functions. Import each fixture name at the top of the test file and use it directly in the test body.
>
> The one exception is the autouse reset fixture in `tests/conftest.py`, which imports `deprecate.deprecation` when it runs. CI installs the package without `-e`. A module-level import there would load the installed copy before `--doctest-modules` collects `src/`, and collection then fails with `import file mismatch`.
>
> ```python
> # ✗ wrong — local import inside a test method
> def test_something(self) -> None:
>     import warnings as _warnings
>     from tests.collections.api_deprecated.core import DepAutoExpandReqDC
>
>     with _warnings.catch_warnings(record=True) as caught:
>         ...
>
>
> # ✓ correct — module-level imports
> import warnings
> from tests.collections.api_deprecated.core import DepAutoExpandReqDC
>
>
> def test_something(self) -> None:
>     with warnings.catch_warnings(record=True) as caught:
>         ...
> ```

> [!IMPORTANT]
>
> **Underscore for test helpers.** Every pure helper or offloaded step in `tests/` starts with an underscore (`_build_target`, `_worker`). This applies in `test_*.py`, `_helpers.py` and `conftest.py` files, both at module level and nested inside a test. Only `test_*` functions, pytest fixtures and pytest hooks stay public.
>
> A nested function that is the subject under test keeps its plain name. This means a source, target or decorated callable. A method on a fake class keeps the name of the interface it stands in for (`read_text`, `reconfigure`).
>
> **Public names for collection objects.** In `tests/collections/`, every target, deprecated source and wrapper carries a public name (`batches_source`, not `_batches_source`). This includes a placeholder source that exists only to be wrapped, and a builder that tests import (`make_*`).
>
> The leading underscore is kept in three cases:
>
> - a helper used only inside the collections;
> - a source whose public name is already taken by its own wrapper (`SelfMappedEnum = deprecated_class(...)(_SelfMappedEnum)`);
> - an object whose underscore matters: it tests private-name handling, or it marks a layer that a listed wrapper covers in the audit scan. Say so in a comment.
>
> **"Private" describes scope, not helpers.** Do not call a test helper private in a name, param id or docstring; the underscore already says it. Use the word only for the visibility of the thing under test, such as a private member the audit must find.

#### Asserting warnings

Use `pytest.warns(Category, match=...)` when the test only needs at least one matching warning. Record with `_captured_warnings()` from `tests/_helpers.py` when checking any of the following:

- Check an exact count, the order, or the absence of warnings.
- Check a record's `filename`/`lineno`.

It is `warnings.catch_warnings(record=True)` plus `simplefilter("always")`, so neither the active filters nor the once-per-location registry hide a record.

A warning the test triggers but does not check must not escape into the run's warnings summary. Use either approach:

- Assert it with a second `pytest.warns` in the same `with`.
- When it is pure setup noise, add a narrow `@pytest.mark.filterwarnings("ignore:<message prefix>:<Category>")` to that test.

`pytest.warns` re-emits unmatched warnings from the `warnings` module, so the `tests`-scoped ignores in `pyproject.toml` no longer apply to them.

#### Fixture naming in `api_deprecated/`

The prefix encodes whether the fixture exists in one form or two:

- **Single form** (only one way the deprecation is applied — no decorator/wrapper comparison needed): use `depr_<name>` for functions and `Deprecated<Name>` for classes.
- **Both forms** (decorator and wrapper, used together in a parametrized test): reflect the form in the name:

| Form                         | Functions/methods  | Classes (PascalCase) |
| ---------------------------- | ------------------ | -------------------- |
| Decorator (`@deprecated...`) | `decorated_<name>` | `Decorated<Name>`    |
| Wrapper (assignment form)    | `wrapped_<name>`   | `Wrapped<Name>`      |

Examples:

- `DeprecatedEnum` — single form, no wrapper counterpart
- `decorated_sum_warn_only` / `wrapped_sum_warn_only` — paired for parametrize
- `DecoratedEnum` / `WrappedEnum` — paired class fixtures for the same parametrized comparison

When adding a parametrized test that covers both forms, always add both fixtures and share the same `deprecated(...)` instance to guarantee identical configuration:

```python
from deprecate import TargetMode, deprecated, void


# original_* is declared first — _deprecation_* refers to it immediately after.
def original_sum_warn_only(a: int, b: int = 5) -> int:
    """Source function for the wrapper form."""
    return void(a, b)


# The _deprecation_* variable is the deprecation tool (the decorator instance),
# NOT a deprecated callable — that distinction is why it's named _deprecation_*
# rather than _depr_* (which would imply the thing being deprecated).
_deprecation_warn_only = deprecated(target=TargetMode.NOTIFY, deprecated_in="0.2", remove_in="0.3")


@_deprecation_warn_only
def decorated_sum_warn_only(a: int, b: int = 5) -> int:
    """..."""
    return void(a, b)


wrapped_sum_warn_only = _deprecation_warn_only(original_sum_warn_only)
```

The same pattern applies to `deprecated_class()` pairs — define `_class_deprecation_<name> = deprecated_class(...)` once and reuse it for both `Wrapped<Name>` and `@Decorated<Name>`:

```python
from deprecate import deprecated_class


class NewWidget:
    """Canonical replacement class."""

    size: int = 42


_class_deprecation_widget = deprecated_class(target=NewWidget, deprecated_in="1.0", remove_in="2.0")


@_class_deprecation_widget
class DecoratedWidget:
    """Decorator-form: same config as WrappedWidget."""

    size: int = 42


class OriginalWidget:
    """Source class for the wrapper form."""

    size: int = 42


WrappedWidget = _class_deprecation_widget(OriginalWidget)
```

> [!NOTE]
>
> **Rule**: when a `Decorated<Name>` / `Wrapped<Name>` pair exists, both **must** share a single `_class_deprecation_<name>` instance. Duplicating the `deprecated_class(...)` kwargs is a bug. A silent config drift will make the parametrized test compare two different deprecations instead of the same one in two application forms.

#### Unification pattern — shared version kwargs and hoisted instances

When three or more `@deprecated(...)` or `@deprecated_class(...)` call sites share the same `(deprecated_in, remove_in[, num_warns])` combination, extract the repeated kwargs into a named `dict` constant and splat it at each call site. This eliminates silent version drift and makes bulk version-bump changes a one-line edit.

Naming convention: `_DEPRS_CASE_<SLUG>_ARGS` where `<SLUG>` is an ALL_CAPS descriptor of the usage context (e.g. `PROXY_LEGACY`, `TGT_MODE`, `STD_INF`). Type-annotate as `dict[str, Any]` to avoid mypy narrowing complaints on heterogeneous values.

```python
from typing import Any

# Reusable deprecation-version kwarg groups.
_DEPRS_CASE_PROXY_LEGACY_ARGS: dict[str, Any] = {"deprecated_in": "0.1", "remove_in": "0.2", "num_warns": -1}
_DEPRS_CASE_TGT_MODE_ARGS: dict[str, Any] = {"deprecated_in": "1.2", "remove_in": "2.0"}


@deprecated_class(**_DEPRS_CASE_PROXY_LEGACY_ARGS)
class DeprecatedEnum(Enum): ...


@deprecated_class(target=NewEnum, **_DEPRS_CASE_PROXY_LEGACY_ARGS)
class RedirectedEnum(Enum): ...


@deprecated(**_DEPRS_CASE_TGT_MODE_ARGS, target=TargetMode.NOTIFY, num_warns=-1)
def depr_target_mode_whole_warns_on_every_call(x: int) -> int: ...
```

**Rules:**

- Minimum **3 call sites** before extracting — two occurrences stay inline.
- Only group call sites where **all three** of `deprecated_in`, `remove_in`, and `num_warns` are identical (or all three omit `num_warns`). Sites that differ on any key stay inline. One existing exception predates this rule: `**_DEPRS_CASE_STD_ARGS, num_warns=1` in `tests/collections/api_deprecated/core.py`. Do not add more.
- `_class_deprecation_*` shared instances (see above) and `_DEPRS_CASE_*` constants both go in the **constants block at the top of `tests/collections/api_deprecated/core.py`**. Place them right after `_SHORT_MSG_FUNC` / `_SHORT_MSG_ARGS`. This makes version metadata scannable in one place.
  - Sibling collection modules import shared constants and instances from there; the original module never imports from its siblings.
  - `misconfigured.py` keeps its own `_DEPRS_CASE_OLD_ARGS`. `tests/integration/audit/test_action.py` copies that file into a standalone package that can import only from `deprecate`. `policy.py` and `pep702.py` also define module-local constants for their own schedules.
- When adding a new fixture group that would form a third call site for an existing tuple, extract rather than inline.
- **Exception — fixtures under `assert_type`:** a fixture whose *static* type is pinned by `assert_type` spells its version kwargs out inline. Currently this covers `DeprecatedColorEnumFunctional` and `DeprecatedPaletteFunctionalFallback`, asserted in `tests/unittests/proxy/test_factories.py`. mypy resolves an overloaded call against a `dict[str, Any]` splat by falling back to `Any`. This erases the overload the assertion exists to verify. Do not "unify" these back into a `_DEPRS_CASE_*` splat — the assertion would keep passing while proving nothing.

#### Docstrings in test collections

Functions in `api_deprecated/`, `misconfigured.py`, `chains.py`, `policy.py`, `pep702.py`, and `docstrings.py` must have Google-style docstrings with a **user-first focus**. Describe the real-world scenario a user would encounter, not just the technical configuration. This keeps tests grounded in actual use cases and helps contributors understand *why* each deprecation pattern exists.

Use a one-line summary of the deprecation pattern, then an `Examples:` section describing the user scenario:

```python
from deprecate import TargetMode, deprecated


@deprecated(target=TargetMode.NOTIFY, deprecated_in="0.2", remove_in="0.3")
def decorated_sum_warn_only(a: int, b: int = 5) -> int:
    """Warning-only deprecation with no forwarding.

    Examples:
        The function is going away but has no replacement yet. The user gets
        warned, but the original body still executes (TargetMode.NOTIFY).
    """
```

#### Test requirements

> [!IMPORTANT]
>
> **All new features and bug fixes must include tests.** This is non-negotiable.

- Every new function or behavior change must have accompanying tests.
- For every new utility or feature, include tests for:
  1. Happy path — expected correct behavior with valid inputs
  2. Failure path — expected errors are raised with appropriate messages
  3. Edge cases — the ones a user can plausibly reach, such as None types, empty inputs, circular chains, missing arguments or boundary conditions; a contrived case needs neither a test nor a branch
- **Group related tests in classes** — use test classes when you have multiple related tests or need shared fixtures.
- **Avoid redundant naming** — don't repeat class context in test method names (e.g., in `TestDeprecatedWrapper`, use `test_shows_warning` not `test_deprecated_wrapper_shows_warning`).
- **Use fixtures for independence** — use pytest fixtures to reset state between tests. Add `autouse=True` fixtures when a class needs per-test reset.
- **One behavior per test** — each test method should verify one specific aspect.
- **Parametrize look-alike tests** — when tests in one class differ only in inputs or expected values, write one `pytest.mark.parametrize(...)` test with a `pytest.param(..., id=...)` per case, and keep each case's scenario in the docstring. Keep the tests separate when:
  - they need different patch setup or behavior. A patch target that varies by parameter can still use a shared setup.
  - most of the body would sit inside `if`/`else` branches. An `if`/`else` on a parameter is fine while most of the code (such as setup, the call under test and assertions) stays shared by all cases; when branches hold the bulk of the body, parametrizing defeats its own point.
  - the parameters would be large multi-line literals that read worse than separate tests.
- **Parametrize before adding a test** — before writing a new `test_*` function, look in the same class for one with the same call shape and add a case to it.
  - An object built from a decorator stack or a docstring counts as a parameter when a small builder makes it. Keep the tests separate when the builder is longer than the tests it replaces.
  - A patched return value that differs per case is a parameter too: patch it in the body.
  - A test that asserts a line number or a definition site stays separate.
- **Tests cover real or plausible cases** — each test states a scenario a user's code could contain: a reported bug, a documented behaviour, a shape seen in a real package, or a hypothetical one with a plausible author.
  - Do not write a test only to reach a branch or to pin a helper's current output. The tests also show that the code is needed, so a branch without a case is deleted, not tested.
  - Assert the result the user relies on. "Did not crash", an empty list or a table header also passes for a scan that read nothing.
  - Prefer an independent oracle for the expected value: the import scan for `--static`, the documented output for docs.
- **Test file limit** — split a `test_*.py` file that passes 2600 lines by concern into sibling files, as `tests/unittests/proxy/test_core*.py` does, with shared helpers in the folder's `_helpers.py` or `conftest.py`. Fixture modules under `tests/collections/` are not bound by the limit.
- **One `pytest.param` per line** — put each `pytest.param(...)` of a case list on its own line, never beside another case or the opening bracket. A trailing comma after the last case makes `ruff format` keep that layout.
- **Static mocks are decorators** — when the target and the replacement are known at import time, use `@patch`, `@patch.object` or `@patch.dict` instead of a `with patch(...)` block or a `monkeypatch.setattr`/`setitem`/`setenv` call in the test body. Patch in the body only when:
  - the value comes from a fixture, a local variable or a test parameter;
  - the patch must cover only part of the test;
  - the code under test mutates an explicitly supplied replacement, such as a mutable `new`, `return_value`, or exception instance used as `side_effect`. Create a fresh replacement per test. The default mock is fresh on each invocation, and `new_callable` lets you supply a factory for custom replacements.
  - the test patches `sys.modules` and needs to preserve other imports made during the test. Use `monkeypatch.setitem` or `monkeypatch.delitem` for the specific keys. Both decorator and context-manager forms of `patch.dict` restore the whole mapping on exit.
  - you need `monkeypatch.delattr`, `delenv`, `delitem`, `chdir` or `syspath_prepend`.
- **Assertions on warnings:** Use `pytest.warns(FutureWarning|DeprecationWarning)` to verify deprecation warnings are emitted correctly.
- **Scenario description in docstrings** — every non-trivial test method must include a prose paragraph after the one-line summary that describes the real-world situation being tested. A one-line summary alone is not sufficient for complex tests.

```python
def test_warns_on_read(self) -> None:
    """FutureWarning fires on property read access.

    A user accesses a deprecated property on an existing object and
    expects a FutureWarning with the original value still returned.
    """
```

**For bug fixes:**

- Use **Test-Driven Development (TDD)**: Write a failing test that reproduces the bug first, then implement the fix to make it pass. This ensures the bug is truly fixed and won't regress.

Example:

```python
import pytest


class TestMyFeature:
    """Test suite for my feature."""

    @pytest.fixture(autouse=True)
    def reset_state(self) -> None:
        """Reset state before each test."""
        # Reset any shared state

    def test_basic_functionality(self) -> None:
        """Test that feature works correctly."""
        # Test one specific behavior
```

> [!NOTE]
>
> Test classes are most beneficial when you have multiple tests or need fixtures. For single standalone tests, a simple test function is sufficient.

### Coding-Agent Plugin (`plugins/pydeprecate/`)

- **Three-way sync**: `src/deprecate/` (code) ↔ `README.md`/`docs/llms.txt`/`docs/{usage,audit,integrations,adoption,migration}/*.md` (docs) ↔ `plugins/pydeprecate/skills/*/SKILL.md` (plugin). A public API change updates all three; a `SKILL.md` referencing an identifier not in the installed API is a bug.
  - `test_skill_docs_reference_real_api` in `tests/integration/package/test_agent_plugin.py` guards backticked identifiers and call forms against the installed API:
    - bare tokens (module exports, `TargetMode` members, decorator kwargs such as `deprecated_class`, `TargetMode.ARGS_REMAP` or `skip_if`);
    - the `deprecate.`/`TargetMode.` prefix of dotted tokens;
    - for each unqualified backticked call such as `find_deprecation_wrappers(..., recursive=True)`, the callee, every `kw=` name and every `TargetMode.` member inside it.
  - Version strings, extras such as `[audit]`, and every behavioural prose claim (warning category, counter semantics, forwarding side effects) are not machine-checked. Review them by hand on any API change.
- **Docs and this guide outrank plugin guidance** — `docs/llms.txt`, this guide and `AGENTS.md` are the authoritative contract; `plugins/pydeprecate/skills/*/SKILL.md` is a cached, separately-installed copy that can lag the actual installed package version. On any conflict, trust those and fix the `SKILL.md`, never the reverse.
- **No extra blank-line spacing in `plugins/**/*.md`** — single blank line between blocks, no blank line between list items in a tight list (see existing `SKILL.md` files for the pattern).
- **Calibrate skill changes** — a change to the guidance in a `SKILL.md` is measured with a low-tier model against a hidden answer, old text against new. [`plugins/AGENTS.md`](../plugins/AGENTS.md) describes the cases, the shielding, the grading and the gate, which is advisory for now.
- **Recalibrate with every release** — part of [Preparing a Release](#preparing-a-release), also when no skill text changed.
- **Version policy**: plugin `version` (in both `.claude-plugin/plugin.json` and `.codex-plugin/plugin.json`) bumps on its own cadence — skill content changed. It is independent of the package's `__version__`.
  - One pull request or direct commit to `main` bumps the plugin `version` once, counted from `main`: minor when a skill gains something new, otherwise patch, never both. See [Bump the version once per change](../plugins/AGENTS.md#bump-the-version-once-per-change).
  - Each manifest also declares `compatible_package_version` (PEP 440 specifier, e.g. `">=0.10"`). This floating support window has a floor of the current minor version minus three (`0.14` → `>=0.11`), bumped at every minor release and whenever a skill drops support for an older spelling. The window never reaches back across a major release: while the current minor is below three (`1.0` to `1.2`), the floor is clamped to `>=X.0` of the current major.
  - The field is a repo-side convention, not a host signal: `claude plugin validate` reports it as an unknown field that Claude Code ignores at load time, and Codex has no validator. The same range is therefore repeated in prose ("Verified against pyDeprecate …") as the first body paragraph of the `SKILL.md` files, which is where agents read it. Update both together.
  - Identifiers the `SKILL.md` files reference that are newer than the floor carry an inline since-note naming the release and the older spelling or fallback, such as `message_template` (since v0.12; `template_mgs` before v0.12) or `get_deprecation_config` (since v0.13). Check `CHANGELOG.md`, not guesswork.
  - Never collapse the two fields into one shared number. The `plugin-compat-floor` pre-commit hook (`.github/scripts/check_plugin_compat_floor.py`) enforces this:
    - The manifests agree.
    - The floor is within three minors of `__version__`.
    - The `SKILL.md` prose mirrors it.
  - It is a policy check, so it lives in pre-commit rather than the test suite: a stale floor is maintainer housekeeping, not a package failure. The script is self-contained, so it also runs on pre-commit.ci.
  - The skills fetch the root agent guide `https://borda.github.io/pyDeprecate/llms.txt`, which tracks the development line. The since-notes and the `deprecate.__version__` check keep an agent on an older release inside the window from calling an API it does not have.

### Common Patterns

Every deprecation states its `deprecated_in` and `remove_in` versions, and its warning carries a migration message: it names the replacement, or says that there is none.

<details>
<summary>Adding a new deprecation wrapper (in test collections)</summary>

```python
# tests/collections/api_current/core.py — the new implementation
def new_implementation(x: int) -> int:
    """New implementation."""
    return x * 2


# tests/collections/api_deprecated/core.py — the deprecated wrapper
from deprecate import deprecated
from tests.collections.api_current.core import new_implementation


@deprecated(target=new_implementation, deprecated_in="1.0", remove_in="2.0")
def old_implementation(x: int) -> int:
    """Deprecated: use new_implementation instead."""


# tests/integration/calls/test_functions.py — the test
import pytest
from tests.collections.api_deprecated.core import old_implementation


def test_deprecation_warning() -> None:
    with pytest.warns(FutureWarning, match="was deprecated"):
        assert old_implementation(5) == 10
```

</details>

<details>
<summary>Argument renaming</summary>

```python
from deprecate import TargetMode, deprecated


@deprecated(target=TargetMode.ARGS_REMAP, deprecated_in="1.0", remove_in="2.0", args_mapping={"old_param": "new_param"})
def my_func(old_param: int = 0, new_param: int = 0) -> int:
    """Function with renamed parameter."""
    return new_param
```

</details>

<details>
<summary>Testing without warnings</summary>

```python
from deprecate import assert_no_warnings


def test_without_warning() -> None:
    with assert_no_warnings(FutureWarning):
        # ... test code that should not emit warnings
        pass
```

</details>

## 📝 Documentation Site

The project ships two separate documentation surfaces:

| Surface               | File                                    | Purpose                                                                 |
| --------------------- | --------------------------------------- | ----------------------------------------------------------------------- |
| PyPI cover page       | `README.md`                             | Install instructions, full API reference — do **not** prune             |
| Docs site home        | `docs/index.md`                         | Curated overview — links to topic pages; **not** a README copy          |
| Getting started       | `docs/getting-started.md`               | Install + quick-start                                                   |
| How it works          | `docs/how-it-works.md`                  | Decoration time, call time, audit time                                  |
| Use cases             | `docs/usage/index.md`                   | Patterns extracted from real usage                                      |
| Deprecation lifecycle | `docs/usage/lifecycle.md`               | Warn, migrate, audit, remove: the ordered procedure                     |
| Class attributes      | `docs/usage/attributes.md`              | Selective attribute deprecation                                         |
| void() helper         | `docs/usage/void-helper.md`             | void() stub helper reference                                            |
| Migration guide       | `docs/migration/index.md`               | Source-version upgrade paths to the current API                         |
| Migration deltas      | `docs/migration/_deltas/`               | Heading-free interval snippets split into `breaking/` and `behavior/`   |
| Audit tools           | `docs/audit/index.md`                   | validate\_\* and find_deprecation_wrappers()                            |
| Audit policy          | `docs/audit/policy.md`                  | Removal deadlines and deprecation policy rules                          |
| CI integration        | `docs/audit/ci-integration.md`          | Pre-commit and GitHub Actions audit setup                               |
| Testing               | `docs/integrations/testing.md`          | Testing deprecated code and suppressing warnings in tests               |
| Docs integration      | `docs/integrations/docs-integration.md` | Sphinx and MkDocs rendering of deprecation notices                      |
| Adoption guides       | `docs/adoption/*.md`                    | Tool comparison, converting existing deprecations, coding-agent recipes |
| Troubleshooting       | `docs/troubleshooting.md`               | Q&A; also drives FAQPage JSON-LD                                        |
| Theme override        | `docs/overrides/main.html`              | Jinja2 template — OG tags + JSON-LD per page; **prettier-excluded**     |
| AI discoverability    | `docs/llms.txt`                         | Spec-compliant link directory for AI crawlers                           |
| AI crawler policy     | `docs/robots.txt`                       | Crawler allow/block rules; comment links to `docs/llms.txt`             |

### Heading rules

Headings are navigation and anchors, so keep them predictable across pages:

- **Numbered H2s** — write `## N. Verb phrase` only on a page that is one ordered procedure, with the numbered H2s in one contiguous run (`docs/usage/lifecycle.md`, `docs/how-it-works.md`). A closing unnumbered H2 such as `## See also` may follow the run.
- **`Label N —`** — use it only for a stable name that other pages cite, such as `Mode 1 —` in `docs/usage/modules.md`. Do not number patterns or options (`Pattern N —`, `Option N:`).
- **Sentence case** — capitalise the first word, proper nouns and code only, for every heading below the H1.
- **H1 matches the nav** — the H1 wording equals its `mkdocs.yml` nav label (case-insensitive); the home page `docs/index.md` is the exception (visually hidden H1 `pyDeprecate`, nav label `Home`).
- **One H1, no skipped levels** — one H1 per page; an H3 never sits directly under the H1.
- **Closing links section** — name it `## See also`, never `Related pages`, `Next steps` or `Where to go next`.
- **Anchors** — dropping a number or changing wording changes the anchor slug; grep inbound `#anchor` links in `docs/`, `README.md`, `docs/llms.txt` and `mkdocs.yml` (`extra.anchor_moves` keys) before renaming.

### Writing style

- **Honest and optimistic docs** — describe what the library really does, and cover every supported user scenario in the topic pages and the [use-cases](../docs/usage/index.md) map.
  - Present a limitation as a small known edge with its workaround: a short plain paragraph under its own heading, with a block only for the few that can silently give a wrong result. Do not dwell on it.
  - Where a limitation can block real work, invite the reader to [open an issue](https://github.com/Borda/pyDeprecate/issues) with their practical use case; we are happy to discuss it and integrate it when it fits.
- **Active emphasis in human-facing docs** — break up monotone prose with markup:
  - **bold** marks the decision, rule or consequence the reader must not miss, typically the lead-in phrase of a key bullet;
  - *italic* marks a term at its first use, or a contrast such as *when*, *only*, *before*;
  - underline, written `<u>…</u>`, marks the single most critical caveat of a section, at most two per page;
  - keep it to about one emphasised phrase per three sentences, never a whole sentence or list, and never inside code, headings or link text;
  - use underline only in `docs/` pages, never in `README.md` (PyPI), `docs/llms*.txt` or `plugins/**`.
- **Tight lists in every `*.md`** — no blank line between list items or before a nested list.
  - Keep blank lines only when an item holds a block that needs them (code block, table, image, admonition).
  - Write a follow-on point as a nested bullet, not an indented second paragraph. Never nest a single bullet; fold it into its parent item.

### Admonitions

Admonitions are the exception, typed by meaning. Most text is plain prose; a block that appears on every item stops signalling anything, so never give each list item or limitation its own block, never stack two blocks, and keep to a page budget:

- **Budget** — at most 4 blocks on a page under 250 lines and 8 on a longer one, collapsibles and blocks inside tabs included, with at most 2 `warning` and 1 `abstract` per page.
- **Troubleshooting page** — `docs/troubleshooting.md` allows at most one block per `###` question, never before the first prose paragraph (the FAQPage JSON-LD is built from it).
- **Last to drop** — a `note` or `tip` that orients the reader at the start of a section, bridges from the old way of thinking to the new, or makes a step easier is welcome.
- **Fixed forms** — a block holding a fenced code block that phmdoctest runs, and a block that mirrors library output such as `!!! warning "Deprecated in …"`, keep their form.
- **Titles** — give a block a short title, and use none for a single sentence that is not a hazard.

Use the full range the site supports (`admonition`, `pymdownx.details`, `pymdownx.tabbed`):

| Block              | Use it for                                              |
| ------------------ | ------------------------------------------------------- |
| `note`             | a neutral aside                                         |
| `info`             | background or a version fact such as "Changed in v0.15" |
| `tip`              | a shortcut or a workaround                              |
| `example`          | a worked scenario                                       |
| `abstract`         | one summary at the top of a long page                   |
| `success`          | the outcome to expect                                   |
| `question`         | an FAQ entry                                            |
| `quote`            | an external source                                      |
| `warning`          | only behaviour that silently gives a wrong result       |
| `danger`           | only data loss, security or an irreversible step        |
| `failure`, `bug`   | an error to expect or a known defect                    |
| `??? type "Title"` | long optional detail, collapsible                       |
| `=== "Title"` tabs | parallel variants such as pip and uv, or Python and CLI |

### Video embeds

Never commit a video file. The `check-added-large-files` hook caps a file at 250 KB, and the file would stay in git history.

- Upload it as a GitHub `user-attachments` asset and reuse that URL.
- In `docs/`, embed it with `<video controls preload="metadata">`, one `<source>` and a direct link below the player.
- In `README.md`, put the video URL alone on its own line, which GitHub renders as a player and PyPI as a link. Before upload, make the thumbnail asset from the [wiki](https://github.com/Borda/pyDeprecate/wiki) for that video its opening frame.

### Local Build

Run the commands below inside the virtual environment from [Quick Start](#-quick-start) (`uv venv`, then activate it), so `make` finds the installed docs dependencies.

```bash
# Install docs dependencies (the `docs` group, separate from the `tests` group)
uv pip install -e ".[audit]" --group docs

make docs-build   # one-shot build with strict mode (fails on warnings)
make docs-serve   # live-reload preview at http://127.0.0.1:8000
make docs-tests   # regenerate tests/integration/test_readme.py and tests/docs/test_*.py
```

> [!NOTE]
>
> Every Python code block in a docs page is extracted by `phmdoctest` and executed as a test. After updating any `docs/**/*.md` code example, regenerate the corresponding `tests/docs/test_<name>.py` file using the commands above. The generated files are gitignored — CI regenerates them automatically before running pytest.

> [!NOTE]
>
> The `git-revision-date-localized` plugin requires a full git history. Run `git fetch --unshallow` (or use `fetch-depth: 0` in CI) if revision dates show as today for old files.

### Consistency Rules

When making changes, keep all surfaces in sync:

1. **New, renamed or changed public API** — update `README.md` (API reference) **and** the relevant `docs/` topic page.
2. **New use-case pattern** — add an entry to `docs/usage/index.md`.
3. **New troubleshooting item** — add a Q&A block to `docs/troubleshooting.md`; the `FAQPage` JSON-LD in `docs/overrides/main.html` is generated by `docs/mkdocs_hooks.py` from each `###` question under a topic `##` heading and its first prose paragraph. Add the item to `docs/troubleshooting.md` only, and never edit the JSON-LD by hand.
4. **README stays authoritative for install and full API** — `docs/index.md` is a curated overview that links out, never a verbatim copy.
5. **Never copy README → docs in CI** — the build workflow (`build-docs.yml`) does not copy `README.md`; tracked `docs/index.md` is used directly.
6. **AI crawler policy** — when a new mainstream AI crawler is released, add a `User-agent: <bot> / Allow: /` pair to `docs/robots.txt`. The comment line referencing `docs/llms.txt` must stay current if the llms.txt URL changes.
7. **Migration fragments use minor-line granularity** — store required rewrites under `_deltas/breaking/v0.N-to-v0.M.md` and observable changes under `_deltas/behavior/v0.N-to-v0.M.md`.
   - Include only changes that require existing users to rewrite code or account for different behavior. Keep addition-only notes in the changelog and relevant topic guide.
   - Patch and post releases are folded into the minor interval whose destination contains them. Do not create patch-specific fragments or `Coming from` sections.
   - Fragments intentionally omit headings and outer admonitions. The `Coming from ...` section and its `Breaking changes` / `Behavior changes` tabs provide that context after injection. Keep each compatibility item in exactly one category.
   - Atomic minor intervals can be composed. A verified cumulative file such as `v0.4-to-v0.12.md` may replace a long include chain when it stays self-contained.
8. **Structural changes** — after adding, moving, renaming or deleting a file, folder or module, immediately update the [Project Structure](#project-structure) tree and the [Test Organization](#test-organization) table here, and every other `*.md` that references the affected path or name.

### Moving or Renaming Pages

Readers arrive from README links on PyPI, search results, bookmarks and `docs/llms.txt`. A moved, renamed or deleted page, or a heading that moves to another page, must keep its old address working:

- **Page moved or renamed:** add `old/path.md: new/path.md` to `plugins.redirects.redirect_maps` in `mkdocs.yml`. The plugin writes a stub at the old URL that keeps the `#anchor`. Never delete a line from that map.
- **Section moved to another page:** add `old-anchor: new/page.html` under `extra.anchor_moves` in `mkdocs.yml`. `docs/overrides/main.html` follows it when the anchor is missing on the page the old link reached.
- **Links:** update every link to the old address in `docs/`, `README.md`, `docs/llms.txt`, `plugins/**/SKILL.md`, `.github/` and docstrings, plus the nav and the structure tree here.
- **Check:** run `make docs-build` with no new warnings, then open the old URL in the built site and confirm it lands on the new page.

Older releases keep their own versioned copy of the site, so this protects the `stable` and `latest` aliases.

### Code Example Conventions

Two audiences read the docs examples — name accordingly.

**Human-facing docs** (`docs/{usage,audit,integrations,adoption,migration}/*.md`, `README.md`, `docs/index.md`) — domain-realistic, story-telling names (e.g. `score` → `score_predictions`, `detect` → `detect_objects`).

Readers understand *why* the rename happened. Never use generic placeholders like `old_func` / `new_func`.

**AI-facing docs only** (`docs/llms.txt`, `docs/llms-full.txt`, `plugins/pydeprecate/skills/*/SKILL.md`) — generic placeholder names (`old_func`/`new_func`, `old_arg`/`new_arg`). Must not appear in the human-facing docs pages, `README.md`, or `docs/index.md`. `SKILL.md` prose task examples (e.g. "Deprecate `old_func` in `package.module`, deprecated_in=1.4, remove_in=2.0.") are fine as-is — the generic-name rule applies to code identifiers, not to natural-language request examples.

**Orientation comments** — every paired example (new API + deprecated wrapper) opens with:

- '# NEW API — <one-line purpose>' above the replacement function
- '# DEPRECATED API — `old_name` replaced by `new_name`' above the deprecated decorator

Use `# NEW/FUTURE API —` when the replacement is defined in the same block immediately before the deprecated wrapper.

**Release references** — in docs prose, `SKILL.md` files and docstrings, write every pyDeprecate release, older or future, with a `v` prefix: "since v0.16", "removed in v1.0", "before v0.12 use `template_mgs`". For availability that continues to the latest release write "since vX", never "from vX", "vX+", "vX or later" or "in vX" (meaning "since vX"); for anything lower write "before vX", never "on vX and older" or "pre-vX". "In vX" stays correct for a one-time event: "renamed in v0.12", "removed in v1.0". Exact literals keep the bare number:

- code values such as `deprecated_in="0.16"` and `remove_in="1.0"`;
- version specifiers such as `>=0.13` and `pydeprecate>=0.16`;
- printed output and `__version__` values;
- the SKILL.md sentence "Verified against pyDeprecate `>=X.Y`", which the `plugin-compat-floor` hook parses.

Python and third-party versions never take the prefix ("Python 3.9"), and neither do example versions of a user's own package.

**`attrs_mapping` key naming** — keys must be the original names callers use today (at deprecation time), never a meta-name like `legacy_X` or `deprecated_X`. The key is what callers call *now*; the value is what they should migrate to. If a function was introduced as `compute` and is now renamed to `add`, write `{"compute": "add"}`, not `{"legacy_compute": "add"}` — no one names a function `legacy_compute` at introduction time.

### Keeping AI-agent documentation in sync

`docs/llms.txt` is a machine-readable contract. AI coding assistants and agent frameworks fetch it before generating any pyDeprecate code. An inaccuracy there propagates into every AI-generated snippet at scale.

**What `docs/llms.txt` contains:** package facts, links to human-facing docs, and Agent notes (critical mental model, anti-patterns with WRONG/CORRECT pairs, decision flowchart for choosing the right API).

**The comprehensive sync rule:** these five surfaces must always agree: public-API module docstrings (`routine.py`, `audit/__init__.py`, `proxy/__init__.py`, `utils.py`) ↔ inline comments in changed `src/` files ↔ `README.md` ↔ the relevant `docs/usage/*.md` topic page ↔ `docs/llms.txt`. Additionally update `docs/robots.txt` when AI crawler policy changes.

| When you change...                                                          | Also update...                                                                                                                                                                                                                                                                                                                                   |
| --------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Public API behavior (parameter meaning, forwarding semantics, default mode) | affected module docstrings (`routine.py`, `audit/__init__.py`, `proxy/__init__.py`, `utils.py`) · inline comments in changed `src/` files · `README.md` Quick Start · relevant `docs/usage/*.md` topic page · `docs/llms.txt` § Agent notes · `docs/troubleshooting.md` (add or update a Q&A) · affected `plugins/pydeprecate/skills/*/SKILL.md` |
| A new supported deprecation pattern                                         | `docs/usage/index.md` (new entry) · relevant `docs/usage/*.md` topic page · `docs/llms.txt` Decision Flowchart                                                                                                                                                                                                                                   |
| A newly discovered anti-pattern                                             | `docs/llms.txt` § Anti-patterns · relevant `docs/usage/*.md` topic page (admonition type matched to the consequence)                                                                                                                                                                                                                             |
| A `TargetMode` value (added, renamed, removed)                              | `docs/llms.txt` Critical mental model and Decision Flowchart · relevant `docs/usage/*.md` topic page · `README.md`                                                                                                                                                                                                                               |
| A new mainstream AI crawler is released                                     | `docs/robots.txt` (new `User-agent: <bot> / Allow: /` block)                                                                                                                                                                                                                                                                                     |

> [!IMPORTANT]
>
> `docs/llms.txt` is the highest-leverage surface for AI agents. Update it in the same commit as the code change — never as a follow-up.

**Keep `docs/llms.txt` compact** — agents pay for every token, so the file spends none on layout:

- Break a code fence or flowchart at logical steps, one step per line, and never hard-wrap a long step onto hanging-indent continuation lines. Split a long note at its `;` into separate `Note:` lines instead.
- Leave tables unpadded (mdformat skips this file on purpose), use one blank line between sections and none inside a block, and indent only what the syntax needs.
- Never edit or commit `docs/llms-full.txt`: it is gitignored and generated from `docs/llms.txt` plus an API map by `make llms-full` (also run by `make docs-build` and the docs workflow).

### Template Override

`docs/overrides/main.html` is a Jinja2 template (MkDocs Material `custom_dir`). It is excluded from prettier (`^docs/overrides/.*\.html$` in `.pre-commit-config.yaml`) because prettier corrupts Jinja2 syntax. Do not put Markdown content files in `docs/overrides/` — that directory is excluded from MkDocs page output via `exclude_docs` in `mkdocs.yml`.

## 📄 License

By contributing, you agree that your contributions will be licensed under the same license as the project (see [LICENSE](../LICENSE) file).

______________________________________________________________________

<div align="center">

**Questions about security?** See our [Security Policy](SECURITY.md) for reporting vulnerabilities.

Made with 💙 by pyDeprecate contributors.

</div>
