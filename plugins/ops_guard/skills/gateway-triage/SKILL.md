---
name: gateway-triage
description: >
  Work out why a Hermes messaging gateway stopped answering (Telegram, Discord, Slack and the rest) and get
  it back. Use when someone says "the bot is down", "it's not replying", "it replies to nobody", or the
  gateway keeps restarting.
license: MIT
metadata:
  hermes:
    tags: [operations, gateway, troubleshooting]
    category: devops
    requires_toolsets: [terminal]
---
# Gateway triage

Find the first broken link between "message sent" and "reply received", fix only that, then confirm with a
real message. Most outages are one of four things: the process is down, the platform token is wrong, the
sender isn't allowed, or the model provider is failing.

## When to Use
- A user reports the bot is silent on one platform or on all of them.
- `hermes gateway status` shows the gateway stopped or restarting.
- Replies arrive empty, garbled or only for some people.

## Quick Reference
| Check | Command | What good looks like |
|---|---|---|
| Process | `hermes gateway status` | running |
| Recent errors | `hermes logs errors --since 1h` | nothing new |
| Gateway log | `hermes logs gateway --since 1h --level WARNING` | no auth or token errors |
| Provider | `hermes doctor` | provider check passes |
| Risky settings | `ops_healthcheck` tool or `/opscheck` | no errors |

## Procedure
1. Run `hermes gateway status`. If it is stopped, read `hermes logs gateway -n 100` before starting it, so
   you restart into a known cause, not the same crash.
2. Run `hermes logs errors --since 1h`. Group what you see:
   - `401`, `Unauthorized`, `invalid token` on a platform: the bot token in `.env` is wrong or revoked.
     Only the operator can issue a new one; tell them which variable (for example `TELEGRAM_BOT_TOKEN`).
   - Provider errors (`429`, `quota`, `authentication`): go to the `ops_guard:rotate-provider-key` skill.
   - `Model context too small`: the model is under 64K context; the operator must pick another model.
3. If the gateway runs and logs are clean but one person gets no reply, the sender is probably not
   allowed. Call `ops_healthcheck` and look for OG004/OG005, then follow `ops_guard:grant-gateway-access`.
4. If nobody gets replies on Signal specifically, check `display.platforms.signal.tool_progress` is `off`:
   Signal can't edit messages.
5. Restart only after you know the cause: `hermes gateway restart`. Restarting from inside a gateway chat
   ends your own session, so say so first and ask the operator to send a test message afterwards.

## Pitfalls
- On WSL, systemd is unreliable: run the gateway with `hermes gateway run` inside tmux instead of `start`.
- A restart loop with no error usually means two gateways share one bot token (one per profile only).
- Don't paste tokens into chat to "test" them. Ask the operator to update `.env` themselves.

## Verification
- `hermes gateway status` reports running.
- The person who reported it sends a message and gets a reply.
- `hermes logs errors --since 10m` shows nothing new.
