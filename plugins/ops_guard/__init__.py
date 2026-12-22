"""ops_guard: an operator's guard rails for a Hermes Agent deployment.

Registers, when enabled in Hermes (`plugins.enabled: [ops_guard]`):

* tool ``ops_healthcheck``: read-only check of the running Hermes home
  (config.yaml + .env) for risky deployment settings. Never returns secrets.
* hook ``pre_tool_call``: change freeze + approval gate on Hermes' own files.
* hook ``post_tool_call``: redacted JSON Lines audit log, and the directory the terminal ended in.
* slash commands ``/opscheck`` and ``/opsfreeze on <reason> | off | status``.
* skills ``ops_guard:<name>``: operator runbooks Hermes can load with
  ``skill_view("ops_guard:gateway-triage")``.

Everything here is plain Python plus PyYAML (declared in plugin.yaml).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from . import audit, checks, guard, settings

logger = logging.getLogger(__name__)

SKILLS_DIR = Path(__file__).parent / "skills"

HEALTHCHECK_SCHEMA = {
    "name": "ops_healthcheck",
    "description": (
        "Check this Hermes deployment's config.yaml and .env for risky settings: open gateway access, "
        "secrets in config.yaml, approvals switched off, commands running on the host, context window "
        "below 64K, and similar. Read-only. Returns findings with a fix for each; never returns secret values. "
        "Use it before and after changing Hermes settings, and when triaging gateway problems."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "min_severity": {
                "type": "string",
                "enum": ["error", "warn", "info"],
                "description": "Lowest severity to include (default: info, meaning everything).",
            }
        },
        "required": [],
    },
}


def handle_healthcheck(args: dict[str, Any] | None = None, **kwargs: Any) -> str:
    args = args or {}
    snap = checks.load_home(settings.hermes_home())
    findings = checks.run_checks(snap)
    floor = checks.SEVERITY_ORDER.get(str(args.get("min_severity", "info")), 2)
    shown = [f for f in findings if checks.SEVERITY_ORDER.get(f.severity, 9) <= floor]
    counts = checks.summarize(findings)
    return json.dumps({
        "ok": counts["error"] == 0,
        "counts": counts,
        "freeze": guard.freeze_reason(),
        "findings": [f.as_dict() for f in shown],
    })


def cmd_opscheck(raw_args: str = "") -> str:
    snap = checks.load_home(settings.hermes_home())
    text = checks.format_text(checks.run_checks(snap), snap.home)
    reason = guard.freeze_reason()
    return text + (f"\n\nChange freeze is ON: {reason}" if reason else "")


def cmd_opsfreeze(raw_args: str = "") -> str:
    parts = (raw_args or "").strip().split(maxsplit=1)
    verb = parts[0].lower() if parts else "status"
    if verb == "on":
        reason = parts[1] if len(parts) > 1 else "maintenance window"
        guard.set_freeze(reason)
        return f"Change freeze ON: {reason}. Only read-only tools and commands run until it's lifted."
    if verb == "off":
        return "Change freeze lifted." if guard.clear_freeze() else "No change freeze was on."
    reason = guard.freeze_reason()
    return f"Change freeze is ON: {reason}" if reason else "No change freeze is on."


def on_post_tool_call(**kwargs: Any) -> None:
    """post_tool_call hook: note where the terminal ended up, then write the audit line."""
    guard.on_post_tool_call(**kwargs)
    audit.on_post_tool_call(**kwargs)


def register(ctx) -> None:
    ctx.register_tool(
        name="ops_healthcheck",
        toolset="ops_guard",
        schema=HEALTHCHECK_SCHEMA,
        handler=handle_healthcheck,
    )
    ctx.register_hook("pre_tool_call", guard.on_pre_tool_call)
    ctx.register_hook("post_tool_call", on_post_tool_call)

    if hasattr(ctx, "register_command"):
        ctx.register_command("opscheck", cmd_opscheck, description="Check this Hermes deployment for risky settings")
        ctx.register_command("opsfreeze", cmd_opsfreeze, description="Change freeze: on <reason> | off | status")

    if hasattr(ctx, "register_skill") and SKILLS_DIR.is_dir():
        for skill_md in sorted(SKILLS_DIR.glob("*/SKILL.md")):
            try:
                ctx.register_skill(skill_md.parent.name, skill_md)
            except Exception as exc:  # a bad skill must not take the plugin down
                logger.warning("ops_guard: skipped skill %s: %s", skill_md.parent.name, exc)
