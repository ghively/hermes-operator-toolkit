---
name: safe-upgrade
description: >
  Upgrade Hermes Agent on a server with a backup, a change freeze and a tested way back. Use when the
  operator asks to update or upgrade Hermes, or `hermes update --check` shows a new version.
license: MIT
metadata:
  hermes:
    tags: [operations, upgrade, backup]
    category: devops
    requires_toolsets: [terminal]
---
# Safe upgrade

An upgrade is the one change most likely to stop the gateway, and it is easy to make reversible: take a
backup, write down the current version, upgrade, check, and keep the backup until the next day.

## When to Use
- The operator asks to update Hermes.
- `hermes update --check` reports a newer version and the operator wants it.

## Quick Reference
| Step | Command |
|---|---|
| Is there an update? | `hermes update --check` |
| Backup | `hermes backup -o ~/hermes-pre-upgrade-$(date +%F).zip` |
| Freeze changes | `/opsfreeze on Hermes upgrade` (or `hermes-ops freeze on --reason "Hermes upgrade"`) |
| Upgrade | `hermes update` |
| Post-checks | `hermes doctor`, `hermes config check`, `ops_healthcheck` |
| Roll back | `hermes import <backup.zip>` |

## Procedure
1. Run `hermes update --check` and `hermes --version`. Record both in your reply so the operator knows
   what is changing.
2. Take a backup: `hermes backup -o ~/hermes-pre-upgrade-$(date +%F).zip`. Confirm the file exists and is
   not empty before going on.
3. Ask the operator to turn on a change freeze (`/opsfreeze on Hermes upgrade`) so no other agent work
   changes files during the upgrade.
4. The upgrade itself restarts Hermes. If you are running inside the gateway, do not run `hermes update`
   yourself: give the operator the commands to run in their own shell, in order.
5. After the upgrade: `hermes doctor`, then `hermes config check` (new options), then `ops_healthcheck`.
   Report anything new compared with before.
6. Ask the operator to send one test message on each connected platform, then lift the freeze with
   `/opsfreeze off`.

## Pitfalls
- `hermes config check` may list new options; adding them with `hermes config migrate` is a separate,
  deliberate step. Don't run it silently.
- A bundled skill the agent edited stops updating. `hermes skills reset <name>` re-baselines it, which
  discards the edits: ask first.
- Keep the backup until the gateway has run a full day on the new version.

## Verification
- `hermes --version` shows the new version.
- `hermes doctor` passes and `ops_healthcheck` reports no new errors.
- A test message gets a reply on every connected platform.

## Rolling back
`hermes import ~/hermes-pre-upgrade-<date>.zip` restores config, skills, sessions and keys. Reinstall the
previous Hermes version first if the new code is the problem, then import, then `hermes gateway restart`.
