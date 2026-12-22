# hermes-operator-toolkit

**The reusable kit an operator installs next to [Hermes Agent](https://hermes-agent.nousresearch.com/docs) before letting a team use it.**

Hermes Agent (by [Nous Research](https://nousresearch.com)) is a self-improving agent that runs on a server and answers people
through Telegram, Discord, Slack and other chat apps. Getting it running takes ten minutes. Running it
safely for other people is where the work is: who is allowed to talk to it, where its commands run,
what it may change during an upgrade, and what it did last Tuesday.

This repo packages that operator work so it can be reused on any Hermes deployment:

- **`ops_guard`, a Hermes plugin** that Hermes loads like any other plugin:
  - a **health check tool** (`ops_healthcheck`, also `/opscheck` in chat) that finds risky settings,
  - a **change freeze** (`/opsfreeze on <reason>`) that blocks every tool except a short list of
    read-only ones during a maintenance window, but still lets the agent read logs and run status commands,
  - a **human-approval gate** for changes to Hermes' own `config.yaml`, `.env`, `SOUL.md` or `auth.json`,
    `hermes` commands that write them (`hermes config set ...`), and changes to the plugin itself. It
    reads tool arguments as text, so it catches mistakes and is not a sandbox: see
    [docs/LIMITS.md](docs/LIMITS.md),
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
make test     # 760 tests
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
| `OPS_GUARD_FREEZE_TOOLS` | none | Comma-separated tool names to allow during a freeze on top of the built-in read-only list (for example a read-only MCP tool) |

The guard also reads Hermes' own `TERMINAL_CWD`, the directory a session's first terminal command starts in
when the call gives no `workdir`; without it that is your home directory. After that, a session starts each
command where its last one ended, and the guard keeps track of that directory too.

## What the health check looks for

| ID | Severity | Finding |
|---|---|---|
| OG001 | error | `config.yaml` missing or doesn't parse, or `.env` can't be read |
| OG002 | error | `model.context_length` below 64,000 (Hermes refuses to start) |
| OG003 | error | A key, token, password or `Authorization` header written into `config.yaml` instead of `.env`, found by the setting's name, by a flag such as `--api-key` or by a known key format (`${VAR}` and 1Password `op://` references are fine) |
| OG004 | error | `GATEWAY_ALLOW_ALL_USERS` or `<PLATFORM>_ALLOW_ALL_USERS` set to true, or a `*` in an `*_ALLOWED_USERS` list |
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
(`hermes_cli/config.py`). What a `*` in an allowlist does was checked in the 0.23.4 source
(`gateway/authz_mixin.py`).

## How the guard decides

The guard is one `pre_tool_call` hook in `plugins/ops_guard/guard.py`, with the shell reading in
`plugins/ops_guard/shellscan.py`.

- **No freeze:** everything goes through, except changes to Hermes' own `config.yaml`, `.env`, `SOUL.md`
  and `auth.json`, and to the guard's own files (the plugin folder, the audit log and the freeze file).
  Those go to Hermes' human approval prompt. An agent that can quietly edit its own approval settings can
  switch them off. That covers:
  - `write_file` and `patch` (both `replace` mode and V4A patch text). Relative paths are tried against
    every directory Hermes might resolve them from, and `~`, `$HOME` and `${HOME:-...}` are expanded.
  - Terminal commands that could change one of those files: anything but a read-only command (`cp`,
    `mv`, `sed -i`, `>>`, `ln`, `install` and so on) whose arguments, redirections or `-C`/`--chdir`
    directories name one. Removing, moving or copying the Hermes home itself, or a tree that contains it
    (`rm -rf ~`, `find ~ ... -delete`, `chmod -R ... ~`), asks too, and so does any change run from inside
    the Hermes home (`cd ~/.hermes && git reset --hard`).
  - `hermes` CLI commands that write Hermes' settings: everything except a list of read-only ones
    (`status`, `doctor`, `logs`, `config show`, `config check`, `auth list`, `gateway status`,
    `gateway restart` and similar). So `hermes config set approvals.mode off`, `hermes auth add`,
    `hermes setup` and subcommands the guard doesn't know ask for approval. Behind a launcher the guard
    doesn't know (`docker compose exec hermes hermes ...`, `flock F hermes ...`), or in a string given to
    another program, the known settings commands ask.
  - `execute_code` scripts that name one of the files, remove the Hermes home, run such a `hermes` command
    (`subprocess.run(["hermes", "config", "set", ...])`) or import `hermes_cli`.
  - Text typed into a background process with the `process` tool.
- **How it reads a command line:** the way bash would, as far as text allows. It knows quotes, heredocs,
  `$(...)`, variables and arrays set in the same line, `{a,b}`, wildcards and `../`. It follows `cd` through
  the line and from one call to the next, and looks inside `bash -c`, `eval`, `trap` and common wrappers
  such as `sudo`, `env`, `timeout`, `xargs` and `docker exec`. Where a line can go two ways (`a && b`, `if`,
  a `cd` that may fail) it keeps both. A word it can't work out becomes a wildcard: `rm $X/.env` asks,
  because `$X` could be the Hermes home.
- **When it can't read a line:** it asks if the line has anything to do with Hermes, for example
  `bash -c "$SCRIPT" hermes`, `curl .../hermes/install.sh | bash`, or a quote that never closes next to
  `~/.hermes`. An unreadable line that doesn't mention Hermes passes, so `eval "$(ssh-agent -s)"` and other
  everyday commands don't ask. `tests/test_guard_reading.py` holds a table of each kind.
- **Nobody to ask:** when a change needs approval and no person can answer (a one-shot `hermes -z` run, a
  cron job, any unattended run), the guard blocks it instead of sending it for approval, and the agent is
  told why. If the guard cannot tell whether someone is present, it treats that as nobody.
- **Freeze on:** deny by default. Only read-only tools run: `read_file`, `search_files`, `web_search`,
  `web_extract`, `session_search`, `skills_list`, `skill_view`, `vision_analyze`, `clarify`,
  `browser_snapshot`, `browser_vision`, `browser_console` without a JavaScript expression,
  `process`/`process_manage` with `list`, `poll`, `log` or `wait`, `todo`/`todo_list` without new
  items, the read-only kanban and Home Assistant tools, `ops_healthcheck` and a few more (the list is
  `DEFAULT_FREEZE_TOOLS` in `settings.py`; names cover Hermes 0.19 and 0.23). Everything else is
  blocked, including `memory`, `send_message`, `browser_click`, MCP tools, tools from other plugins
  and tools a later Hermes adds. Terminal commands run only if every piped stage starts with a
  read-only command from the allowlist (`ls`, `cat`, `git status`, `hermes doctor`, `hermes logs`,
  `systemctl status`, `journalctl`, `docker ps`, `date`, `uname` and similar), and never if they
  contain `;`, `&`, `&&`, `||`, `>`, `<`, a newline, backticks or `$(...)`, even inside quotes. A single `|`
  inside quotes is text, so `grep -E 'ERROR|WARN' log` runs. Flags that make an allowlisted command write
  block too, including any abbreviation of them
  (`git diff --output`, `--ext-diff`, `journalctl --vacuum-*`, `hermes doctor --fix` and `--f`,
  `hermes doctor --ack`), and so do commands that never finish on their own and would hang the agent
  (`tail -f`, `journalctl -f`, `docker logs -f`, `hermes logs -f`, `top -b` without `-n`, `free -s`
  without `-c`, reading `/dev/zero` or `/dev/stdin`, or `cat`, `head`, `tail` or `wc` with no file).
  A stage may start with harmless settings like `TZ=` or `LANG=`, but `PATH=`, `LD_PRELOAD=` and `date --set` still block.
- When it blocks, the agent receives the freeze reason, and the `change-freeze` skill tells it to explain
  the situation and prepare the change instead of trying another route.

Scope, known limits and what has not been tested: [docs/LIMITS.md](docs/LIMITS.md).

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
  shellscan.py             reads terminal command lines for guard.py (quotes, heredocs, cd, variables, wrappers)
  audit.py                 redacted JSON Lines audit log
  settings.py              paths and environment variables
  skills/<name>/SKILL.md   five operator runbooks in Hermes skill format
src/hermes_ops/            the hermes-ops CLI, skill linter, offline demo, plugin stand-in
templates/production-gateway/   config.yaml + .env.example for a shared gateway
examples/broken-home/      a deliberately misconfigured Hermes home (fake values only)
tests/                     760 pytest tests
```

## Finished means

- [x] `make demo` runs in one command with no keys, GPU or Hermes install (offline after the first install), and ends with
      "everything behaved as expected".
- [x] 760 tests pass on Python 3.11, 3.12 and 3.13; ruff is clean.
- [x] CI workflow runs tests, lint, skill lint, template check, demo and a package install.
- [x] The plugin registers through the same calls Hermes 0.19 offers (`register_tool`, `register_hook`,
      `register_command`, `register_skill`), and hooks accept extra keyword arguments as Hermes requires.
- [x] All five runbook skills pass the skill lint, and every `hermes` command they quote exists in 0.19.
- [x] The production template passes every check.
- [x] No real hosts, keys or employer details: all example values are fake.
- [x] Loaded in a live Hermes (0.23.4, Docker, Telegram gateway): `/opscheck` and the health check tool
      work, `/opsfreeze on` blocks a file write and `touch` while `uptime` still runs, and changing `.env`
      by `patch`, `cp` or `execute_code` stops at the approval prompt. `.env` and `config.yaml` were
      unchanged afterwards, and the audit log held no keys or tokens. What was added since (deny-by-default
      freeze, `hermes` CLI gate, shell path resolution, the directory kept between calls, protection of the
      plugin's own files) is covered by the tests above but has not been through a live run yet.

## License

MIT. See [LICENSE](LICENSE). Hermes Agent itself is by Nous Research; this is an independent add-on, not
a Nous Research project.
