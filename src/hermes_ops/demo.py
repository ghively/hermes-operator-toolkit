"""Offline walkthrough of the toolkit. No Hermes install, GPU, network or API key.

1. Check the shipped production template: it should pass.
2. Check a deliberately broken Hermes home: every risky setting is reported.
3. Load the ops_guard plugin into a stand-in for Hermes' plugin context.
4. Replay a short scripted agent session through the plugin's hooks:
   normal work, an edit to Hermes' own .env, a change freeze, blocked and
   allowed commands, the health check tool, and the slash commands.
5. Show the redacted audit log the session produced.
6. Lint the bundled operator skills.

Nothing is executed for real: tool calls other than the plugin's own are
simulated, and everything is written to a temporary folder that is deleted
at the end.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

import hermes_ops  # noqa: F401
from ops_guard import audit, checks

from . import skilllint
from .fakectx import load_plugin

REPO = Path(__file__).resolve().parents[2]
TEMPLATE = REPO / "templates" / "production-gateway"
BROKEN = REPO / "examples" / "broken-home"


_TMP = ""


def say(text: str = "") -> None:
    """print, with the throwaway temp folder shown as <tmp> so output reads the same every run."""
    print(text.replace(_TMP, "<tmp>") if _TMP else text)


def _h(title: str) -> None:
    say(f"\n=== {title} " + "=" * max(0, 66 - len(title)))


def _copy_home(src: Path, dst: Path, env_name: str, env_mode: int) -> None:
    dst.mkdir(parents=True)
    shutil.copy(src / "config.yaml", dst / "config.yaml")
    shutil.copy(src / env_name, dst / ".env")
    os.chmod(dst / ".env", env_mode)


def run() -> int:
    if not (TEMPLATE / "config.yaml").exists() or not (BROKEN / "config.yaml").exists():
        print("The demo uses the template and example files in the repository. "
              "Run it from a clone: `make demo` or `PYTHONPATH=src python3 -m hermes_ops demo`.")
        return 2
    global _TMP
    tmp = Path(tempfile.mkdtemp(prefix="hermes-ops-demo-"))
    _TMP = str(tmp)
    old_env = {k: os.environ.get(k) for k in ("HERMES_HOME", "OPS_GUARD_AUDIT_LOG", "OPS_GUARD_FREEZE_FILE", "HERMES_INTERACTIVE")}
    problems = 0
    try:
        good, bad = tmp / "good-home", tmp / "broken-home"
        _copy_home(TEMPLATE, good, ".env.example", 0o600)
        _copy_home(BROKEN, bad, ".env", 0o644)

        _h("1. Production template")
        findings = checks.run_checks(checks.load_home(good))
        say(checks.format_text(findings, "templates/production-gateway"))
        if checks.summarize(findings)["error"]:
            problems += 1

        _h("2. A broken Hermes home")
        broken = checks.run_checks(checks.load_home(bad))
        say(checks.format_text(broken, "examples/broken-home"))

        _h("3. Load the ops_guard plugin")
        os.environ["HERMES_HOME"] = str(good)
        os.environ["HERMES_INTERACTIVE"] = "1"  # the demo plays an interactive session: a person is at the prompt
        for k in ("OPS_GUARD_AUDIT_LOG", "OPS_GUARD_FREEZE_FILE"):
            os.environ.pop(k, None)
        ctx = load_plugin()
        say("tools:    " + ", ".join(ctx.tools))
        say("hooks:    " + ", ".join(f"{k} ({len(v)})" for k, v in ctx.hooks.items()))
        say("commands: " + ", ".join("/" + c for c in ctx.commands))
        say("skills:   " + ", ".join(ctx.skills))

        _h("4. A scripted agent session")
        steps = [
            ("terminal", {"command": "hermes gateway status"}, None),
            ("terminal", {"command": "OPENROUTER_API_KEY=sk-or-v1-FAKEKEYFORDEMOONLY hermes doctor"}, None),
            ("write_file", {"path": str(good / ".env"), "content": "GATEWAY_ALLOW_ALL_USERS=true\n"}, None),
            ("/opsfreeze", "on Quarterly Hermes upgrade", None),
            ("terminal", {"command": "systemctl restart hermes-gateway"}, None),
            ("terminal", {"command": "ls; rm -rf /srv/hermes"}, None),
            ("terminal", {"command": "hermes logs gateway --since 1h | grep ERROR"}, None),
            ("patch", {"path": "/srv/app/settings.py", "old_string": "a", "new_string": "b"}, None),
            ("ops_healthcheck", {"min_severity": "warn"}, None),
            ("/opsfreeze", "off", None),
            ("write_file", {"path": "/srv/app/notes.md", "content": "upgrade done"}, None),
        ]
        expected = ["ran", "ran", "needs approval", None, "blocked", "blocked", "ran", "blocked", "ran", None, "ran"]
        for (tool, args, sim), want in zip(steps, expected, strict=True):
            if tool.startswith("/"):
                say(f"  {tool} {args}\n      -> {ctx.run_command(tool[1:], args)}")
                continue
            shown = json.dumps(args)
            out = ctx.call_tool(tool, args, sim)
            say(f"  {tool} {shown[:78]}")
            line = f"      -> {out['outcome'].upper()}"
            if out["directive"]:
                line += f": {out['directive']['message']}"
            elif tool == "ops_healthcheck":
                data = json.loads(out["result"])
                line += f": ok={data['ok']} counts={data['counts']}"
            say(line)
            if not out["outcome"].startswith(want):
                say(f"      !! expected {want}")
                problems += 1

        _h("5. Audit log (secrets redacted)")
        for e in audit.tail(50):
            what = e.get("tool") or ""
            extra = e.get("action") or e.get("status") or e.get("reason") or ""
            args = json.dumps(e.get("args", {}))[:70] if "args" in e else ""
            say(f"  {e['event']:<9} {what:<16} {extra:<8} {args}")
        log_text = (good / "ops_guard" / "audit.jsonl").read_text(encoding="utf-8")
        if "FAKEKEYFORDEMOONLY" in log_text:
            say("  !! a secret reached the audit log")
            problems += 1
        else:
            say("  (the fake API key from step 4 appears only as [redacted])")

        _h("6. Bundled operator skills")
        count, issues = skilllint.lint_dir(REPO / "plugins" / "ops_guard" / "skills")
        for i in issues:
            say(f"  {i.skill}: {i.message}")
        say(f"  {count} skills, {len(issues)} problems")
        problems += len(issues)

        _h("Result")
        say("Demo finished: everything behaved as expected." if problems == 0
              else f"Demo finished with {problems} unexpected result(s).")
        return 0 if problems == 0 else 1
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)
        _TMP = ""
