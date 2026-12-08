import pytest

from ops_guard import guard, settings


def test_no_freeze_lets_everything_through():
    assert guard.decide("terminal", {"command": "systemctl restart nginx"}) is None
    assert guard.decide("write_file", {"path": "/srv/app/x.py"}) is None


@pytest.mark.parametrize("name", ["config.yaml", ".env", "SOUL.md", "auth.json"])
def test_protected_files_need_approval(isolated_env, name):
    d = guard.decide("write_file", {"path": str(isolated_env / name)})
    assert d["action"] == "approve"
    assert d["rule_key"] == f"ops_guard:protected:{name}"


def test_protected_match_is_exact(isolated_env):
    assert guard.decide("patch", {"path": str(isolated_env / "skills" / "config.yaml")}) is None
    assert guard.decide("patch", {"path": str(isolated_env / ".." / "hermes-home" / ".env")})["action"] == "approve"


def test_freeze_blocks_changes_and_quotes_reason():
    guard.set_freeze("DB migration window")
    for tool, args in [("terminal", {"command": "systemctl restart x"}), ("write_file", {"path": "/a"}),
                       ("patch", {"path": "/a"}), ("execute_code", {"code": "1"}), ("cronjob", {}),
                       ("delegate_task", {}), ("skill_manage", {})]:
        d = guard.decide(tool, args)
        assert d["action"] == "block", tool
        assert "DB migration window" in d["message"]


def test_freeze_allows_read_tools_and_read_only_commands():
    guard.set_freeze("x")
    assert guard.decide("read_file", {"path": "/etc/hosts"}) is None
    assert guard.decide("web_search", {"query": "q"}) is None
    for cmd in ["hermes doctor", "git status", "journalctl -u hermes-gateway -n 50",
                "hermes logs gateway --since 1h | grep ERROR | tail -n 5", "ls"]:
        assert guard.decide("terminal", {"command": cmd}) is None, cmd


@pytest.mark.parametrize("cmd", [
    "ls; rm -rf /", "cat x && reboot", "cat x || reboot", "ls > /etc/passwd", "cat $(whoami)",
    "cat `id`", "ls | sh", "lsof", "git stash", "hermes doctorx", "", "ls\nrm -rf /",
])
def test_freeze_blocks_disguised_commands(cmd):
    guard.set_freeze("x")
    assert guard.decide("terminal", {"command": cmd})["action"] == "block"


def test_freeze_blocks_protected_file_outright(isolated_env):
    guard.set_freeze("x")
    assert guard.decide("write_file", {"path": str(isolated_env / ".env")})["action"] == "block"


def test_custom_allowlist(monkeypatch):
    monkeypatch.setenv("OPS_GUARD_FREEZE_ALLOW", "kubectl get, kubectl describe")
    guard.set_freeze("x")
    assert guard.decide("terminal", {"command": "kubectl get pods"}) is None
    assert guard.decide("terminal", {"command": "ls"})["action"] == "block"


def test_freeze_lifecycle():
    assert guard.freeze_reason() is None
    path = guard.set_freeze("  upgrade  ")
    assert path == settings.freeze_file()
    assert guard.freeze_reason() == "upgrade"
    assert guard.clear_freeze() is True
    assert guard.clear_freeze() is False
    assert guard.freeze_reason() is None


def test_empty_freeze_file_still_freezes():
    settings.freeze_file().parent.mkdir(parents=True, exist_ok=True)
    settings.freeze_file().write_text("")
    assert guard.freeze_reason() == "no reason given"


def test_hook_tolerates_odd_args_and_logs_decisions():
    from ops_guard import audit
    guard.set_freeze("x")
    assert guard.on_pre_tool_call(tool_name="terminal", args=None, task_id="t1", extra="ignored")["action"] == "block"
    events = [e for e in audit.tail() if e["event"] == "guard"]
    assert events and events[-1]["task_id"] == "t1"
