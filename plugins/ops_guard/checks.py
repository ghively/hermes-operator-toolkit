"""Read-only health checks for a Hermes home directory (config.yaml + .env).

These catch the deployment mistakes that `hermes doctor` does not treat as
errors because they are legal settings, just risky ones for a shared gateway.
Every finding names the setting and the fix. Findings never include secret
values: only key names.

Each rule is grounded in Hermes Agent 0.19 behaviour (see README, "Where the
rules come from").
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

MIN_CONTEXT = 64_000  # Hermes refuses models with less (agent/model_metadata.py)

# Platforms whose bot token lives in .env, and the allowlist variable for each.
PLATFORM_TOKENS = {
    "TELEGRAM_BOT_TOKEN": "TELEGRAM",
    "DISCORD_BOT_TOKEN": "DISCORD",
    "SLACK_BOT_TOKEN": "SLACK",
    "MATTERMOST_TOKEN": "MATTERMOST",
    "MATRIX_ACCESS_TOKEN": "MATRIX",
    "WEIXIN_TOKEN": "WEIXIN",
}

SECRET_KEY_RE = re.compile(r"(api[_-]?key|token|secret|password|passwd)$", re.IGNORECASE)
TRUE_WORDS = {"1", "true", "yes", "on"}

SEVERITY_ORDER = {"error": 0, "warn": 1, "info": 2}


@dataclass
class Finding:
    id: str
    severity: str  # error | warn | info
    title: str
    detail: str
    fix: str

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class HomeSnapshot:
    home: Path
    config: dict[str, Any] | None
    config_error: str | None
    env: dict[str, str] = field(default_factory=dict)
    env_path: Path | None = None
    env_mode: int | None = None  # permission bits, None when unknown


def parse_env(text: str) -> dict[str, str]:
    """Parse a .env file: KEY=VALUE lines, # comments, optional quotes and `export`."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def load_home(home: str | os.PathLike[str], env_file: str | os.PathLike[str] | None = None) -> HomeSnapshot:
    """Read config.yaml and .env from a Hermes home. Never raises for bad content."""
    home = Path(home).expanduser()
    config: dict[str, Any] | None = None
    config_error: str | None = None
    cfg_path = home / "config.yaml"
    if not cfg_path.exists():
        config_error = f"{cfg_path} not found"
    else:
        try:
            loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
            if loaded is None:
                config = {}
            elif isinstance(loaded, dict):
                config = loaded
            else:
                config_error = "config.yaml is not a mapping at the top level"
        except yaml.YAMLError as exc:
            config_error = f"config.yaml does not parse: {exc.__class__.__name__}"

    env_path = Path(env_file).expanduser() if env_file else home / ".env"
    env: dict[str, str] = {}
    env_mode: int | None = None
    if env_path.exists():
        env = parse_env(env_path.read_text(encoding="utf-8"))
        if os.name == "posix":
            env_mode = stat.S_IMODE(env_path.stat().st_mode)
    else:
        env_path = None
    return HomeSnapshot(home, config, config_error, env, env_path, env_mode)


def _get(cfg: dict[str, Any], dotted: str, default: Any = None) -> Any:
    node: Any = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def _walk(node: Any, path: str = ""):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _walk(v, f"{path}.{k}" if path else str(k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk(v, f"{path}[{i}]")
    else:
        yield path, node


def _is_reference(value: str) -> bool:
    """A pointer to a secret kept elsewhere, not the secret itself: ${VAR} or a 1Password op:// URI."""
    return "${" in value or value.strip().startswith("op://")


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in TRUE_WORDS


def run_checks(snap: HomeSnapshot) -> list[Finding]:
    findings: list[Finding] = []
    add = findings.append

    if snap.config is None:
        add(Finding("OG001", "error", "config.yaml can't be read", snap.config_error or "unknown error",
                    "Run `hermes config check`, or restore config.yaml from your last `hermes backup`."))
        cfg: dict[str, Any] = {}
    else:
        cfg = snap.config

    # OG002: context window below Hermes' hard minimum.
    ctx_len = _get(cfg, "model.context_length")
    if isinstance(ctx_len, int) and ctx_len < MIN_CONTEXT:
        add(Finding("OG002", "error", "Model context window is below 64K",
                    f"model.context_length is {ctx_len}; Hermes rejects models under {MIN_CONTEXT} tokens at startup.",
                    "Pick a model with at least 64K context, or raise the server's context (llama.cpp --ctx-size 65536)."))

    # OG003: literal secrets in config.yaml (they belong in .env, referenced as ${VAR}).
    leaked = []
    for path, value in _walk(cfg):
        if not isinstance(value, str) or not value.strip() or _is_reference(value):
            continue
        last = path.rsplit(".", 1)[-1]
        if SECRET_KEY_RE.search(last) or (last.lower() == "authorization" and value.lower().startswith("bearer ")):
            leaked.append(path)
    if leaked:
        add(Finding("OG003", "error", "Secrets written directly in config.yaml",
                    "These settings hold a literal secret: " + ", ".join(leaked) + ". config.yaml is often shared or backed up in plain text.",
                    "Move each value to ~/.hermes/.env and reference it as \"${VAR_NAME}\" in config.yaml."))

    # OG004: allow-all switches let anyone who finds the bot use it.
    allow_all = sorted(k for k, v in snap.env.items() if k.endswith("_ALLOW_ALL_USERS") and _truthy(v))
    if allow_all:
        add(Finding("OG004", "error", "Gateway lets every user in",
                    "Set to true in .env: " + ", ".join(allow_all) + ". Anyone who can message the bot can run tools on this machine.",
                    "Remove these and list people in <PLATFORM>_ALLOWED_USERS or GATEWAY_ALLOWED_USERS."))

    # OG005: a platform is connected but nobody is explicitly allowed.
    global_allow = bool(snap.env.get("GATEWAY_ALLOWED_USERS", "").strip()) or _truthy(snap.env.get("GATEWAY_ALLOW_ALL_USERS"))
    platforms = [p for var, p in PLATFORM_TOKENS.items() if snap.env.get(var, "").strip()]
    no_list = [
        p for p in platforms
        if not global_allow
        and not snap.env.get(f"{p}_ALLOWED_USERS", "").strip()
        and not _truthy(snap.env.get(f"{p}_ALLOW_ALL_USERS"))
    ]
    if no_list:
        add(Finding("OG005", "warn", "Connected platform has no allowlist",
                    "No allowlist for: " + ", ".join(no_list) + ". Hermes denies unknown users by default, so only people you approve "
                    "through pairing codes can talk to the bot, and that list lives outside your config.",
                    "Set <PLATFORM>_ALLOWED_USERS (or GATEWAY_ALLOWED_USERS) in .env so access is written down and reviewable."))

    # OG006: approvals switched off. Unquoted `off` in YAML parses as False.
    mode = _get(cfg, "approvals.mode")
    if mode is False or (isinstance(mode, str) and mode.strip().lower() == "off"):
        add(Finding("OG006", "error" if platforms else "warn", "Dangerous-command approvals are off",
                    "approvals.mode is off, so risky commands (rm -r, DROP TABLE, writes to /etc) run without asking."
                    + (" This home also runs a messaging gateway." if platforms else ""),
                    "Set approvals.mode to \"manual\" or \"smart\" (quote it in YAML)."))

    # OG007: a gateway running commands straight on the host.
    backend = _get(cfg, "terminal.backend", "local")
    if platforms and backend == "local":
        add(Finding("OG007", "warn", "Gateway runs commands directly on the host",
                    "terminal.backend is local while a messaging platform is connected, so chat users' commands run on this machine.",
                    "Use terminal.backend: docker (with container_persistent: true) for a shared gateway."))

    # OG008: private-network fetches allowed.
    private = [p for p in ("security.allow_private_urls", "browser.allow_private_urls") if _get(cfg, p) is True]
    if private:
        add(Finding("OG008", "warn", "Agent may reach private network addresses",
                    "Enabled: " + ", ".join(private) + ". This turns off Hermes' SSRF protection for localhost, LAN and cloud metadata addresses.",
                    "Leave these false unless the agent must reach an internal service, and document why."))

    # OG009: a plugin both enabled and disabled (disabled wins).
    enabled = set(_get(cfg, "plugins.enabled", []) or [])
    disabled = set(_get(cfg, "plugins.disabled", []) or [])
    both = sorted(enabled & disabled)
    if both:
        add(Finding("OG009", "warn", "Plugin listed as both enabled and disabled",
                    "In both lists: " + ", ".join(both) + ". The disabled list wins, so these never load.",
                    "Remove each name from one of plugins.enabled / plugins.disabled."))

    # OG010: .env readable by other users. A *.example file holds placeholders, and git checks it out 0644.
    if snap.env_mode is not None and snap.env_mode & 0o077 and not snap.env_path.name.endswith(".example"):
        add(Finding("OG010", "warn", ".env is readable by other users",
                    f"{snap.env_path} has permissions {oct(snap.env_mode)}; it holds every API key and bot token.",
                    f"chmod 600 {snap.env_path}"))

    # OG011: config references ${VARS} that .env (or the environment) never sets.
    refs = sorted({m for _, v in _walk(cfg) if isinstance(v, str) for m in re.findall(r"\$\{([A-Z0-9_]+)\}", v)})
    missing = [r for r in refs if r not in snap.env and r not in os.environ]
    if missing:
        add(Finding("OG011", "error", "config.yaml uses variables that aren't set",
                    "Referenced but not defined in .env: " + ", ".join(missing) + ".",
                    "Add each one to .env (values stay out of config.yaml)."))

    # OG012: memory disabled (legal, but usually a mistake on a long-lived gateway).
    if _get(cfg, "memory.memory_enabled") is False:
        add(Finding("OG012", "info", "Persistent memory is off",
                    "memory.memory_enabled is false, so the agent forgets environment facts between sessions.",
                    "hermes config set memory.memory_enabled true, unless this is deliberate."))

    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), f.id))
    return findings


def summarize(findings: list[Finding]) -> dict[str, int]:
    counts = {"error": 0, "warn": 0, "info": 0}
    for f in findings:
        counts[f.severity] = counts.get(f.severity, 0) + 1
    return counts


def format_text(findings: list[Finding], home: Path | str) -> str:
    counts = summarize(findings)
    head = f"Hermes home: {home}\n{counts['error']} error(s), {counts['warn']} warning(s), {counts['info']} note(s)"
    if not findings:
        return head + "\nNo problems found."
    lines = [head, ""]
    for f in findings:
        lines.append(f"[{f.severity.upper():5}] {f.id} {f.title}")
        lines.append(f"        {f.detail}")
        lines.append(f"        Fix: {f.fix}")
    return "\n".join(lines)
