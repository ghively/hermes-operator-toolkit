"""pre_tool_call policy: change freeze + protected Hermes files.

Two rules:

1. Change freeze. While a freeze file exists (`hermes-ops freeze on`, or `/opsfreeze on <reason>` in
   chat), every tool is blocked except a short list of read-only ones (settings.DEFAULT_FREEZE_TOOLS),
   and the terminal only runs read-only commands from an allowlist. Tools from other plugins, MCP
   servers and future Hermes versions are blocked until someone adds them to OPS_GUARD_FREEZE_TOOLS.
   The agent gets the freeze reason back as the tool error, so it can tell the user why.
2. Protected files. Changing Hermes' own config.yaml, .env, SOUL.md or auth.json always goes to the
   human approval prompt, freeze or not. That covers write_file and patch (both modes), terminal
   commands that could change one of those files (shellscan.py reads the command line: relative paths,
   cd, -C flags, variables and simple substitutions are followed, and the directory carries over from
   one call to the next), `hermes` CLI commands that write Hermes' settings (`hermes config set`,
   `hermes auth add`, ...), text typed into a background process, and execute_code scripts that name a
   protected file or run such a CLI command. The plugin's own files, its audit log and the freeze file
   are protected the same way. An agent that can edit its own approval settings can switch them off.
   A terminal command that has to do with Hermes but can't be read with confidence asks as well.

Hermes treats {"action": "block", "message": ...} as a veto and {"action": "approve", ...} as "ask the
human first". When nobody can be asked (one-shot `hermes -z` / `chat -q`, cron, an unattended platform),
the guard turns its own "approve" into a "block": needing a person and having none is a denial.
Returning None lets the call through. If this hook raises, Hermes 0.23 blocks the call
(fails closed); Hermes 0.19 logged a warning and let it through.

This is best-effort pattern matching over tool arguments, not a sandbox. docs/LIMITS.md lists what still
gets through.
"""

from __future__ import annotations

import ast
import functools
import importlib
import json
import os
import posixpath
import re
import shlex
import threading
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import audit, settings, shellscan

PROTECTED_NAMES = ("config.yaml", ".env", "SOUL.md", "auth.json")
HOME_DIR = "home-dir"  # label for a change aimed at the Hermes home directory itself
GUARD_NAMES = tuple(p.name for p in Path(__file__).parent.iterdir() if p.is_file()) + ("audit.jsonl", "FREEZE")
GUARD_FILES = "guard-files"  # label for this plugin's code, its audit log and the freeze file
UNCLEAR = "unclear"  # label for a command about Hermes that can't be read

# Tools in DEFAULT_FREEZE_TOOLS that are read-only only with some arguments.
_TOOL_ARG_RULES = {
    "process": lambda a: str(a.get("action", "")) in {"list", "poll", "log", "wait"},
    "process_manage": lambda a: str(a.get("action", "")) in {"list", "poll", "log", "wait"},
    "todo": lambda a: a.get("todos") is None,          # without todos it reads the list
    "todo_list": lambda a: a.get("todos") is None,
    "browser_console": lambda a: not a.get("expression"),  # an expression runs JavaScript in the page
}

# Shell syntax that could smuggle a second command past a prefix check.
_UNSAFE_SHELL = re.compile(r"(;|&|\|\||`|\$\(|>|<|\n)")

# Leading `NAME=value` assignments that only change formatting, never which program runs or what it
# can reach (so no PATH, LD_*, PYTHON*, HOME ...). Words end only at a space or tab, as in the shell,
# and a backslash is refused: in `LANG=x\ ls rm f` the program that runs is `rm`, not `ls`.
_SAFE_ENV_NAMES = r"TZ|LANG|LANGUAGE|LC_[A-Z]+|COLUMNS|LINES|TERM|NO_COLOR|FORCE_COLOR"
_SAFE_ENV_PREFIX = re.compile(rf"^(?:(?:{_SAFE_ENV_NAMES})=[^ \t'\"\\]*[ \t]+)+")

# Allowlisted commands that change something with particular flags: (long option names, short-option
# regex). Long options may be abbreviated (getopt and argparse accept any unambiguous start), so any
# start of a listed name counts: --f is --fix. A name ending in * also matches anything that starts
# with it (`--vac-size` is refused by journalctl, but there's no reason to let it through).
_WRITING_FLAGS: dict[tuple[str, ...], tuple[tuple[str, ...], str | None]] = {
    # set the clock: -s, -us, --set, or a bare MMDDhhmm[[CC]YY][.ss]
    ("date",): (("set",), r"-[uR]*s.*|\d{8}(\d\d){0,2}(\.\d\d)?"),
    # --output writes a file; --ext-diff runs whatever external diff program the repo config names
    **{("git", verb): (("output", "ext-diff"), None) for verb in ("diff", "log", "show")},
    ("journalctl",): (("vacuum-size", "vacuum-files", "vacuum-time", "rotate", "flush", "sync",
                       "relinquish-var", "smart-relinquish-var", "update-catalog", "setup-keys",
                       "cursor-file", "va*", "cursor-*"), None),
    ("hermes", "doctor"): (("fix", "ack"), None),
    ("file",): (("compile",), r"-\w*C.*"),  # compiles a magic database
}
# Options that start like a writing one but are real options of their own (exact matches win).
_EXACT_READS = {("journalctl",): {"cursor"}}
# Allowlisted commands that never exit with these flags, so the agent would hang on them.
_FOLLOW_FLAGS: dict[tuple[str, ...], tuple[tuple[str, ...], str | None]] = {
    ("tail",): (("follow",), r"-[A-Za-z\d]*[fF].*"),
    ("journalctl",): (("follow",), r"-[A-Za-z]*f.*"),
    ("docker", "logs"): (("follow",), r"-[A-Za-z]*f.*"),
    ("hermes", "logs"): (("follow",), r"-[A-Za-z]*f.*"),
}
# Variable or brace expansion can produce a flag the checks above never see.
_EXPANSION = re.compile(r"\$[\w{'\"@*#?!-]|\{[^{}]*(,|\.\.)[^{}]*\}")

# V4A patch headers that name a file (`*** Move File: a -> b` names two).
_V4A_PATH = re.compile(r"^\*\*\*\s*(?:Update|Add|Delete|Move)\s+File:\s*(.+?)\s*$", re.MULTILINE)
_V4A_MOVE_TO = re.compile(r"^\*\*\*\s*Move to:\s*(.+?)\s*$", re.MULTILINE)

# Commands that only read, on top of the freeze allowlist, used to decide whether a terminal command
# that names a protected file could change it.
_READ_ONLY_EXTRA = ("cd", "pushd", "popd", "cmp", "diff", "sha256sum", "sha1sum", "md5sum", "stat", "file",
                    "test", "[", "[[", "echo", "true", "false", ":", "for", "select", "case", "export", "unset",
                    "realpath", "readlink", "basename", "dirname", "pwd")
# Commands that act on a whole tree, so naming a parent of the Hermes home reaches its files too.
_TREE_COMMANDS = {"rm", "find", "chmod", "chown", "chgrp", "rsync", "tar", "bsdtar", "shred", "mv", "setfacl",
                  "unzip", "cp", "ln", "srm", "wipe"}

# `hermes` subcommands that write none of the protected files. Every other subcommand (config set,
# config edit, auth add, login, approvals, model, setup, tools, plugins, update, ...) or one we can't
# read asks for approval.
_HERMES_SAFE = {tuple(p.split()[1:]) for p in settings.DEFAULT_FREEZE_ALLOW if p.startswith("hermes ")} | {
    ("config", "path"), ("config", "env-path"), ("config", "get"), ("gateway", "start"), ("gateway", "stop"),
    ("gateway", "restart"), ("version",), ("--version",), ("-V",), ("help",), ("--help",), ("-h",),
    ("skills", "list"), ("skills", "search"), ("tools", "list"), ("mcp", "list"), ("cron", "status"),
    ("profile", "list"), ("insights",), ("usage",),
}


# The same commands, for places where the word `hermes` may only be a service, container or file name
# (`docker compose exec hermes hermes config set`, `systemctl restart hermes`): there a call asks only if a
# subcommand that writes settings follows. None: the subcommand is enough on its own.
_HERMES_SETTERS: dict[str, set[str] | None] = {
    "config": {"set", "edit", "unset", "migrate", "import", "reset"},
    "auth": {"add", "remove", "reset", "login", "logout"},
    "plugins": {"enable", "disable", "install", "remove", "uninstall", "update"},
    "tools": {"enable", "disable"}, "mcp": {"add", "remove", "login"}, "pairing": {"approve", "revoke"},
    "profile": {"create", "use", "delete", "import", "rename"},
    **dict.fromkeys(("approvals", "soul", "login", "logout", "model", "setup", "secrets", "update", "uninstall", "import")),
}
_HERMES_PROGRAM = re.compile(r"(?:.*/)?(?:hermes|hermes-agent|(?:hermes_cli(?:[/.].*)?))")
# Commands that never run the text they are given, so `git commit -m "document hermes config set"` passes.
_INERT = {"echo", "printf", "git", "gh", "glab", "grep", "egrep", "fgrep", "rg", "ag", "ack", "sed", "tee", "cat",
          "touch", "mkdir", "cp", "mv", "rm", "ln", "jq", "yq", "curl", "wget", "http", "export", "declare", "local",
          "readonly", "typeset", "set", "read", "for", "case", "select", "return", "exit", "alias", "cut", "sort",
          "uniq", "tr", "fold", "fmt", "column", "pip", "pip3"}
# Something in a script that changes files, so naming the Hermes home itself is more than a look inside.
_REMOVES = re.compile(r"\b(?:rmtree|unlink|remove|removedirs|rename|replace|move|rmdir|rmSync|rm_rf|truncate|chmod|chown|"
                      r"copytree|system|subprocess|Popen|exec\w*|spawn\w*)\b")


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
    audit.write({"event": "freeze_on", "reason": audit.redact_text(reason.strip())})
    return path


def clear_freeze() -> bool:
    path = settings.freeze_file()
    if path.exists():
        path.unlink()
        audit.write({"event": "freeze_off"})
        return True
    return False


# --- flags --------------------------------------------------------------------------------------------

def _flag_matches(rules: dict, words: list[str], has_expansion: bool) -> bool:
    for prefix, (longs, short) in rules.items():
        if tuple(words[:len(prefix)]) != prefix:
            continue
        if has_expansion:
            return True
        exact = _EXACT_READS.get(prefix, set())
        for arg in words[len(prefix):]:
            if arg.startswith("--") and len(arg) > 2:
                name = arg[2:].split("=", 1)[0]
                if name not in exact and any(
                        name.startswith(long[:-1]) if long.endswith("*") else long.startswith(name) for long in longs):
                    return True
            elif short and re.fullmatch(short, arg):
                return True
        return False
    return False


_ENDLESS_DEVICES = {"/dev/zero", "/dev/random", "/dev/urandom", "/dev/full", "/dev/stdin", "/dev/tty", "-",
                    "/dev/fd/0", "/proc/self/fd/0"}


def _waits_for_stdin(words: list[str]) -> bool:
    """`cat`, `wc -l` or `head -n 5` with no file, and no pipe in front of it."""
    if words[:1] not in (["cat"], ["head"], ["tail"], ["wc"]):
        return False
    rest = [w for w in words[1:] if not w.startswith("-")]
    if words[0] in ("head", "tail"):  # the count in `-n 5` is not a file
        rest = rest[sum(w in ("-n", "-c", "--lines", "--bytes") for w in words[1:]):]
    return not rest and not any(w.startswith(("--files0-from", "--help", "--version")) for w in words[1:])


def _never_exits(words: list[str], stage: str = "", piped: bool = False) -> bool:
    if _flag_matches(_FOLLOW_FLAGS, words, bool(re.search(r"\{[^{}]*(,|\.\.)[^{}]*\}", stage))):
        return True
    if any(w in _ENDLESS_DEVICES for w in words[1:]):  # cat /dev/zero, grep x /dev/stdin ...
        return True
    if not piped and _waits_for_stdin(words):
        return True
    if words[:1] == ["top"]:  # batch mode loops until killed unless -n gives a count
        return not any(re.fullmatch(r"-[A-Za-z]*n.*|--iterations.*", w) for w in words[1:])
    if words[:1] == ["free"]:  # -s repeats forever unless -c gives a count
        repeats = any(re.fullmatch(r"-[A-Za-z]*s.*|--se.*", w) for w in words[1:])
        return repeats and not any(re.fullmatch(r"-[A-Za-z]*c.*|--co.*", w) for w in words[1:])
    return False


def _words(stage: str) -> list[str] | None:
    try:
        return shlex.split(stage)
    except ValueError:
        return None


def _simple_command(stage: str) -> str:
    """One command with its spacing normalised and any harmless env prefix removed."""
    stage = re.sub(r"[ \t]+", " ", stage).strip(" \t\r")
    return _SAFE_ENV_PREFIX.sub("", stage, count=1)


def _allowed_prefix(stage: str, allow: tuple[str, ...]) -> bool:
    return any(stage == p or stage.startswith(p + " ") for p in allow)


def _stages(command: str) -> list[str] | None:
    """The command split at its pipes; a quoted or escaped | is text. None if the quoting is unclear."""
    if "|" in command and re.search(r"\$['\"]", command):
        return None  # $'...' has quoting rules of its own
    out, quote, k = [""], "", 0
    while k < len(command):
        c = command[k]
        if c == "\\" and quote != "'":
            out[-1] += command[k:k + 2]
            k += 2
            continue
        if c == "|" and not quote:
            out.append("")
        else:
            out[-1] += c
        if c in "'\"" and quote in ("", c):
            quote = "" if quote else c
        k += 1
    return None if quote else out


def _stage_runs_during_freeze(stage: str, allow: tuple[str, ...], piped: bool = False) -> bool:
    if not _allowed_prefix(stage, allow):
        return False
    words = _words(stage)
    if words is None:
        return False
    return not (_flag_matches(_WRITING_FLAGS, words, bool(_EXPANSION.search(stage))) or
                _never_exits(words, stage, piped))


def command_is_read_only(command: str, allow: tuple[str, ...] | None = None) -> bool:
    """True if every piped stage starts with an allowlisted read-only command and will exit.

    A stage may start with harmless locale/format assignments such as `TZ=America/Chicago date`;
    anything that could change which program runs (PATH=, LD_PRELOAD=, ...) is not accepted. Flags
    that make an allowlisted command write (`hermes doctor --fix`) or never exit (`tail -f`) block.
    """
    allow = allow if allow is not None else settings.freeze_allow()
    command = command.strip()
    if not command or _UNSAFE_SHELL.search(command):
        return False
    stages = _stages(command)
    return stages is not None and all(
        _stage_runs_during_freeze(_simple_command(stage), allow, k > 0) for k, stage in enumerate(stages))


# --- protected files -------------------------------------------------------------------------------------

_MEMO = threading.local()  # answers that hold for one decision: the Hermes home and the paths under it


def _once_per_decision(fn: Callable[[], Any]) -> Callable[[], Any]:
    @functools.wraps(fn)
    def wrapper() -> Any:
        memo = getattr(_MEMO, "values", None)
        if memo is None:
            return fn()
        if fn.__name__ not in memo:
            memo[fn.__name__] = fn()
        return memo[fn.__name__]
    return wrapper


@_once_per_decision
def _homes() -> list[str]:
    home = settings.hermes_home()
    out = [posixpath.normpath(str(home.expanduser().absolute()))]
    try:
        out.append(str(home.resolve()))
    except (OSError, RuntimeError):
        pass
    return list(dict.fromkeys(out))


def _ctx(cwd: str | None) -> shellscan.Ctx:
    return shellscan.Ctx(cwd=cwd, home=str(Path.home()), hermes_home=_homes()[0])


def _start_dir(workdir: str) -> str:
    """Where a terminal command starts: its workdir, else TERMINAL_CWD, else the user's home (Hermes' rule)."""
    base = workdir or os.environ.get("TERMINAL_CWD") or str(Path.home())
    return posixpath.normpath(os.path.expanduser(base) if base.startswith("~") else
                              posixpath.join(str(Path.home()), base))


@_once_per_decision
def _guard_paths() -> list[str]:
    """This plugin's folder and its state folder in the Hermes home, and the log and freeze file if moved."""
    out = [h + sub for h in _homes() for sub in ("/plugins/ops_guard", "/ops_guard")]
    out += [posixpath.normpath(str(p.expanduser().absolute())) for p in (settings.audit_log(), settings.freeze_file())]
    out += [os.path.realpath(p) for p in out]
    return list(dict.fromkeys(out))


def _inside(path: str, folder: str) -> bool:
    return (path + "/").startswith(folder.rstrip("/") + "/")


def _label_for_path(path: str, tree: bool) -> str | None:
    homes, guards = _homes(), _guard_paths()
    for candidate in dict.fromkeys([path, os.path.realpath(path)]):
        for h in homes:
            if candidate == h:
                return HOME_DIR
            if posixpath.dirname(candidate) == h and posixpath.basename(candidate) in PROTECTED_NAMES:
                return posixpath.basename(candidate)
            if tree and _inside(h, candidate):
                return HOME_DIR
        for g in guards:
            if _inside(candidate, g) or (tree and _inside(g, candidate)):
                return GUARD_FILES
    return None


def _parents(path: str) -> list[str]:
    out = []
    while (path := posixpath.dirname(path)) and path != "/":
        out.append(path)
    return out


def _label_for_candidate(cand: tuple, cwd: str | None, tree: bool) -> str | None:
    """The protected thing a word could name, or None. Unknown parts make it a pattern."""
    text = shellscan.literal(cand)
    if text is not None:
        if not text:
            return None
        if text.startswith("/"):
            return _label_for_path(posixpath.normpath(text), tree)
        if cwd is not None:
            return _label_for_path(posixpath.normpath(posixpath.join(cwd, text)), tree)
        # unknown directory: a bare protected name or the home's own name might be it, so ask
        parts = posixpath.normpath(text).split("/")
        if parts[-1] in PROTECTED_NAMES:
            return parts[-1]
        if "ops_guard" in parts:
            return GUARD_FILES
        return HOME_DIR if parts[-1] == posixpath.basename(_homes()[0]) else None
    if shellscan.names_nothing(cand):
        return None  # a bare $VAR could be anything; nothing ties it to Hermes
    unknown_start = cand[0] == shellscan.ANY
    if not (unknown_start or cand[0][0] == "lit" and cand[0][1].startswith("/")):
        if cwd is not None:
            cand = (("lit", cwd.rstrip("/") + "/"), *cand)
        elif not "".join(v for k, v in cand if k == "lit").strip("/."):
            return None  # `*` in an unknown directory
        else:
            cand, unknown_start = (shellscan.ANY, ("lit", "/"), *cand), True
    cand = shellscan.normalise(cand)
    rx = shellscan.pattern(cand)
    homes, guards = _homes(), _guard_paths()
    targets = [(h + "/" + n, n) for h in homes for n in PROTECTED_NAMES] + [(h, HOME_DIR) for h in homes]
    if tree:
        targets += [(p, HOME_DIR) for h in homes for p in _parents(h)]
    if not unknown_start or "ops_guard" in shellscan.render(cand):
        targets += [(g, GUARD_FILES) for g in guards] + [(g + "/" + n, GUARD_FILES) for g in guards for n in GUARD_NAMES]
        targets += [(p, GUARD_FILES) for g in guards for p in _parents(g) if tree]
        folder = cand[0][1].rpartition("/")[0] if cand[0][0] == "lit" else ""
        if any(_inside(folder, g) for g in guards) or re.search(r"(?:^|/)ops_guard/", shellscan.render(cand)):
            return GUARD_FILES
    for path, label in targets:
        if rx.fullmatch(path):
            return label
    return None


def _hermes_args(cmd: shellscan.Cmd) -> list[str] | None:
    """The argument list of a `hermes` CLI call, or None if the command isn't one."""
    texts = cmd.texts
    if cmd.name in ("hermes", "hermes-agent"):
        rest, known = texts[1:], cmd.known[1:]
    elif re.fullmatch(r"python[\d.]*", cmd.name) and (
            module := next(((k, m) for k, t in enumerate(texts) if (m := re.fullmatch(r"-[A-Za-z]*?m(.*)", t))), None)):
        k, m = module
        k, named = (k, m.group(1)) if m.group(1) else (k + 1, texts[k + 1] if k + 1 < len(texts) else "")
        if named.split(".")[0] not in ("hermes_cli", "hermes"):
            return None
        rest, known = texts[k + 1:], cmd.known[k + 1:]
    else:
        return None
    return _subcommand(rest, known)


def _subcommand(rest: list[str], known: list[bool]) -> list[str]:
    out, i = [], 0
    while i < len(rest):
        if not known[i]:
            out.append("\x00")  # unknown word: can't be matched to a safe subcommand
        elif rest[i] in ("-p", "--profile"):
            i += 1
        elif not rest[i].startswith("--profile="):
            out.append(rest[i])
        i += 1
    return out


def _hermes_cli_target(args: list[str]) -> str | None:
    """The protected file a `hermes` CLI call may write, or None if it's on the safe list."""
    if any(tuple(args[:len(p)]) == p for p in _HERMES_SAFE) and \
            not _flag_matches(_WRITING_FLAGS, ["hermes", *args], "\x00" in args):
        return None
    sub = args[0] if args else ""
    if sub in ("auth", "login", "logout"):
        return "auth.json"
    if sub == "soul":
        return "SOUL.md"
    if sub == "secrets":
        return ".env"
    return "config.yaml"


def _setter_target(args: list[str]) -> str | None:
    """Like _hermes_cli_target, for a `hermes` that may only be a name: only known settings commands count."""
    while args and args[0].startswith("-"):
        args = args[1:]
    if not args:
        return None
    if args[0] == "\x00":
        return UNCLEAR
    if args[0] not in _HERMES_SETTERS:
        return None
    verbs = _HERMES_SETTERS[args[0]]
    if verbs is not None and (len(args) < 2 or args[1] not in verbs | {"\x00"}):
        return None
    return _hermes_cli_target(args)


def _text_target(text: str) -> str | None:
    """A `hermes` settings command inside a string that a program may run (`tmux send-keys '...'`, os.system)."""
    words = re.findall(r"[^\s'\"`,\[\](){};|&+]+", text)
    for k, word in enumerate(words):
        if _HERMES_PROGRAM.fullmatch(word):
            rest = words[k + 1:k + 9]
            if target := _setter_target(_subcommand(rest, [True] * len(rest))):
                return target
    return None


def _script_touches(code: str) -> str | None:
    """What a piece of code given to a program names: a protected file, the guard, the home, Hermes' own config writer."""
    in_home = bool(re.search(r"HERMES_HOME|get_hermes_home|\.hermes\b", code))
    if names := _named_protected_files(code, in_home):
        return names[0]
    if in_home:  # "$ENV{HOME}/.hermes/.env", get_hermes_home() + "/.env"
        for name in PROTECTED_NAMES:
            if re.search(r"(?:\.hermes/+|['\"]/)" + re.escape(name) + r"(?![\w.-])", code):
                return name
    if re.search(r"\b(?:from|import)\s+hermes_cli\b", code):
        return "config.yaml"  # hermes_cli.config.save_config and friends write the settings directly
    if in_home and re.search(r"\bops_guard\b", code):
        return GUARD_FILES
    bare = r"(?:" + "|".join(re.escape(s) for s in _home_spellings()) + r"|(?<![\w.])\.hermes)/?(?![\w./-])"
    return HOME_DIR if _REMOVES.search(code) and re.search(bare, code) and not re.search(
        r"\.hermes['\"]\s*[/,)]\s*['\"/]", code) else None


def _launched_target(cmd: shellscan.Cmd, runs_text: bool) -> str | None:
    """A `hermes` settings command, or code about Hermes' files, that a program is told to run."""
    args = [t if known else "\x00" for t, known in zip(cmd.texts, cmd.known, strict=True)]
    if not cmd.name and len(args) > 2 and (args[1] == "approvals" or args[2] in (_HERMES_SETTERS.get(args[1]) or ())):
        return UNCLEAR  # `$X config set ...`: $X could be hermes
    for k, word in enumerate(args[1:], 1):
        if _HERMES_PROGRAM.fullmatch(word) and (target := _setter_target(_subcommand(args[k + 1:], cmd.known[k + 1:]))):
            return target
    if cmd.name in _INERT and not runs_text:
        return None
    for text in args[1:] + cmd.stdin:
        if re.search(r"[\s(]", text) and (target := _text_target(text) or (_script_touches(text) if cmd.name not in _INERT or runs_text else None)):
            return target
    return None


def _mentions_hermes(command: str) -> bool:
    """Whether a line has anything to do with Hermes: its home in any spelling, its CLI, or a service, container
    or folder called hermes (but not a longer name such as hermes-operator-toolkit)."""
    text = re.sub(r"['\"\\]", "", command)
    return any(s in text for s in _home_spellings()) or bool(
        re.search(r"(?<![\w-])\.?(?:hermes|hermes-agent|hermes_cli|HERMES_HOME)(?![\w-])", text))


def _names_home(text: str, cwds: list[str | None]) -> bool:
    """Whether the Hermes home, or something in it, is spelled out in a line."""
    plain = re.sub(r"['\"\\]", "", text)
    relative = [posixpath.relpath(h, d) for d in cwds if d for h in _homes() if h != d and _inside(h, d)]
    return any(s in plain for s in _home_spellings()) or any(
        re.search(r"(?<![\w./-])" + re.escape(r) + r"(?![\w.-])", plain) for r in relative)


_FIND_ACTIONS = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}


def _cmd_is_read_only(cmd: shellscan.Cmd, allow: tuple[str, ...]) -> bool:
    if cmd.kind == "cd":
        return True
    if cmd.kind in ("unknown",) or not cmd.texts:
        return cmd.kind == "assign"
    if any(not re.fullmatch(_SAFE_ENV_NAMES, n) for n in cmd.prefix_env):
        return False  # PATH=/tmp/evil cat ... runs some other cat
    words = cmd.core or cmd.texts
    if words[0] == "find":
        return all(cmd.known) and not _FIND_ACTIONS.intersection(words)
    if not _allowed_prefix(" ".join(words), allow):
        return False
    return not _flag_matches(_WRITING_FLAGS, words, not all(cmd.known))


def _unparsable_fallback(command: str, starts: list[str | None]) -> str | None:
    """Unbalanced quotes and the like: ask whenever the line mentions Hermes' files or CLI."""
    names = _named_protected_files(command, in_home=True)
    if names:
        return names[0]
    here = any(d is not None and _inside(d, h) for d in starts for h in _homes())
    return UNCLEAR if here or re.search(r"\bhermes\b", command) or _mentions_hermes(command) else None


def shell_changes_protected(command: str, workdir: str = "", starts: list[str | None] | None = None) -> str | None:
    """The protected file a terminal command could change, or None.

    A command that names a protected file (or the Hermes home, or a parent of it for rm -r, find,
    chmod -R ...) passes only if every simple command in the line is read-only (cat, grep, wc, cmp,
    ...) and nothing is redirected into a file. A `hermes` CLI call that writes settings, or any
    change run from inside the Hermes home, asks too. So does a line that has to do with Hermes and
    runs something that can't be read (UNCLEAR). starts: the directories the command may start in,
    the likely one first, when it has no workdir; None in it means unknown.
    """
    starts = starts if starts and not workdir else [_start_dir(workdir)]
    ctx = _ctx(starts[0])
    ctx.alts = [d for d in starts[1:] if d]
    try:
        cmds = shellscan.parse(command, ctx)
    except Exception:  # noqa: BLE001 - unbalanced quotes, deep nesting, anything unexpected: be careful
        return _unparsable_fallback(command, starts)
    allow = settings.freeze_allow() + _READ_ONLY_EXTRA
    homes, guards = set(_homes()), _guard_paths()
    read_only = [_cmd_is_read_only(cmd, allow) for cmd in cmds]
    hits: list[str] = []
    writes, in_home = False, False
    relative: set[str] = set()  # the Hermes home as spelled from each directory the line passes through
    # text that is only printed or saved still runs if it goes to another program, or if the file is run
    shells = shellscan.SHELLS | {"ssh", "source", ".", "at", "batch"}
    saved = {shellscan.render(c) for cmd in cmds for op, cands in cmd.redirects if cands and op in shellscan.WRITE_REDIRECTS
             for c in cands} | {t for cmd in cmds if cmd.name == "tee" for t in cmd.texts[1:]}
    runs_text = any((cmd.piped or saved.intersection(cmd.texts)) and not ro and cmd.kind != "assign" and cmd.name not in _INERT
                    for cmd, ro in zip(cmds, read_only, strict=True))
    by_shell = any((cmd.piped and cmd.name in shells) or (saved.intersection(cmd.texts) and (
        cmd.name in shells or cmd.texts[0] in saved)) for cmd in cmds)
    for cmd in cmds:  # shell commands on the stdin of another launcher, or saved to a file this line runs
        texts = cmd.stdin if by_shell or any(posixpath.basename(t) in shells for t in cmd.texts) else []
        if by_shell and cmd.name in ("echo", "printf"):
            texts = texts + [t for t in cmd.texts[1:] if " " in t]
        for text in texts:
            if text != command and (target := shell_changes_protected(text, starts=[cmd.shell_cwd, *cmd.shell_alts])):
                return target
    names_home = _names_home(command, [d for cmd in cmds for d in (cmd.shell_cwd, *cmd.shell_alts)])
    for cmd, ro in zip(cmds, read_only, strict=True):
        cwds, shell_cwds = [cmd.cwd, *cmd.alts], [cmd.shell_cwd, *cmd.shell_alts]
        if None in shell_cwds or homes.intersection(shell_cwds):
            in_home = True
        for d in shell_cwds + cwds:
            for h in homes:
                if d and h.startswith(d.rstrip("/") + "/"):
                    relative.add(posixpath.relpath(h, d))
        args = _hermes_args(cmd)
        if args is not None and (target := _hermes_cli_target(args)):
            return target
        if (not ro or runs_text) and args is None and (target := _launched_target(cmd, runs_text)):
            return target
        if cmd.unclear and not ro and (_mentions_hermes(command) or any(d and _inside(d, h) for d in cwds for h in homes)):
            return UNCLEAR
        for op, cands in cmd.redirects:
            if cands is None:
                continue
            text = shellscan.literal(cands[0]) if len(cands) == 1 else None
            if op in shellscan.WRITE_REDIRECTS and text not in ("/dev/null", "/dev/stdout", "/dev/stderr") and \
                    not (op in (">&", "<&") and text is not None and re.fullmatch(r"\d+-?|-", text)):
                writes = True
            hits += [lab for c in cands for d in shell_cwds if (lab := _label_for_candidate(c, d, False))]
        if cmd.kind == "cd":
            continue
        if not ro:
            writes = True
            if any(d is not None and (d in homes or any(_inside(d, g) for g in guards)) for d in cwds):
                hits.append(HOME_DIR)
        tree = cmd.name in _TREE_COMMANDS and (cmd.name != "cp" or any(
            re.fullmatch(r"-[A-Za-z]*[rRa][A-Za-z]*|--recursive|--archive", t) for t in cmd.texts))
        if tree and not ro and names_home and (cmd.stdin_args or any(
                shellscan.names_nothing(c) for cands in cmd.argv[1:] for c in cands)):
            hits.append(HOME_DIR)  # rm -rf "$d", in a line that spells the Hermes home: $d may be it
        for cands in cmd.argv[1:] + cmd.values:
            hits += [lab for c in cands for d in cwds if (lab := _label_for_candidate(c, d, tree))]
        for cands in cmd.dirs:
            hits += [lab for c in cands for d in shell_cwds if (lab := _label_for_candidate(c, d, tree))]
    if re.search(r"`|\$\(|[<>]\(", command):
        writes = True  # a command substitution's effects are not read off its output
    # names inside strings and code (python3 -c "open('~/.hermes/.env')") that aren't words of their own
    plain = _collapse_dots(re.sub(r"['\"\\]", "", command))
    hits += _named_protected_files(plain, in_home, sorted(relative, key=len, reverse=True))
    if hits and writes:
        named = [h for h in hits if h != HOME_DIR]
        return named[0] if named else HOME_DIR
    return None


@_once_per_decision
def _home_spellings() -> list[str]:
    """Ways a command line or script can spell the Hermes home directory, longest first."""
    home = settings.hermes_home()
    spellings = {str(home).rstrip("/"), str(home.resolve()).rstrip("/"), "$HERMES_HOME", "${HERMES_HOME}"}
    try:
        rel = home.resolve().relative_to(Path.home().resolve()).as_posix()
        spellings.update({"~/" + rel, "$HOME/" + rel, "${HOME}/" + rel})
    except ValueError:
        pass
    return sorted(spellings, key=len, reverse=True)


def _named_protected_files(text: str, in_home: bool, relative: list[str] | None = None) -> list[str]:
    """Protected names a command or script refers to by text.

    A name counts when the Hermes home is spelled in front of it (`/home/hermes/.hermes/.env`,
    `$HERMES_HOME/.env`, `~/.hermes/.env`, or `.hermes/.env` relative to a directory the command runs
    in), or as a bare word (`.env`, but not `.env.example`) when the code runs inside the Hermes home.
    """
    found = []
    rel = [r"(?<![\w./-])" + re.escape(r) for r in relative or []]
    spellings = [re.escape(s) for s in _home_spellings()] + rel
    for name in PROTECTED_NAMES:
        esc = re.escape(name)
        if any(re.search(s + r"/+" + esc + r"(?![\w.-])", text) for s in spellings):
            found.append(name)
        elif in_home and re.search(r"(?<![\w./-])" + esc + r"(?![\w.-])", text):
            found.append(name)
    return found


def _collapse_dots(text: str) -> str:
    """Drop `./` and `dir/../` from paths: `$HERMES_HOME/./.env` names the same file."""
    text = re.sub(r"(?<![\w.])\./+", "", text)
    while True:
        text, n = re.subn(r"(?<=/)(?!\.\./)[^/\s;&|<>]+/+\.\./+", "", text, count=1)
        if not n:
            return text


def _script_cli_target(code: str) -> str | None:
    """A `hermes` CLI write or Hermes' own config writer used from an execute_code script."""
    if re.search(r"^\s*(?:from|import)\s+hermes_cli\b", code, re.MULTILINE):
        return "config.yaml"  # hermes_cli.config.save_config and friends write the settings directly
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return "config.yaml" if re.search(r"\bhermes\b\W+\w", code) else None
    for node in ast.walk(tree):
        line = None
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts and all(
                isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts):
            line = shlex.join([e.value for e in node.elts])  # type: ignore[attr-defined]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and " " in node.value.strip():
            line = node.value  # a whole command line, as given to os.system or shell=True
        if not line or not re.search(r"\bhermes(?:_cli)?\b", line):
            continue
        try:
            cmds = shellscan.parse(line, _ctx(None))
        except (ValueError, RecursionError):
            continue
        for cmd in cmds:
            args = _hermes_args(cmd)
            if args is not None and (target := _hermes_cli_target(args)):
                return target
    return None


def script_names_protected(code: str, starts: list[str | None] | None = None) -> str | None:
    """The protected file an execute_code script names or could change, or None.

    A bare name counts only when the script also refers to the Hermes home (HERMES_HOME,
    get_hermes_home, ~/.hermes) or may start inside it; reads are asked about too, because a script's intent can't be read
    from its text. Running a `hermes` CLI command that writes settings counts as well.
    """
    in_home = bool(re.search(r"HERMES_HOME|get_hermes_home|\.hermes\b", code)) or any(d in _homes() for d in starts or [])
    relative = set()  # the Hermes home spelled from where the script may start
    for base in (os.environ.get("TERMINAL_CWD"), str(Path.home()), *(starts or [])):
        for h in _homes():
            if base and h.startswith(base.rstrip("/") + "/"):
                relative.add(posixpath.relpath(h, base))
    names = _named_protected_files(code, in_home, sorted(relative, key=len, reverse=True))
    if names:
        return names[0]
    return _script_touches(code) or _script_cli_target(code)


# --- file tools ------------------------------------------------------------------------------------------

def _protected_target(path_arg: str, starts: list[str | None] | None = None) -> str | None:
    """The protected file a write_file / patch path names. Relative paths are tried against every directory
    Hermes might resolve them from (the session's, TERMINAL_CWD, the user's home, the gateway's cwd)."""
    if not path_arg:
        return None
    bases = [b for b in (os.environ.get("TERMINAL_CWD"), str(Path.home()), os.getcwd(), *(starts or [])) if b]
    word = shellscan.word_from_text(path_arg)
    for base in dict.fromkeys(posixpath.normpath(b) for b in bases):
        cands = shellscan.expand_segs(word, _ctx(base), []) if word is not None else []
        cands.append((("lit", os.path.expanduser(path_arg)),))
        for cand in cands:
            label = _label_for_candidate(cand, base, False)
            if label in PROTECTED_NAMES or label == GUARD_FILES:
                return label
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


# --- decisions -------------------------------------------------------------------------------------------

def _what(name: str) -> str:
    return {HOME_DIR: "the Hermes home directory", GUARD_FILES: "ops_guard's own files",
            UNCLEAR: "Hermes"}.get(name, f"Hermes' own {name}")


def _protected_decision(name: str, via: str) -> dict[str, str]:
    reason = freeze_reason()
    if reason:
        return {"action": "block",
                "message": f"Change freeze in effect ({reason}). {_what(name)} can't be changed until it's lifted."}
    if name == UNCLEAR:
        return {"action": "approve",
                "message": f"ops_guard: this {via} call may have to do with Hermes, but what it runs can't be read from "
                           "the command line, so it needs a human's OK.",
                "rule_key": f"ops_guard:protected:{via}:{name}"}
    if via == "file":
        return {"action": "approve",
                "message": f"ops_guard: editing {_what(name)} needs a human's OK.",
                "rule_key": f"ops_guard:protected:{name}"}
    return {"action": "approve",
            "message": f"ops_guard: this {via} call may change {_what(name)} and needs a human's OK.",
            "rule_key": f"ops_guard:protected:{via}:{name}"}


def tool_runs_during_freeze(tool_name: str, args: dict[str, Any]) -> bool:
    """Deny by default: only the read-only tools in settings.freeze_tools() run during a freeze."""
    extra = settings.freeze_tools()[len(settings.DEFAULT_FREEZE_TOOLS):]
    if tool_name in extra:
        return True
    if tool_name not in settings.DEFAULT_FREEZE_TOOLS:
        return False
    rule = _TOOL_ARG_RULES.get(tool_name)
    return rule is None or bool(rule(args))


def decide(tool_name: str, args: dict[str, Any], starts: list[str | None] | None = None) -> dict[str, str] | None:
    """The guard's decision for one tool call (pure apart from reading the freeze file).

    starts: the directories the session's shell may be in, when earlier calls moved it."""
    _MEMO.values = {}
    try:
        return _decide(tool_name, args, starts)
    finally:
        _MEMO.values = None


def _decide(tool_name: str, args: dict[str, Any], starts: list[str | None] | None) -> dict[str, str] | None:
    name, via = None, ""
    if tool_name == "patch":
        name = next((n for p in _patch_paths(args) if (n := _protected_target(p, starts))), None)
        via = "file"
    elif tool_name == "write_file":
        name, via = _protected_target(str(args.get("path", "")), starts), "file"
    elif tool_name == "terminal":
        name = shell_changes_protected(str(args.get("command", "")), str(args.get("workdir") or ""), starts)
        via = "terminal"
    elif tool_name in ("process", "process_manage") and args.get("action") in ("write", "submit"):
        data = str(args.get("data") or "")  # typed into a running program, often a shell; its directory isn't known
        name, via = shell_changes_protected(data, starts=[None]) or _script_touches(data), tool_name
    elif tool_name == "execute_code":
        name, via = script_names_protected(str(args.get("code", "")), starts), "execute_code"
    if name:
        return _protected_decision(name, via)

    reason = freeze_reason()
    if not reason:
        return None
    if tool_name == "terminal":
        if command_is_read_only(str(args.get("command", ""))):
            return None
        return {"action": "block",
                "message": (f"Change freeze in effect ({reason}). Only read-only commands that finish on their "
                            "own run right now (status, logs without -f, ls, git status, hermes doctor ...). "
                            "Tell the user what you would run and wait until the freeze is lifted.")}
    if tool_runs_during_freeze(tool_name, args):
        return None
    return {"action": "block",
            "message": f"Change freeze in effect ({reason}). {tool_name} is paused until it's lifted."}


# --- the session's directory ------------------------------------------------------------------------------

# Hermes starts a terminal call without a workdir where the session's last one ended. The directory each
# session may be in, the likely one first, by task id and by session id.
_SESSION_DIRS: OrderedDict[str, list[str | None]] = OrderedDict()
_SESSION_LOCK = threading.Lock()
_MAX_SESSIONS = 512


def _session_dirs(keys: list[str]) -> list[str | None] | None:
    with _SESSION_LOCK:
        return next((_SESSION_DIRS[k] for k in keys if k in _SESSION_DIRS), None)


def _set_session_dirs(keys: list[str], dirs: list[str | None] | None) -> None:
    with _SESSION_LOCK:
        for k in keys:
            _SESSION_DIRS.pop(k, None)
            if dirs:
                _SESSION_DIRS[k] = dirs
        while len(_SESSION_DIRS) > _MAX_SESSIONS:
            _SESSION_DIRS.popitem(last=False)


def _keys(task_id: str, kwargs: dict[str, Any]) -> list[str]:
    return [str(k) for k in dict.fromkeys((task_id, kwargs.get("session_id"))) if k] or [""]


def _dirs_after(command: str, starts: list[str | None] | None) -> list[str | None] | None:
    """The directories a command may leave the session in."""
    ctx = _ctx(starts[0] if starts else _start_dir(""))
    ctx.alts = [d for d in (starts or [])[1:] if d]
    try:
        shellscan.parse(command, ctx)
    except Exception:  # noqa: BLE001 - not readable, so not known to have moved
        return starts
    return [ctx.cwd, *ctx.alts]


def on_post_tool_call(tool_name: str = "", args: Any = None, result: Any = None, task_id: str = "", **kwargs: Any) -> None:
    """post_tool_call hook: correct the session's directory from what really happened."""
    if tool_name != "terminal" or not isinstance(args, dict) or args.get("workdir"):
        return
    keys = _keys(task_id, kwargs)
    with _SESSION_LOCK:
        before = _BEFORE_CALL.pop(keys[0], None)
    if before is None:
        return
    if kwargs.get("status") == "blocked":  # declined, so it never ran
        _set_session_dirs(keys, before[0])
        return
    try:
        data = json.loads(result)
        cwd, code = data.get("cwd"), data.get("exit_code")
    except (TypeError, ValueError, AttributeError):
        cwd, code = None, None
    if isinstance(cwd, str) and cwd.startswith("/"):  # Hermes 0.23 reports a changed directory
        _set_session_dirs(keys, [posixpath.normpath(cwd)])
    elif code != 0:  # failed or timed out: it may not have got to its cd
        now = _session_dirs(keys) or [_start_dir("")]
        old = [d for d in before[0] or [] if d and d not in now and any(_inside(d, h) for h in _homes())]
        if old:
            _set_session_dirs(keys, now + old)


# What _SESSION_DIRS held before a terminal call that is still running, to go back to if it is declined.
_BEFORE_CALL: OrderedDict[str, tuple[list[str | None] | None]] = OrderedDict()


def _remember_dirs(command: str, keys: list[str], starts: list[str | None] | None) -> None:
    after = _dirs_after(command, starts)
    with _SESSION_LOCK:
        _BEFORE_CALL[keys[0]] = (starts,)
        while len(_BEFORE_CALL) > _MAX_SESSIONS:
            _BEFORE_CALL.popitem(last=False)
    if after != (starts or [_start_dir("")]):
        _set_session_dirs(keys, after)


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def someone_can_answer() -> bool:
    """True only when a person can answer an approval prompt for this tool call.

    Hermes' own view is used when it can be imported (one-shot `-z` / `chat -q`, cron and unattended
    platforms have nobody to ask, even though some of them set HERMES_INTERACTIVE). Outside Hermes, or
    on a version without those functions, the session markers in the environment decide. Anything
    unclear counts as "nobody": the caller then denies.
    """
    try:  # Hermes 1.x: the same presence check its approval gate uses
        gate = importlib.import_module("approval.gate")
        _, is_cli, is_gateway, is_ask = gate._presence()
        return bool(is_cli or is_gateway or is_ask)
    except Exception:
        pass
    for module in ("approval.context", "tools.approval"):
        try:
            ctx = importlib.import_module(module)
            for name in ("_no_user_can_answer", "_is_single_query_approval_context", "_is_cron_approval_context"):
                check = getattr(ctx, name, None)
                if check is not None and check():
                    return False
            if _truthy("HERMES_SINGLE_QUERY_SESSION") or _truthy("HERMES_CRON_SESSION"):
                return False
            return bool(ctx._is_interactive_cli() or ctx._is_gateway_approval_context())
        except Exception:
            continue
    if _truthy("HERMES_SINGLE_QUERY_SESSION") or _truthy("HERMES_CRON_SESSION"):
        return False
    return _truthy("HERMES_INTERACTIVE") or _truthy("HERMES_GATEWAY_SESSION") or _truthy("HERMES_EXEC_ASK")


def _deny_when_nobody_can_answer(decision: dict[str, str]) -> dict[str, str]:
    """A "needs a person" decision with no person to ask is a denial, never an approval."""
    if decision.get("action") != "approve" or someone_can_answer():
        return decision
    return {"action": "block",
            "message": (decision["message"] + " Nobody is present to give it (one-shot, cron or unattended "
                        "run), so it is blocked. Do not retry it another way; ask the user when they are "
                        "available."),
            "was": "approve"}


def on_pre_tool_call(tool_name: str = "", args: Any = None, task_id: str = "", **kwargs: Any):
    """pre_tool_call hook registered by the plugin."""
    args = args if isinstance(args, dict) else {}
    keys = _keys(task_id, kwargs)
    starts = _session_dirs(keys)
    decision = decide(tool_name, args, starts)
    if decision is not None:
        decision = _deny_when_nobody_can_answer(decision)
    if tool_name == "terminal" and not args.get("workdir") and not args.get("background") and \
            (decision is None or decision["action"] == "approve"):
        _remember_dirs(str(args.get("command", "")), keys, starts)
    if decision is not None:
        audit.write({
            "event": "guard",
            "tool": tool_name,
            "action": decision["action"],
            "message": audit.redact_text(decision["message"]),
            "task_id": task_id or kwargs.get("session_id", ""),
            "args": audit.redact(args),
        })
    return decision
