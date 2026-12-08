"""Append-only JSON Lines audit log of tool calls, with secrets redacted.

One line per event. Tool results are never stored, only their size, because a
result can hold anything a command printed (keys included).
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any

from . import settings

_LOCK = threading.Lock()
MAX_VALUE_CHARS = 400

SECRET_KEY_RE = re.compile(r"(api[_-]?key|token|secret|password|passwd|authorization)", re.IGNORECASE)
SECRET_VALUE_PATTERNS = [
    re.compile(r"\b(sk|rk|pk)-[A-Za-z0-9_\-]{8,}"),            # OpenAI/OpenRouter/Anthropic style keys
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{8,}"),                  # GitHub tokens
    re.compile(r"\bxox[abpors]-[A-Za-z0-9\-]{8,}"),               # Slack tokens
    re.compile(r"\b\d{6,}:[A-Za-z0-9_\-]{10,}"),                  # Telegram bot tokens
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{8,}"),               # Authorization headers
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),                  # AWS access key IDs
]
# One shell word: quoted parts (closed or not), escaped characters, bare characters.
_WORD = r"""(?:'[^']*'?|"(?:\\.|[^"\\])*"?|\\.|[^\s'"\;&|])+"""
# Keep the first group (the name or flag), drop the value that follows it.
SECRET_ARGUMENT_PATTERNS = [
    re.compile(rf"(?i)\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)=){_WORD}"),              # NAME_KEY=value
    re.compile(rf"(?i)(--(?:api[_-]?key|token|secret|password|passwd)(?:=|\s+)){_WORD}"),  # --api-key value
    re.compile(rf"(\bcurl\b[^;&|\n]*?\s(?:-u\s*|--user(?:=|\s+))){_WORD}"),                # curl -u user:pass
    re.compile(r"""(\b[A-Za-z][A-Za-z0-9+.\-]*://[^/\s:@'"]*:)[^/\s'"]+(?=@)"""),          # user:pass@host
]


def redact_text(text: str) -> str:
    for pat in SECRET_ARGUMENT_PATTERNS:
        text = pat.sub(lambda m: f"{m.group(1)}[redacted]", text)
    for pat in SECRET_VALUE_PATTERNS:
        text = pat.sub("[redacted]", text)
    return text


def redact(value: Any, key: str = "") -> Any:
    if key and SECRET_KEY_RE.search(key):
        return "[redacted]"
    if isinstance(value, dict):
        return {k: redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        out = redact_text(value)
        if len(out) > MAX_VALUE_CHARS:
            out = out[:MAX_VALUE_CHARS] + f"... [{len(out) - MAX_VALUE_CHARS} more chars]"
        return out
    return value


def write(event: dict[str, Any], path: Path | None = None) -> None:
    """Append one event. Never raises: an audit failure must not break the agent."""
    if not settings.audit_enabled():
        return
    path = path or settings.audit_log()
    record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **event}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, sort_keys=False)
        with _LOCK, open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def on_post_tool_call(tool_name: str = "", args: Any = None, result: Any = None, task_id: str = "",
                      duration_ms: int | None = None, **kwargs: Any) -> None:
    """post_tool_call hook: record what ran, how long it took, and whether it failed."""
    status = kwargs.get("status")
    if status is None and isinstance(result, str):
        status = "error" if result.lstrip().startswith('{"error"') else "ok"
    write({
        "event": "tool_call",
        "tool": tool_name,
        "status": status or "ok",
        "duration_ms": duration_ms,
        "task_id": task_id or kwargs.get("session_id", ""),
        "args": redact(args if isinstance(args, dict) else {}),
        "result_chars": len(result) if isinstance(result, str) else None,
    })


def tail(n: int = 20, path: Path | None = None) -> list[dict[str, Any]]:
    path = path or settings.audit_log()
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()[-n:]
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
