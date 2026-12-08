"""A stand-in for Hermes' PluginContext, so the plugin can be loaded and exercised offline.

It mirrors the calls ops_guard makes against Hermes 0.19's PluginContext:
register_tool(name, toolset, schema, handler), register_hook(name, callback),
register_command(name, handler, description) and register_skill(name, path).
It also runs hooks the way Hermes does around a tool call: pre_tool_call
directives first ("block" wins, then "approve"), then the tool, then
post_tool_call.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VALID_HOOKS = {"pre_tool_call", "post_tool_call", "pre_llm_call", "post_llm_call",
               "transform_tool_result", "on_session_start", "on_session_end"}


@dataclass
class FakeContext:
    plugin_name: str = "ops_guard"
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)
    hooks: dict[str, list[Callable]] = field(default_factory=dict)
    commands: dict[str, dict[str, Any]] = field(default_factory=dict)
    skills: dict[str, Path] = field(default_factory=dict)

    def register_tool(self, name: str, toolset: str, schema: dict, handler: Callable, **kwargs: Any) -> None:
        if name in self.tools:
            raise ValueError(f"tool {name} registered twice")
        if schema.get("name") != name:
            raise ValueError(f"schema name {schema.get('name')!r} != {name!r}")
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}

    def register_hook(self, hook_name: str, callback: Callable) -> None:
        if hook_name not in VALID_HOOKS:
            raise ValueError(f"unknown hook {hook_name}")
        params = inspect.signature(callback).parameters.values()
        if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params):
            raise ValueError(f"hook {callback.__name__} must accept **kwargs")
        self.hooks.setdefault(hook_name, []).append(callback)

    def register_command(self, name: str, handler: Callable, description: str = "", args_hint: str = "") -> None:
        self.commands[name] = {"handler": handler, "description": description}

    def register_skill(self, name: str, path: Path, description: str = "") -> None:
        if ":" in name:
            raise ValueError("skill name must not contain ':'")
        if not Path(path).exists():
            raise FileNotFoundError(path)
        self.skills[f"{self.plugin_name}:{name}"] = Path(path)

    # --- simulation helpers -------------------------------------------------

    def run_command(self, name: str, raw_args: str = "") -> str:
        return self.commands[name]["handler"](raw_args)

    def call_tool(self, tool_name: str, args: dict[str, Any], simulated_result: str | None = None,
                  task_id: str = "demo-session") -> dict[str, Any]:
        """Run pre hooks, the tool (plugin tools for real, others simulated), then post hooks."""
        directives = [cb(tool_name=tool_name, args=args, task_id=task_id) for cb in self.hooks.get("pre_tool_call", [])]
        directives = [d for d in directives if isinstance(d, dict) and d.get("action") in {"block", "approve"}]
        blocked = next((d for d in directives if d["action"] == "block"), None)
        if blocked:
            result, outcome = json.dumps({"error": blocked["message"]}), "blocked"
        else:
            approve = next((d for d in directives if d["action"] == "approve"), None)
            if approve:
                outcome = "needs approval"
                result = json.dumps({"error": "waiting for human approval: " + approve["message"]})
            elif tool_name in self.tools:
                outcome, result = "ran", self.tools[tool_name]["handler"](args, task_id=task_id)
            else:
                outcome, result = "ran (simulated)", simulated_result or json.dumps({"output": "ok"})
        status = "ok" if outcome.startswith("ran") else "blocked"
        for cb in self.hooks.get("post_tool_call", []):
            cb(tool_name=tool_name, args=args, result=result, task_id=task_id, duration_ms=12, status=status)
        return {"outcome": outcome, "result": result, "directive": (blocked or (directives[0] if directives else None))}


def load_plugin() -> FakeContext:
    import ops_guard

    ctx = FakeContext()
    ops_guard.register(ctx)
    return ctx
