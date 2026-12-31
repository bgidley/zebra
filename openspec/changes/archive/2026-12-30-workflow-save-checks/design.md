## Decisions

- **Refuse on save, not at run time.** Making the engine fail on an unknown condition would break
  stored workflows that happen to work through their first routing (#374).
- **Known conditions** are the engine defaults plus `zebra.conditions` entry points, the same sources
  as `IoCActionRegistry`.
- **Any `globals()` / `locals()` use is refused**, without inferring intent; code may rebind the names.
- **One namespace** for `exec`: with separate locals, code runs like a class body and nested scopes
  cannot see its names.

## Rollback

Revert the merge. v11 stays in `retired/`, but restoring it alone brings the failure back.
