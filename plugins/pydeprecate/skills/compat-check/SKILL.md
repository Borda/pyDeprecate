---
name: compat-check
description: Use when changing a function, class, signature, config key, schema or data format tempts you to keep the old form working through a shim, alias, fallback, type coercion or accept-both branch. Compatibility is owed only to what already shipped or is already stored; anything else is changed in place. Not for implementing a requested deprecation.
---

# Check whether compatibility is owed

Verified against pyDeprecate `>=0.14`. This check reads only the repository and its releases, so it works without pyDeprecate installed.

Code that never shipped has no callers to protect. Changing it is an ordinary edit, not a migration.

## Find what shipped

Run these in the project you are changing:

```bash
git fetch --tags                                # local tags can be missing or behind
git tag --sort=-v:refname                       # every release line, highest version first
git tag --merged HEAD --sort=-v:refname         # the release line your branch descends from
git grep -n "old_name" "<tag>" -- :/            # was the old form in that release?
git grep -n "old_name" "<default-branch>" -- :/ # is it on the default branch?
git show "<tag>:path/to/file.py"                # compare the exact signature or format
```

`:/` searches the whole repository from any directory.

- Check the latest final release of every release line the project still supports, always including the line you are changing. While v1 is maintained next to v2, check both. The old form shipped if any of them contains it. If you cannot tell which lines are supported, ask.
- Pick the latest by PEP 440 order, not by position in the list: git puts v2.0rc1 above v2.0 and v1.0.post1 above v1.0.1. Skip pre-release and development tags; a post-release counts. In a repository with several packages, read the tags of the one you are changing.
- Compare with the released form, not with your previous edit. A signature changed three times since the release owes compatibility to the released one only.
- When tags are missing, or you cannot confirm the newest one is the latest release (shallow clone, failed fetch), check the published package. Without it, the commit that bumped the version for the last release can only show that a form did ship; a form absent there is still unknown. Missing tags never prove that something is unreleased.

## Decide

Take the first row that matches.

| What you find | What to do |
| -- | -- |
| There are signs that something outside the repository already uses the old form: stored files or records, data migrations, deployment from untagged commits, or published docs telling users to write it | Ask the user. Fixtures and examples inside the repository are not such signs; update them. |
| The old form shipped in a supported release and is public | Keep it working through a deprecation, using the sunset skill. |
| The name is private (leading underscore, neither exported nor documented) | Change it in place, update callers, tests and docs, and delete the old form. |
| No supported release contains the old form, or there is no release yet and it exists only in work not merged to the default branch | Change it in place the same way. Add no shim, alias, fallback, coercion or deprecation warning. |
| You cannot tell whether it shipped | Ask the user. |

- An explicit user request to keep or to drop compatibility, or a written project policy, wins over this table.
- If you find existing compatibility code for something that never shipped, outside the change you were asked to make, report it and leave it in place.
- Say in one line what you checked and assumed, for example: "The old spec is not in v1.4.0 and I found no sign of outside use, so I changed it in place."
