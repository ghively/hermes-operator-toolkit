"""Command lines that look read-only to a prefix check but are not."""

import pytest

from ops_guard import audit, checks, guard


@pytest.mark.parametrize("cmd", [
    # second command
    "ls & rm -rf /srv/x",
    "hermes logs & systemctl restart x",
    "ls&reboot",
    "ls &\nreboot",
    "ls |& sh",
    "ls\nreboot",
    "ls &> /srv/x",
    "cat <(reboot)",
    "ls >| /srv/x",
    # a "harmless" prefix that is really part of the assignment, so another program runs
    "LANG=x\\ ls rm -rf /srv/x",
    "LANG=x ls rm -rf /srv/x",
    "LANG=x\x0bls rm -rf /srv/x",
    # allowlisted commands with a writing flag
    "git diff --output=/srv/x",
    "git log -p --output /srv/x",
    "git show --outp=/srv/x",
    "git log --out'put'=/srv/x",
    "git diff $FLAGS",
    "git diff --{output=/srv/x,stat}",
    "journalctl --vacuum-time=1s",
    "journalctl --vac-size=1M",
    "journalctl --rotate",
    "journalctl --flush",
    "journalctl --cursor-file=/srv/x",
    "journalctl '--vacuum-files=1'",
    "date -us 2020-01-01",
    "date --se=now",
    "date --s=now",
    "date 010100002020",
    "hermes doctor --fix",
])
def test_freeze_blocks_bypasses(cmd):
    guard.set_freeze("x")
    d = guard.decide("terminal", {"command": cmd})
    assert d and d["action"] == "block", repr(cmd)


@pytest.mark.parametrize("cmd", [
    "git log --oneline -n 5", "git diff --stat HEAD@{1}", "git diff --output-indicator-new=+",
    "journalctl --since '1 hour ago' --system -f", "journalctl -u x --cursor=abc",
    "date -u '+%Y-%m-%d'", "date -Iseconds", "hermes doctor",
])
def test_freeze_still_allows_reads(cmd):
    guard.set_freeze("x")
    assert guard.decide("terminal", {"command": cmd}) is None, cmd


@pytest.mark.parametrize("cmd", [
    "cat x & cp x $HERMES_HOME/config.yaml",
    "ls & rm $HERMES_HOME/.env",
    "ls&rm {home}/.env",
    "cat {home}/.env\nrm {home}/.env",
    'cp /tmp/x "$HERMES_HOME"/.env',
    "rm $HERMES_HOME/'.env'",
    "rm {home}/\\.env",
    'cd -- "$HERMES_HOME" && rm .env',
    "git diff --output=$HERMES_HOME/config.yaml",
    "echo x >/dev/null.d {home}/.env",
    "echo x >&1.log {home}/.env",
    "LANG=x\\ cat rm {home}/.env",
    "cat <(rm {home}/.env)",
    "rm $HERMES_HOME/./.env",
    "rm {home}/logs/../.env",
    'cd "$HERMES_HOME" && rm ./.env',
    "pushd $HERMES_HOME && rm .env",
])
def test_protected_file_bypasses_need_approval(isolated_env, cmd):
    d = guard.decide("terminal", {"command": cmd.format(home=isolated_env)})
    assert d and d["action"] == "approve", repr(cmd)


@pytest.mark.parametrize("cmd", [
    "cat {home}/.env 2>&1 | grep X", "cat {home}/.env &>/dev/null", "cat {home}/.env >/dev/null 2>&1; echo ok",
    "cat {home}/.env & wc -l {home}/.env",
])
def test_protected_file_reads_with_fd_redirects_pass(isolated_env, cmd):
    assert guard.decide("terminal", {"command": cmd.format(home=isolated_env)}) is None, cmd


@pytest.mark.parametrize(("text", "secret"), [
    ("export OPENAI_API_KEY='abc def' && ls", "def"),
    ('API_TOKEN="abc \\" def" ls', "def"),
    ("PASSWORD=abc\\ def ls", "def"),
    ("DB_PASSWORD='unterminated tail", "tail"),
    ("tool --api-key hunter2value run", "hunter2value"),
    ("tool --password='two words' run", "words"),
    ("git clone https://bob:hunter2pw@example.com/r.git", "hunter2pw"),
    ("curl -u bob:hunter2pw https://example.com", "hunter2pw"),
    ("curl -sS --user 'bob:hunter2 pw' https://example.com", "pw'"),
    ("aws configure set id AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
])
def test_redaction_leaves_no_part_of_the_secret(text, secret):
    out = audit.redact_text(text)
    assert "[redacted]" in out and secret not in out, out


def test_redaction_keeps_the_rest_of_the_line():
    assert audit.redact_text("export API_KEY='a b' && ls -u") == "export API_KEY=[redacted] && ls -u"
    assert audit.redact_text("journalctl -u hermes-gateway") == "journalctl -u hermes-gateway"


def test_example_env_file_permissions_are_not_flagged(tmp_path):
    (tmp_path / "config.yaml").write_text("{}\n")
    env = tmp_path / ".env.example"
    env.write_text("A=1\n")
    env.chmod(0o644)
    assert "OG010" not in {f.id for f in checks.run_checks(checks.load_home(tmp_path, env))}


def test_file_compile_flag_is_not_a_read(isolated_env):
    d = guard.decide("terminal", {"command": f"file -C -m {isolated_env}/.env"})
    assert d["action"] == "approve"
