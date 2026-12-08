import json

from conftest import BROKEN, TEMPLATE, make_home
from hermes_ops.cli import main


def test_check_template_with_example_env(capsys):
    assert main(["check", str(TEMPLATE), "--env-file", str(TEMPLATE / ".env.example")]) == 0


def test_check_broken_fails_and_json(tmp_path, capsys):
    home = make_home(BROKEN, tmp_path / "h")
    assert main(["check", str(home), "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["counts"]["error"] >= 4


def test_strict_fails_on_warnings(tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    (home / "config.yaml").write_text("security: {allow_private_urls: true}\n")
    assert main(["check", str(home)]) == 0
    assert main(["check", str(home), "--strict"]) == 1


def test_freeze_and_audit_commands(tmp_path, capsys):
    home = tmp_path / "h"
    assert main(["freeze", "on", "--reason", "window", "--home", str(home)]) == 0
    assert main(["freeze", "status", "--home", str(home)]) == 0
    assert "ON: window" in capsys.readouterr().out
    assert main(["freeze", "off", "--home", str(home)]) == 0
    assert main(["audit", "tail", "--home", str(home)]) == 0
    out = capsys.readouterr().out
    assert "freeze_on" in out and "freeze_off" in out


def test_skills_lint_command(capsys):
    assert main(["skills", "lint"]) == 0
    assert "0 problem(s)" in capsys.readouterr().out


def test_demo_runs_clean(capsys):
    assert main(["demo"]) == 0
    out = capsys.readouterr().out
    assert "everything behaved as expected" in out
    assert "FAKEKEYFORDEMOONLY hermes doctor" not in out.split("5. Audit log")[1]
