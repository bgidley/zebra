## Context

#339 / WZ5. See `specs/work-zebra-mac-design.md` section WZ5.

## Decisions

- The setting is read from `ZEBRA_AGENT_SETTINGS["COMMONS_OWNER_USERNAME"]` on every owner lookup, so
  a missing user fails loudly each time rather than once at start-up, and a created user takes over
  without a restart. When it names a user, the persisted `commons_owner_user_id` is updated to match.
- `resolve_commons_owner()` (library provenance) honours the same setting.
- ARN handling: on OpenRouter an ARN is checked before the `vendor/model` slug rule, because an ARN
  contains `/`.

## Risks

Changing the setting later moves ownership of the Commons to another user; intended.
