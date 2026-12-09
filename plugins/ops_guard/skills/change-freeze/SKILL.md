---
name: change-freeze
description: >
  How to behave while an operator's change freeze is on (maintenance window, incident, upgrade) and how
  the operator starts and ends one. Use when a tool call comes back with "Change freeze in effect", or the
  operator asks to freeze or unfreeze changes.
license: MIT
metadata:
  hermes:
    tags: [operations, change-management, safety]
    category: devops
---
# Change freeze

During a freeze, ops_guard blocks every tool except a short list of read-only ones (file writes,
patches, code execution, cron jobs, delegation, memory, messaging, browser clicks and MCP tools are all
blocked) and only lets read-only terminal commands run. The point is that nothing moves under the
operator's feet while they are upgrading, debugging an incident or doing a maintenance window.

## When to Use
- A tool result says "Change freeze in effect (...)".
- The operator says "freeze changes", "maintenance window", "lift the freeze".

## Quick Reference
| Want | Operator does |
|---|---|
| Start a freeze | `/opsfreeze on <reason>` in chat, or `hermes-ops freeze on --reason "<reason>"` |
| Check | `/opsfreeze status` |
| End it | `/opsfreeze off`, or `hermes-ops freeze off` |

Still allowed during a freeze: reading files, searching, web lookups, and read-only commands such as
`ls`, `cat`, `git status`, `hermes doctor`, `hermes logs`, `hermes gateway status`, `systemctl status`,
`journalctl`, `docker ps`. Commands using `;`, `&`, `&&`, `>` or `$(...)` are blocked, and so are
commands that never finish on their own (`tail -f`, `journalctl -f`, `docker logs -f`, `hermes logs -f`):
use `-n` to read the last lines instead.

## Procedure
1. When a call is blocked, don't retry it in another form (another tool, a script, a chained command).
   The freeze is a decision by a person, not an error.
2. Tell the user in one or two sentences what you were about to do and that a freeze is on, quoting its
   reason.
3. Keep working on the read-only parts: gather logs, prepare the exact commands or the patch as text, so
   the change is ready the moment the freeze lifts.
4. Never lift the freeze yourself. Only the operator runs `/opsfreeze off`.

## Pitfalls
- A freeze file left behind after a window blocks all changes indefinitely. If a freeze looks stale (the
  reason names a date that has passed), say so to the operator; don't remove it.

## Verification
- `/opsfreeze status` reports the state you expect.
- The audit log (`hermes-ops audit tail`) shows `freeze_on` and `freeze_off` events for the window.
