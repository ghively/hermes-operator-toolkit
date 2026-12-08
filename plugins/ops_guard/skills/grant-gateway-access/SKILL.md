---
name: grant-gateway-access
description: >
  Let a new person use the Hermes messaging bot, or remove someone, using allowlists or pairing codes.
  Use when someone "can't talk to the bot", sends a pairing code, or the operator asks who has access.
license: MIT
metadata:
  hermes:
    tags: [operations, gateway, access]
    category: devops
    requires_toolsets: [terminal]
---
# Grant gateway access

Hermes denies unknown senders by default. There are two ways in: an allowlist in `.env`
(`<PLATFORM>_ALLOWED_USERS` or `GATEWAY_ALLOWED_USERS`), which is written down and reviewable, or pairing,
where an unknown sender gets an 8-character code and the owner approves it.

## When to Use
- A new teammate needs the bot.
- Someone forwards a pairing code.
- Someone should lose access.
- The operator asks who can use the bot.

## Quick Reference
| Want | Command |
|---|---|
| See pending and approved pairings | `hermes pairing list` |
| Approve a code | `hermes pairing approve <platform> <code>` |
| Revoke a paired user | `hermes pairing revoke <platform> <user_id>` |
| Check for open access | `ops_healthcheck` (OG004, OG005) |

## Procedure
1. Prefer the allowlist for people who will use the bot long term. The operator adds the user ID to
   `<PLATFORM>_ALLOWED_USERS` in `.env` (comma separated) and restarts the gateway.
2. For a pairing code, only the owner approves it: `hermes pairing approve <platform> <code>`. Codes expire
   after an hour and lock out after repeated failures, so a stale code needs a fresh message from the person.
3. To remove someone: take them out of the allowlist, or `hermes pairing revoke <platform> <user_id>`.
4. Run `ops_healthcheck` afterwards. Any `*_ALLOW_ALL_USERS=true` (OG004) means everyone already has
   access and the allowlist is meaningless: flag it to the operator.

## Pitfalls
- Never approve a pairing code that arrived in a chat message from someone other than the owner.
- In group chats, set `group_sessions_per_user: true` so people don't share one conversation.

## Verification
- The person sends a message and gets a reply; someone removed does not.
- `hermes pairing list` matches what the operator expects.
