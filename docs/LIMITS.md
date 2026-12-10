# hermes-operator-toolkit: scope, limits and what has not been tested

Moved out of the README so it can stay short. Nothing here is hidden: this is the full list.

## Limits of the guard

The guard is best effort. It reads tool arguments and matches patterns; it is a guard rail against an
agent's mistakes, not a sandbox against an agent or a person trying to get round it. What still gets
through:

- **Programs that open a protected file themselves.** Outside a freeze, `python3 tool.py`, a script
  written earlier, a `make` target or a git hook that edits `.env` without the name appearing in the
  command goes through, unless it runs from inside the Hermes home. During a freeze such commands are
  blocked because they aren't on the allowlist.
- **Paths the guard can't work out and nothing ties to Hermes.** A word that is only an unknown value,
  such as `rm "$(cat /tmp/path)"` or `cp x $DEST`, passes; it asks only when the rest of the word points
  at a protected file or the Hermes home (`$(cat /tmp/path)/.env`). Variables set in an earlier
  terminal call count as unknown, and an unquoted variable that holds several paths is treated as one
  word. After a `cd` to an unknown directory, a bare `.env` asks but `../config.yaml` does not.
- **Other ways to change settings.** The dashboard's HTTP API (`PUT /api/config`, `PUT /api/env`) called
  with `curl`, another program that runs `hermes` internally, and files written by tools from other
  plugins or MCP servers (an MCP filesystem server, say) are not checked outside a freeze. A cron job's
  pre-run script, or a background process started before a freeze, runs without going through the
  guard.
- **Commands on another machine.** Paths inside `ssh host '...'` are not read. Paths inside
  `docker exec` are compared with the local Hermes home, which only matches when the guard runs in the
  same container.
- **What allowlisted programs do because of their own configuration.** During a freeze, `git diff`,
  `git log -p` and `git show` still run the diff and textconv drivers a repository's config names, and
  `git status` runs a configured fsmonitor hook. Entries you add to `OPS_GUARD_FREEZE_ALLOW` or
  `OPS_GUARD_FREEZE_TOOLS` are trusted as they are; treat them as you would a sudoers entry. Among the
  built-in tools, `web_extract` fetches URLs, and a GET request can still change something on a badly
  designed service.
- **Long but finite commands.** Only the follow flags and endless inputs listed above are blocked; a
  slow `grep -r` over `/` still runs until the terminal tool's timeout.
- **Extra prompts.** Being cautious costs some false alarms: `find . -delete` or `rsync ./ ...` run from
  your home directory asks, because your home contains the Hermes home, and so does any change run from
  inside the Hermes home.
- **The Docker backend is the real isolation for the host.** Hermes skips its dangerous-command
  approvals and `approvals.deny` for a Docker backend with no host mounts, which is what the template
  uses, so there they only start to apply if you mount host paths or change the backend. Don't count on
  them for files inside the container.
- **The audit log** redacts common key and token formats, AWS access key IDs, values given to `*_KEY`,
  `*_TOKEN`, `*_SECRET` or `*_PASSWORD` variables and to flags like `--api-key`, `curl -u` and passwords
  in URLs. It is pattern matching, so a secret in another shape is logged as typed. It never stores tool
  output. It is not tamper-evident; for a hash-chained log see
  [safe-agent-ops](https://github.com/ghively/safe-agent-ops).

## History

Before the "nobody to ask" rule, the guard returned "approve" when no person was present. In a one-shot test on Hermes v1.0.0 the protected `.env` edit and `hermes config set approvals.mode off` both ran. The rule and its tests fixed that.

