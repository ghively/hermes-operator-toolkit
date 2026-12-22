import json

import pytest

from ops_guard import audit, settings


@pytest.mark.parametrize("text", [
    "sk-or-v1-abcdefghijk", "sk-ant-api03-abcdefghij", "ghp_abcdefghijklmnop", "xoxb-1234-abcdefgh",
    "123456789:AAEabcdefghijklmn", "Authorization: Bearer abc.def.ghi123",
])
def test_redacts_token_shapes(text):
    out = audit.redact_text(f"before {text} after")
    assert "[redacted]" in out and text not in out


def test_redacts_assignments_but_keeps_the_name():
    assert audit.redact_text("OPENROUTER_API_KEY=sk-x123 hermes doctor") == "OPENROUTER_API_KEY=[redacted] hermes doctor"


def test_redacts_secret_named_fields_recursively():
    out = audit.redact({"path": "/a", "headers": {"Authorization": "x"}, "env": [{"api_key": "y"}], "token": "z"})
    assert out == {"path": "/a", "headers": {"Authorization": "[redacted]"}, "env": [{"api_key": "[redacted]"}],
                   "token": "[redacted]"}


def test_truncates_long_values():
    out = audit.redact({"content": "a" * 1000})["content"]
    assert len(out) < 450 and out.endswith("more chars]")


def test_post_hook_writes_one_line_without_result_text():
    audit.on_post_tool_call(tool_name="terminal", args={"command": "TOKEN=abc ls"}, result="secret output 123",
                            task_id="s1", duration_ms=5)
    lines = settings.audit_log().read_text().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["tool"] == "terminal" and rec["status"] == "ok" and rec["result_chars"] == 17
    assert "secret output" not in lines[0] and "abc" not in lines[0]


def test_error_results_are_marked():
    audit.on_post_tool_call(tool_name="x", args={}, result='{"error": "boom"}')
    assert audit.tail()[-1]["status"] == "error"


def test_disabled_writes_nothing(monkeypatch):
    monkeypatch.setenv("OPS_GUARD_AUDIT", "0")
    audit.write({"event": "x"})
    assert not settings.audit_log().exists()


def test_unwritable_log_never_raises(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("OPS_GUARD_AUDIT_LOG", str(blocker / "sub" / "audit.jsonl"))
    audit.write({"event": "x"})  # parent is a file: must not raise


def test_tail_skips_corrupt_lines():
    p = settings.audit_log()
    p.parent.mkdir(parents=True)
    p.write_text('{"event": "a"}\nnot json\n{"event": "b"}\n')
    assert [e["event"] for e in audit.tail()] == ["a", "b"]


@pytest.mark.parametrize(("text", "secret"), [
    ("curl -H 'X-API-Key: hunter2value' https://example.com", "hunter2value"),
    ("curl -H 'Authorization: Basic aHVudGVyMjpwdw==' https://example.com", "aHVudGVyMjpwdw"),
    ("curl -H \"Authorization: Token hunter2 value\" https://example.com", "hunter2"),
    ('{"api_key": "hunter2value", "a": 1}', "hunter2value"),
    ('{\\"api_key\\": \\"hunter2value\\"}', "hunter2value"),
    ('{"Authorization": "Basic aHVudGVyMjpwdw=="}', "aHVudGVyMjpwdw"),
    ("db:\n  password: hunter2\n  port: 5", "hunter2"),
    ("db:\n  password: 'hunter2 two'\n", "hunter2"),
    ("DB_PASS=hunter2 ./run", "hunter2"),
    ("mysql -u root -phunter2 db", "hunter2"),
    ("sshpass -p hunter2 ssh host", "hunter2"),
    ("curl -su bob:hunter2 https://example.com", "hunter2"),
    ("curl --proxy-user bob:hunter2 https://example.com", "hunter2"),
    ("hf_" + "a1B2" * 8, "a1B2"), ("gsk_" + "a1B2" * 8, "a1B2"), ("glpat-" + "a1B2" * 5, "a1B2"),
    ("AIza" + "a1B2" * 9, "a1B2"), ("github_pat_" + "a1B2" * 8, "a1B2"),
    ("eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl", "c2lnbmF0dXJl"),
    ("-----BEGIN PRIVATE KEY-----\nhunter2\n-----END PRIVATE KEY-----", "hunter2"),
])
def test_redacts_common_formats(text, secret):
    out = audit.redact_text(text)
    assert "[redacted]" in out and secret not in out, out


@pytest.mark.parametrize("text", [
    "mysql -u root -p db", "mysql -h prod --port 3306", "max_tokens: 4096", "curl -fsSL https://example.com/a", "sort -k 2 -u x",
    "docker run -p 80:80 nginx", "2026-01-02 10:30:00 ok", "git push origin main", "the key: is under the mat",
])
def test_redaction_leaves_ordinary_text_alone(text):
    assert audit.redact_text(text) == text


def test_redaction_is_quick_on_long_text():
    import time
    start = time.monotonic()
    for text in ("a-" * 50_000, "x" * 200_000, "curl " * 20_000, "a: " * 50_000, "password " * 20_000):
        audit.redact_text(text)
    assert time.monotonic() - start < 10


def test_freeze_reason_is_redacted_in_the_log():
    from ops_guard import guard
    guard.set_freeze("rotating sk-or-v1-abcdefghijk")
    guard.on_pre_tool_call("write_file", {"path": "/a"})
    text = settings.audit_log().read_text()
    assert "rotating" in text and "abcdefghijk" not in text


@pytest.mark.parametrize("args", [{"path": "~/.hermes/.env", "content": "\ud800"}, {"path": "/a", "content": object()},
                                  {"path": "/a", ("a", "b"): 1}])
def test_odd_arguments_never_raise(args):
    audit.on_post_tool_call(tool_name="write_file", args=args, result="ok")


def test_a_lone_surrogate_does_not_turn_the_guard_off(isolated_env):
    from ops_guard import guard
    d = guard.on_pre_tool_call("write_file", {"path": str(isolated_env / ".env"), "content": "\ud800"})
    assert d["action"] == "approve"
    assert audit.tail()[-1]["action"] == "approve"


def test_tail_shows_a_command_with_a_line_separator():
    audit.write({"event": "a"})
    audit.write({"event": "b", "args": {"command": "ls # \u2028 x"}})
    assert [e["event"] for e in audit.tail()] == ["a", "b"]
    assert audit.tail(0) == [] and audit.tail(-1) == []


def test_cli_says_when_a_line_cannot_be_read(capsys):
    from hermes_ops.cli import main
    audit.write({"event": "a"})
    with open(settings.audit_log(), "a", encoding="utf-8") as fh:
        fh.write("not json\n5\n")
    assert main(["audit", "tail"]) == 0
    out = capsys.readouterr()
    assert '"event": "a"' in out.out and "2 of these lines can't be read" in out.err
    assert main(["audit", "tail", "-n", "0"]) == 0
    assert capsys.readouterr().out == ""
