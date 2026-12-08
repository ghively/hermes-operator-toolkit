---
name: rotate-provider-key
description: >
  Replace a model provider API key (OpenRouter, Anthropic, OpenAI and others) without downtime by adding
  the new key to a credential pool before removing the old one. Use when a key leaked, expired, hit its
  quota, or is due for routine rotation.
license: MIT
metadata:
  hermes:
    tags: [operations, credentials, security]
    category: devops
    requires_toolsets: [terminal]
---
# Rotate a provider key

Hermes can hold several keys per provider (a credential pool) and tries them in turn. Rotation is: add the
new key, prove it works, then remove the old one. At no point is there zero working keys.

## When to Use
- A key was exposed (pasted somewhere, committed, shared).
- The provider reports quota or authentication errors for the current key.
- Scheduled rotation.

## Quick Reference
| Step | Command |
|---|---|
| See current keys (labels only) | `hermes auth list <provider>` |
| Add the new key | `hermes auth add <provider> --type api-key --label <new-label>` |
| Clear a key marked exhausted | `hermes auth reset <provider>` |
| Remove the old key | `hermes auth remove <provider> <old-label>` |
| Confirm | `hermes doctor` |

## Procedure
1. Run `hermes auth list <provider>` and note the label of the key being replaced.
2. The operator creates the new key in the provider's console. They add it with
   `hermes auth add <provider> --type api-key --label <new-label>`, which prompts for the key securely.
   Never ask for the key in chat, never pass it with `--api-key` on a command line (it lands in shell
   history), and never write it into config.yaml.
3. Run `hermes doctor` and confirm the provider check passes.
4. Remove the old key: `hermes auth remove <provider> <old-label>`. If the old key also sits in `.env`
   (for example `OPENROUTER_API_KEY`), the operator edits `.env` themselves; ops_guard asks for approval
   before any agent edit to `.env`.
5. If the key leaked, the operator also revokes it in the provider's console. Removing it from Hermes does
   not revoke it.

## Pitfalls
- Removing the old key first leaves the gateway with no working credential until the new one is added.
- `hermes auth reset` only clears an "exhausted" flag; it doesn't fix a revoked key.
- The audit log redacts key-shaped strings, but a key pasted into chat is still in the session history.
  Treat it as leaked.

## Verification
- `hermes auth list <provider>` shows only the new label.
- `hermes doctor` passes.
- `hermes logs errors --since 15m` shows no provider authentication errors.
