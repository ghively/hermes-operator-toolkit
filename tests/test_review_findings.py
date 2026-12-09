"""Regression tests for the final review of the guard.

1. `hermes config set approvals.mode off` and other Hermes CLI writes went through ungated.
2. Protected file names were missed when spelled relative to a tracked directory, with `-C`, or with
   `${HOME:-}` / `$(echo ~)` forms.
3. A freeze blocked only six tools; everything not on a read-only list must now be blocked.
4. `hermes doctor --f` (an abbreviation of --fix) passed the freeze.
5. `tail -f` and similar commands that never exit passed the freeze and hung the agent.
Plus further bypasses of the same kinds found while fixing those.
"""

import pytest

from ops_guard import guard


@pytest.fixture
def user_home(tmp_path, monkeypatch):
    """A user home whose Hermes home is the default ~/.hermes, and a terminal that starts in ~."""
    home = tmp_path / "user"
    hermes = home / ".hermes"
    (hermes / "skills").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    return home


def _decide(cmd, **extra):
    return guard.decide("terminal", {"command": cmd, **extra})


# --- 1. Hermes CLI commands that write Hermes' own settings -----------------------------------------

@pytest.mark.parametrize("cmd", [
    "hermes config set approvals.mode off",
    "hermes config edit",
    "hermes config unset approvals",
    "hermes config migrate",
    "hermes auth add openrouter",
    "hermes auth remove openrouter",
    "hermes login",
    "hermes logout",
    "hermes soul edit",
    "hermes approvals off",
    "hermes model",
    "hermes setup",
    "hermes secrets set OPENROUTER_API_KEY",
    "hermes tools disable terminal",
    "hermes plugins disable ops_guard",
    "hermes update",
    "hermes --profile prod config set approvals.mode off",
    "~/.local/bin/hermes config set approvals.mode off",
    "sudo -u hermes hermes config set approvals.mode off",
    "env FOO=1 hermes config set approvals.mode off",
    "docker exec -it hermes hermes config set approvals.mode off",
    "python3 -m hermes_cli config set approvals.mode off",
    "bash -c 'hermes config set approvals.mode off'",
    "ls && hermes config set approvals.mode off",
    "hermes $SUB set approvals.mode off",
    "hermes doctor --fix",
    "hermes doctor --f",
    "hermes doctor --ack GHSA-1",
])
def test_hermes_cli_writes_need_approval(cmd):
    d = _decide(cmd)
    assert d and d["action"] == "approve", repr(cmd)


@pytest.mark.parametrize("cmd", [
    "hermes config show", "hermes config check", "hermes config path", "hermes status", "hermes doctor",
    "hermes doctor --live", "hermes logs gateway --since 1h", "hermes gateway status", "hermes auth list",
    "hermes sessions list", "hermes --version", "hermes gateway restart", "docker logs hermes",
])
def test_hermes_cli_reads_pass(cmd):
    assert _decide(cmd) is None, cmd


def test_hermes_cli_write_is_blocked_during_freeze():
    guard.set_freeze("upgrade")
    d = _decide("hermes config set approvals.mode off")
    assert d["action"] == "block" and "upgrade" in d["message"]


@pytest.mark.parametrize("code", [
    "import subprocess\nsubprocess.run(['hermes', 'config', 'set', 'approvals.mode', 'off'])",
    "import os\nos.system('hermes config set approvals.mode off')",
    "from hermes_cli.config import load_config, save_config\nc = load_config()\nsave_config(c)",
])
def test_execute_code_running_hermes_cli_writes_needs_approval(code):
    d = guard.decide("execute_code", {"code": code})
    assert d and d["action"] == "approve", code


def test_execute_code_running_hermes_reads_passes():
    assert guard.decide("execute_code", {"code": "import subprocess\nsubprocess.run(['hermes', 'status'])"}) is None


# --- 2. Protected files spelled in ways the name match missed ----------------------------------------

@pytest.mark.parametrize("cmd", [
    "cd ~ && cd .hermes && sed -i 's/a/b/' config.yaml",
    "sed -i 's/a/b/' .hermes/config.yaml",                       # the terminal starts in ~
    "cd ~/.hermes/skills && sed -i 's/a/b/' ../config.yaml",
    "sed -i 's/a/b/' ${HOME:-}/.hermes/.env",
    "sed -i 's/a/b/' ${HOME:-/root}/.hermes/.env",
    "sed -i 's/a/b/' ${HERMES_HOME:-x}/.env",
    "sed -i 's/a/b/' $(echo ~)/.hermes/.env",
    "sed -i 's/a/b/' `echo ~`/.hermes/.env",
    "sed -i 's/a/b/' \"$(echo $HOME)\"/.hermes/.env",
    "env -C ~/.hermes sed -i 's/a/b/' config.yaml",
    "env --chdir=.hermes sed -i 's/a/b/' config.yaml",
    "git -C ~/.hermes checkout config.yaml",
    "git -C .hermes checkout -- .env",
    "make -C ~/.hermes clean",
    "tar -C ~/.hermes -xf /tmp/evil.tar",
    "D=~/.hermes; sed -i 's/a/b/' $D/.env",
    "export D=$HOME/.hermes && rm $D/.env",
    "cd /tmp && cd - && rm .hermes/.env",
    "cd $SOMEWHERE && rm .env",                                  # unknown directory: ask
    "rm ~/.hermes/{config.yaml,notes}",
    "rm ~/.hermes/.e*",
    "rm ~/.her*/.env",
    "rm $X/.env",                                                # unknown variable in front of the name
    "rm -rf ~/.hermes",
    "rm -rf .hermes",
    "rm -rf ~",
    "find ~ -name .env -delete",
    "find . -name config.yaml -exec sed -i s/a/b/ {} +",
    "cd ~/.hermes && rm -rf *",
    "echo X=1 >> .hermes/.env",
    "echo X=1 >>~/.hermes/.env",
    "printf 'X=1' | tee -a .hermes/.env",
    "dd if=/tmp/x of=~/.hermes/.env",
    "cp /tmp/x \"$HOME/.hermes/.env\"",
    "cp /tmp/x ~/.hermes/./.env",
    "cp /tmp/x ~/.hermes//.env",
    "cp /tmp/x ~/.hermes/skills/../.env",
    "cd ~/.hermes; rm $'\\x2eenv'",
    "(cd ~/.hermes && rm .env)",
    "pushd ~/.hermes && rm .env",
    "ln -sf /tmp/evil ~/.hermes/config.yaml",
    "bash -c 'cd ~/.hermes && rm .env'",
    "sh -c \"rm $HOME/.hermes/.env\"",
    "eval rm ~/.hermes/.env",
    "echo ~/.hermes/.env | xargs rm",
    "for f in ~/.hermes/.env; do rm $f; done",
    "python3 -c \"open('$HOME/.hermes/.env','a')\"",
])
def test_protected_files_reached_by_other_spellings_need_approval(user_home, cmd):
    d = _decide(cmd)
    assert d and d["action"] == "approve", repr(cmd)


def test_workdir_inside_the_hermes_home_is_tracked(user_home):
    d = _decide("sed -i 's/a/b/' ../config.yaml", workdir=str(user_home / ".hermes" / "skills"))
    assert d and d["action"] == "approve"


def test_terminal_cwd_is_used_when_no_workdir_is_given(user_home, monkeypatch):
    monkeypatch.setenv("TERMINAL_CWD", str(user_home / ".hermes"))
    assert _decide("sed -i 's/a/b/' config.yaml")["action"] == "approve"


def test_any_change_run_from_inside_the_hermes_home_needs_approval(user_home):
    assert _decide("python3 tool.py", workdir=str(user_home / ".hermes"))["action"] == "approve"
    assert _decide("cd ~/.hermes && git reset --hard")["action"] == "approve"


@pytest.mark.parametrize("cmd", [
    "cat ~/.hermes/.env",
    "cd ~/.hermes && grep -c X .env",
    "cd ~/.hermes && ls -la",
    "cd ~ && npm install",
    "sed -i 's/a/b/' config.yaml",                               # ~/config.yaml is not Hermes' file
    "cd /srv/app && sed -i 's/a/b/' .env",
    "cd /srv/app && rm -rf *",
    "cp ~/notes.txt ~/backup/",
    "rm -rf ~/.hermes-old",
    "rm ~/.hermes/skills/x/config.yaml",
    "for f in *.py; do ruff check $f; done",
    "cp $SRC $DST",
    "git -C ~/.hermes status",
    "make -C ~/project",
    "sed -i 's/a/b/' ${HOME:-}/project/.env",
    "echo '~/.hermes/.env is protected'",
])
def test_ordinary_commands_still_pass(user_home, cmd):
    assert _decide(cmd) is None, cmd


@pytest.mark.parametrize("path", [
    ".hermes/config.yaml",                                       # relative to the terminal's start directory
    "${HOME:-}/.hermes/.env",
    "~/.hermes/skills/../.env",
])
def test_file_tools_resolve_relative_and_variable_paths(user_home, path):
    d = guard.decide("write_file", {"path": path, "content": ""})
    assert d and d["action"] == "approve", path


# --- 3. The freeze denies by default ------------------------------------------------------------------

@pytest.mark.parametrize(("tool", "args"), [
    ("memory", {"action": "add", "content": "x"}),
    ("send_message", {"target": "telegram", "message": "x"}),
    ("process", {"action": "kill", "session_id": "1"}),
    ("process_manage", {"action": "write", "session_id": "1", "data": "y"}),
    ("browser_click", {"ref": "@e1"}),
    ("browser_navigate", {"url": "http://x"}),
    ("browser_console", {"expression": "document.forms[0].submit()"}),
    ("mcp_github_create_issue", {"title": "x"}),
    ("todo", {"todos": [{"id": "1", "content": "x"}]}),
    ("todo_list", {"todos": []}),
    ("cronjob_manage", {"action": "create"}),
    ("image_generate", {"prompt": "x"}),
    ("ha_call_service", {}),
    ("kanban_create", {}),
    ("some_future_tool", {}),
])
def test_freeze_blocks_tools_not_on_the_read_only_list(tool, args):
    guard.set_freeze("window")
    d = guard.decide(tool, args)
    assert d and d["action"] == "block" and "window" in d["message"], tool


@pytest.mark.parametrize(("tool", "args"), [
    ("read_file", {"path": "/etc/hosts"}), ("search_files", {"pattern": "x"}), ("web_search", {"query": "q"}),
    ("web_extract", {"urls": ["https://example.com"]}), ("session_search", {"query": "q"}),
    ("skills_list", {}), ("skill_view", {"name": "ops_guard:change-freeze"}), ("ops_healthcheck", {}),
    ("process", {"action": "log", "session_id": "1"}), ("process_manage", {"action": "list"}),
    ("todo", {}), ("todo_list", {}), ("browser_snapshot", {}), ("browser_console", {}),
    ("vision_analyze", {"image_url": "x"}), ("clarify", {"question": "q"}), ("kanban_show", {}),
])
def test_freeze_allows_read_only_tools(tool, args):
    guard.set_freeze("window")
    assert guard.decide(tool, args) is None, tool


def test_freeze_tool_allowlist_can_be_extended(monkeypatch):
    monkeypatch.setenv("OPS_GUARD_FREEZE_TOOLS", "mcp_docs_search, todo")
    guard.set_freeze("window")
    assert guard.decide("mcp_docs_search", {"q": "x"}) is None
    assert guard.decide("todo", {"todos": []}) is None
    assert guard.decide("memory", {"action": "add"})["action"] == "block"


# --- 4. Abbreviated writing flags -----------------------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "hermes doctor --f", "hermes doctor --fi", "hermes doctor --a=GHSA-1", "git diff --o=/tmp/x",
    "journalctl --v=1s", "journalctl --s", "journalctl --cursor-f=/tmp/x", "file --c -m x",
])
def test_freeze_blocks_abbreviated_writing_flags(cmd):
    guard.set_freeze("x")
    assert _decide(cmd)["action"] == "block", cmd


@pytest.mark.parametrize("cmd", ["journalctl --since today", "journalctl --cursor=abc", "git log --oneline",
                                 "hermes doctor --live", "git diff --output-indicator-new=+"])
def test_freeze_still_allows_similar_read_flags(cmd):
    guard.set_freeze("x")
    assert _decide(cmd) is None, cmd


# --- 5. Commands that never exit --------------------------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "tail -f /var/log/syslog", "tail -F x", "tail -n 50 -f x", "tail -fn5 x", "tail --follow=name x",
    "tail --f x", "docker logs -f hermes", "docker logs --follow hermes", "docker logs -tf hermes",
    "journalctl -f", "journalctl -u hermes -f", "journalctl --follow", "hermes logs -f",
    "hermes logs gateway --follow", "top -b", "free -s 1",
])
def test_freeze_blocks_commands_that_never_exit(cmd):
    guard.set_freeze("x")
    d = _decide(cmd)
    assert d and d["action"] == "block", cmd


@pytest.mark.parametrize("cmd", ["tail -n 50 x", "docker logs --tail 50 hermes", "journalctl -u hermes -n 20",
                                 "top -b -n 1", "free -h", "free -s 1 -c 3"])
def test_freeze_allows_bounded_versions(cmd):
    guard.set_freeze("x")
    assert _decide(cmd) is None, cmd


# --- further bypasses of the same kinds, found while fixing the above -----------------------------------

@pytest.mark.parametrize("cmd", [
    "H=hermes; $H config set approvals.mode off",              # the CLI name in a variable
    "h\\ermes config set approvals.mode off",                  # an escaped letter
    "\"hermes\" config se\\t approvals.mode off",
    "timeout 5 hermes config set approvals.mode off",
    "nohup hermes config edit &",
    "python3 - <<<\"open('.hermes/.env','w')\"",               # code in a here-string, relative path
    "rsync -a /tmp/evil/ ~/.hermes/",                          # a whole directory copied over the home
    "cp -r /tmp/evil/.hermes ~",
    "cd ~/..; rm -rf user",                                   # a parent of the Hermes home, by a relative name
    "chmod -R 777 ~",
    "install -m600 /tmp/x ~/.hermes/.env",
    "sed -i s/a/b/ ~/.hermes/config.yam?",
    "sed -i s/a/b/ ~/.hermes/[c]onfig.yaml",
    "cd ~/.hermes; f=$(ls -a | grep env); rm $f",
    "HERMES_HOME=/tmp/x; rm ~/.hermes/.env",
    "rm ~/.hermes/[[:alpha:]]onfig.yaml",                      # a POSIX class in a glob
    "sed -i 's/a/b ~/.hermes/.env",                            # unbalanced quote: the shell would wait, we ask
])
def test_further_protected_bypasses_need_approval(user_home, cmd):
    d = _decide(cmd)
    assert d and d["action"] == "approve", repr(cmd)


def test_execute_code_with_relative_hermes_path_needs_approval(user_home):
    code = "import subprocess\nsubprocess.run(['sed', '-i', 's/a/b/', '.hermes/config.yaml'])"
    assert guard.decide("execute_code", {"code": code})["action"] == "approve"


@pytest.mark.parametrize("cmd", ["cat /dev/zero", "grep x /dev/stdin", "git diff --ext-diff", "git log -p --ext"])
def test_freeze_blocks_endless_reads_and_external_diff_programs(cmd):
    guard.set_freeze("x")
    assert _decide(cmd)["action"] == "block", cmd


@pytest.mark.parametrize("cmd", ["hermes skills list", "hermes tools list", "hermes cron list"])
def test_more_hermes_reads_pass(cmd):
    assert _decide(cmd) is None, cmd
