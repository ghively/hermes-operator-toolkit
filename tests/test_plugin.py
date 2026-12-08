"""The plugin against a stand-in for Hermes' PluginContext (signatures from Hermes 0.19)."""

import inspect
import json
from pathlib import Path

import yaml

import ops_guard
from conftest import BROKEN, SKILLS, make_home
from hermes_ops.fakectx import load_plugin

PLUGIN_DIR = Path(ops_guard.__file__).parent


def manifest():
    return yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text())


def test_manifest_matches_directory_and_registrations():
    m = manifest()
    assert m["name"] == PLUGIN_DIR.name  # Hermes keys a flat plugin by its manifest name
    ctx = load_plugin()
    assert sorted(m["provides_tools"]) == sorted(ctx.tools)
    assert sorted(m["provides_hooks"]) == sorted(ctx.hooks)


def test_every_hook_and_handler_accepts_kwargs():
    ctx = load_plugin()
    callables = [cb for cbs in ctx.hooks.values() for cb in cbs] + [t["handler"] for t in ctx.tools.values()]
    for fn in callables:
        kinds = [p.kind for p in inspect.signature(fn).parameters.values()]
        assert inspect.Parameter.VAR_KEYWORD in kinds, fn.__name__


def test_tool_schema_is_valid_function_schema():
    schema = load_plugin().tools["ops_healthcheck"]["schema"]
    assert schema["parameters"]["type"] == "object"
    assert len(schema["description"]) > 40


def test_healthcheck_tool_on_broken_home(isolated_env):
    make_home(BROKEN, isolated_env)
    ctx = load_plugin()
    out = json.loads(ctx.tools["ops_healthcheck"]["handler"]({}, task_id="t"))
    assert out["ok"] is False and out["counts"]["error"] >= 4
    only_errors = json.loads(ctx.tools["ops_healthcheck"]["handler"]({"min_severity": "error"}))
    assert {f["severity"] for f in only_errors["findings"]} == {"error"}
    assert "FAKEKEY" not in json.dumps(out)


def test_slash_commands():
    ctx = load_plugin()
    assert "No change freeze" in ctx.run_command("opsfreeze", "")
    assert "ON: patching window" in ctx.run_command("opsfreeze", "on patching window")
    assert "Change freeze is ON" in ctx.run_command("opscheck", "")
    assert ctx.run_command("opsfreeze", "off") == "Change freeze lifted."


def test_bundled_skills_are_registered_namespaced():
    ctx = load_plugin()
    on_disk = {p.name for p in SKILLS.iterdir() if (p / "SKILL.md").exists()}
    assert set(ctx.skills) == {f"ops_guard:{n}" for n in on_disk}


def test_register_survives_a_context_without_optional_apis():
    class Minimal:
        def __init__(self):
            self.calls = []

        def register_tool(self, **kw):
            self.calls.append(("tool", kw["name"]))

        def register_hook(self, name, cb):
            self.calls.append(("hook", name))

    m = Minimal()
    ops_guard.register(m)
    assert ("tool", "ops_healthcheck") in m.calls and ("hook", "pre_tool_call") in m.calls


def test_session_replay_blocks_and_audits():
    ctx = load_plugin()
    assert ctx.call_tool("terminal", {"command": "uptime"})["outcome"].startswith("ran")
    ctx.run_command("opsfreeze", "on test")
    assert ctx.call_tool("terminal", {"command": "reboot"})["outcome"] == "blocked"
    from ops_guard import audit
    events = [e["event"] for e in audit.tail()]
    assert events == ["tool_call", "freeze_on", "guard", "tool_call"]
