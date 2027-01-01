# Copilot Instructions for pyDeprecate

> [!TIP]
>
> **The [Contributing Guide](CONTRIBUTING.md) is the master document** for coding standards and workflow. [AGENTS.md](../AGENTS.md) states the main rules as one line each and names the sections to read for each kind of task; follow it. This file only adds an overview and the constraints Copilot needs when it has loaded nothing else.

For pull request or changed-code reviews, use the [code-review skill](skills/code-review/SKILL.md). Keep reviews read-only; implementation and commit workflows do not apply.

## Project Overview

pyDeprecate is a lightweight Python library (Python 3.9+) for decorator-based deprecation of functions, methods, and classes with automatic call forwarding. **Zero runtime dependencies** by design.

**Tech stack**: Python, pytest, setuptools, pre-commit, GitHub Actions

**Configuration files outrank documentation.** Trust `pyproject.toml`, `.pre-commit-config.yaml`, `setup.py` and `.github/workflows/*.yml`; when a guide contradicts them, suggest updating the guide.

## Critical Constraints

- **Zero runtime dependencies** — `dependencies` in `pyproject.toml` is empty and must stay that way
- **Fast imports** — no expensive module-level code or premature imports
- **Type hints required** — all function signatures must have type hints
- **No bare `except:`** — always catch specific exceptions
- **Circular imports** — in `src/deprecate/`, use `if TYPE_CHECKING:` blocks for type-only imports ([example](CONTRIBUTING.md#project-structure))
- **Deprecation chains** — handle infinite loops (A deprecates B, B deprecates A) gracefully
- **Three-layer tests** — targets in `api_current/`, `@deprecated` wrappers in `api_deprecated/`, test logic in `test_*.py`; do not define targets or wrappers in test files, except in the [listed cases](CONTRIBUTING.md#three-layer-rule)
- **Tests are mandatory** — happy path, failure path and plausible edge cases; a bug fix starts with a failing test ([details](CONTRIBUTING.md#test-requirements))
- **Branch names** — `{type}/{issue-nb}-description` with `fix/`, `feat/`, `docs/`, `refactor/`, `test/` or `chore/` ([details](CONTRIBUTING.md#-branch-naming-convention))

## Where to Look

- **Setup & commands** → [Quick Start](CONTRIBUTING.md#-quick-start)
- **Running tests** → [Tests and Quality Assurance](CONTRIBUTING.md#-tests-and-quality-assurance)
- **Code examples** (deprecation wrappers, argument renaming, testing without warnings) → [Common Patterns](CONTRIBUTING.md#common-patterns)
- **CI checks and Python versions** → `.github/workflows/`; linting, typing, formatting and tests must pass before merge
- **Security reporting** → [SECURITY.md](SECURITY.md)
- **Code of Conduct** → [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

> [!NOTE]
>
> **Anchor Links**: GitHub strips emojis from section headers and then converts the remaining text to lowercase-with-dashes. For headers like `## 🚀 Quick Start`, the emoji is removed and the space after it becomes the leading dash, so the anchor is `#-quick-start`. Subsections without emojis (e.g., `### Reviewing PRs`) become `#reviewing-prs` (no dash prefix).
