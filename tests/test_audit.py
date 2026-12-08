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
