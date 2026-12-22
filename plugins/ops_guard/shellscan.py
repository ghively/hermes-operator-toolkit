"""A small, conservative reader for the command lines the agent sends to the terminal tool.

Nothing here runs a command. `parse()` splits a line into simple commands the way bash would (quotes,
escapes, operators, heredocs, `$(...)`, backticks, `<(...)`), expands what it can predict (`~`, `$HOME`,
`$HERMES_HOME`, `${VAR:-default}`, variables and arrays assigned earlier in the same line, `$(echo ...)`,
`$(pwd)`, `{a,b}`), follows the working directory through `cd`, `pushd`, `popd`, `cd -` and subshells,
looks through wrappers (`sudo`, `env -C`, `nice`, `timeout`, `xargs`, `docker exec`, ...) and reads
`bash -c '...'`, `eval`, `trap` and a heredoc given to a shell as commands of their own.

What it can't predict becomes a wildcard, so the guard can ask "could this word name that file?"
instead of "does it?". A word is a list of candidates; each candidate is a tuple of pieces:
("lit", text), ("glob", "*" | "?" | "{}" | "[...]") for unquoted glob characters, and ("any", "") for
text that is not known at all (it may contain "/"). "{}" is a brace range such as {1..9}.

Where a line can take two courses (`a && b`, `if`, a loop, a pipeline, a `cd` that may fail) it keeps both:
a variable holds every value it may have, and Ctx.alts holds the Hermes directories the shell may still be
in. A command that can't be read at all is marked `unclear`, or parse() raises ValueError; the guard then
asks if the line has anything to do with Hermes.
"""

from __future__ import annotations

import itertools
import os
import posixpath
import re
from collections.abc import Iterator
from dataclasses import dataclass, field

ANY = ("any", "")
MAX_CANDIDATES = 32
MAX_ALTS = 16
MAX_DEPTH = 6   # bash -c inside bash -c
MAX_NESTED = 3  # $(...) inside $(...), when working out what it prints

_OPS = sorted(["&&", "||", ";;", "|&", "&>>", "&>", ">>", ">|", ">&", "<<<", "<<-", "<<", "<&", "<>",
               ";", "|", "&", "(", ")", ">", "<", "\n"], key=len, reverse=True)
REDIRECTS = {">>", ">|", ">&", "&>", "&>>", "<<<", "<<-", "<<", "<&", "<>", ">", "<"}
WRITE_REDIRECTS = {">>", ">|", ">&", "&>", "&>>", "<>", ">"}
_NAME = re.compile(r"[A-Za-z_]\w*")
_ASSIGN = re.compile(r"^([A-Za-z_]\w*)(\[[^\]]*\])?(\+?)=")
_PLAIN = re.compile(r"[^\s\\'\"`$<>;&|()#]+")
_ARRAY_HEAD = re.compile(r"[A-Za-z_]\w*\+?=")
_KEYWORDS = {"!", "{", "}", "if", "then", "else", "elif", "fi", "do", "done", "while", "until", "time",
             "coproc", "esac"}
_OPENERS, _CLOSERS = {"if", "while", "until", "for", "select", "case"}, {"fi", "done", "esac"}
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


def _backtick(text: str, k: int) -> tuple[str, int]:
    """(the command, index of the closing backtick) for a backtick opened just before k."""
    j = _backtick_end(text, k)
    return re.sub(r"\\([`$\\])", r"\1", text[k:j]), j


def _double_end(text: str, k: int) -> int:
    """Index of the closing double quote, for a quote opened just before k."""
    while k < len(text):
        c = text[k]
        if c == "\\":
            k += 2
        elif c == '"':
            return k
        elif text.startswith("$((", k):
            k = _close(text, k + 2, "(", ")", code=False) + 1
        elif text.startswith("$(", k):
            k = _close(text, k + 2, "(", ")") + 1
        elif text.startswith("${", k):
            k = _close(text, k + 2, "{", "}") + 1
        elif c == "`":
            k = _backtick_end(text, k + 1) + 1
        else:
            k += 1
    raise ValueError("unterminated quote")


def _heredoc_word(text: str, k: int) -> tuple[str, bool, bool, int]:
    """Read the end marker after a `<<` that stops at k: (marker, quoted, strip tabs, index after it)."""
    strip = text[k:k + 1] == "-"
    k += strip
    while text[k:k + 1] in (" ", "\t"):
        k += 1
    out, quoted, start = "", False, k
    while k < len(text) and text[k] not in " \t\n;&|<>()":
        c = text[k]
        if c in "'\"":
            j = text.find(c, k + 1)
            if j < 0:
                raise ValueError("unterminated quote")
            out, quoted, k = out + text[k + 1:j], True, j + 1
        elif c == "\\":
            out, quoted, k = out + text[k + 1:k + 2], True, k + 2
        else:
            out, k = out + c, k + 1
    if k == start:
        raise ValueError("heredoc without an end marker")
    return out, quoted, strip, k


def _heredoc_body(text: str, k: int, marker: str, strip: bool) -> tuple[str, int]:
    """(body, index after the end marker's line) of a heredoc whose first line starts at k."""
    start = k
    while k < len(text):
        end = text.find("\n", k)
        end = len(text) if end < 0 else end
        line = text[k:end]
        if (line.lstrip("\t") if strip else line) == marker:
            return text[start:k], min(end + 1, len(text))
        k = end + 1
    raise ValueError("unterminated heredoc")


def _close(text: str, k: int, open_: str, close: str, code: bool = True) -> int:
    """Index of the bracket that closes one opened just before k, skipping quoted text.

    With code (a `$(...)`, not arithmetic) comments and heredoc bodies are skipped too: an apostrophe in
    either is just text."""
    depth, first = 1, k
    code = code and open_ == "("
    heredocs: list[tuple[str, bool]] = []
    while k < len(text):
        c = text[k]
        if code and c == "#" and (k == first or text[k - 1] in " \t\n;&|("):
            j = text.find("\n", k)
            k = len(text) if j < 0 else j
            continue
        if code and text.startswith("<<<", k):
            k += 3
            continue
        if code and text.startswith("<<", k):
            marker, _, strip, k = _heredoc_word(text, k + 2)
            heredocs.append((marker, strip))
            continue
        if c == "\n" and heredocs:
            k += 1
            for marker, strip in heredocs:
                _, k = _heredoc_body(text, k, marker, strip)
            heredocs = []
            continue
        if text.startswith("$((", k):
            k = _close(text, k + 2, "(", ")", code=False) + 1
            continue
        if text.startswith("$'", k):
            k = _ansi_end(text, k + 2) + 1
            continue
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


def _ansi_end(text: str, k: int) -> int:
    """Index of the quote that closes a $'...' opened just before k."""
    while k < len(text) and text[k] != "'":
        k += 2 if text[k] == "\\" else 1
    if k >= len(text):
        raise ValueError("unterminated quote")
    return k


def _body_subs(body: str) -> list[str]:
    """The $(...) and `...` in text where only those run: arithmetic, or the body of an unquoted heredoc."""
    out, k = [], 0
    while k < len(body):
        if body[k] == "\\":
            k += 2
        elif body.startswith("$((", k):
            k += 3
        elif body.startswith("$(", k):
            j = _close(body, k + 2, "(", ")")
            out.append(body[k + 2:j])
            k = j + 1
        elif body[k] == "`":
            code, j = _backtick(body, k + 1)
            out.append(code)
            k = j + 1
        else:
            k += 1
    return out


def _dollar(text: str, i: int, segs: list, quoted: bool) -> int:
    """Read the expansion starting at text[i] == "$"; return the index after it."""
    nxt = text[i + 1:i + 2]
    if text.startswith("$((", i):
        j = _close(text, i + 2, "(", ")", code=False)
        segs.append(("param", "?", quoted))  # arithmetic: a number we don't compute
        segs += [("sub", code, quoted) for code in _body_subs(text[i + 3:j])]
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
        k = _ansi_end(text, i + 2)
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
                code, j = _backtick(text, i + 1)
                segs.append(("sub", code, True))
                i = j + 1
            continue
        buf.append(c)
        i += 1
    if buf:
        segs.append(("lit", "".join(buf), True))
    return i + 1


def tokenize(text: str) -> list[tuple[str, object]]:
    """("op", operator) and ("word", segments) items. Raises ValueError on unbalanced quoting.

    The word after `<<` holds one ("heredoc", (body, end marker was quoted), True) segment.
    """
    toks: list[tuple[str, object]] = []
    segs: list = []
    started = False
    heredocs: list[tuple[int, str, bool, bool]] = []  # (index in toks, marker, quoted, strip tabs)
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
            code, j = _backtick(text, i + 1)
            segs.append(("sub", code, False))
            started, i = True, j + 1
        elif c in "<>" and text[i + 1:i + 2] == "(":
            j = _close(text, i + 2, "(", ")")
            segs.append(("sub", text[i + 2:j], False))
            started, i = True, j + 1
        elif c == "(" and started and all(k == "lit" and not q for k, _, q in segs) and \
                _ARRAY_HEAD.fullmatch(head := "".join(v for _, v, _ in segs)):  # a=(...)
            j = _close(text, i + 1, "(", ")")
            segs = [("lit", head, False), ("array", text[i + 1:j], False)]
            i = j + 1
        elif c == "(" and started and segs[-1][0] == "lit" and not segs[-1][2] and segs[-1][1][-1:] in tuple("@!+*?"):
            j = _close(text, i + 1, "(", ")")  # an extglob, or a subshell after a `!`: unknown word, and read as code
            segs.append(("sub", text[i + 1:j], False))
            i = j + 1
        elif not started and text.startswith("((", i) and \
                text[(j := _close(text, i + 2, "(", ")", code=False)) + 1:j + 2] == ")":
            toks.append(("word", [("lit", ":", False)]))  # ((...)): arithmetic, only sets numbers
            toks += [("word", [("sub", code, True)]) for code in _body_subs(text[i + 2:j])]
            i = j + 2
        elif text.startswith("<<", i) and not text.startswith("<<<", i):
            if started and all(k == "lit" and not q and v.isdigit() for k, v, q in segs):
                segs, started = [], False
            flush()
            marker, quoted, strip, i = _heredoc_word(text, i + 2)
            toks += [("op", "<<"), ("word", [("lit", marker, True)])]
            heredocs.append((len(toks) - 1, marker, quoted, strip))
        elif c in ";&|()<>\n":
            op = next(o for o in _OPS if text.startswith(o, i))
            if c in "<>" and started and all(k == "lit" and not q and v.isdigit() for k, v, q in segs):
                segs, started = [], False  # an fd number, like the 2 in 2>&1
            flush()
            toks.append(("op", op))
            i += len(op)
            if op == "\n":
                for index, marker, quoted, strip in heredocs:
                    body, i = _heredoc_body(text, i, marker, strip)
                    toks[index] = ("word", [("heredoc", (body, quoted), True)])
                heredocs = []
        else:
            run = _PLAIN.match(text, i)
            segs.append(("lit", run.group(0) if run else c, False))
            started = True
            i += len(segs[-1][1])
    flush()
    if heredocs:
        raise ValueError("unterminated heredoc")
    return toks


# --- expansion ------------------------------------------------------------------------------------------

_RANGE, _MORE = "\U0010fffe", "\U0010ffff"  # stand for {1..9} and "too many items to list" in a brace string
_OPAQUE = 0x100000                             # quoted text and expansions, while braces are expanded


def _brace_iter(s: str) -> Iterator[str]:
    depth, start = 0, -1
    for k, c in enumerate(s):
        if c == "{":
            if depth == 0:
                start = k
            depth += 1
        elif c == "}" and depth:
            depth -= 1
            if depth == 0:
                body, head, tail = s[start + 1:k], s[:start], s[k + 1:]
                parts, d, last = [], 0, 0
                for m, ch in enumerate(body):
                    if ch == "{":
                        d += 1
                    elif ch == "}":
                        d -= 1
                    elif ch == "," and d == 0:
                        parts.append(body[last:m])
                        last = m + 1
                parts.append(body[last:])
                if len(parts) > 1:
                    options = [x for p in parts for x in _braces(p)][:MAX_CANDIDATES + 1]
                elif ".." in body:
                    options = [_RANGE]
                else:
                    options = ["{" + x + "}" for x in _braces(body)]
                for option in options:
                    for rest in _brace_iter(tail):
                        yield head + option + rest
                return
    yield s


def _braces(s: str) -> list[str]:
    """Bash brace expansion of a string: a{b,c}d -> abd acd. More results than MAX_CANDIDATES become one,
    their common start followed by an unknown."""
    out = list(itertools.islice(_brace_iter(s), MAX_CANDIDATES + 1))
    if len(out) <= MAX_CANDIDATES:
        return out
    return [s[:s.index("{")] + _MORE]


def _brace_words(segs: list) -> list[list]:
    """The words one word becomes by brace expansion, which bash does before anything else."""
    if not any(k == "lit" and not q and "{" in v for k, v, q in segs):
        return [segs]
    text, opaque = "", []
    for seg in segs:
        if seg[0] == "lit" and not seg[2]:
            if any(ord(c) >= _OPAQUE for c in seg[1]):
                raise ValueError("private-use character in a brace expansion")
            text += seg[1]
        else:
            text += chr(_OPAQUE + len(opaque))
            opaque.append(seg)
    words = []
    for expanded in _braces(text):
        word: list = []
        for c in expanded:
            if c == _RANGE:
                word.append(("range", "", False))
            elif c == _MORE:
                word.append(("param", "?", False))
            elif ord(c) >= _OPAQUE:
                word.append(opaque[ord(c) - _OPAQUE])
            elif word and word[-1][0] == "lit" and not word[-1][2]:
                word[-1] = ("lit", word[-1][1] + c, False)
            else:
                word.append(("lit", c, False))
        words.append(word)
    return words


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
        elif piece[0] == "lit" and not piece[1] or piece == ANY and out and out[-1] == ANY:
            continue
        else:
            out.append(piece)
    return tuple(out)


def normalise(cand: tuple) -> tuple:
    """Resolve `.`, `..` and `//` in a path with wildcards: /a/b*/../c?.txt -> /a/c?.txt.

    `..` after an unknown part makes the whole start unknown (the part may hold several names)."""
    parts: list[list] = [[]]
    for kind, value in cand:
        if kind != "lit":
            parts[-1].append((kind, value))
            continue
        for k, text in enumerate(value.split("/")):
            if k:
                parts.append([])
            if text:
                parts[-1].append(("lit", text))
    out: list[list] = []
    absolute = not parts[0]
    for part in parts:
        if not part or part == [("lit", ".")]:
            continue
        if part == [("lit", "..")]:
            if out and ANY in out[-1]:
                out[-1] = [ANY]
            elif out and out[-1] != [("lit", "..")]:
                out.pop()
            elif not absolute:
                out.append(part)
            continue
        out.append(part)
    flat: list = [("lit", "/")] if absolute else []
    for k, part in enumerate(out):
        flat += ([("lit", "/")] if k else []) + part
    return _merge(flat)


def pattern(cand: tuple) -> re.Pattern[str]:
    """A regular expression for the paths a candidate could be."""
    for classes in (True, False):
        out, at_start = [], True
        for kind, value in cand:
            if kind == "lit":
                out.append(re.escape(value))
                at_start = value.endswith("/")
                continue
            if kind == "any":
                out.append(".*")
            elif value == "{}":
                out.append("[^/]*")
            elif value == "*":
                out.append(("(?!\\.)" if at_start else "") + "[^/]*")
            elif value == "?":
                out.append(("(?!\\.)" if at_start else "") + "[^/]")
            elif classes:  # [...] class: escape everything but ranges, and never match "/"
                body = value[1:-1]
                negate = body[:1] in ("!", "^")
                body = "".join(c if c == "-" else re.escape(c) for c in (body[1:] if negate else body) if c != "/")
                out.append("[" + ("^/" if negate else "") + body + "]")
            else:
                out.append("[^/]")
            at_start = False
        try:
            return re.compile("".join(out))
        except re.error:  # a class like [z-a]: match any one character instead
            continue
    return re.compile(".*")


def names_nothing(cand: tuple) -> bool:
    """A word that is only an unknown value (`$X`, `$X/..`): it could be anything, so it points at nothing."""
    return ANY in cand and not "".join(v for k, v in cand if k == "lit").strip("/.")


Value = list[tuple]  # every value a variable may have, each one a candidate


@dataclass
class Ctx:
    cwd: str | None                      # None: not known
    home: str                            # the user's home, for ~ and $HOME
    hermes_home: str
    vars: dict[str, Value] = field(default_factory=dict)
    oldpwd: str | None = None
    stack: list[str | None] = field(default_factory=list)
    depth: int = 0
    alts: list[str] = field(default_factory=list)     # Hermes directories the shell may be in instead of cwd
    pending: list[str] = field(default_factory=list)  # the same, once the current `&&` chain ends
    cond: bool = False                   # the command being read may not run (`&&`, `||`, if, loop ...)
    sub: bool = False                    # it runs in a pipeline or in the background: cd and = don't last
    fed: bool = False                    # a pipe leads into the group or script being read: `x | (sh)`

    def copy(self) -> Ctx:
        new = Ctx(self.cwd, self.home, self.hermes_home)
        new.restore(self)
        new.depth, new.fed = self.depth, self.fed
        return new

    def restore(self, prev: Ctx) -> None:
        self.cwd, self.vars, self.oldpwd, self.stack = prev.cwd, dict(prev.vars), prev.oldpwd, list(prev.stack)
        self.alts, self.pending = list(prev.alts), list(prev.pending)

    def in_hermes(self, path: str | None) -> bool:
        return path is not None and (path + "/").startswith(self.hermes_home.rstrip("/") + "/")

    def lookup(self, name: str) -> Value | None:
        """Every value the variable may have, or None if nothing is known about it."""
        if name in self.vars:
            return self.vars[name]
        if name == "PWD":
            return [((("lit", d),) if d is not None else (ANY,)) for d in [self.cwd, *self.alts]]
        text = {"HOME": self.home, "HERMES_HOME": self.hermes_home, "OLDPWD": self.oldpwd}.get(name)
        if text is None and name != "OLDPWD" and _NAME.fullmatch(name):
            text = os.environ.get(name)
        return None if text is None else [(("lit", text),) if text else ()]

    def assign(self, name: str, values: Value, append: bool = False, array: bool = False) -> None:
        old = self.lookup(name) or []
        if append and array:
            values = old + values
        elif append:
            values = [_merge([*o, *v]) for o in old or [()] for v in values]
        if self.cond or self.sub:
            values = old + values
        values = list(dict.fromkeys(values))
        self.vars[name] = values if len(values) <= MAX_CANDIDATES else [(ANY,)]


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
    m = re.fullmatch(r"([A-Za-z_]\w*|[0-9@*#?$!-])(\[[^\]]*\])?(?:(:?[-=+?])(.*))?", expr, re.S)
    if not m:
        # ${x%y}, ${x#y}, ${x/a/b}, ${x:0:9} ...: the value itself, or some other text. ${#x}, ${!x}: unknown.
        subs += _body_subs(expr)
        m = re.match(r"([A-Za-z_]\w*|[0-9@*])(\[[^\]]*\])?[%#/:^,@]", expr)
        return [list(v) for v in (ctx.lookup(m.group(1)) or [])] + [[ANY]] if m else [[ANY]]
    name, _, op, word = m.groups()
    vals = ctx.lookup(name)
    known = [list(v) for v in vals or []]
    if op is None:
        return known or [[ANY]]
    segs = word_from_text(word)
    alts = [list(a) for a in expand_segs(segs, ctx, subs)] if segs is not None else [[ANY]]
    empty = ":" in op and [] in known  # `:` treats an empty value like an unset one
    if op in ("?", ":?"):  # stops the command when the variable isn't set, so the word is only a message
        return [v for v in known if v or ":" not in op] or [[ANY]]
    if op in ("-", ":-", "=", ":="):
        if vals is None:
            return [[ANY]] + alts
        return [v for v in known if v or ":" not in op] + (alts if empty else [])
    # + and :+ use the word only when the variable is set
    if vals is None:
        return alts + [[("lit", "")]]
    return (alts if any(v or ":" not in op for v in known) else []) + ([[("lit", "")]] if empty else [])


def _subst(inner: str, ctx: Ctx, subs: list) -> list[list]:
    """What a command substitution prints, when that is easy to know: echo, printf, pwd, realpath, which,
    mktemp, and cat of a heredoc."""
    subs.append(inner)
    if inner.count("$(") + inner.count("`") > MAX_NESTED:
        return [[ANY]]
    toks = [t for t in tokenize(inner) if t != ("op", "\n")]
    if len(toks) == 3 and toks[0] == ("word", [("lit", "cat", False)]) and toks[1] == ("op", "<<"):
        body, quoted = toks[2][1][0][1]  # type: ignore[index]
        return [[("lit", body.rstrip("\n"))]] if quoted or not re.search(r"[$`\\]", body) else [[ANY]]
    if any(t[0] == "op" for t in toks):
        return [[ANY]]
    words = [t[1] for t in toks if t[0] == "word"]
    if not words:
        return [[("lit", "")]]
    head = literal(expand_segs(words[0], ctx, []) [0]) if words else None
    rest = words[1:]
    if head == "pwd" and not rest:
        return [list(v) for v in ctx.lookup("PWD") or [(ANY,)]]
    if head == "mktemp":
        template = [t for w in rest if (t := literal(expand_segs(w, ctx, [])[0])) and "XXX" in t]
        start = template[0].partition("XXX")[0] if template else "/tmp/tmp."
        return [[("lit", start), ("glob", "{}")]] if start.startswith("/") else [[ANY]]
    if head in ("which", "command", "type") and rest:
        found = literal(expand_segs(rest[-1], ctx, [])[0])
        return [[("lit", found)]] if found and not found.startswith("-") else [[ANY]]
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


def _expand_word(segs: list, ctx: Ctx, subs: list) -> list[tuple]:
    segs = list(segs)
    # tilde at the start of the word
    if segs and segs[0][0] == "lit" and not segs[0][2] and segs[0][1].startswith("~"):
        text = segs[0][1]
        head, slash, tail = text.partition("/")
        user = head[1:]
        name = {"": "HOME", "+": "PWD", "-": "OLDPWD"}.get(user)
        if name:
            segs[0] = ("tilde", (ctx.lookup(name) or [(ANY,)], slash + tail), False)
        elif _NAME.fullmatch(user):
            expanded = os.path.expanduser(head)
            if expanded != head:
                segs[0] = ("tilde", ([(("lit", expanded),)], slash + tail), False)
    alts: list[list] = [[]]
    for kind, value, quoted in segs:
        if kind == "tilde":
            bases, rest = value
            options = [[*base, *_glob_pieces(rest)] for base in bases]
        elif kind == "lit" and not quoted:
            options = [_glob_pieces(value)]
        elif kind == "lit":
            options = [[("lit", value)]]
        elif kind == "range":
            options = [[("glob", "{}")]]
        elif kind == "param":
            options = _param(value, ctx, subs)
        elif kind == "sub":
            options = _subst(value, ctx, subs)
        else:
            options = [[ANY]]
        alts = [a + o for a in alts for o in options]
        if len(alts) > MAX_CANDIDATES:
            alts = [_common_start(alts)]
    return [_merge(a) for a in alts] or [()]


def _common_start(cands: list) -> list:
    """One candidate for too many: the text they all start with, then an unknown."""
    starts = [cand[0][1] if (cand := _merge(c)) and cand[0][0] == "lit" else "" for c in cands]
    return [("lit", os.path.commonprefix(starts)), ANY]


def expand_segs(segs: list, ctx: Ctx, subs: list) -> list[tuple]:
    """Every candidate a word could expand to (see the module docstring)."""
    out = [c for word in _brace_words(segs) for c in _expand_word(word, ctx, subs)]
    return out if len(out) <= MAX_CANDIDATES * 2 else [_merge(_common_start(out))]


def _assigned(segs: list, ctx: Ctx, subs: list) -> Value:
    """The values an assignment gives: one word, or every element of a=(...)."""
    if not segs or segs[0][0] != "array":
        return expand_segs(segs, ctx, subs)
    out: Value = []
    for kind, word in tokenize(segs[0][1]):
        if kind == "word":
            if word[0][0] == "lit" and not word[0][2]:  # type: ignore[index]
                word = [("lit", re.sub(r"^\[[^\]]*\]=", "", word[0][1]), False), *word[1:]]  # type: ignore[index]
            out += expand_segs(word, ctx, subs)  # type: ignore[arg-type]
    return out or [()]


def word_text(segs: list) -> str:
    """The word as typed, quotes removed, expansions left as written ($X stays $X)."""
    out = []
    for kind, value, _ in segs:
        if kind == "lit":
            out.append(value)
        elif kind == "param":
            out.append("${" + value + "}")
        elif kind == "sub":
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
    alts: list[str] = field(default_factory=list)  # Hermes directories it may run in instead of cwd
    shell_alts: list[str] = field(default_factory=list)  # the same for shell_cwd
    stdin: list[str] = field(default_factory=list)  # heredoc and here-string text it reads
    piped: bool = False                       # reads the output of another command
    unclear: bool = False                     # what it runs can't be told from the line

    @property
    def name(self) -> str:
        """The program's name; $VENV/bin/python counts as python."""
        if not self.argv or len(self.argv[0]) != 1 or not self.argv[0][0]:
            return ""
        kind, text = self.argv[0][0][-1]
        return posixpath.basename(text) if kind == "lit" and (self.known[0] or "/" in text) else ""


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
    "xargs": {"-a", "-E", "-I", "-L", "-n", "-P", "-s", "-d", "--arg-file", "--delimiter", "--max-args",
              "--max-procs", "--max-chars"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
}
_DIR_OPTS = {"-C", "--chdir", "-D", "--directory", "--work-tree", "--git-dir", "--working-directory", "-w",
             "--workdir"}


def _shell_operand(texts: list[str], j: int) -> tuple[bool, int]:
    """Read a shell's options from index j: (whether -c was given, index of the first word after them)."""
    script = False
    while j < len(texts) and texts[j][:1] in ("-", "+") and texts[j] not in ("-", "--"):
        t = texts[j]
        script = script or bool(re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", t))
        j += 2 if re.fullmatch(r"[-+][A-Za-z]*[oO]|--rcfile|--init-file", t) else 1
    return script, j + (j < len(texts) and texts[j] in ("-", "--"))


def _dash_c(words: list[list], texts: list[str], j: int) -> list | None:
    """The command string given to su, runuser, flock and script: -c X, -cX, --command X, --command=X."""
    for k in range(j, len(words)):
        t = texts[k]
        if re.fullmatch(r"-[A-Za-z]*c|--command", t):
            return words[k + 1] if k + 1 < len(words) else None
        if t.startswith("--command="):
            return _value_after_equals(words[k])
        if t.startswith("-c") and words[k][0][0] == "lit" and words[k][0][1].startswith("-c"):
            return [("lit", words[k][0][1][2:], words[k][0][2]), *words[k][1:]]
    return None


class _Unwrapper:
    """Strip wrapper commands off a word list, remembering directory flags and nested scripts."""

    def __init__(self, words: list[list], texts: list[str], known: list[bool]):
        self.words, self.texts, self.known = words, texts, known
        self.dirs: list[list] = []
        self.scripts: list[list] = []   # segs of strings to read as commands (bash -c, eval, env -S)
        self.stdin_args = False
        self.same_shell = False         # eval: a cd or an assignment in the script lasts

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
                script, j = _shell_operand(self.texts, j)
                if script and j < len(self.words):
                    self.scripts.append(self.words[j])
                    return -1
                return i
            if name == "eval":
                joined = [("lit", " ".join(self.texts[i + 1:]), True)]
                if all(self.known[i + 1:]):
                    self.scripts.append(joined)
                    self.same_shell = True
                    return -1
                return i
            if name in ("su", "runuser", "flock", "script") and (segs := _dash_c(self.words, self.texts, i + 1)):
                self.scripts.append(segs)
                return -1 if name in ("su", "runuser") else i
            if name == "trap" and i + 2 < len(self.words) and self.texts[i + 1] not in ("-", "", "-l", "-p"):
                self.scripts.append(self.words[i + 1])  # runs later, from this shell
                return -1
            if name == "watch":
                j = i + 1
                while j < len(self.words) and self.texts[j].startswith("-"):
                    j += 2 if self.texts[j] in ("-n", "--interval") else 1
                if j < len(self.words) and all(self.known[j:]):  # watch gives its words to sh -c
                    self.scripts.append([("lit", " ".join(self.texts[j:]), True)])
                    return -1
                i = j
                continue
            return i
        return i

    def _skip_opts(self, j: int, name: str) -> int:
        takes = _WRAPPER_VALUE_OPTS[name]
        while j < len(self.words):
            t = self.texts[j]
            if name == "env" and (t == "-" or _ASSIGN.match(t)):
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
            elif not t.startswith("--"):  # -nu bob: the last letter of a group may take the next word
                valued = [k for k, c in enumerate(t[1:], 1) if "-" + c in takes]
                j += bool(valued) and valued[0] == len(t) - 1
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


def _go(ctx: Ctx, bases: list[str | None], cands: list[tuple]) -> tuple[str | None, list[str]]:
    """Where `cd X` or `-C X` leads from any of bases: (directory or None if not known, other Hermes
    directories it could be)."""
    found: list[str | None] = []
    for base in bases:
        for cand in cands:
            text = literal(cand)
            if text is None and names_nothing(cand):
                found.append(None)
                continue
            if not cand or cand[0][0] == "lit" and cand[0][1].startswith("/") or cand[0] == ANY:
                full = normalise(cand)
            elif base is None:
                found.append(None)
                continue
            else:
                full = normalise((("lit", base.rstrip("/") + "/"), *cand))
            path = literal(full)
            if path is None and pattern(full).fullmatch(ctx.hermes_home):
                path = ctx.hermes_home  # a wildcard that could be the Hermes home: assume it is
            found.append(path)
    hermes = list(dict.fromkeys(d for d in found if d is not None and ctx.in_hermes(d)))
    if hermes:
        return hermes[0], hermes[1:]
    return found[0] if len(cands) == 1 else None, []


def parse(command: str, ctx: Ctx) -> list[Cmd]:
    """Every simple command in a line, nested ones (bash -c, $(...), eval) included. Afterwards ctx holds
    the directory the shell ends in. Raises ValueError for a line bash itself would find incomplete."""
    out: list[Cmd] = []
    _parse_into(command, ctx, out)
    return out


def _leading_keywords(words: list[list]) -> list[str]:
    out = []
    for w in words:
        if len(w) != 1 or w[0][0] != "lit" or w[0][2]:
            break
        if w[0][1] in _KEYWORDS:
            out.append(w[0][1])
            continue
        if w[0][1] in _OPENERS:
            out.append(w[0][1])
        break
    return out


def _parse_into(command: str, ctx: Ctx, out: list[Cmd]) -> None:
    if ctx.depth > MAX_DEPTH:
        raise ValueError("nested too deeply")
    toks = tokenize(command.replace("\r", ""))
    saved: list[tuple[Ctx, int]] = []
    cur: list = []
    redirects: list[tuple[str, list]] = []
    pending: str | None = None
    before, nested, cases = "\n", 0, 0  # the operator before this command; open if/for/case blocks; open cases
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
        words = _leading_keywords(cur)
        nested += sum(w in _OPENERS for w in words) - sum(w in _CLOSERS for w in words)
        cases += ("case" in words) - ("esac" in words)
        ctx.cond = nested > 0 or before in ("&&", "||")
        ctx.sub = before in ("|", "|&") or val in ("|", "|&", "&")
        piped = before in ("|", "|&")
        ctx.fed = ctx.fed or piped and bool(words or (val == "(" and not cur))
        if cur or redirects:
            _simple(cur, redirects, ctx, out, piped=piped or ctx.fed)
        cur, redirects = [], []
        if val != "&&":
            ctx.alts = list(dict.fromkeys(ctx.alts + ctx.pending))
            ctx.pending = []
            if len(ctx.alts) > MAX_ALTS:
                raise ValueError("too many possible directories")
        if val == "(":
            saved.append((ctx.copy(), cases))
        elif val == ")" and saved and saved[-1][1] == cases:  # else it ends a case pattern: `a)`
            ctx.restore(saved.pop()[0])
        before = val  # type: ignore[assignment]


def _split_words(words: list[list], ctx: Ctx, subs: list) -> list[list]:
    """Bash splits an unquoted $X at spaces: with C="rm -rf", `$C x` is three words."""
    out: list[list] = []
    for w in words:
        if len(w) == 1 and w[0][0] in ("param", "sub") and not w[0][2]:
            cands = expand_segs(w, ctx, subs)
            text = literal(cands[0]) if len(cands) == 1 else None
            if text is not None and re.search(r"\s", text.strip()):
                out += [[("lit", part, True)] for part in text.split()]
                continue
        out.append(w)
    return out


def _simple(words: list[list], redirects: list, ctx: Ctx, out: list[Cmd], piped: bool = False) -> None:
    subs: list[str] = []
    while words and words[0] and words[0][0][0] == "lit" and not words[0][0][2] and len(words[0]) == 1 \
            and words[0][0][1] in _KEYWORDS | {"function"}:
        words = words[2:] if words[0][0][1] == "function" else words[1:]
    # leading NAME=value assignments; with nothing after them they last, and each one sees those before it
    count = next((k for k, w in enumerate(words) if not (w and w[0][0] == "lit" and not w[0][2] and
                                                         _ASSIGN.match(w[0][1]))), len(words))
    lasting = count == len(words)
    prefix: dict[str, Value] = {}  # the values by name, for D=x bash -c 'echo $D'
    for w in words[:count]:
        m, value = _ASSIGN.match(w[0][1]), _value_after_equals(w) or []
        prefix[m.group(1)] = values = _assigned(value, ctx, subs)  # type: ignore[union-attr]
        if lasting:
            array = bool(m.group(2)) or bool(value) and value[0][0] == "array"  # type: ignore[union-attr]
            ctx.assign(m.group(1), values, bool(m.group(3) or m.group(2)), array)  # type: ignore[union-attr]
    words = words[count:]
    red, stdin = [], []
    for op, target in redirects:
        if op == "<<":
            body, quoted = target[0][1]
            stdin.append(body)
            subs += [] if quoted else _body_subs(body)
            red.append((op, None))
            continue
        cands = expand_segs(target, ctx, subs)
        if op == "<<<":
            stdin += [render(c) for c in cands]
        red.append((op, None if op == "<<<" else cands))

    def command(argv: list, texts: list[str], known: list[bool], kind: str, **extra) -> Cmd:
        fields = {"alts": list(ctx.alts), "cwd": ctx.cwd, **extra}
        cmd = Cmd(argv, texts, known, red, shell_cwd=ctx.cwd, prefix_env=list(prefix),
                  shell_alts=list(ctx.alts), stdin=stdin, piped=piped, kind=kind, **fields)
        out.append(cmd)
        return cmd

    if not words:
        if red:
            command([], [], [], "assign", prefix_env=[])
        _nested(subs, ctx, out)
        return
    words = _split_words(words, ctx, subs)
    argv = [expand_segs(w, ctx, subs) for w in words]
    texts = [render(c[0]) if len(c) == 1 else "*" for c in argv]
    known = [len(c) == 1 and literal(c[0]) is not None for c in argv]
    unwrap = _Unwrapper(words, texts, known)
    start = unwrap.run()
    for j in range(max(start, 0) + 1, len(words)):  # a shell behind some other launcher: flock F bash -c '...'
        if start >= 0 and known[j] and posixpath.basename(texts[j]) in SHELLS:
            inner_shell = _Unwrapper(words[j:], texts[j:], known[j:])
            inner_shell.run()
            unwrap.scripts += inner_shell.scripts
    for segs in unwrap.scripts:
        script_cands = expand_segs(segs, ctx, subs)
        script = literal(script_cands[0]) if len(script_cands) == 1 else None
        if script is None:
            command(argv, texts, known, "unknown", unclear=True)
            continue
        inner = _read_script(script, ctx, out, prefix, piped)
        if unwrap.same_shell and not (ctx.cond or ctx.sub):
            ctx.restore(inner)
        elif unwrap.same_shell:
            ctx.alts += [d for d in (inner.cwd, *inner.alts) if d is not None and ctx.in_hermes(d)]
    if unwrap.stdin_args and (unwrap.scripts or start >= len(words)):  # xargs env, xargs sh -c '{}'
        command(argv, texts, known, "unknown", unclear=True)
    if start < 0:
        if red:
            command([], [], [], "assign", prefix_env=[])
        _nested(subs, ctx, out)
        return
    dirs = [expand_segs(d, ctx, subs) for d in unwrap.dirs]
    argv, texts, known = argv[start:], texts[start:], known[start:]
    words = words[start:]
    cwd, alts = ctx.cwd, list(ctx.alts)
    name = posixpath.basename(texts[0]) if texts and known[0] else ""
    flagged, used = _dir_flags(name, words, texts)
    dirs += [expand_segs(d, ctx, subs) for d in flagged]
    for d in dirs:
        cwd, alts = _go(ctx, [cwd, *alts], d)
    values = [expand_segs(v, ctx, subs) for w in words[1:] if (v := _value_after_equals(w)) is not None]
    cmd = command(argv, texts, known, "cmd", cwd=cwd, alts=alts, dirs=dirs, values=values,
                  stdin_args=unwrap.stdin_args)
    cmd.core = [t for k, t in enumerate(texts) if k not in used]
    if not texts:
        cmd.kind = "assign"
    elif not cmd.name:
        cmd.kind, cmd.unclear = "unknown", True
    elif name in ("cd", "pushd", "popd"):
        cmd.kind = "cd"
        _change_dir(name, argv[1:], texts[1:], ctx)
    elif name in ("export", "declare", "typeset", "local", "readonly"):
        for w in words[1:]:
            if w and w[0][0] == "lit" and (m := _ASSIGN.match(w[0][1])):
                value = _value_after_equals(w) or []
                ctx.assign(m.group(1), _assigned(value, ctx, []), bool(m.group(3)), bool(value) and value[0][0] == "array")
    elif name in ("for", "select") and len(texts) > 1:
        ctx.assign(texts[1], [c for cands in argv[3:] for c in cands] or [(ANY,)])
    elif name == "set":
        operands = argv[_shell_operand(texts, 1)[1]:]
        if operands:
            for k, cands in enumerate(operands, 1):
                ctx.assign(str(k), cands)
            for every in "@*":
                ctx.assign(every, [c for cands in operands for c in cands])
    elif name in ("read", "mapfile", "readarray", "getopts", "printf"):
        for before, t in zip(texts, texts[1:], strict=False):
            if _NAME.fullmatch(t) and (name != "printf" or before == "-v"):
                ctx.assign(t, [(ANY,)])
    elif name == "alias" and len(texts) > 1:
        cmd.unclear = True
    elif name in SHELLS:
        _, operand = _shell_operand(texts, 1 + (name == "busybox"))
        if operand >= len(texts) or texts[operand] in ("/dev/stdin", "/dev/fd/0") or \
                any(re.fullmatch(r"-[a-z]*s[a-z]*", t) for t in texts[1:operand]):  # it reads commands from stdin
            for body in stdin:
                _read_script(body, ctx, out, prefix)
            cmd.unclear = not stdin and (piped or any(op == "<" for op, _ in red))
    _nested(subs, ctx, out)


def _read_script(text: str, ctx: Ctx, out: list[Cmd], env: dict[str, Value], fed: bool = False) -> Ctx:
    """Read text as the commands of a shell started here; return the state it ends in."""
    inner = ctx.copy()
    inner.depth += 1
    inner.fed = inner.fed or fed
    inner.vars.update(env)
    _parse_into(text, inner, out)
    return inner


def _nested(subs: list[str], ctx: Ctx, out: list[Cmd]) -> None:
    for inner_text in dict.fromkeys(subs):
        inner = ctx.copy()
        inner.depth += 1
        _parse_into(inner_text, inner, out)


def _change_dir(name: str, args: list[list[tuple]], texts: list[str], ctx: Ctx) -> None:
    while texts and texts[0] in ("-L", "-P", "-e", "-@", "--"):
        args, texts = args[1:], texts[1:]
    prev, here = ctx.cwd, [ctx.cwd, *ctx.alts]
    others: list[str] = []
    if name == "popd":
        new = ctx.stack.pop() if ctx.stack else None
    elif not args:
        new, others = _go(ctx, here, ctx.lookup("HOME") or [(ANY,)]) if name == "cd" else (None, [])
    elif texts[0] == "-":
        new = ctx.oldpwd
    elif name == "pushd" and re.fullmatch(r"[+-]\d+", texts[0]):
        new = None
    else:
        new, others = _go(ctx, here, args[0])
    if ctx.sub:  # a pipeline or background job has a shell of its own; be careful and keep both readings
        ctx.alts += [d for d in [new, *others] if d is not None and ctx.in_hermes(d)]
        return
    ctx.cwd, ctx.alts = new, others
    if ctx.cond or new is None or not os.path.isdir(new):  # it may not run, or fail: still in the old place
        ctx.pending += [d for d in here if d is not None and d != new and ctx.in_hermes(d)]
    if name == "pushd":
        ctx.stack.append(prev)
    ctx.oldpwd = prev
