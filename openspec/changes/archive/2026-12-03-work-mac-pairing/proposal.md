## Why

WZ5 of the work Zebra (#334, #339): the sandboxed Mac Zebra becomes a `work` / observed device of
the home Zebra. The Commons owner defaults to the first user to sign in, which is not deterministic
on a Mac; a workflow synced across providers may pin a model that the other provider cannot serve; and
the pairing steps are not written down.

## What Changes

- `ZEBRA_COMMONS_OWNER_USERNAME`: that user is the Commons owner. A missing user is a logged error with
  no owner, never a fallback to the first user. Unset = today's behaviour.
- Cross-provider model pins: tests both ways (OpenRouter slug on Bedrock, Bedrock ID / ARN on
  OpenRouter) through `model_for` / `get_llm` / `llm_call`; fix: a Bedrock ARN on OpenRouter was sent
  as a slug.
- Runbook "The work Mac" (profile, pair, device-key backup, revoke, live E2E checklist); WZ5 section
  in the design doc; as-is; CLAUDE.md settings row.

## Non-goals

The live pairing and E2E on the owner's Mac (stays open on #339; this change does not close it),
`work.env.example` (WZ2, #336), new sync behaviour.

## Outcomes

| # | Outcome | How we'll know |
|---|---------|----------------|
| O1 | With `ZEBRA_COMMONS_OWNER_USERNAME` set (exact, case-sensitive match) the Commons owner is that user, not the first user; a missing user logs an error, yields no owner and never falls back; unset keeps first-user behaviour | unit tests in `test_commons_owner.py` (three cases) |
| O2 | A workflow synced from home pinning an OpenRouter slug runs on a Bedrock instance at its tier, and a Bedrock model ID or ARN synced home maps to a tier on OpenRouter; an unmapped model falls back to the medium tier with a logged warning | `test_llm_client.py` asserts the exact model each case builds the stub provider with (slug, Bedrock ID, ARN, unmapped) through `model_for`, `get_llm` and `llm_call`; real Bedrock IDs stay a live check |
| O3 | The runbook gives the work profile, pairing from home `/commons/` (sphere `work`, observed), cert import, daemon restart, device-key backup, revoke, and an owner E2E checklist whose relay check names the real event kinds (SKILL 4236, DEVICE_CERT 30228, DEVICE_REVOKE 1228, RECEIPT 1246, from `commons/kinds.py`) and which keeps the device-key backup off the synced paths | `specs/commons-sync-relay-runbook.md` section 6 "The work Mac" |
| O4 | The live E2E (the issue's own live outcomes) is not claimed: #339 stays open for the owner's Mac | commits use `Refs #339`; issue open |

## Impact

`zebra-agent-web/zebra_agent_web/api/commons_identity.py`, `commons_owner.py`, `settings.py`,
`zebra-tasks/zebra_tasks/llm/models.py`, tests, `specs/`, `CLAUDE.md`.
