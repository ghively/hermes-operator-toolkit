# hermes-operator-toolkit

**The reusable kit an operator installs next to [Hermes Agent](https://hermes-agent.nousresearch.com/docs) before letting a team use it.**

Hermes Agent (by [Nous Research](https://nousresearch.com)) is a self-improving agent that runs on a server and answers people
through Telegram, Discord, Slack and other chat apps. Getting it running takes ten minutes. Running it
safely for other people is where the work is: who is allowed to talk to it, where its commands run,
what it may change during an upgrade, and what it did last Tuesday.

This repo packages that operator work so it can be reused on any Hermes deployment:

- **`ops_guard`, a Hermes plugin** that Hermes loads like any other plugin:
  - a **health check tool** (`ops_healthcheck`, also `/opscheck` in chat) that finds risky settings,
  - a **change freeze** (`/opsfreeze on <reason>`) that blocks changes during a maintenance window but
    still lets the agent read logs and run status commands,
  - a **human-approval gate** whenever the agent tries to edit Hermes' own `config.yaml`, `.env`,
    `SOUL.md` or `auth.json`,
  - an **audit log** of every tool call, with common API key, token and password formats redacted.
- **Five operator runbooks written as Hermes skills**, so the agent itself can follow them: gateway
  triage, safe upgrade with rollback, provider key rotation, change freeze etiquette, granting access.
- **`hermes-ops`, a small command-line tool** to run the same health check from a shell or CI, lint
  skills, and start or end a freeze.
- **A production config template** for a shared gateway that passes every check.

After the first install everything runs offline. There are no API keys, servers or GPUs involved, and
the only runtime dependency is PyYAML. The plugin declares it in `plugin.yaml`, so Hermes installs it when you enable the plugin.

## Run it in one command

You need Python 3.11 or newer and `make`.

```bash
git clone https://github.com/ghively/hermes-operator-toolkit && cd hermes-operator-toolkit
make demo
```

`make demo` creates a local `.venv` the first time and installs PyYAML, pytest and ruff into it.
Without `make`:

```bash
python3 -m pip install PyYAML
PYTHONPATH=src python3 -m hermes_ops demo
```

## What you'll see

The demo works in a throwaway folder and walks through six steps:

1. **The production template is checked** and comes back clean.
2. **A deliberately broken Hermes home is checked.** It reports 5 errors, 5 warnings and 1 note: a model
   under the 64K context minimum, an API key pasted into `config.yaml`, a bot open to everyone, approvals
   switched off (by writing `mode: off` unquoted, which YAML turns into `false`), commands running on the
   host, and more. Each finding says what to change.
3. **The plugin is loaded** into a stand-in for Hermes' plugin interface, and lists what it registered:
   one tool, two hooks, two slash commands, five skills.
4. **A scripted agent session is replayed through the plugin's hooks.** Normal status commands run. An
   attempt to edit Hermes' `.env` is sent to a human for approval. A freeze goes on for a "Quarterly
   Hermes upgrade"; a service restart, a sneaky `ls; rm -rf ...` and a code patch are blocked with the
   freeze reason, while `hermes logs ... | grep ERROR` still runs. The freeze comes off and work resumes.
5. **The audit log** shows every step, including the blocks, and the fake API key the agent typed shows up
   only as `[redacted]`.
6. **The bundled skills are linted** against the format Hermes loads.

No command in the session is actually executed: the demo only runs the plugin's own code.

## Run the tests

```bash
make test     # 197 tests
make lint     # ruff + skill lint
```

CI (GitHub Actions) runs the tests on Python 3.11, 3.12 and 3.13, lints, checks the template, runs the
demo and installs the package.

## Use it on a real Hermes

The plugin was built against the Hermes Agent 0.19.0 source and then run live on Hermes Agent 0.23.4
(Docker install, gateway with Telegram connected). That first live run found four problems, all fixed
here: the plugin didn't load on 0.23, a `cp` in the terminal could copy `.env` without approval, the
freeze blocked a harmless `TZ=... date`, and a 1Password `op://` reference was flagged as a secret.

```bash
# 1. Install the plugin as a user plugin and turn it on
cp -r plugins/ops_guard ~/.hermes/plugins/ops_guard
hermes plugins enable ops_guard
hermes gateway restart          # needed on 0.23: a new chat session isn't enough

# 2. In a chat with Hermes
/opscheck                       # health check
/opsfreeze on Upgrading Hermes  # start a freeze; /opsfreeze off to end it

# 3. From a shell, or in CI against a config you're about to deploy
pip install .                   # gives you the hermes-ops command
hermes-ops check ~/.hermes
hermes-ops audit tail -n 20
```

Things the live run taught us on Hermes 0.23:

- `hermes plugins enable` installs PyYAML into Hermes' plugin dependency environment, because Hermes'
  own environment is read-only and ships `ruamel.yaml`, not PyYAML.
- `hermes plugins list` says "enabled" even when the plugin failed to load. Check `errors.log` in your
  Hermes home after the restart.
- A chat is a thin client of the shared gateway, so plugin commands and hooks only appear after a gateway
  restart, which can't be done from inside the gateway.
- The freeze and the approval gate apply to every session and cron job on that gateway. A cron job that
  tries to edit a protected file fails closed, because nobody is there to approve it.

The runbook skills come with the plugin and load by name, for example
`skill_view("ops_guard:safe-upgrade")`. Hermes doesn't list plugin skills in its automatic skill index,
so if you want the agent to discover them on its own, also copy them into `~/.hermes/skills/`.

To start from the template: copy `templates/production-gateway/config.yaml` to `~/.hermes/config.yaml`
and `.env.example` to `~/.hermes/.env`, fill in your keys, `chmod 600 ~/.hermes/.env`, then run
`hermes-ops check ~/.hermes` and `hermes doctor`.

### Settings

Hermes 0.19 has no settings API for plugins, so, like Hermes' own bundled plugins, `ops_guard` reads
environment variables (put them in `~/.hermes/.env`):

| Variable | Default | Meaning |
|---|---|---|
| `OPS_GUARD_AUDIT` | `1` | `0` turns the audit log off |
| `OPS_GUARD_AUDIT_LOG` | `~/.hermes/ops_guard/audit.jsonl` | Where the audit log goes |
| `OPS_GUARD_FREEZE_FILE` | `~/.hermes/ops_guard/FREEZE` | A freeze is on while this file exists; its first line is the reason |
| `OPS_GUARD_FREEZE_ALLOW` | built-in list | Comma-separated command prefixes allowed during a freeze |

## What the health check looks for

| ID | Severity | Finding |
|---|---|---|
| OG001 | error | `config.yaml` missing or doesn't parse |
| OG002 | error | `model.context_length` below 64,000 (Hermes refuses to start) |
| OG003 | error | A key, token, password or `Bearer` header written into `config.yaml` instead of `.env` (`${VAR}` and 1Password `op://` references are fine) |
| OG004 | error | `GATEWAY_ALLOW_ALL_USERS` or `<PLATFORM>_ALLOW_ALL_USERS` set to true |
| OG005 | warn | A chat platform is connected with no allowlist (only paired users get in, and that list isn't in your config) |
| OG006 | error/warn | `approvals.mode` is off (error when a chat platform is connected) |
| OG007 | warn | A chat gateway with `terminal.backend: local`, so users' commands run on the host |
| OG008 | warn | `allow_private_urls` is on (turns off protection against reaching internal addresses) |
| OG009 | warn | A plugin is both enabled and disabled (disabled wins) |
| OG010 | warn | `.env` is readable by other users on the machine |
| OG011 | error | `config.yaml` uses a `${VARIABLE}` that is never set |
| OG012 | info | Persistent memory is off |

Findings name settings, never values, so the output is safe to paste into a ticket.

### Where the rules come from

Each rule maps to Hermes behaviour that was checked in the 0.19.0 source: the 64,000-token minimum
(`agent/model_metadata.py`), the allow-all and allowlist variables (`gateway/authz_mixin.py`), the
platform token variables (`gateway/config.py`), `approvals.mode` accepting `manual`, `smart` or `off`
and treating YAML `false` as off (`tools/approval.py`), and the `security` and `terminal` defaults
(`hermes_cli/config.py`).

## How the guard decides

The guard is one `pre_tool_call` hook in `plugins/ops_guard/guard.py`.

- **No freeze:** everything goes through, except changes to Hermes' own `config.yaml`, `.env`, `SOUL.md`
  and `auth.json`, which go to Hermes' human approval prompt. That covers `write_file`, `patch` (both
  `replace` mode and V4A patch text), terminal commands that touch one of those files with anything but a
  read-only command (`cp`, `mv`, `sed`, `>>` and so on), and `execute_code` scripts that name one. An
  agent that can quietly edit its own approval settings can switch them off.
- **Freeze on:** `write_file`, `patch`, `execute_code`, `skill_manage`, `cronjob` and `delegate_task`
  are blocked. Terminal commands run only if every piped stage starts with a read-only command from the
  allowlist (`ls`, `cat`, `git status`, `hermes doctor`, `hermes logs`, `systemctl status`,
  `journalctl`, `docker ps`, `date`, `uname` and similar), and never if they contain `;`, `&&`, `||`,
  `&`, `>`, `<`, a newline, backticks or `$(...)`, even inside quotes. Flags that make an allowlisted
  command write (`git diff --output`, `journalctl --vacuum-*`, `hermes doctor --fix`) block too. A stage may start with harmless settings like `TZ=` or `LANG=`, but
  `PATH=`, `LD_PRELOAD=` and `date --set` still block. Read-only tools (reading files, search) always work.
- When it blocks, the agent receives the freeze reason, and the `change-freeze` skill tells it to explain
  the situation and prepare the change instead of trying another route.

### Limits, stated plainly

- This is a guard rail, not a sandbox. The guard only sees tool arguments, so a program that edits a
  protected file without naming it (say `python3 tool.py`, which opens `.env` itself) gets through when
  no freeze is on. The same is true of a file name built from a variable or a glob, or matched by a
  search such as `find -name .env -delete`. The Docker backend is
  the real isolation for the host. Hermes skips its dangerous-command approvals and `approvals.deny` for a
  Docker backend with no host mounts, which is what the template uses, so there they only start to apply if
  you mount host paths or change the backend. Don't count on them for files inside the container.
- The freeze allowlist matches command prefixes. Treat additions to it as you would a sudoers entry.
- The audit log redacts common key and token formats, AWS access key IDs, values given to `*_KEY`,
  `*_TOKEN`, `*_SECRET` or `*_PASSWORD` variables and to flags like `--api-key`, `curl -u` and passwords
  in URLs. It is pattern matching, so a secret in another shape is logged as typed. It never stores tool output. It is not tamper-evident; for a
  hash-chained log see [safe-agent-ops](https://github.com/ghively/safe-agent-ops).

## How it fits with the other repos

- [hermes-field-engineering-lab](https://github.com/ghively/hermes-field-engineering-lab) is a full, made-up company running Hermes end to end. This plugin and
  these runbooks are the operations layer that would sit next to a deployment like that one; the lab
  doesn't install them today.
- [hermes-runtime-reliability](https://github.com/ghively/hermes-runtime-reliability) reproduces and
  explains real Hermes runtime bugs.
- [safe-agent-ops](https://github.com/ghively/safe-agent-ops) is the general design for agent permissions, risk tiers and approvals, independent of
  any one agent. This repo is the Hermes-specific, install-today version of a small part of that idea.

## Repository layout

```
plugins/ops_guard/         the Hermes plugin (copy this folder into ~/.hermes/plugins/)
  plugin.yaml              manifest: one tool, two hooks
  __init__.py              register(ctx): tool, hooks, slash commands, skills
  checks.py                the health check rules
  guard.py                 change freeze and protected files
  audit.py                 redacted JSON Lines audit log
  settings.py              paths and environment variables
  skills/<name>/SKILL.md   five operator runbooks in Hermes skill format
src/hermes_ops/            the hermes-ops CLI, skill linter, offline demo, plugin stand-in
templates/production-gateway/   config.yaml + .env.example for a shared gateway
examples/broken-home/      a deliberately misconfigured Hermes home (fake values only)
tests/                     197 pytest tests
```

## Finished means

- [x] `make demo` runs in one command with no keys, GPU or Hermes install (offline after the first install), and ends with
      "everything behaved as expected".
- [x] 197 tests pass on Python 3.11, 3.12 and 3.13; ruff is clean.
- [x] CI workflow runs tests, lint, skill lint, template check, demo and a package install.
- [x] The plugin registers through the same calls Hermes 0.19 offers (`register_tool`, `register_hook`,
      `register_command`, `register_skill`), and hooks accept extra keyword arguments as Hermes requires.
- [x] All five runbook skills pass the skill lint, and every `hermes` command they quote exists in 0.19.
- [x] The production template passes every check.
- [x] No real hosts, keys or employer details: all example values are fake.
- [x] Loaded in a live Hermes (0.23.4, Docker, Telegram gateway): `/opscheck` and the health check tool
      work, `/opsfreeze on` blocks a file write and `touch` while `uptime` still runs, and changing `.env`
      by `patch`, `cp` or `execute_code` stops at the approval prompt. `.env` and `config.yaml` were
      unchanged afterwards, and the audit log held no keys or tokens.

## License

MIT. See [LICENSE](LICENSE). Hermes Agent itself is by Nous Research; this is an independent add-on, not
a Nous Research project.
