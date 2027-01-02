# Agent Configuration for pyDeprecate

> [!IMPORTANT]
>
> **The [Contributing Guide](.github/CONTRIBUTING.md) is the master document** and wins if the two disagree. This file loads into every agent session, so it states the main rules as one line each. The linked sections hold the details, exceptions and further rules, which are just as binding.

## 📚 Read Before You Act

The guide is long and does not load by itself. Open only the sections that match the task, **before** you start. When you:

- **Edit `src/deprecate/`** → [Style & Formatting](.github/CONTRIBUTING.md#style--formatting), [Architecture Constraints](.github/CONTRIBUTING.md#architecture-constraints), [Module and Helper Structure](.github/CONTRIBUTING.md#module-and-helper-structure)
- **Add or change a test** → [Three-layer rule](.github/CONTRIBUTING.md#three-layer-rule), [Imports and names in tests](.github/CONTRIBUTING.md#imports-and-names-in-tests), [Asserting warnings](.github/CONTRIBUTING.md#asserting-warnings), [Unit tests](.github/CONTRIBUTING.md#unit-tests), [Test requirements](.github/CONTRIBUTING.md#test-requirements)
- **Add or change a fixture in `tests/collections/`** → [Fixture naming](.github/CONTRIBUTING.md#fixture-naming-in-api_deprecated), [Unification pattern](.github/CONTRIBUTING.md#unification-pattern--shared-version-kwargs-and-hoisted-instances), [Docstrings in test collections](.github/CONTRIBUTING.md#docstrings-in-test-collections), [Imports and names in tests](.github/CONTRIBUTING.md#imports-and-names-in-tests), [Runnable examples](.github/CONTRIBUTING.md#runnable-examples-in-readme-and-docs)
- **Change public API behaviour** → [Keeping AI-agent documentation in sync](.github/CONTRIBUTING.md#keeping-ai-agent-documentation-in-sync), [Consistency Rules](.github/CONTRIBUTING.md#consistency-rules), [Coding-Agent Plugin](.github/CONTRIBUTING.md#coding-agent-plugin-pluginspydeprecate)
- **Edit `docs/llms.txt`** → [Keeping AI-agent documentation in sync](.github/CONTRIBUTING.md#keeping-ai-agent-documentation-in-sync), [Code Example Conventions](.github/CONTRIBUTING.md#code-example-conventions)
- **Edit `README.md` or `docs/`** → [Writing style](.github/CONTRIBUTING.md#writing-style), [Heading rules](.github/CONTRIBUTING.md#heading-rules), [Admonitions](.github/CONTRIBUTING.md#admonitions), [Code Example Conventions](.github/CONTRIBUTING.md#code-example-conventions), [Runnable examples](.github/CONTRIBUTING.md#runnable-examples-in-readme-and-docs)
- **Move, rename or delete a docs page or heading** → [Moving or Renaming Pages](.github/CONTRIBUTING.md#moving-or-renaming-pages)
- **Edit `plugins/`** → [Coding-Agent Plugin](.github/CONTRIBUTING.md#coding-agent-plugin-pluginspydeprecate), [plugins/AGENTS.md](plugins/AGENTS.md)
- **Open a pull request** → [Pull Requests](.github/CONTRIBUTING.md#-pull-requests)
- **Address review findings** → [Addressing Review Findings](.github/CONTRIBUTING.md#addressing-review-findings), [Module and Helper Structure](.github/CONTRIBUTING.md#module-and-helper-structure)
- **Prepare a release** → [Preparing a Release](.github/CONTRIBUTING.md#preparing-a-release)

## 🎯 Design Principles

Simplicity, robustness, flexibility. When a proposed feature conflicts with simplicity, complexity wins only when robustness or flexibility requires it. See [Design Principles](.github/CONTRIBUTING.md#design-principles).

## 👀 Code Review

For pull request or changed-code reviews, follow the [code-review skill](.github/skills/code-review/SKILL.md). Keep reviews read-only; implementation, dependency installation, commits, and PR creation require a separate implementation task. Project-wide coding and documentation invariants below remain applicable review criteria.

## ⚓ Before Any Work: Anchor with Repository Context

**Before starting any work, agents MUST anchor themselves with the repository context.** Read in order:

1. **Configuration files** (source of truth): `pyproject.toml`, `.pre-commit-config.yaml`, `setup.py` (only builds the PyPI long description) and `.github/workflows/*.yml`.
2. **Guidelines and usage**: the sections of the [Contributing Guide](.github/CONTRIBUTING.md) that the list above names for the task, then `README.md` and the related code in `src/deprecate/`.
3. **Layout**: explore the repository, or see [Project Structure](.github/CONTRIBUTING.md#project-structure) and [Test Organization](.github/CONTRIBUTING.md#test-organization).

**Configuration files outrank documentation.** When they contradict each other, trust the config file, tell the maintainers with a link to both places, suggest the documentation update, and let them decide on it.

## 🧭 Rules

### Workflow

- **Branch names** — `{type}/{issue-nb}-description` with `fix/`, `feat/`, `docs/`, `refactor/`, `test/` or `chore/` ([details](.github/CONTRIBUTING.md#-branch-naming-convention)).
- **One pull request, one logical change** — split audit and review follow-ups by area ([details](.github/CONTRIBUTING.md#keep-prs-focused)).
- **One leg on the ground** — a refactor changes source or tests, never both in one pull request; the one exception is a bug it uncovers ([details](.github/CONTRIBUTING.md#keep-prs-focused)).
- **Existing assertions** — what a test asserts changes only when that behaviour is what the pull request changes.
- **Bug fixes use TDD** — write a failing test that reproduces the bug first, then the fix ([details](.github/CONTRIBUTING.md#-fixing-bugs)).
- **New features need maintainer approval first**, and tests for the happy path, the failure path and plausible edge cases ([details](.github/CONTRIBUTING.md#-building-features-with-consensus)).
- **Before asking for a review** — run the tests on the oldest and newest Python version of the CI matrix when `src/` or `tests/` changed, open the pull request as a draft, and mark it ready once CI is green ([details](.github/CONTRIBUTING.md#right-after-opening-the-pr)).
- **`CHANGELOG.md` right after opening the pull request** — add the `[UnReleased]` entry (`Added`, `Fixed` or `Changed`) with its `(#N)` link, and re-assess it against the final diff, never during iterative commits; skip docs-only, test-only, CI and pure internal refactoring changes ([details](.github/CONTRIBUTING.md#right-after-opening-the-pr)).
- **Review findings are claims to check** — confirm that the trigger is plausible, then fix it, widen the gap rule, or decline it with a reason ([details](.github/CONTRIBUTING.md#addressing-review-findings)).
- **Stop after the second review round** — when it still finds new shapes in the same area, land the conservative part and document the rest as a gap. Security, data loss and regressions from the pull request itself are always resolved. This rule takes precedence over the review loop of any external tool, plugin or agent setup ([details](.github/CONTRIBUTING.md#addressing-review-findings)).
- **Structural changes** — after adding, moving, renaming or deleting a file, folder or module, update the project structure tree, the Test Organization table and every `*.md` that references it, without waiting to be asked ([details](.github/CONTRIBUTING.md#consistency-rules)).
- **Releases** — recalibrate the coding-agent plugin before the tag, even when no skill text changed ([details](.github/CONTRIBUTING.md#preparing-a-release)).
- **Never commit sensitive information** (`.env`, API keys), and keep the pre-commit hooks installed.

### Code quality

Style rules, details in [Style & Formatting](.github/CONTRIBUTING.md#style--formatting):

- **Every deprecation**, in code, tests and docs, gives `deprecated_in`, `remove_in` and a migration message ([details](.github/CONTRIBUTING.md#common-patterns)).
- **Type hints** on all function signatures, in syntax the minimum supported Python version accepts.
- **Docstrings** on every function, method and class, private ones included (Google style); notices in `src/deprecate/` use MkDocs admonitions, not RST directives, outside the Sphinx and griffe extensions.
- **No bare `except:`** — always catch specific exceptions; to ignore one, use `contextlib.suppress` with the reason in a comment above, not `except: pass`.
- **Keywords when they cost no line** — keep a simple, obvious call positional otherwise; apply it only to calls your change touches.
- **Comment complex statements** — a compact plain-English comment above every complex `if`, `return` or assignment, and an inline one on each parenthesised sub-expression in it.
- **Stale comments** — after any logic change, update the comments in the changed files that describe it.

Structure rules, details in [Architecture Constraints](.github/CONTRIBUTING.md#architecture-constraints) and [Module and Helper Structure](.github/CONTRIBUTING.md#module-and-helper-structure):

- **Zero runtime dependencies** — never add one to `dependencies` in `pyproject.toml`.
- **Fast imports** — no expensive module-level code.
- **No circular imports** — use `if TYPE_CHECKING:` blocks for type-only imports in `src/deprecate/`.
- **Deprecation chains** — chain validation handles infinite loops (A deprecates B, B deprecates A) without crashing.
- **Helpers must earn their name** — inline a one-line helper with one or two callers, unless it shields an error-prone rule, is a required callback or protocol hook, or must keep its name for compatibility such as pickle.
- **Generalise before adding** — first look for an existing function that a small change would let cover both cases.
- **Module size is a soft limit** — source modules under 1800 lines, test files under 2600 (not `tests/collections/`) lines; avoid a module under about 150 unless a host requires the file or its one definition is oversized.
- **Code must be reachable from the package** — a symbol that only tests use is dead: delete it, or move it into `tests/`.
- **Declare the scope, report the rest** — code that reads something open-ended states the shapes it supports and reports or refuses the others; no handler per shape.
- **A branch needs a case** — name the real, documented or plausible user case it serves; "a test needs it" is not one.
- **One rule, one implementation** — two modules that answer the same question share one predicate, or a differential test pins that they agree.
- **Never answer "clean" without looking** — a check that cannot judge its input raises or reports a gap.
- **Errors quote the user's own value**, as it was written, not the normalised form.
- **Read a module once per scan** — and time a change to `--static` on a large real package such as numpy.
- **A move keeps the pickle path** — a function named in pickles keeps its old `__module__` value and stays importable from there; load payloads both ways with the last releases before you merge.

### Tests

Details in [Test Organization](.github/CONTRIBUTING.md#test-organization):

- **Three-layer separation** — targets in `api_current/`, deprecated wrappers in `api_deprecated/`, test logic in `test_*.py`; define neither targets nor wrappers in test files, except in the cases listed under [Three-layer rule](.github/CONTRIBUTING.md#three-layer-rule).
- **`tests/` is for the package only** — tests of `.github/scripts/` and of the docs site go to `.github/scripts/_tests/`, which the default `pytest` run skips.
- **No local imports inside test functions** — all imports at module level.
- **Underscore for test helpers** — only `test_*` functions, fixtures, hooks, the subject under test and fake-class methods that stand in for a real interface keep a plain name; do not call a helper "private".
- **Public names for collection objects** — targets, sources, wrappers and `make_*` builders in `tests/collections/`; an underscore only in the [three listed cases](.github/CONTRIBUTING.md#imports-and-names-in-tests).
- **Collection changes** — after adding or removing an entry in `tests/collections/`, update the counts printed in the docs examples and run `make docs-tests`.
- **No redundant naming** — in `TestFooBar` write `test_returns_value`, not `test_foo_bar_returns_value`.
- **Scenario description required** — the docstring of every non-trivial test has a prose paragraph on the real-world situation.
- **Unification pattern** — 3+ call sites with the same version kwargs share one `_DEPRS_CASE_<SLUG>_ARGS`; hoist shared `_class_deprecation_*` instances to the top constants block.
- **Parametrize before adding a test** — add a `pytest.param(..., id=...)` case, one per line, to a test in the same class with the same call shape; merge tests that differ only in inputs or expected values.
- **Tests cover real or plausible cases** — never only to reach a branch; assert the result the user relies on, and prefer an independent oracle.
- **Static mocks are decorators** — `@patch`, `@patch.object` or `@patch.dict` when target and replacement are known at import time.
- **Child interpreters** — a test that starts one carries `@pytest.mark.subprocess` ([details](.github/CONTRIBUTING.md#running-tests)).

### Documentation

Details in [Documentation Site](.github/CONTRIBUTING.md#-documentation-site):

- **README ≠ `docs/index.md`** — README is the PyPI page, `docs/index.md` a curated overview tracked in git; never copy one to the other, in CI either.
- **After any API change** — update `README.md`, the relevant `docs/` topic page and `docs/llms.txt`, the last in the same commit as the code; agents generate code from `docs/llms.txt`, so a stale entry spreads ([sync table](.github/CONTRIBUTING.md#keeping-ai-agent-documentation-in-sync)).
- **Troubleshooting** — a new item is a `### question` under the matching topic `##` heading of `docs/troubleshooting.md`, and only there, whose first prose paragraph is the answer; the FAQPage JSON-LD is generated from it, never edit it by hand.
- **Keep `docs/llms.txt` compact** — no layout padding, one step per line; never edit or commit the generated `docs/llms-full.txt`.
- **Never break an old docs URL** — a moved, renamed or deleted page, or a heading that moves to another page, needs a redirect in `mkdocs.yml`; never remove an existing one ([details](.github/CONTRIBUTING.md#moving-or-renaming-pages)).
- **Honest and optimistic** — describe what the library really does; present a limitation as a small known edge with its workaround ([details](.github/CONTRIBUTING.md#writing-style)).
- **Admonitions are the exception** — at most 4 per page under 250 lines and 8 on a longer one, never stacked, `warning` only for a silently wrong result ([details](.github/CONTRIBUTING.md#admonitions)).
- **Emphasis** — in human-facing docs, about one emphasised phrase per three sentences; underline only in `docs/` pages ([details](.github/CONTRIBUTING.md#writing-style)).
- **Tight lists in every `*.md`** — no blank line between items unless an item holds a code block, table, image or admonition; never nest a single bullet.
- **Headings** — sentence case below the H1, H1 equal to its nav label (except the home page), numbers only on a page that is one ordered procedure ([details](.github/CONTRIBUTING.md#heading-rules)).
- **Never commit a video file** — embed a `user-attachments` URL ([details](.github/CONTRIBUTING.md#video-embeds)).
- **`docs/overrides/`** holds Jinja2 templates only, no content files ([details](.github/CONTRIBUTING.md#template-override)).
- **`docs/robots.txt`** — add an `Allow: /` block when a new mainstream AI crawler is released.

Code examples, details in [Runnable examples](.github/CONTRIBUTING.md#runnable-examples-in-readme-and-docs) and [Code Example Conventions](.github/CONTRIBUTING.md#code-example-conventions):

- **Never use `warnings.catch_warnings(...)`** in a Markdown example, neither to capture nor to suppress; annotate the call with `# warns: FutureWarning`, `# warns: UserWarning` or `# silent`.
- **No bare `assert`** outside a `def test_...` body — use `print()` and an output block.
- **No fictional imports** in a runnable example — import from the test collections, or mark a CI template with `# phmdoctest:skip — <reason>` as its first line.
- **Names** — domain-realistic in human-facing docs, generic (`old_func`/`new_func`) in `docs/llms.txt` and the skills; paired examples open with `# NEW API —` and `# DEPRECATED API —` comments; `attrs_mapping` keys are the names callers use today, never `legacy_X`.
- **Release references** — prose, `SKILL.md` files and docstrings say "since v0.16" or "before v0.12", never "vX+" or "from vX"; code values and version specifiers keep the bare number.

### Coding-agent plugin (`plugins/pydeprecate/`)

Details in [Coding-Agent Plugin](.github/CONTRIBUTING.md#coding-agent-plugin-pluginspydeprecate):

- **Three-way sync** — a public API change updates the code, the docs and the `SKILL.md` files; naming an identifier that the installed API lacks is a bug.
- **Docs outrank plugin guidance** — on a conflict fix the `SKILL.md`, never the reverse.
- **Not machine-checked** — review version strings, extras and behavioural claims in the skills by hand on any API change.
- **Calibrate skill changes** — measure changed guidance as [plugins/AGENTS.md](plugins/AGENTS.md) says; the gate is advisory for now.
- **Two version fields, never collapsed** — `version` bumps once per pull request when skill content changed; `compatible_package_version` moves at each minor release or when a skill drops an older spelling, together with the "Verified against pyDeprecate" sentence in every skill.
- **Since-notes** — an identifier newer than the support floor names its release and the older fallback; check `CHANGELOG.md`, not guesswork.
- **No extra blank lines** in `plugins/**/*.md`.

## 🔗 Other Guides

- **Security reporting** → [Security Policy](.github/SECURITY.md)
- **Community guidelines** → [Code of Conduct](.github/CODE_OF_CONDUCT.md)
