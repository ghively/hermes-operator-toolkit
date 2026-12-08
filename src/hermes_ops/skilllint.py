"""Lint SKILL.md files against the format Hermes Agent loads.

Hermes needs a YAML front matter block with `name` and `description`
(name up to 64 characters, description up to 1024). On top of that this
toolkit asks every runbook skill for the sections an operator relies on, and
checks that each `hermes <command>` it quotes is a real Hermes subcommand, so
a renamed command is caught here instead of at 3 a.m.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
REQUIRED_SECTIONS = ("## When to Use", "## Procedure", "## Verification")

# Top-level `hermes` subcommands in Hermes Agent 0.19.
HERMES_COMMANDS = {
    "acp", "auth", "backup", "bundles", "chat", "claw", "config", "console", "cron", "curator",
    "dashboard", "debug", "doctor", "dump", "fallback", "gateway", "hooks", "import", "insights",
    "kanban", "login", "logout", "logs", "mcp", "memory", "model", "pairing", "plugins", "portal",
    "postinstall", "profile", "prompt-size", "security", "sessions", "setup", "skills", "slack",
    "status", "tools", "uninstall", "update", "version", "webhook", "whatsapp",
}
_CMD_RE = re.compile(r"`hermes ([a-z][a-z-]*)")


@dataclass
class LintIssue:
    skill: str
    message: str


def split_front_matter(text: str) -> tuple[dict | None, str, str | None]:
    if not text.startswith("---"):
        return None, text, "missing front matter (file must start with ---)"
    parts = text.split("\n---", 2)
    if len(parts) < 2:
        return None, text, "front matter is not closed with ---"
    head = parts[0][3:]
    body = text[len(parts[0]) + 4:]
    try:
        data = yaml.safe_load(head)
    except yaml.YAMLError as exc:
        return None, body, f"front matter is not valid YAML ({exc.__class__.__name__})"
    if not isinstance(data, dict):
        return None, body, "front matter must be a mapping"
    return data, body, None


def lint_skill(skill_md: Path) -> list[LintIssue]:
    label = skill_md.parent.name
    issues: list[LintIssue] = []
    text = skill_md.read_text(encoding="utf-8")
    meta, body, err = split_front_matter(text)
    if err:
        return [LintIssue(label, err)]
    assert meta is not None

    name = meta.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name):
        issues.append(LintIssue(label, "name must be lowercase letters, digits and dashes, 1-64 chars"))
    elif name != label:
        issues.append(LintIssue(label, f"name {name!r} doesn't match its folder {label!r}"))

    desc = meta.get("description")
    if not isinstance(desc, str) or not desc.strip():
        issues.append(LintIssue(label, "description is required"))
    elif len(desc) > 1024:
        issues.append(LintIssue(label, f"description is {len(desc)} chars (max 1024)"))

    for section in REQUIRED_SECTIONS:
        if section not in body:
            issues.append(LintIssue(label, f"missing section '{section}'"))

    for cmd in sorted(set(_CMD_RE.findall(body))):
        if cmd not in HERMES_COMMANDS:
            issues.append(LintIssue(label, f"`hermes {cmd}` is not a Hermes command"))
    return issues


def lint_dir(root: Path) -> tuple[int, list[LintIssue]]:
    files = sorted(root.glob("*/SKILL.md"))
    issues: list[LintIssue] = []
    for f in files:
        issues.extend(lint_skill(f))
    return len(files), issues
