# hermes-operator-toolkit: scope, limits and what has not been tested

Moved out of the README so it can stay short. Nothing here is hidden: this is the full list.

## Limits of the guard

The guard is best effort. It reads tool arguments as text and decides before anything runs. It is a guard
rail against an agent's mistakes, not a sandbox against an agent or a person trying to get round it.

### Why a text scan can't catch everything

What a shell command does depends on things that aren't in its text: files, variables set elsewhere, the
output of other programs, and what each program does with its arguments. No amount of parsing changes that.
So the guard does two things. It follows the forms people and agents really write. And when a line has to do
with Hermes but can't be read, it asks a person.

That leaves a gap by design: a line that can't be read **and** shows no sign of Hermes goes through. Asking on
all of those would mean a prompt for `eval "$(ssh-agent -s)"`, `$EDITOR notes.md` and half of everyday work.
If you need a guarantee, take the write permission away: run the agent's commands as another user or in a
container that can't write to the Hermes home.

### What still gets through outside a freeze

- **Programs that open a protected file themselves.** `python3 tool.py`, a script written earlier, a `make`
  target or a git hook that edits `.env` without the name appearing in the command goes through, unless it
  runs from inside the Hermes home. The same goes for a file written with `write_file` in one call and run in
  the next. During a freeze such commands are blocked because they aren't on the allowlist.
- **Text that is put together while the command runs.** A path or command that is decoded, downloaded,
  read from a file, or joined from pieces that don't show it (`printf %s%s`, `${X/a/b}`, `base64 -d`,
  `"her" + "mes"` in a script) isn't seen unless the rest of the line points at Hermes.
- **Paths the guard can't work out and nothing ties to Hermes.** A word that is only an unknown value, such
  as `rm "$(cat /tmp/path)"` or `cp x $DEST`, passes. It asks when the rest of the word points at a
  protected file or the Hermes home (`$(cat /tmp/path)/.env`), or when a command that acts on whole trees
  (`rm`, `mv`, `cp -r`, `chmod` ...) gets it in a line that spells the Hermes home. Variables set in an
  earlier terminal call count as unknown.
- **Shell features that are read simply.** Functions are read where they are written, not where they are
  called, and a loop is read once. Aliases and functions from earlier calls or from your shell's startup
  files are unknown. Extended globs count as unknown words. The rules are bash's; another shell can differ.
- **The session's directory.** The guard works it out from each command and corrects it when Hermes
  reports a changed directory. It is kept in memory, so after a gateway restart it starts from the default
  again, and a subagent that starts in its parent's directory is not known to be there. Text typed into a
  background process is read without knowing that process's directory, and one command sent in several
  pieces is read piece by piece.
- **Names are compared exactly.** On a disk that ignores case, `~/.hermes/.ENV` is the same file as `.env`
  but isn't recognised.
- **Only the listed files are protected.** Other files in the Hermes home (skills, sessions, other plugins,
  Hermes' own program files) can be changed without approval when the command doesn't run from the Hermes
  home itself.
- **Other ways to change settings.** The dashboard's HTTP API (`PUT /api/config`, `PUT /api/env`) called
  with `curl`, another program that runs `hermes` internally, and files written by tools from other
  plugins or MCP servers (an MCP filesystem server, say) are not checked outside a freeze. A cron job's
  pre-run script, or a background process started before a freeze, runs without going through the
  guard.
- **Commands on another machine.** The guard doesn't know the other machine. It reads the text given to
  `ssh host '...'` for protected paths and `hermes` settings commands as if they were local. Paths inside
  `docker exec` are compared with the local Hermes home, which only matches when the guard runs in the
  same container.

### Other limits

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
  inside the Hermes home. A command that writes a file and only mentions `~/.hermes/.env` in its text asks,
  and so does an unreadable line about something else that is called hermes.
- **The Docker backend is the real isolation for the host.** Hermes skips its dangerous-command
  approvals and `approvals.deny` for a Docker backend with no host mounts, which is what the template
  uses, so there they only start to apply if you mount host paths or change the backend. Don't count on
  them for files inside the container.
- **The health check** knows the settings listed in the README. OG005, OG006 and OG007 look at Telegram,
  Discord, Slack, Mattermost, Matrix and Weixin only. OG003 finds secrets by name and by common key formats,
  so an unusual key under an unusual name is missed.
- **The audit log** redacts common key and token formats, JSON Web Tokens, private key blocks, AWS access key
  IDs, `Authorization` and API key headers, values given to `*_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD` or
  `*_PASS` variables, to settings with such names in JSON or YAML and to flags like `--api-key`, `curl -u`,
  `mysql -p` and passwords in URLs. It is pattern matching, so a secret in another shape is logged as typed,
  for example a password typed into a background process. It never stores tool output. Changing it needs
  approval like the protected files, but it is not tamper-evident; for a hash-chained log see
  [safe-agent-ops](https://github.com/ghively/safe-agent-ops).

## History

Before the "nobody to ask" rule, the guard returned "approve" when no person was present. In a one-shot test on Hermes v1.0.0 the protected `.env` edit and `hermes config set approvals.mode off` both ran. The rule and its tests fixed that.

