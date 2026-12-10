---
name: compat-check
description: Use when changing a function, class, signature, config key, schema or data format tempts you to keep the old form working through a shim, alias, fallback, type coercion or accept-both branch. Compatibility is owed only to what already shipped or is already stored; anything else is changed in place. Not for implementing a requested deprecation.
---

# Check whether compatibility is owed

Verified against pyDeprecate `>=0.13`. This check reads only the repository and its releases, so it works without pyDeprecate installed.

Code that never shipped has no callers to protect. Changing it is an ordinary edit, not a migration.

## Find what shipped

Run these in the project you are changing:

```bash
git tag --sort=-v:refname                       # version tags, highest first
git grep -n "old_name" "<tag>" --               # was the old form in that release?
git grep -n "old_name" "<default-branch>" --    # is it on the default branch?
git show "<tag>:path/to/file.py"                # compare the exact signature or format
```

- Take the highest final release tag of the package you are changing, from any branch. The sort lists a release candidate such as v2.0rc1 above v2.0, so skip pre-release and development tags.
- Compare with the released form, not with your previous edit. A signature changed three times since the release owes compatibility to the released one only.
- When no tag is found, check whether the clone is shallow or the tags are not fetched. Then use the published package, or else the commit that bumped the version for the last release. Missing tags alone never prove that something is unreleased.

## Decide

Take the first row that matches.

| What you find | What to do |
| -- | -- |
| Something outside the repository already depends on the old form: stored files or records, or a service or client deployed from an untagged commit | Ask the user. Fixtures and examples inside the repository do not count; update them. |
| The old form shipped in a release and is public | Keep it working through a deprecation, using the sunset skill. |
| The name is private (leading underscore, neither exported nor documented) | Change it in place, update callers, tests and docs, and delete the old form. |
| The old form is not in the latest release, or there is no release yet and it exists only in work not merged to the default branch | Change it in place the same way. Add no shim, alias, fallback, coercion or deprecation warning. |
| You cannot tell whether it shipped | Ask the user. |

- An explicit user request to keep or to drop compatibility, or a written project policy, wins over this table.
- If you find existing compatibility code for something that never shipped, outside the change you were asked to make, report it and leave it in place.
- Say in one line what you checked, for example: "The old spec is not in v1.4.0, so I changed it in place."
