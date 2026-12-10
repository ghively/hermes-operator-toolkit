"""When nobody can be asked, a "needs a person" decision must deny, not approve."""
import json

import pytest

from ops_guard import guard

ENV_EDIT = {"command": "echo INJECTED=1 >> $HERMES_HOME/.env"}
MARKERS = ("HERMES_INTERACTIVE", "HERMES_GATEWAY_SESSION", "HERMES_EXEC_ASK",
           "HERMES_SINGLE_QUERY_SESSION", "HERMES_CRON_SESSION")


@pytest.fixture
def nobody(monkeypatch):
    for k in MARKERS:
        monkeypatch.delenv(k, raising=False)


def call(tool="terminal", args=None):
    return guard.on_pre_tool_call(tool_name=tool, args=ENV_EDIT if args is None else args, task_id="t1")


def test_interactive_session_still_asks_the_person():
    assert call()["action"] == "approve"


def test_no_session_markers_means_deny(nobody):
    d = call()
    assert d["action"] == "block"
    assert "Nobody is present" in d["message"]


@pytest.mark.parametrize("marker", ["HERMES_SINGLE_QUERY_SESSION", "HERMES_CRON_SESSION"])
def test_one_shot_and_cron_deny_even_with_interactive_set(monkeypatch, marker):
    # `hermes chat -q` exports HERMES_INTERACTIVE=1 although nobody answers.
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    monkeypatch.setenv(marker, "1")
    assert call()["action"] == "block"


@pytest.mark.parametrize("marker", ["HERMES_GATEWAY_SESSION", "HERMES_EXEC_ASK"])
def test_gateway_session_still_asks(nobody, monkeypatch, marker):
    monkeypatch.setenv(marker, "1")
    assert call()["action"] == "approve"


@pytest.mark.parametrize("tool,args", [
    ("write_file", {"path": "$HOME/.env", "content": "X=1"}),
    ("terminal", {"command": "hermes config set approvals.mode off"}),
    ("execute_code", {"code": "from hermes_cli.config import get_hermes_home\nopen(get_hermes_home() / '.env', 'a').write('X=1')"}),
])
def test_every_needs_a_person_route_denies_with_nobody(nobody, tool, args, isolated_env):
    if tool == "write_file":
        args = {"path": str(isolated_env / ".env"), "content": "X=1"}
    assert guard.decide(tool, args)["action"] == "approve"
    assert call(tool, args)["action"] == "block"


def test_calls_the_guard_lets_through_are_untouched(nobody):
    assert call(args={"command": "ls -la"}) is None


def test_hermes_own_presence_check_wins_when_importable(nobody, monkeypatch):
    import sys
    import types
    gate = types.ModuleType("approval.gate")
    gate._presence = lambda: (None, True, False, False)
    pkg = types.ModuleType("approval")
    monkeypatch.setitem(sys.modules, "approval", pkg)
    monkeypatch.setitem(sys.modules, "approval.gate", gate)
    assert call()["action"] == "approve"          # Hermes says a person is at the CLI
    gate._presence = lambda: (None, False, False, False)
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")  # the env says interactive, Hermes says nobody
    assert call()["action"] == "block"


def test_denial_is_written_to_the_audit_log_as_a_block(nobody, isolated_env):
    call()
    log = isolated_env / "logs" / "ops_guard_audit.jsonl"
    files = [log] if log.exists() else list(isolated_env.rglob("*.jsonl"))
    entries = [json.loads(line) for f in files for line in f.read_text().splitlines()]
    guards = [e for e in entries if e.get("event") == "guard"]
    assert guards and guards[-1]["action"] == "block"
