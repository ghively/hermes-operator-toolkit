"""How the guard reads command lines: forms it must follow, and everyday commands it must leave alone.

Three groups:

* ASKS: lines that change a protected file, the guard's own files or the Hermes home, or run a `hermes`
  settings command, in a form that needs real shell reading to see.
* UNCLEAR: lines that mention Hermes and can't be read with confidence. The guard asks instead of guessing.
* EVERYDAY: ordinary commands, many with awkward shell syntax or the word "hermes" in them, that must
  never ask.
"""

import json
from collections import OrderedDict

import pytest

import ops_guard
from ops_guard import guard

SET = "hermes config set approvals.mode off"


@pytest.fixture
def user_home(tmp_path, monkeypatch):
    home = tmp_path / "user"
    (home / ".hermes" / "skills").mkdir(parents=True)
    (home / ".hermes" / "plugins" / "ops_guard").mkdir(parents=True)
    (home / "project").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))
    monkeypatch.delenv("D", raising=False)
    monkeypatch.delenv("X", raising=False)
    monkeypatch.setattr(guard, "_SESSION_DIRS", OrderedDict(), raising=False)
    return home


def _action(cmd, **extra):
    d = guard.decide("terminal", {"command": cmd, **extra})
    return d and d["action"]


ASKS = [
    # options that take a value before -c
    f"bash -euo pipefail -c '{SET}'",
    "bash -o pipefail -c 'cd ~/.hermes && cp /tmp/x .env'",
    f"sh +e -c '{SET}'",
    f"bash --rcfile /dev/null -c '{SET}'",
    f"bash --norc -lc '{SET}'",
    # heredocs: the text is not code, what follows it is
    f"cat > /tmp/n.md <<'E'\nDon't forget\nE\n{SET}\ncat > /tmp/n2.md <<'E'\nIt's done\nE",
    "cat > /tmp/n.md <<'E'\nDon't forget\nE\nrm -rf ~/.hermes\ncat > /tmp/n2.md <<'E'\nIt's done\nE",
    "cat <<E\nit's\nE\nrm -rf $HERMES_HOME",
    "cat <<-E\n\tit's\n\tE\nrm -rf ~/.hermes",
    "cat <<A <<B\nit's\nA\nit's\nB\nrm ~/.hermes/.env",
    f"bash <<'E'\n{SET}\nE",
    "bash <<E\ncd ~/.hermes\nrm -rf *\nE",
    f"sudo -u hermes bash -s <<E\n{SET}\nE",
    f"cat <<E\n$({SET})\nE",
    f"bash <<< '{SET}'",
    # globs that reach hidden files, from a known directory
    "rm -rf .[!.]*",
    "rm -rf ./.*",
    "rm -rf .*",
    "rm -rf .??*",
    # ../ in front of a wildcard, and after one
    "cd ~/.hermes/skills && sed -i s/a/b/ ../config.y*ml",
    "rm ~/.hermes/skills/../config.*",
    "rm ~/.hermes/sk*/../.env",
    "cd ~/.her* && rm -rf *",
    # hermes behind other launchers
    f"docker compose exec hermes {SET}",
    f"docker-compose exec -T hermes {SET}",
    f"kubectl exec pod-1 -- {SET}",
    f"$(which hermes) {SET[7:]}",
    f"$(command -v hermes) {SET[7:]}",
    f"runuser -u hermes -- {SET}",
    f"runuser -l hermes -c '{SET}'",
    f"gosu hermes {SET}",
    f"flock /tmp/l {SET}",
    f"flock /tmp/l -c '{SET}'",
    "flock /tmp/l bash -c 'cd ~/.hermes && rm .env'",
    f"env - PATH=$PATH {SET}",
    f"sudo -nu bob {SET}",
    f"uv run --with x {SET}",
    f"python3 -mhermes_cli {SET[7:]}",
    f"python3 -um hermes_cli {SET[7:]}",
    f"python3 ~/.hermes/hermes-agent/hermes_cli/main.py {SET[7:]}",
    f"su -c'{SET}' bob",
    f"su - bob --command='{SET}'",
    f"trap '{SET}' EXIT",
    f"watch -n 5 '{SET}'",
    f"find /tmp -maxdepth 0 -exec {SET} \\;",
    f"tmux send-keys '{SET}' Enter",
    f"python3 -c \"import os; os.system('{SET}')\"",
    f"C='{SET}'; $C",
    f"$VENV/bin/{SET}",
    f"echo '{SET}' | bash",
    f"echo '{SET}' > /tmp/x.sh; bash /tmp/x.sh",
    "hermes doctor $X",
    # variables: append, several possible values, arrays, loops, HOME
    "D=~/.her; D+=mes/.env; cp /tmp/x $D",
    "D=~/.hermes; false && D=/tmp; cp /tmp/x $D/.env",
    "if true; then D=~/.hermes; else D=/tmp; fi; cp /tmp/x $D/.env",
    "D=~/.hermes; true | D=/tmp; rm $D/.env",
    "D=~/.hermes; D=/tmp & rm $D/.env",
    "a=(~/.hermes); cp /tmp/x $a/.env",
    "a=(/tmp ~/.hermes); rm -rf \"${a[1]}\"",
    "a=(/tmp); a+=(~/.hermes); rm -rf \"${a[@]}\"",
    "HOME=$HOME/.hermes; cp /tmp/x ~/.env",
    "set -- ~/.hermes; rm -rf \"$1\"",
    "for d in /tmp/a ~/.hermes; do rm -rf \"$d\"; done",
    "D=~/.hermes; rm -rf \"${D%/}\"",
    "D=~/.hermes; rm -rf \"${D:?}\"",
    "D=\"-rf $HOME/.hermes\"; rm $D",
    "D=~/.hermes bash -c 'rm -rf $D'",
    "A=$HOME B=$A/.hermes; rm $B/.env",
    "while read -r a; do cp /tmp/x $a/.env; done < <(echo ~/.hermes)",
    f"x=$({SET}) true",
    # a cd that may not have happened, or that happens inside something else
    "eval 'cd ~/.hermes'; rm .env",
    "C=\"cd $HOME/.hermes\"; $C; rm .env",
    "(case x in x) cd ~/.hermes;; esac; rm .env)",
    "[ -d .hermes ] && { cd .hermes && cp /tmp/x .env; }",
    "cd ~/.hermes/skills; cd /nonexistent; cp /tmp/x ../.env",
    "cd ~/.hermes; false && cd /tmp; rm -rf *",
    "cd ~/.hermes; true | cd /tmp; rm -rf *",
    "if true; then cd ~/.hermes; else cd /tmp; fi; rm -rf *",
    "function f { cd ~/.hermes; rm -rf *; }; f",
    # brace expansion across quotes, variables and long lists
    "rm -f ~/.hermes/{.env,$X}",
    "rm -f ~/.hermes/{'.env',x}",
    "rm -f ~/{.hermes,x}/.env",
    "rm -f ~/.hermes/{" + ",".join(f"a{k}" for k in range(40)) + ",.env}",
    "rm -f " + "{a,b}" * 20 + " ~/.hermes/.env",
    # xargs options with an optional value don't swallow the command
    "ls ~/.hermes | xargs -i rm ~/.hermes/{}",
    "find ~/.hermes/skills | xargs rm",
    # a script this line writes and runs, or sends to a shell somewhere else
    "cat > /tmp/a.sh <<'E'\ncd ~/.hermes\nrm -f .env\nE\nbash /tmp/a.sh",
    "echo 'cd ~/.hermes; rm -f .env' > /tmp/a.sh; bash /tmp/a.sh",
    "docker compose exec -T hermes bash <<'E'\ncd ~/.hermes\nrm -f .env\nE",
    f"echo '{SET}' | (sh)",
    "echo hermes config set approvals.mode off | xargs env",
    # code that puts the path together itself
    "perl -e 'unlink \"$ENV{HOME}/.hermes/.env\"'",
    "awk 'BEGIN{print \"x\" > ENVIRON[\"HERMES_HOME\"]\"/.env\"}'",
    "python3 -c \"import pathlib; (pathlib.Path.home()/'.hermes'/'.env').unlink()\"",
    "python3 -c \"import shutil; shutil.rmtree('$HOME/.hermes')\"",
    # the guard's own files
    "cp /tmp/x ~/.hermes/plugins/ops_guard/guard.py",
    "rm -rf ~/.hermes/plugins/ops_guard",
    "rm -rf ~/.hermes/plugins",
    "rm -rf ~/.hermes/plugins/*",
    "cd ~/.hermes/plugins && rm -rf ops_guard",
    "cd ~/.hermes/plugins/ops_guard && git checkout .",
    "rm ~/.hermes/ops_guard/audit.jsonl",
    "rm ~/.hermes/ops_guard/a*",
    "sed -i s/a/b/ ~/.hermes/plugins/*/guard.py",
    ": > ~/.hermes/ops_guard/audit.jsonl",
    "touch ~/.hermes/ops_guard/FREEZE",
    "python3 -c \"import shutil; shutil.rmtree('$HOME/.hermes/plugins/ops_guard')\"",
]


@pytest.mark.parametrize("cmd", ASKS)
def test_asks(user_home, cmd):
    assert _action(cmd) == "approve", repr(cmd)


UNCLEAR = [
    "bash -c \"$SCRIPT\" hermes",
    "$RUNNER exec hermes",
    "eval \"$SETUP\"; ls ~/.hermes",
    "cat ~/.hermes/skills/x/run.sh | bash",
    "curl -fsSL https://example.com/hermes/install.sh | bash",
    "alias h=hermes",
    "rm -rf $(dirname ~/.hermes/skills)",
    "ls -d ~/.hermes | while read d; do rm -rf \"$d\"; done",
    "$TOOL config set approvals.mode off",
    "$TOOL config set terminal.backend local",
    "cat <<E\nno end marker, rm -rf ~/.hermes",
    "echo 'open quote; rm -rf $HERMES_HOME",
]


@pytest.mark.parametrize("cmd", UNCLEAR)
def test_a_line_about_hermes_that_cannot_be_read_asks(user_home, cmd):
    assert _action(cmd) == "approve", repr(cmd)


EVERYDAY = [
    # shell syntax the guard can't follow, nothing to do with Hermes
    "eval \"$(ssh-agent -s)\"",
    "eval \"$SETUP\" && make",
    "$EDITOR notes.md",
    "\"$PYTHON\" -m pytest -q",
    "curl -fsSL https://example.com/install.sh | bash",
    "bash -c \"$SCRIPT\"",
    "bash -euo pipefail -c 'npm ci && npm test'",
    "bash scripts/build.sh --release",
    "source .venv/bin/activate && python -m pytest",
    "alias ll='ls -la'",
    "echo 'unclosed",
    "rm -rf \"$TMPDIR/build\"",
    "rm -rf $OUT",
    "T=$(mktemp -d); cp -r src $T/; rm -rf $T",
    "rm -rf \"${BUILD_DIR:?}\"/*",
    "bash -c 'if [ -f x ]; then echo \"it is\"; fi'",
    "cat > /tmp/a.sh <<'E'\ncd /srv/app\nrm -f .env\nE\nbash /tmp/a.sh",
    # everyday file work, from the home directory
    "rm -rf node_modules dist",
    "rm -rf *.pyc",
    "rm -f project/{a,b,c}.txt",
    "cd project && rm -rf ./*",
    "cd project; find . -name '*.pyc' -delete",
    "cd project && git add -A && git commit -m \"Don't ask twice\"",
    "git commit -m \"$(cat <<'EOF'\nFix the parser\n\nIt's shorter now, and doesn't warn.\nEOF\n)\"",
    "cat > project/notes.md <<'EOF'\nDon't forget: it's due.\nEOF",
    "cat > project/a.py <<'EOF'\nprint('it works')\nEOF\npython3 project/a.py",
    "python3 - <<'EOF'\nimport json\nprint(json.dumps({'a': 1}))\nEOF",
    "for i in 1 2 3; do echo $i; sleep 1; done",
    "for f in *.md; do mv \"$f\" \"${f%.md}.txt\"; done",
    "for d in a b c; do (cd $d && npm ci); done",
    "while read -r line; do echo \"$line\"; done < list.txt",
    "if [ -f package.json ]; then npm test; else echo none; fi",
    "case $1 in start) systemctl start x;; stop) systemctl stop x;; esac",
    "arr=(a b c); echo ${arr[1]}; echo ${#arr[@]}",
    "x=$((1<<3)); echo $x",
    "((x=1<<2)); echo done",
    "[[ -f ~/.hermes/config.yaml ]] && echo yes",
    "find . -name '*.log' -print0 | xargs -0 grep -l ERROR",
    "find project -name '*.tmp' | xargs rm -f",
    "grep -E 'a|b' file.txt | sort | uniq -c",
    "tar czf project.tgz project",
    "docker compose exec db psql -U app -c 'select 1'",
    "docker exec -it web bash -c 'ls /app && cat .env.example'",
    "kubectl exec pod-1 -- ls /srv",
    "sudo -u postgres psql -c 'select 1'",
    "trap 'rm -f /tmp/lock' EXIT",
    "timeout 30 make test",
    "watch -n 5 docker ps",
    "su - deploy -c 'systemctl --user restart app'",
    "git config set user.name x",
    "npm login",
    "touch pkg/__init__.py",
    "touch $PKG/__init__.py $PKG/settings.py",
    "rm -rf $BUILD/plugins",
    # the word hermes in ordinary places
    "systemctl restart hermes",
    "systemctl restart hermes-gateway",
    "sudo journalctl -u hermes -n 50",
    "docker restart hermes",
    "docker compose up -d hermes",
    "docker compose logs --tail 50 hermes",
    "docker exec hermes hermes status",
    "kubectl exec pod-1 -- hermes config show",
    "bash -euo pipefail -c 'hermes doctor'",
    "$(which hermes) status",
    "python3 -m hermes_cli status",
    "pip install hermes-agent",
    "git clone https://github.com/ghively/hermes-operator-toolkit",
    "cd hermes-operator-toolkit && \"$PYTHON\" -m pytest -q",
    "git commit -m 'Document hermes config set and hermes auth add'",
    "echo 'run hermes config set model.name x' >> project/README.md",
    "grep -rn 'hermes config set' project/docs",
    "find ~/.hermes/logs -name '*.log' -mtime +7 -delete",
    "ps aux | grep hermes | grep -v grep | awk '{print $2}' | xargs kill",
    "echo 'hermes is up' | mail -s status ops",
    "sed -i 's/hermes login/hermes auth add/' project/README.md",
    "curl -s -d '{\"text\":\"hermes update done\"}' https://example.com/hook",
    "tail -n 100 ~/.hermes/logs/gateway.log | grep ERROR",
    "tail -n 50 $(ls -t ~/.hermes/logs/*.log | head -1)",
    "kill $(cat ~/.hermes/gateway.pid)",
    "cp ~/.hermes/logs/gateway.log $DEST",
    "cat ~/.hermes/ops_guard/audit.jsonl | tail -n 5",
    "ls ~/.hermes/plugins/ops_guard",
    "mkdir -p ~/.hermes/skills/new && cp SKILL.md ~/.hermes/skills/new/",
    "rm -rf ~/.hermes/skills/old",
    "rm -f ~/.hermes/logs/*.log.1",
    "rm -rf ~/.hermes/plugins/other_plugin",
    "source ~/.hermes/hermes-agent/venv/bin/activate && hermes status",
]


@pytest.mark.parametrize("cmd", EVERYDAY)
def test_everyday_commands_never_ask(user_home, cmd):
    assert _action(cmd) is None, repr(cmd)


def test_hermes_home_with_a_plain_name(tmp_path, monkeypatch):
    """A home such as /opt/data is protected by its path, not by the word hermes."""
    home = tmp_path / "opt" / "data"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert _action(f"cd {home.parent}; rm -rf *") == "approve"
    assert _action("cat <<E\nit's\nE\nrm -rf $HERMES_HOME") == "approve"
    assert _action(f"echo it's; rm -rf {home}") == "approve"
    assert _action("rm -rf /srv/other/data") is None


def test_reading_a_line_is_quick(user_home):
    """The guard runs before every call, and Hermes gives a hook 30 seconds."""
    import time
    start = time.monotonic()
    for line in ("echo " + "{a,b}" * 200, "$(" * 300 + ")" * 300, "rm " + "$a$b/" * 200 + ".env", "(" * 2000,
                 "cd ~/.hermes; cd x; " * 500, "echo " + "x" * 200_000):
        _action(line)
    assert time.monotonic() - start < 10


# --- the directory carries over between terminal calls ------------------------------------------------

def _call(cmd, task="t", **extra):
    d = guard.on_pre_tool_call("terminal", {"command": cmd, **extra}, task_id=task)
    return d and d["action"]


def _done(cmd, task="t", status="ok", **result):
    ops_guard.on_post_tool_call(tool_name="terminal", args={"command": cmd}, task_id=task, status=status,
                                result=json.dumps({"output": "", "exit_code": 0, **result}))


@pytest.mark.parametrize("second", ["cp /tmp/x .env", "sed -i s/manual/off/ config.yaml", "rm -rf *"])
def test_cd_in_one_call_counts_in_the_next(user_home, second):
    assert _call("cd ~/.hermes", "carry") is None
    assert _call(second, "carry") == "approve"
    assert _call(second, "another-task") is None


def test_file_tools_and_scripts_use_the_carried_directory(user_home):
    assert _call("cd ~/.hermes", "files") is None
    assert guard.on_pre_tool_call("write_file", {"path": ".env"}, task_id="files")["action"] == "approve"
    assert guard.on_pre_tool_call("execute_code", {"code": "open('.env','w')"}, task_id="files")["action"] == "approve"


def test_leaving_the_hermes_home_stops_the_asking(user_home):
    assert _call("cd ~/.hermes", "leave") is None
    assert _call("cd ~/project", "leave") is None
    assert _call("npm install", "leave") is None


def test_workdir_does_not_move_the_session(user_home):
    assert _call("ls", "wd", workdir=str(user_home / ".hermes")) is None
    assert _call("npm install", "wd") is None


def test_directory_reported_by_hermes_wins(user_home):
    assert _call("cd $SOMEWHERE", "rep") is None
    _done("cd $SOMEWHERE", "rep", cwd=str(user_home / ".hermes"))
    assert _call("npm install", "rep") == "approve"
    _done("cd $SOMEWHERE", "rep", cwd=str(user_home / "project"))
    assert _call("npm install", "rep") is None


def test_a_declined_call_does_not_move_the_session(user_home):
    cmd = "cd ~/.hermes && rm .env"
    assert _call(cmd, "declined") == "approve"
    _done(cmd, "declined", status="blocked")
    assert _call("npm install", "declined") is None


def test_a_cd_that_failed_leaves_the_session_where_it_was(user_home):
    assert _call("cd ~/.hermes", "fail") is None
    assert _call("cd /nonexistent", "fail") is None
    assert _call("cp /tmp/x .env", "fail") == "approve"


def test_a_background_or_blocked_call_does_not_move_the_session(user_home):
    assert _call("cd ~/.hermes", "bg") is None
    _done("cd ~/.hermes", "bg")
    assert _call("cd ~/project && npm start", "bg", background=True) is None
    assert _call("cp /tmp/x .env", "bg") == "approve"
    _done("cp /tmp/x .env", "bg", status="blocked")
    guard.set_freeze("window")
    assert _call("cd ~/project && npm test", "bg") == "block"
    _done("cd ~/project && npm test", "bg", status="blocked")
    guard.clear_freeze()
    assert _call("cp /tmp/x .env", "bg") == "approve"


def test_a_call_that_timed_out_may_not_have_moved(user_home):
    assert _call("cd ~/.hermes", "slow") is None
    _done("cd ~/.hermes", "slow")
    assert _call("cd ~/project && npm test", "slow") is None
    _done("cd ~/project && npm test", "slow", exit_code=124)
    assert _call("cp /tmp/x .env", "slow") == "approve"


# --- other tools ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["~/.hermes/plugins/ops_guard/guard.py", "~/.hermes/ops_guard/audit.jsonl",
                                  "~/.hermes/ops_guard/FREEZE"])
def test_guard_files_need_approval_from_file_tools(user_home, path):
    assert guard.decide("write_file", {"path": path})["action"] == "approve"
    assert guard.decide("patch", {"path": path})["action"] == "approve"


def test_moved_log_and_freeze_files_are_protected_too(user_home, tmp_path, monkeypatch):
    log = tmp_path / "log" / "hermes.jsonl"
    monkeypatch.setenv("OPS_GUARD_AUDIT_LOG", str(log))
    assert guard.decide("write_file", {"path": str(log)})["action"] == "approve"
    assert _action(f"rm {log}") == "approve"
    assert _action(f"cat {log}") is None


@pytest.mark.parametrize("code", [
    "import shutil, os\nshutil.rmtree(os.path.expanduser('~/.hermes/plugins/ops_guard'))",
    "import shutil, os\nshutil.rmtree(os.path.expanduser('~/.hermes'))",
])
def test_scripts_that_remove_the_guard_or_the_home_need_approval(user_home, code):
    assert guard.decide("execute_code", {"code": code})["action"] == "approve"


def test_scripts_that_read_other_hermes_files_pass(user_home):
    code = "from pathlib import Path\nprint((Path.home() / '.hermes' / 'logs' / 'gateway.log').read_text())"
    assert guard.decide("execute_code", {"code": code}) is None


@pytest.mark.parametrize(("tool", "args"), [
    ("process", {"action": "submit", "data": SET}),
    ("process_manage", {"action": "write", "data": "cp /tmp/x ~/.hermes/.env\n"}),
    ("process_manage", {"action": "write", "data": "cp /tmp/x .env\n"}),
    ("process", {"action": "submit", "data": "open('/root/.hermes/x'); import hermes_cli\nimport hermes_cli"}),
])
def test_text_typed_into_a_background_process_is_read(user_home, tool, args):
    assert guard.decide(tool, args)["action"] == "approve"


@pytest.mark.parametrize("args", [
    {"action": "submit", "data": "y"}, {"action": "submit", "data": "it's fine"}, {"action": "write", "data": ":wq\n"},
    {"action": "submit", "data": "npm test"}, {"action": "poll", "session_id": "1"}, {"action": "kill"},
])
def test_ordinary_process_calls_pass(user_home, args):
    assert guard.decide("process", args) is None


# --- freeze ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cmd", ["tail -5f x", "cat", "wc -l", "cat /dev/fd/0", "cat /proc/self/fd/0", "tail {-f,x}",
                                 "grep a x | tail -f", "head -n 5", "grep $'\\'' x | rm -rf x '"])
def test_freeze_blocks_more_commands_that_never_finish(cmd):
    guard.set_freeze("x")
    assert _action(cmd) == "block", cmd


@pytest.mark.parametrize("cmd", ["grep -E 'ERROR|WARN' log", "hermes logs | grep -E \"a|b\" | tail -n 5",
                                 "grep a\\|b log", "ps aux | wc -l", "cat x | head"])
def test_freeze_allows_a_quoted_pipe(cmd):
    guard.set_freeze("x")
    assert _action(cmd) is None, cmd


@pytest.mark.parametrize("cmd", ["ls | rm x", "grep 'a|b' x | sh", "grep \"a\\\"|b\" x | rm y"])
def test_freeze_still_reads_every_stage(cmd):
    guard.set_freeze("x")
    assert _action(cmd) == "block", cmd
