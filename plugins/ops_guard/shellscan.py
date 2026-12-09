"""A small, conservative reader for the command lines the agent sends to the terminal tool.

Nothing here runs a command. `parse()` splits a line into simple commands the way bash would (quotes,
escapes, operators, `$(...)`, backticks, `<(...)`), expands what it can predict (`~`, `$HOME`,
`$HERMES_HOME`, `${VAR:-default}`, variables assigned earlier in the same line, `$(echo ...)`,
`$(pwd)`, `{a,b}`), follows the working directory through `cd`, `pushd`, `popd`, `cd -` and subshells,
looks through wrappers (`sudo`, `env -C`, `nice`, `timeout`, `xargs`, `docker exec`, ...) and reads
`bash -c '...'` and `eval` strings as commands of their own.

What it can't predict becomes a wildcard, so the guard can ask "could this word name that file?"
instead of "does it?". A word is a list of candidates; each candidate is a tuple of pieces:
("lit", text), ("glob", "*" | "?" | "[...]") for unquoted glob characters, and ("any", "") for text
that is not known at all (it may contain "/").
"""

from __future__ import annotations

import os
import posixpath
import re
from dataclasses import dataclass, field

ANY = ("any", "")
MAX_CANDIDATES = 32
MAX_DEPTH = 6

_OPS = sorted(["&&", "||", ";;", "|&", "&>>", "&>", ">>", ">|", ">&", "<<<", "<<-", "<<", "<&", "<>",
               ";", "|", "&", "(", ")", ">", "<", "\n"], key=len, reverse=True)
REDIRECTS = {">>", ">|", ">&", "&>", "&>>", "<<<", "<<-", "<<", "<&", "<>", ">", "<"}
WRITE_REDIRECTS = {">>", ">|", ">&", "&>", "&>>", "<>", ">"}
_NAME = re.compile(r"[A-Za-z_]\w*")
_ASSIGN = re.compile(r"^([A-Za-z_]\w*)\+?=")
_KEYWORDS = {"!", "{", "}", "if", "then", "else", "elif", "fi", "do", "done", "while", "until", "time",
             "coproc", "esac"}
SHELLS = {"sh", "bash", "dash", "zsh", "ksh", "mksh", "ash", "busybox"}


# --- tokenizer ----------------------------------------------------------------------------------------

def _backtick_end(text: str, k: int) -> int:
    while k < len(text):
        if text[k] == "\\":
            k += 2
            continue
        if text[k] == "`":
            return k
        k += 1
    raise ValueError("unterminated backtick")


def _double_end(text: str, k: int) -> int:
    """Index of the closing double quote, for a quote opened just before k."""
    while k < len(text):
        c = text[k]
        if c == "\\":
            k += 2
        elif c == '"':
            return k
        elif text.startswith("$(", k):
            k = _close(text, k + 2, "(", ")") + 1
        elif c == "`":
            k = _backtick_end(text, k + 1) + 1
        else:
            k += 1
    raise ValueError("unterminated quote")


def _close(text: str, k: int, open_: str, close: str) -> int:
    """Index of the bracket that closes one opened just before k, skipping quoted text."""
    depth = 1
    while k < len(text):
        c = text[k]
        if c == "\\":
            k += 2
            continue
        if c == "'":
            j = text.find("'", k + 1)
            if j < 0:
                raise ValueError("unterminated quote")
            k = j + 1
            continue
        if c == '"':
            k = _double_end(text, k + 1) + 1
            continue
        if c == "`":
            k = _backtick_end(text, k + 1) + 1
            continue
        if c == open_:
            depth += 1
        elif c == close:
            depth -= 1
            if depth == 0:
                return k
        k += 1
    raise ValueError(f"unterminated {open_}")


def _dollar(text: str, i: int, segs: list, quoted: bool) -> int:
    """Read the expansion starting at text[i] == "$"; return the index after it."""
    nxt = text[i + 1:i + 2]
    if text.startswith("$((", i):
        j = _close(text, i + 2, "(", ")")
        segs.append(("param", "?", quoted))  # arithmetic: a number we don't compute
        return j + 1
    if nxt == "(":
        j = _close(text, i + 2, "(", ")")
        segs.append(("sub", text[i + 2:j], quoted))
        return j + 1
    if nxt == "{":
        j = _close(text, i + 2, "{", "}")
        segs.append(("param", text[i + 2:j], quoted))
        return j + 1
    if nxt == "'" and not quoted:  # $'...' ANSI-C quoting: $'\x2eenv' is .env
        k = i + 2
        while k < len(text) and text[k] != "'":
            k += 2 if text[k] == "\\" else 1
        if k >= len(text):
            raise ValueError("unterminated quote")
        raw = text[i + 2:k]
        try:
            value = raw.encode("latin-1", "backslashreplace").decode("unicode_escape")
        except (UnicodeDecodeError, UnicodeEncodeError):
            value = raw
        segs.append(("lit", value, True))
        return k + 1
    if nxt == '"' and not quoted:
        return _double(text, i + 2, segs)
    m = _NAME.match(text, i + 1)
    if m:
        segs.append(("param", m.group(0), quoted))
        return m.end()
    if nxt and nxt in "0123456789@*#?$!-":
        segs.append(("param", nxt, quoted))
        return i + 2
    segs.append(("lit", "$", quoted))
    return i + 1


def _double(text: str, i: int, segs: list) -> int:
    """Read a double-quoted string whose opening quote is just before i; return the index after it."""
    buf: list[str] = []
    segs.append(("lit", "", True))  # "" is still a word
    while True:
        if i >= len(text):
            raise ValueError("unterminated quote")
        c = text[i]
        if c == '"':
            break
        if c == "\\" and text[i + 1:i + 2] in ("$", "`", '"', "\\", "\n"):
            buf.append(text[i + 1])
            i += 2
            continue
        if c in "$`":
            if buf:
                segs.append(("lit", "".join(buf), True))
                buf = []
            if c == "$":
                i = _dollar(text, i, segs, quoted=True)
            else:
                j = _backtick_end(text, i + 1)
                segs.append(("sub", text[i + 1:j], True))
                i = j + 1
            continue
        buf.append(c)
        i += 1
    if buf:
        segs.append(("lit", "".join(buf), True))
    return i + 1


def tokenize(text: str) -> list[tuple[str, object]]:
    """("op", operator) and ("word", segments) items. Raises ValueError on unbalanced quoting."""
    toks: list[tuple[str, object]] = []
    segs: list = []
    started = False
    i, n = 0, len(text)

    def flush() -> None:
        nonlocal segs, started
        if started:
            merged: list = []
            for seg in segs:  # join neighbouring literal pieces that share a quoting state
                if merged and seg[0] == "lit" and merged[-1][0] == "lit" and merged[-1][2] == seg[2]:
                    merged[-1] = ("lit", merged[-1][1] + seg[1], seg[2])
                else:
                    merged.append(seg)
            toks.append(("word", merged))
        segs, started = [], False

    while i < n:
        c = text[i]
        if c in " \t\r":
            flush()
            i += 1
        elif c == "#" and not started:
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif c == "\\":
            if text[i + 1:i + 2] != "\n":
                segs.append(("lit", text[i + 1:i + 2], True))
                started = True
            i += 2
        elif c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                raise ValueError("unterminated quote")
            segs.append(("lit", text[i + 1:j], True))
            started, i = True, j + 1
        elif c == '"':
            i = _double(text, i + 1, segs)
            started = True
        elif c == "$":
            i = _dollar(text, i, segs, quoted=False)
            started = True
        elif c == "`":
            j = _backtick_end(text, i + 1)
            segs.append(("sub", text[i + 1:j], False))
            started, i = True, j + 1
        elif c in "<>" and text[i + 1:i + 2] == "(":
            j = _close(text, i + 2, "(", ")")
            segs.append(("sub", text[i + 2:j], False))
            started, i = True, j + 1
        elif c in ";&|()<>\n":
            op = next(o for o in _OPS if text.startswith(o, i))
            if c in "<>" and started and all(k == "lit" and not q and v.isdigit() for k, v, q in segs):
                segs, started = [], False  # an fd number, like the 2 in 2>&1
            flush()
            toks.append(("op", op))
            i += len(op)
        else:
            segs.append(("lit", c, False))
            started = True
            i += 1
    flush()
    return toks


# --- expansion ------------------------------------------------------------------------------------------

def _braces(s: str) -> list[str]:
    """Bash brace expansion of an unquoted string: a{b,c}d -> abd acd. {1..3} becomes a glob."""
    depth, start = 0, -1
    for k, c in enumerate(s):
        if c == "{":
            if depth == 0:
                start = k
            depth += 1
        elif c == "}" and depth:
            depth -= 1
            if depth == 0:
                body = s[start + 1:k]
                parts, d, last = [], 0, 0
                for m, ch in enumerate(body):
                    if ch == "{":
                        d += 1
                    elif ch == "}":
                        d -= 1
                    elif ch == "," and d == 0:
                        parts.append(body[last:m])
                        last = m
                        last += 1
                parts.append(body[last:])
                head, tail = s[:start], s[k + 1:]
                if len(parts) > 1:
                    out = [x for p in parts for x in _braces(head + p + tail)]
                    return out[:MAX_CANDIDATES]
                if ".." in body:
                    return [head + "*" + t for t in _braces(tail)]
                return [head + "{" + body + "}" + t for t in _braces(tail)]
    return [s]


def _glob_pieces(s: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    k = 0
    while k < len(s):
        c = s[k]
        if c in "*?":
            out.append(("glob", c))
            k += 1
        elif c == "[" and "[:" in s[k + 1:k + 4] and ":]]" in s[k:]:
            j = s.index(":]]", k)
            out.append(("glob", "?"))  # a POSIX class like [[:alpha:]] matches one character
            k = j + 3
        elif c == "[" and "]" in s[k + 2:]:
            j = s.index("]", k + 2)
            out.append(("glob", s[k:j + 1]))
            k = j + 1
        else:
            out.append(("lit", c))
            k += 1
    return out


def render(cand: tuple) -> str:
    """A candidate as text; unknown parts become *."""
    return "".join(v if k != "any" else "*" for k, v in cand)


def literal(cand: tuple) -> str | None:
    """The candidate's text if it is fully known, else None."""
    if all(k == "lit" for k, _ in cand):
        return "".join(v for _, v in cand)
    return None


def _merge(cand: list) -> tuple:
    out: list[tuple[str, str]] = []
    for piece in cand:
        if piece[0] == "lit" and out and out[-1][0] == "lit":
            out[-1] = ("lit", out[-1][1] + piece[1])
        elif piece[0] == "lit" and not piece[1]:
            continue
        else:
            out.append(piece)
    return tuple(out)


@dataclass
class Ctx:
    cwd: str | None                      # None: not known
    home: str                            # the user's home, for ~ and $HOME
    hermes_home: str
    vars: dict[str, str | None] = field(default_factory=dict)
    oldpwd: str | None = None
    stack: list[str | None] = field(default_factory=list)
    depth: int = 0

    def copy(self) -> Ctx:
        return Ctx(self.cwd, self.home, self.hermes_home, dict(self.vars), self.oldpwd, list(self.stack),
                   self.depth)

    def lookup(self, name: str) -> str | None:
        if name in self.vars:
            return self.vars[name]
        if name == "HOME":
            return self.home
        if name == "HERMES_HOME":
            return self.hermes_home
        if name == "PWD":
            return self.cwd
        if name == "OLDPWD":
            return self.oldpwd
        if _NAME.fullmatch(name):
            return os.environ.get(name)
        return None


def word_from_text(text: str) -> list | None:
    try:
        toks = tokenize(text)
    except ValueError:
        return None
    words = [t[1] for t in toks if t[0] == "word"]
    if len(toks) == 1 and len(words) == 1:
        return words[0]  # type: ignore[return-value]
    return [("lit", "", True)] if not toks else None


def _param(expr: str, ctx: Ctx, subs: list) -> list[list]:
    m = re.fullmatch(r"([A-Za-z_]\w*|[0-9@*#?$!-])(?:(:?[-=+?])(.*))?", expr, re.S)
    if not m:
        return [[ANY]]  # ${#x}, ${x%y}, ${!x}, arithmetic ...
    name, op, word = m.groups()
    val = ctx.lookup(name)
    if op is None:
        return [[("lit", val)]] if val is not None else [[ANY]]
    segs = word_from_text(word)
    alts = expand_segs(segs, ctx, subs) if segs is not None else [(ANY,)]
    alts_l = [list(a) for a in alts]
    if op in ("-", ":-", "=", ":=", "?", ":?"):
        if val is not None and (val != "" or ":" not in op):
            return [[("lit", val)]]
        if val is None:
            return [[ANY]] + alts_l
        return alts_l
    # + and :+ use the word only when the variable is set
    if val is None:
        return alts_l + [[("lit", "")]]
    return alts_l if (val != "" or ":" not in op) else [[("lit", "")]]


def _subst(inner: str, ctx: Ctx, subs: list) -> list[list]:
    """What a command substitution prints, when that is easy to know: echo, printf, pwd, realpath."""
    subs.append(inner)
    try:
        toks = tokenize(inner)
    except ValueError:
        return [[ANY]]
    if any(t[0] == "op" and t[1] != "\n" for t in toks):
        return [[ANY]]
    words = [t[1] for t in toks if t[0] == "word"]
    if not words:
        return [[("lit", "")]]
    head = literal(expand_segs(words[0], ctx, []) [0]) if words else None
    rest = words[1:]
    if head == "pwd" and not rest:
        return [[("lit", ctx.cwd)]] if ctx.cwd else [[ANY]]
    if head == "echo":
        while rest and literal(expand_segs(rest[0], ctx, [])[0]) in ("-n", "-e", "-E"):
            rest = rest[1:]
    elif head == "printf":
        fmt = literal(expand_segs(rest[0], ctx, [])[0]) if rest else None
        if fmt is None or (len(rest) > 1 and fmt not in ("%s", "%s\\n", "%s\n")) or ("%" in fmt and len(rest) == 1):
            return [[ANY]]
        rest = rest[1:] if len(rest) > 1 else rest
    elif head in ("realpath", "readlink") and rest:
        args = [w for w in rest if not (literal(expand_segs(w, ctx, [])[0]) or "").startswith("-")]
        if len(args) != 1:
            return [[ANY]]
        out = []
        for cand in expand_segs(args[0], ctx, []):
            text = literal(cand)
            if text is None:
                return [[ANY]]
            base = ctx.cwd if ctx.cwd else None
            if not text.startswith("/") and base is None:
                return [[ANY]]
            out.append([("lit", posixpath.normpath(posixpath.join(base or "/", text)))])
        return out
    else:
        return [[ANY]]
    alts: list[list] = [[]]
    for k, w in enumerate(rest):
        nxt = []
        for a in alts:
            for c in expand_segs(w, ctx, subs):
                nxt.append(a + ([("lit", " ")] if k else []) + list(c))
        alts = nxt[:MAX_CANDIDATES]
    return alts


def expand_segs(segs: list, ctx: Ctx, subs: list) -> list[tuple]:
    """Every candidate a word could expand to (see the module docstring)."""
    segs = list(segs)
    # tilde at the start of the word
    if segs and segs[0][0] == "lit" and not segs[0][2] and segs[0][1].startswith("~"):
        text = segs[0][1]
        head, slash, tail = text.partition("/")
        user = head[1:]
        if user == "" or user == "+" or user == "-":
            base = {"": ctx.home, "+": ctx.cwd, "-": ctx.oldpwd}[user]
            segs[0] = ("tilde", (base, slash + tail), False)
        elif _NAME.fullmatch(user):
            expanded = os.path.expanduser(head)
            if expanded != head:
                segs[0] = ("tilde", (expanded, slash + tail), False)
    alts: list[list] = [[]]
    for kind, value, quoted in segs:
        if kind == "tilde":
            base, rest = value
            head_piece = ANY if base is None else ("lit", base)
            options = [[head_piece, *_glob_pieces(s)] for s in _braces(rest)]
        elif kind == "lit" and not quoted:
            options = [_glob_pieces(s) for s in _braces(value)]
        elif kind == "lit":
            options = [[("lit", value)]]
        elif kind == "param":
            options = _param(value, ctx, subs)
        else:
            options = _subst(value, ctx, subs)
        alts = [a + o for a in alts for o in options]
        if len(alts) > MAX_CANDIDATES:
            alts = [[ANY]]
    return [_merge(a) for a in alts] or [()]


def word_text(segs: list) -> str:
    """The word as typed, quotes removed, expansions left as written ($X stays $X)."""
    out = []
    for kind, value, _ in segs:
        if kind == "lit":
            out.append(value)
        elif kind == "param":
            out.append("${" + value + "}")
        else:
            out.append("$(" + value + ")")
    return "".join(out)


# --- simple commands ------------------------------------------------------------------------------------

@dataclass
class Cmd:
    argv: list[list[tuple]]                   # candidates per word, after unwrapping wrappers
    texts: list[str]                          # each word rendered (unknown parts as *)
    known: list[bool]                         # whether each word is fully known
    redirects: list[tuple[str, list[tuple] | None]]
    cwd: str | None                           # where relative paths in this command resolve
    shell_cwd: str | None                     # the shell's directory when the command runs
    prefix_env: list[str] = field(default_factory=list)
    dirs: list[list[tuple]] = field(default_factory=list)  # values of -C / --chdir style flags
    values: list[list[tuple]] = field(default_factory=list)  # the part after = in --opt=x and of=x words
    kind: str = "cmd"                         # cmd, cd, assign, unknown
    stdin_args: bool = False                  # xargs: more arguments arrive on stdin
    core: list[str] = field(default_factory=list)  # texts without directory flags (git -C x status)

    @property
    def name(self) -> str:
        return posixpath.basename(self.texts[0]) if self.texts and self.known[0] else ""


def _value_after_equals(segs: list) -> list | None:
    if not segs or segs[0][0] != "lit":
        return None
    head = segs[0][1]
    if "=" not in head:
        return None
    rest = head.split("=", 1)[1]
    return ([("lit", rest, segs[0][2])] if rest else []) + list(segs[1:])


_WRAPPER_VALUE_OPTS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-T", "-r", "-t", "-U", "--user", "--group", "--host", "--prompt",
             "--close-from", "--command-timeout", "--role", "--type", "--other-user"},
    "doas": {"-u", "-C"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "--class", "--classdata"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "chrt": set(), "taskset": set(), "setsid": set(), "nohup": set(), "command": set(), "builtin": set(),
    "exec": {"-a"}, "time": {"-f", "-o", "--format", "--output"}, "unbuffer": set(), "caffeinate": set(),
    "xargs": {"-a", "-E", "-e", "-I", "-i", "-L", "-l", "-n", "-P", "-s", "-d", "--arg-file", "--delimiter",
              "--max-args", "--max-procs", "--max-chars", "--replace", "--eof", "--max-lines"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
}
_DIR_OPTS = {"-C", "--chdir", "-D", "--directory", "--work-tree", "--git-dir", "--working-directory", "-w",
             "--workdir"}


class _Unwrapper:
    """Strip wrapper commands off a word list, remembering directory flags and nested scripts."""

    def __init__(self, words: list[list], texts: list[str], known: list[bool]):
        self.words, self.texts, self.known = words, texts, known
        self.dirs: list[list] = []
        self.scripts: list[list] = []   # segs of strings to read as commands (bash -c, eval, env -S)
        self.stdin_args = False

    def run(self) -> int:
        """Index of the real command's first word."""
        i, guard = 0, 0
        while i < len(self.words) and guard < 20:
            guard += 1
            name = posixpath.basename(self.texts[i]) if self.known[i] else ""
            if name in _WRAPPER_VALUE_OPTS:
                j = self._skip_opts(i + 1, name)
                if name == "timeout" and j < len(self.words):
                    j += 1  # the duration
                if name in ("chrt", "taskset") and j < len(self.words):
                    j += 1  # priority or mask
                if name == "xargs":
                    self.stdin_args = True
                if name == "command" and any(t in ("-v", "-V") for t in self.texts[i + 1:j]):
                    return i
                i = j
                continue
            if name in ("docker", "podman", "nerdctl") and i + 1 < len(self.words) and self.texts[i + 1] == "exec":
                j = i + 2
                while j < len(self.words) and self.texts[j].startswith("-"):
                    t = self.texts[j]
                    if t in ("-e", "-u", "-w", "--env", "--user", "--workdir", "--env-file", "--detach-keys"):
                        j += 1
                    j += 1
                i = j + 1  # skip the container name
                continue
            if name in ("uv", "poetry", "pipx", "pdm", "rye") and i + 1 < len(self.words) and self.texts[i + 1] == "run":
                j = i + 2
                while j < len(self.words) and self.texts[j].startswith("-"):
                    j += 1
                i = j
                continue
            if name in SHELLS:
                j = i + 1
                if name == "busybox" and j < len(self.words) and self.texts[j] in SHELLS:
                    j += 1
                while j < len(self.words) and self.texts[j].startswith("-") and self.texts[j] != "--":
                    if "c" in self.texts[j].lstrip("-") and not self.texts[j].startswith("--"):
                        if j + 1 < len(self.words):
                            self.scripts.append(self.words[j + 1])
                            return -1
                    j += 1
                return i
            if name == "eval":
                joined = [("lit", " ".join(self.texts[i + 1:]), True)]
                if all(self.known[i + 1:]):
                    self.scripts.append(joined)
                    return -1
                return i
            if name == "su":
                for j in range(i + 1, len(self.words) - 1):
                    if self.texts[j] in ("-c", "--command"):
                        self.scripts.append(self.words[j + 1])
                        return -1
                return i
            if name in ("watch",):
                j = i + 1
                while j < len(self.words) and self.texts[j].startswith("-"):
                    j += 2 if self.texts[j] in ("-n", "--interval", "-d") else 1
                i = j
                continue
            return i
        return i

    def _skip_opts(self, j: int, name: str) -> int:
        takes = _WRAPPER_VALUE_OPTS[name]
        while j < len(self.words):
            t = self.texts[j]
            if name == "env" and _ASSIGN.match(t):
                j += 1
                continue
            if t == "--":
                return j + 1
            if not t.startswith("-") or t == "-":
                return j
            opt, eq, _ = t.partition("=")
            if name == "nice" and re.fullmatch(r"-\d+", t):
                j += 1
                continue
            if opt in _DIR_OPTS and name in ("env", "sudo"):
                if eq:
                    self.dirs.append(_value_after_equals(self.words[j]) or [])
                elif j + 1 < len(self.words):
                    self.dirs.append(self.words[j + 1])
                    j += 1
            elif name == "env" and opt in ("-S", "--split-string"):
                if eq:
                    self.scripts.append(_value_after_equals(self.words[j]) or [])
                elif j + 1 < len(self.words):
                    self.scripts.append(self.words[j + 1])
                return len(self.words)
            elif opt in takes and not eq:
                j += 1
            elif name == "env" and re.fullmatch(r"-[iv0]*C.+", t):
                self.dirs.append([("lit", t.split("C", 1)[1], False)])
            j += 1
        return j


def _dir_flags(name: str, words: list[list], texts: list[str]) -> tuple[list[list], set[int]]:
    """Directory flags of commands that run somewhere else (git -C, make -C, tar -C, ...), and the
    indices of the words that spell them."""
    if name not in ("git", "make", "gmake", "tar", "bsdtar", "ninja", "systemd-run", "rsync", "npm", "pnpm",
                    "yarn", "cargo", "go", "terraform"):
        return [], set()
    out, used = [], set()
    j = 1
    while j < len(words):
        t = texts[j]
        opt, eq, _ = t.partition("=")
        if opt in ("-C", "--directory", "--chdir", "--work-tree", "--git-dir", "--working-directory", "--prefix",
                   "--cwd", "-chdir", "--manifest-path"):
            used.add(j)
            if eq:
                out.append(_value_after_equals(words[j]) or [])
            elif j + 1 < len(words):
                out.append(words[j + 1])
                used.add(j + 1)
                j += 1
        elif t.startswith("-C") and len(t) > 2 and name in ("git", "make", "gmake", "tar", "ninja"):
            out.append([("lit", t[2:], False)])
            used.add(j)
        j += 1
    return out, used


def _resolve_dir(base: str | None, cands: list[tuple]) -> tuple[str | None, bool]:
    """New directory for `cd X` or `-C X`: (path or None if unknown, whether it could be anywhere)."""
    texts = [literal(c) for c in cands]
    if len(texts) != 1 or texts[0] is None:
        return None, True
    t = texts[0]
    if not t.startswith("/"):
        if base is None:
            return None, True
        t = posixpath.join(base, t)
    return posixpath.normpath(t), False


def parse(command: str, ctx: Ctx) -> list[Cmd]:
    """Every simple command in a line, nested ones (bash -c, $(...), eval) included."""
    out: list[Cmd] = []
    _parse_into(command, ctx, out)
    return out


def _parse_into(command: str, ctx: Ctx, out: list[Cmd]) -> None:
    if ctx.depth > MAX_DEPTH:
        raise ValueError("nested too deeply")
    toks = tokenize(command.replace("\r", ""))
    saved: list[Ctx] = []
    cur: list = []
    redirects: list[tuple[str, list | None]] = []
    pending: str | None = None
    for kind, val in toks + [("op", "\n")]:
        if kind == "word":
            if pending is not None:
                redirects.append((pending, val))  # type: ignore[arg-type]
                pending = None
            else:
                cur.append(val)
            continue
        if val in REDIRECTS:
            pending = val  # type: ignore[assignment]
            continue
        pending = None
        if cur or redirects:
            _simple(cur, redirects, ctx, out)
        cur, redirects = [], []
        if val == "(":
            saved.append(ctx.copy())
        elif val == ")" and saved:
            prev = saved.pop()
            ctx.cwd, ctx.vars, ctx.oldpwd, ctx.stack = prev.cwd, prev.vars, prev.oldpwd, prev.stack


def _simple(words: list[list], redirects: list, ctx: Ctx, out: list[Cmd]) -> None:
    subs: list[str] = []
    while words and words[0] and words[0][0][0] == "lit" and not words[0][0][2] and len(words[0]) == 1 \
            and words[0][0][1] in _KEYWORDS:
        words = words[1:]
    # leading NAME=value assignments
    assigns: list[tuple[str, list]] = []
    while words and words[0] and words[0][0][0] == "lit" and not words[0][0][2] and _ASSIGN.match(words[0][0][1]):
        name = _ASSIGN.match(words[0][0][1]).group(1)  # type: ignore[union-attr]
        assigns.append((name, _value_after_equals(words[0]) or []))
        words = words[1:]
    red = [(op, expand_segs(t, ctx, subs) if op not in ("<<", "<<-", "<<<") else None) for op, t in redirects]
    if not words:
        for name, value in assigns:
            cands = expand_segs(value, ctx, subs)
            ctx.vars[name] = literal(cands[0]) if len(cands) == 1 else None
        if red:
            out.append(Cmd([], [], [], red, ctx.cwd, ctx.cwd, kind="assign"))
        _nested(subs, ctx, out)
        return
    argv = [expand_segs(w, ctx, subs) for w in words]
    texts = [render(c[0]) if len(c) == 1 else "*" for c in argv]
    known = [len(c) == 1 and literal(c[0]) is not None for c in argv]
    unwrap = _Unwrapper(words, texts, known)
    start = unwrap.run()
    for segs in unwrap.scripts:
        script_cands = expand_segs(segs, ctx, subs)
        script = literal(script_cands[0]) if len(script_cands) == 1 else None
        if script is None:
            out.append(Cmd(argv, texts, known, red, ctx.cwd, ctx.cwd, [a for a, _ in assigns], kind="unknown"))
            continue
        inner = ctx.copy()
        inner.depth += 1
        _parse_into(script, inner, out)
    if start < 0:
        if red:
            out.append(Cmd([], [], [], red, ctx.cwd, ctx.cwd, kind="assign"))
        _nested(subs, ctx, out)
        return
    dirs = [expand_segs(d, ctx, subs) for d in unwrap.dirs]
    argv, texts, known = argv[start:], texts[start:], known[start:]
    words = words[start:]
    cwd = ctx.cwd
    name = posixpath.basename(texts[0]) if texts and known[0] else ""
    flagged, used = _dir_flags(name, words, texts)
    dirs += [expand_segs(d, ctx, subs) for d in flagged]
    for d in dirs:
        cwd, _ = _resolve_dir(cwd, d)
    values = [expand_segs(v, ctx, subs) for w in words[1:] if (v := _value_after_equals(w)) is not None]
    cmd = Cmd(argv, texts, known, red, cwd, ctx.cwd, [a for a, _ in assigns], dirs, values,
              stdin_args=unwrap.stdin_args)
    cmd.core = [t for k, t in enumerate(texts) if k not in used]
    if not texts:
        cmd.kind = "assign"
    elif not known[0]:
        cmd.kind = "unknown"
    elif name in ("cd", "pushd", "popd"):
        cmd.kind = "cd"
        _change_dir(name, argv[1:], texts[1:], ctx)
    elif name in ("export", "declare", "typeset", "local", "readonly"):
        for w in words[1:]:
            m = _ASSIGN.match(word_text(w))
            if m:
                cands = expand_segs(_value_after_equals(w) or [], ctx, [])
                ctx.vars[m.group(1)] = literal(cands[0]) if len(cands) == 1 else None
    elif name in ("for", "select") and len(texts) > 1:
        ctx.vars[texts[1]] = None
    elif name == "read":
        for t in texts[1:]:
            if _NAME.fullmatch(t):
                ctx.vars[t] = None
    out.append(cmd)
    _nested(subs, ctx, out)


def _nested(subs: list[str], ctx: Ctx, out: list[Cmd]) -> None:
    for inner_text in subs:
        inner = ctx.copy()
        inner.depth += 1
        _parse_into(inner_text, inner, out)


def _change_dir(name: str, args: list[list[tuple]], texts: list[str], ctx: Ctx) -> None:
    while texts and texts[0] in ("-L", "-P", "-e", "-@", "--"):
        args, texts = args[1:], texts[1:]
    prev = ctx.cwd
    if name == "popd":
        ctx.cwd = ctx.stack.pop() if ctx.stack else None
    elif not args:
        ctx.cwd = ctx.home if name == "cd" else None
    elif texts[0] == "-":
        ctx.cwd = ctx.oldpwd
    elif name == "pushd" and re.fullmatch(r"[+-]\d+", texts[0]):
        ctx.cwd = None
    else:
        candidates = args[0]
        # if any reading of the target is the Hermes home, assume it is
        for c in candidates:
            t = literal(c)
            if t is not None and posixpath.normpath(t if t.startswith("/") else
                                                    posixpath.join(prev or "/", t)) == ctx.hermes_home:
                if t.startswith("/") or prev is not None:
                    candidates = [c]
                    break
        ctx.cwd, _ = _resolve_dir(prev, candidates)
    if name == "pushd":
        ctx.stack.append(prev)
    ctx.oldpwd = prev
