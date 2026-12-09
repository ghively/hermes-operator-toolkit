"""Where ops_guard keeps its files, and the environment variables that tune it.

Hermes 0.19 gives plugins no settings API, so ops_guard follows the bundled
plugins (security-guidance, disk-cleanup) and reads environment variables,
falling back to files under the Hermes home directory.
"""

from __future__ import annotations

import os
from pathlib import Path

# Read-only commands that still run while a change freeze is on.
DEFAULT_FREEZE_ALLOW = (
    "ls", "cat", "head", "tail", "grep", "wc", "df", "du", "free", "uptime", "ps", "top -b",
    "date", "uname", "whoami", "id",
    "git status", "git log", "git diff", "git show",
    "hermes doctor", "hermes status", "hermes gateway status", "hermes gateway list",
    "hermes logs", "hermes config check", "hermes config show", "hermes sessions list",
    "hermes cron list", "hermes plugins list", "hermes auth list", "hermes dump",
    "systemctl status", "journalctl", "docker ps", "docker logs", "docker inspect",
)


# Tools that keep working during a freeze. Everything else is blocked, including tools added by other
# plugins, MCP servers and future Hermes versions. Names cover Hermes 0.19 and 0.23 (which renamed
# process, todo and cronjob to process_manage, todo_list and cronjob_manage). A few of these only count
# as read-only with particular arguments; guard.py checks those.
DEFAULT_FREEZE_TOOLS = (
    "read_file", "search_files", "web_search", "web_extract", "x_search", "session_search",
    "skills_list", "skill_view", "vision_analyze", "video_analyze", "clarify", "read_terminal",
    "browser_snapshot", "browser_vision", "browser_get_images", "browser_console",
    "kanban_show", "kanban_list", "kanban_attachments",
    "ha_list_entities", "ha_get_state", "ha_list_services",
    "feishu_doc_read", "feishu_drive_list_comments", "feishu_drive_list_comment_replies",
    "process", "process_manage", "todo", "todo_list",
    "ops_healthcheck",
)


def hermes_home() -> Path:
    """The active Hermes home: Hermes' own resolver when loaded inside Hermes."""
    try:
        from hermes_constants import get_hermes_home  # type: ignore[import-not-found]

        return Path(get_hermes_home())
    except Exception:
        env = os.environ.get("HERMES_HOME")
        return Path(env).expanduser() if env else Path.home() / ".hermes"


def state_dir() -> Path:
    return hermes_home() / "ops_guard"


def freeze_file() -> Path:
    env = os.environ.get("OPS_GUARD_FREEZE_FILE")
    return Path(env).expanduser() if env else state_dir() / "FREEZE"


def audit_log() -> Path:
    env = os.environ.get("OPS_GUARD_AUDIT_LOG")
    return Path(env).expanduser() if env else state_dir() / "audit.jsonl"


def audit_enabled() -> bool:
    return os.environ.get("OPS_GUARD_AUDIT", "1").lower() not in {"0", "false", "no", "off"}


def freeze_allow() -> tuple[str, ...]:
    env = os.environ.get("OPS_GUARD_FREEZE_ALLOW")
    if not env:
        return DEFAULT_FREEZE_ALLOW
    return tuple(p.strip() for p in env.split(",") if p.strip())


def freeze_tools() -> tuple[str, ...]:
    """Tools allowed during a freeze: the built-in list plus OPS_GUARD_FREEZE_TOOLS."""
    extra = os.environ.get("OPS_GUARD_FREEZE_TOOLS", "")
    return DEFAULT_FREEZE_TOOLS + tuple(p.strip() for p in extra.split(",") if p.strip())
