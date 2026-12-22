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

SECRET_KEY_RE = re.compile(r"(api[_-]?key|token|secret|password|passwd|passphrase|authorization)", re.IGNORECASE)
SECRET_VALUE_PATTERNS = [
    re.compile(r"\b(sk|rk|pk)-[A-Za-z0-9_\-]{8,}"),            # OpenAI/OpenRouter/Anthropic style keys
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{8,}"),                  # GitHub tokens
    re.compile(r"\bxox[abpors]-[A-Za-z0-9\-]{8,}"),               # Slack tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),              # GitHub fine-grained tokens
    re.compile(r"\b(?:hf|gsk|npm)_[A-Za-z0-9]{16,}"),            # Hugging Face, Groq, npm
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}"),                  # GitLab
    re.compile(r"\bAIza[A-Za-z0-9_\-]{30,}"),                    # Google API keys
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]*"),  # JSON Web Tokens
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
    re.compile(r"\b\d{6,}:[A-Za-z0-9_\-]{10,}"),                  # Telegram bot tokens
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{8,}"),               # Authorization headers
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),                  # AWS access key IDs
]
# One shell word: quoted parts (closed or not), escaped characters, bare characters.
_WORD = r"""(?:'[^']*'?|"(?:\\.|[^"\\])*"?|\\.|[^\s'"\;&|])+"""
# Keep the first group (the name or flag), drop the value that follows it.
SECRET_ARGUMENT_PATTERNS = [
    re.compile(rf"(?i)\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|PASS)=){_WORD}"),  # NAME_KEY=value
    # Authorization: Basic ..., in a header, JSON or YAML: everything up to the quote or the end of the line
    re.compile(r"""(?i)(\bauthorization\\?["']?\s*:\s*\\?["']?)[^\s"'\\][^\r\n"'\\]*"""),
    # X-API-Key: value, "api_key": "value", password: value
    re.compile(r"""(?i)(\b[\w-]{0,40}(?:api[_-]?key|token|secret|password|passwd|passphrase)\\?["']?[ \t]*:[ \t]*)"""
               r"""(?:\\?"(?:\\.|[^"\\])*\\?"?|'[^']*'?|[^\s"',}\]]+)"""),
    re.compile(rf"(?i)(--(?:api[_-]?key|token|secret|password|passwd)(?:=|\s+)){_WORD}"),  # --api-key value
    re.compile(rf"(\bcurl\b[^;&|\n]{{0,2000}}?\s(?:-[A-Za-z]*[uU]\s*|--(?:proxy-)?user(?:=|\s+))){_WORD}"),  # curl -u user:pass
    re.compile(rf"(\b(?:mysql|mysqldump|mysqladmin|mariadb|mariadb-dump)\b[^;&|\n]{{0,2000}}?\s-p){_WORD}"),  # mysql -psecret
    re.compile(rf"(\bsshpass\b[^;&|\n]{{0,2000}}?\s-p\s*){_WORD}"),                                # sshpass -p secret
    re.compile(r"""(\b[A-Za-z][A-Za-z0-9+.\-]{0,30}://[^/\s:@'"]*:)[^/\s'"]+(?=@)"""),          # user:pass@host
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
        line = json.dumps(record, ensure_ascii=False, sort_keys=False, default=str)
        with _LOCK, open(path, "a", encoding="utf-8", errors="backslashreplace") as fh:
            fh.write(line + "\n")
    except (OSError, ValueError, TypeError, RecursionError):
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


def read_tail(n: int = 20, path: Path | None = None) -> tuple[list[dict[str, Any]], int]:
    """The events in the last n lines, and how many of those lines can't be read."""
    path = path or settings.audit_log()
    if n <= 0 or not path.exists():
        return [], 0
    # split on "\n" only: a logged command may hold other characters that splitlines() breaks at
    lines = [line for line in path.read_text(encoding="utf-8", errors="replace").split("\n") if line.strip()][-n:]
    out, unreadable = [], 0
    for line in lines:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            event = None
        if isinstance(event, dict):
            out.append(event)
        else:
            unreadable += 1
    return out, unreadable


def tail(n: int = 20, path: Path | None = None) -> list[dict[str, Any]]:
    return read_tail(n, path)[0]
