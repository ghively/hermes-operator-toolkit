"""hermes-ops command line.

    hermes-ops check [HERMES_HOME] [--env-file F] [--json] [--strict]
    hermes-ops skills lint [DIR]
    hermes-ops freeze on --reason "..." | off | status   [--home DIR]
    hermes-ops audit tail [-n 20]                         [--home DIR]
    hermes-ops demo
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import hermes_ops  # noqa: F401  (puts the plugin on sys.path when run from a clone)
import ops_guard
from ops_guard import audit, checks, guard, settings

from . import skilllint

DEFAULT_SKILLS = Path(ops_guard.__file__).parent / "skills"


def _use_home(home: str | None) -> None:
    if home:
        os.environ["HERMES_HOME"] = str(Path(home).expanduser())


def cmd_check(ns: argparse.Namespace) -> int:
    home = Path(ns.home).expanduser() if ns.home else settings.hermes_home()
    snap = checks.load_home(home, ns.env_file)
    findings = checks.run_checks(snap)
    counts = checks.summarize(findings)
    if ns.json:
        print(json.dumps({"home": str(home), "counts": counts, "findings": [f.as_dict() for f in findings]}, indent=2))
    else:
        print(checks.format_text(findings, home))
    failed = counts["error"] > 0 or (ns.strict and counts["warn"] > 0)
    return 1 if failed else 0


def cmd_skills(ns: argparse.Namespace) -> int:
    root = Path(ns.dir) if ns.dir else DEFAULT_SKILLS
    count, issues = skilllint.lint_dir(root)
    for i in issues:
        print(f"{i.skill}: {i.message}")
    if count == 0:
        print(f"No SKILL.md files under {root}")
        return 1
    print(f"{count} skill(s) checked, {len(issues)} problem(s)")
    return 1 if issues else 0


def cmd_freeze(ns: argparse.Namespace) -> int:
    _use_home(ns.home)
    if ns.action == "on":
        path = guard.set_freeze(ns.reason or "maintenance window")
        print(f"Change freeze ON ({guard.freeze_reason()}). File: {path}")
    elif ns.action == "off":
        print("Change freeze lifted." if guard.clear_freeze() else "No change freeze was on.")
    else:
        reason = guard.freeze_reason()
        print(f"Change freeze is ON: {reason}" if reason else "No change freeze is on.")
    return 0


def cmd_audit(ns: argparse.Namespace) -> int:
    _use_home(ns.home)
    events, unreadable = audit.read_tail(ns.n)
    if not events and not unreadable and ns.n > 0:
        print(f"No audit events yet ({settings.audit_log()})")
    for e in events:
        print(json.dumps(e))
    if unreadable:
        print(f"{unreadable} of these lines can't be read; look at {settings.audit_log()}", file=sys.stderr)
    return 0


def cmd_demo(ns: argparse.Namespace) -> int:
    from .demo import run

    return run()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hermes-ops", description="Operator tools for Hermes Agent deployments.")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="Check a Hermes home (config.yaml + .env) for risky settings")
    c.add_argument("home", nargs="?", help="Hermes home (default: $HERMES_HOME or ~/.hermes)")
    c.add_argument("--env-file", help="Read this file instead of <home>/.env (e.g. .env.example)")
    c.add_argument("--json", action="store_true", help="Machine-readable output")
    c.add_argument("--strict", action="store_true", help="Exit non-zero on warnings too")
    c.set_defaults(func=cmd_check)

    s = sub.add_parser("skills", help="Skill tools")
    s_sub = s.add_subparsers(dest="skills_cmd", required=True)
    sl = s_sub.add_parser("lint", help="Lint SKILL.md files")
    sl.add_argument("dir", nargs="?", help="Folder of skills (default: the plugin's bundled skills)")
    sl.set_defaults(func=cmd_skills)

    f = sub.add_parser("freeze", help="Start, end or show a change freeze")
    f.add_argument("action", choices=["on", "off", "status"])
    f.add_argument("--reason", help="Shown to the agent when it is blocked")
    f.add_argument("--home", help="Hermes home (default: $HERMES_HOME or ~/.hermes)")
    f.set_defaults(func=cmd_freeze)

    a = sub.add_parser("audit", help="Show the audit log")
    a.add_argument("action", choices=["tail"])
    a.add_argument("-n", type=int, default=20)
    a.add_argument("--home", help="Hermes home (default: $HERMES_HOME or ~/.hermes)")
    a.set_defaults(func=cmd_audit)

    d = sub.add_parser("demo", help="Offline walkthrough: no Hermes install, GPU or API key needed")
    d.set_defaults(func=cmd_demo)
    return p


def main(argv: list[str] | None = None) -> int:
    ns = build_parser().parse_args(argv)
    return ns.func(ns)


if __name__ == "__main__":
    sys.exit(main())
