"""pre_tool_call policy: change freeze + protected Hermes files.

Two rules, both small enough to read in one sitting:

1. Change freeze. While a freeze file exists (`hermes-ops freeze on`, or
   `/opsfreeze on <reason>` in chat), tools that change things are blocked and
   the terminal only runs read-only commands from an allowlist. The agent gets
   the freeze reason back as the tool error, so it can tell the user why.
2. Protected files. Changing Hermes' own config.yaml, .env, SOUL.md or
   auth.json always goes to the human approval prompt, freeze or not. That
   covers write_file, patch (both `replace` mode and V4A `patch` mode, whose
   file paths live inside the patch text), terminal commands that touch one of
   those files with anything but a read-only command (cp, mv, sed, `>>` ...),
   and execute_code scripts that name one of them. An agent that can edit its
   own approval settings can switch them off.

Hermes treats {"action": "block", "message": ...} as a veto and
{"action": "approve", ...} as "ask the human first". Returning None lets the
call through. If this hook raises, Hermes 0.23 blocks the call (fails closed);
Hermes 0.19 logged a warning and let it through.

Limit, stated plainly: a program that edits a protected file without naming it
on the command line (say `python3 tool.py`, which opens .env internally) can't
be seen from the tool arguments. The freeze still blocks such commands; outside
a freeze, keep Hermes' own terminal approvals on (they don't run for a Docker
backend with no host mounts). The same goes for a file name built at run time
from a variable or a glob.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from typing import Any

from . import audit, settings

# Tools that change state. Read-only tools (read_file, search_files, web_search,
# session_search, skills_list, ...) are never blocked.
CHANGING_TOOLS = {"write_file", "patch", "execute_code", "skill_manage", "cronjob", "delegate_task"}
FILE_TOOLS = {"write_file", "patch"}
PROTECTED_NAMES = ("config.yaml", ".env", "SOUL.md", "auth.json")

# Shell syntax that could smuggle a second command past a prefix check.
_UNSAFE_SHELL = re.compile(r"(;|&|\|\||`|\$\(|>|<|\n)")

# Leading `NAME=value` assignments that only change formatting, never which
# program runs or what it can reach (so no PATH, LD_*, PYTHON*, HOME ...).
# Words end only at a space or tab, as in the shell, and a backslash is refused:
# in `LANG=x\ ls rm f` the program that runs is `rm`, not `ls`.
_SAFE_ENV_PREFIX = re.compile(
    r"^(?:(?:TZ|LANG|LANGUAGE|LC_[A-Z]+|COLUMNS|LINES|TERM|NO_COLOR|FORCE_COLOR)=[^ \t'\"\\]*[ \t]+)+"
)

# Allowlisted commands that still change something with particular arguments.
# Long options may be abbreviated, so these match the shortest unambiguous start.
_WRITING_FLAGS = {
    # set the clock: -s, -us, --set, or a bare MMDDhhmm[[CC]YY][.ss]
    ("date",): re.compile(r"-[uR]*s.*|--s(e(t)?)?(=.*)?|\d{8}(\d\d){0,2}(\.\d\d)?"),
    **{("git", verb): re.compile(r"--ou(t(p(u(t)?)?)?)?(=.*)?") for verb in ("diff", "log", "show")},
    ("journalctl",): re.compile(r"--(va|rot|fl|syn|rel|sma|up|se|cursor-).*"),
    ("hermes", "doctor"): re.compile(r"--(fi|ac).*"),
    ("file",): re.compile(r"-\w*C.*|--com.*"),  # compiles a magic database
}
# Variable or brace expansion can produce a flag the check above never sees.
_EXPANSION = re.compile(r"\$[\w{'\"@*#?!-]|\{[^{}]*(,|\.\.)[^{}]*\}")

# V4A patch headers that name a file (`*** Move File: a -> b` names two).
_V4A_PATH = re.compile(r"^\*\*\*\s*(?:Update|Add|Delete|Move)\s+File:\s*(.+?)\s*$", re.MULTILINE)
_V4A_MOVE_TO = re.compile(r"^\*\*\*\s*Move to:\s*(.+?)\s*$", re.MULTILINE)

# Commands that only read, on top of the freeze allowlist, used to decide
# whether a terminal command that names a protected file could change it.
_READ_ONLY_EXTRA = ("cd", "cmp", "diff", "sha256sum", "sha1sum", "md5sum", "stat", "file", "test", "[",
                    "echo", "true")  # without a redirect (caught separately) these write nothing
# Redirections that write nowhere interesting.
_NULL_REDIRECT = re.compile(r"(?:(?:\d*|&)>>?[ \t]*/dev/null|\d*>&\d+)(?![^\s;&|()])")
# Splits a command line into simple commands.
_SPLIT_COMMANDS = re.compile(r"&&|\|\||;|\|&|\||&|\n")


def freeze_reason() -> str | None:
    """The freeze reason if a freeze is on, else None."""
    path = settings.freeze_file()
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    return text.splitlines()[0] if text else "no reason given"


def set_freeze(reason: str) -> Path:
    path = settings.freeze_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(reason.strip() + "\n", encoding="utf-8")
    audit.write({"event": "freeze_on", "reason": reason.strip()})
    return path


def clear_freeze() -> bool:
    path = settings.freeze_file()
    if path.exists():
        path.unlink()
        audit.write({"event": "freeze_off"})
        return True
    return False


def _simple_command(stage: str) -> str:
    """One command with its spacing normalised and any harmless env prefix removed."""
    stage = re.sub(r"[ \t]+", " ", stage).strip(" \t\r")
    return _SAFE_ENV_PREFIX.sub("", stage, count=1)


def _has_writing_flag(stage: str) -> bool:
    for words, flags in _WRITING_FLAGS.items():
        if tuple(stage.split(" ")[:len(words)]) != words:
            continue
        if _EXPANSION.search(stage):
            return True
        try:
            args = shlex.split(stage)[len(words):]  # as the shell sees them, quotes removed
        except ValueError:
            return True
        return any(flags.fullmatch(a) for a in args)
    return False


def _starts_with_allowed(stage: str, allow: tuple[str, ...]) -> bool:
    if any(stage == p or stage.startswith(p + " ") for p in allow):
        return not _has_writing_flag(stage)
    return False


def command_is_read_only(command: str, allow: tuple[str, ...] | None = None) -> bool:
    """True if every piped stage starts with an allowlisted read-only command.

    A stage may start with harmless locale/format assignments such as
    `TZ=America/Chicago date`; anything that could change which program runs
    (PATH=, LD_PRELOAD=, ...) is not accepted.
    """
    allow = allow if allow is not None else settings.freeze_allow()
    command = command.strip()
    if not command or _UNSAFE_SHELL.search(command):
        return False
    for stage in command.split("|"):
        if not _starts_with_allowed(_simple_command(stage), allow):
            return False
    return True


# --- protected files -------------------------------------------------------------------------------

def _resolve(path_arg: str) -> Path | None:
    try:
        return Path(os.path.expanduser(os.path.expandvars(path_arg))).resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _protected_target(path_arg: str) -> str | None:
    if not path_arg:
        return None
    target = _resolve(path_arg)
    if target is None:
        return None
    home = settings.hermes_home().resolve()
    for name in PROTECTED_NAMES:
        if target == home / name:
            return name
    return None


def _patch_paths(args: dict[str, Any]) -> list[str]:
    """Every file path a patch call touches: `path` in replace mode, V4A headers in patch mode."""
    paths = [str(args.get("path") or "")]
    body = str(args.get("patch") or "")
    if body:
        for m in _V4A_PATH.finditer(body):
            paths.extend(part.strip() for part in m.group(1).split("->"))
        paths.extend(m.group(1) for m in _V4A_MOVE_TO.finditer(body))
    return [p for p in paths if p]


def _home_spellings() -> list[str]:
    """Ways a command line can spell the Hermes home directory, longest first."""
    home = settings.hermes_home()
    spellings = {str(home).rstrip("/"), str(home.resolve()).rstrip("/"), "$HERMES_HOME", "${HERMES_HOME}"}
    try:
        rel = home.resolve().relative_to(Path.home().resolve()).as_posix()
        spellings.update({"~/" + rel, "$HOME/" + rel, "${HOME}/" + rel})
    except ValueError:
        pass
    return sorted(spellings, key=len, reverse=True)


def _named_protected_files(text: str, in_home: bool) -> list[str]:
    """Protected names a command or script refers to.

    A name counts when the Hermes home is spelled in front of it
    (`/home/hermes/.hermes/.env`, `$HERMES_HOME/.env`, `~/.hermes/.env`), or
    as a bare word (`.env`, but not `.env.example`) when the command runs inside
    the Hermes home.
    """
    found = []
    for name in PROTECTED_NAMES:
        esc = re.escape(name)
        if any(re.search(re.escape(s) + r"/+" + esc + r"(?![\w.-])", text) for s in _home_spellings()):
            found.append(name)
        elif in_home and re.search(r"(?<![\w./-])" + esc + r"(?![\w.-])", text):
            found.append(name)
    return found


def _runs_in_home(command: str, workdir: str) -> bool:
    """The command runs inside the Hermes home: its workdir is the home, or it `cd`s or `pushd`s there."""
    if workdir and _resolve(workdir) == settings.hermes_home().resolve():
        return True
    for s in _home_spellings():
        if re.search(r"(^|[;&|\s])(?:cd|pushd)\s+(?:-[-LP]\s+)?['\"]?" + re.escape(s) + r"/?['\"]?(\s|$|[;&|])", command):
            return True
    return False


def _collapse_dots(text: str) -> str:
    """Drop `./` and `dir/../` from paths: `$HERMES_HOME/./.env` names the same file."""
    text = re.sub(r"(?<![\w.])\./+", "", text)
    while True:
        text, n = re.subn(r"(?<=/)(?!\.\./)[^/\s;&|<>]+/+\.\./+", "", text, count=1)
        if not n:
            return text


def shell_changes_protected(command: str, workdir: str = "") -> str | None:
    """The protected file a terminal command could change, or None.

    A command that names a protected file passes only if every simple command
    in it is read-only (cat, grep, wc, cmp, ...) and nothing is redirected into
    a file. Command substitution counts as not read-only.
    """
    plain = _collapse_dots(re.sub(r"['\"\\]", "", command))  # "$HERMES_HOME"/.env names the same file
    names = _named_protected_files(plain, _runs_in_home(plain, workdir))
    if not names:
        return None
    cleaned = _NULL_REDIRECT.sub(" ", command)
    if re.search(r"[<>]|`|\$\(", cleaned):
        return names[0]
    allow = settings.freeze_allow() + _READ_ONLY_EXTRA
    for stage in _SPLIT_COMMANDS.split(cleaned):
        stage = _simple_command(stage)
        if stage and not _starts_with_allowed(stage, allow):
            return names[0]
    return None


def script_names_protected(code: str) -> str | None:
    """The protected file an execute_code script names, or None.

    A bare name counts only when the script also refers to the Hermes home
    (HERMES_HOME, get_hermes_home, ~/.hermes); reads are asked about too,
    because a script's intent can't be read from its text.
    """
    in_home = bool(re.search(r"HERMES_HOME|get_hermes_home|\.hermes\b", code))
    names = _named_protected_files(code, in_home)
    return names[0] if names else None


def _protected_decision(name: str, via: str) -> dict[str, str]:
    reason = freeze_reason()
    if reason:
        return {"action": "block",
                "message": f"Change freeze in effect ({reason}). {name} can't be edited until it's lifted."}
    if via == "file":
        return {"action": "approve",
                "message": f"ops_guard: editing Hermes' own {name} needs a human's OK.",
                "rule_key": f"ops_guard:protected:{name}"}
    return {"action": "approve",
            "message": f"ops_guard: this {via} call may change Hermes' own {name} and needs a human's OK.",
            "rule_key": f"ops_guard:protected:{via}:{name}"}


def decide(tool_name: str, args: dict[str, Any]) -> dict[str, str] | None:
    """The guard's decision for one tool call (pure apart from reading the freeze file)."""
    name, via = None, ""
    if tool_name == "patch":
        name = next((n for p in _patch_paths(args) if (n := _protected_target(p))), None)
        via = "file"
    elif tool_name == "write_file":
        name, via = _protected_target(str(args.get("path", ""))), "file"
    elif tool_name == "terminal":
        name = shell_changes_protected(str(args.get("command", "")), str(args.get("workdir") or ""))
        via = "terminal"
    elif tool_name == "execute_code":
        name, via = script_names_protected(str(args.get("code", ""))), "execute_code"
    if name:
        return _protected_decision(name, via)

    reason = freeze_reason()
    if not reason:
        return None
    if tool_name == "terminal":
        command = str(args.get("command", ""))
        if command_is_read_only(command):
            return None
        return {"action": "block",
                "message": (f"Change freeze in effect ({reason}). Only read-only commands run right now "
                            "(status, logs, ls, git status, hermes doctor ...). Tell the user what you would "
                            "run and wait until the freeze is lifted.")}
    if tool_name in CHANGING_TOOLS:
        return {"action": "block",
                "message": f"Change freeze in effect ({reason}). {tool_name} is paused until it's lifted."}
    return None


def on_pre_tool_call(tool_name: str = "", args: Any = None, task_id: str = "", **kwargs: Any):
    """pre_tool_call hook registered by the plugin."""
    args = args if isinstance(args, dict) else {}
    decision = decide(tool_name, args)
    if decision is not None:
        audit.write({
            "event": "guard",
            "tool": tool_name,
            "action": decision["action"],
            "message": decision["message"],
            "task_id": task_id or kwargs.get("session_id", ""),
            "args": audit.redact(args),
        })
    return decision
