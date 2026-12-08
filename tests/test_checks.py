import json
import os

import pytest

from conftest import BROKEN, TEMPLATE, make_home
from ops_guard import checks


def ids(findings):
    return {f.id for f in findings}


def write_home(home, config_text, env_text="", mode=0o600):
    (home / "config.yaml").write_text(config_text)
    (home / ".env").write_text(env_text)
    os.chmod(home / ".env", mode)
    return checks.run_checks(checks.load_home(home))


def test_production_template_is_clean(tmp_path):
    home = make_home(TEMPLATE, tmp_path / "h", ".env.example")
    assert checks.run_checks(checks.load_home(home)) == []


def test_broken_home_reports_every_problem(tmp_path):
    home = make_home(BROKEN, tmp_path / "h", mode=0o644)
    found = ids(checks.run_checks(checks.load_home(home)))
    expected = {"OG002", "OG003", "OG004", "OG005", "OG006", "OG007", "OG008", "OG009", "OG011", "OG012"}
    if os.name == "posix":
        expected.add("OG010")
    assert found == expected


def test_findings_never_contain_secret_values(tmp_path):
    home = make_home(BROKEN, tmp_path / "h")
    dumped = json.dumps([f.as_dict() for f in checks.run_checks(checks.load_home(home))])
    assert "FAKEKEYFORDEMOONLY" not in dumped
    assert "FAKE_TOKEN_FOR_DEMO_ONLY" not in dumped


def test_errors_sort_before_warnings(tmp_path):
    home = make_home(BROKEN, tmp_path / "h")
    sev = [f.severity for f in checks.run_checks(checks.load_home(home))]
    assert sev == sorted(sev, key=checks.SEVERITY_ORDER.get)


def test_missing_config_is_an_error(tmp_path):
    found = checks.run_checks(checks.load_home(tmp_path))
    assert [f.id for f in found] == ["OG001"]


def test_unparseable_config_is_an_error(tmp_path):
    (tmp_path / "config.yaml").write_text("model: [unclosed\n")
    assert "OG001" in ids(checks.run_checks(checks.load_home(tmp_path)))


@pytest.mark.parametrize("mode_line", ["mode: off", "mode: 'off'", "mode: OFF", "mode: false"])
def test_approvals_off_in_any_spelling(tmp_path, mode_line):
    assert "OG006" in ids(write_home(tmp_path, f"approvals:\n  {mode_line}\n"))


def test_approvals_manual_is_fine(tmp_path):
    assert "OG006" not in ids(write_home(tmp_path, "approvals:\n  mode: manual\n"))


def test_references_are_not_secrets(tmp_path):
    cfg = 'mcp_servers:\n  x:\n    env: {API_TOKEN: "${MY_TOKEN}"}\n    headers: {Authorization: "Bearer ${MY_TOKEN}"}\n'
    assert ids(write_home(tmp_path, cfg, "MY_TOKEN=abc\n")) == set()


def test_literal_bearer_header_is_a_secret(tmp_path):
    found = write_home(tmp_path, 'mcp_servers:\n  x:\n    headers: {Authorization: "Bearer abc123def456"}\n')
    leak = [f for f in found if f.id == "OG003"]
    assert leak and "mcp_servers.x.headers.Authorization" in leak[0].detail


def test_empty_secret_fields_are_fine(tmp_path):
    assert ids(write_home(tmp_path, 'auxiliary:\n  compression:\n    api_key: ""\n')) == set()


def test_global_allowlist_covers_platforms(tmp_path):
    found = write_home(tmp_path, "terminal: {backend: docker}\n",
                       "TELEGRAM_BOT_TOKEN=x\nSLACK_BOT_TOKEN=y\nGATEWAY_ALLOWED_USERS=1,2\n")
    assert ids(found) == set()


def test_platform_without_allowlist(tmp_path):
    found = write_home(tmp_path, "terminal: {backend: docker}\n", "SLACK_BOT_TOKEN=y\n")
    assert ids(found) == {"OG005"}


def test_local_backend_only_flagged_with_gateway(tmp_path):
    assert ids(write_home(tmp_path, "terminal: {backend: local}\n")) == set()
    assert "OG007" in ids(write_home(tmp_path, "terminal: {backend: local}\n", "TELEGRAM_BOT_TOKEN=x\nTELEGRAM_ALLOWED_USERS=1\n"))


def test_context_length_boundary(tmp_path):
    assert "OG002" in ids(write_home(tmp_path, "model: {context_length: 63999}\n"))
    assert "OG002" not in ids(write_home(tmp_path, "model: {context_length: 64000}\n"))


def test_variable_from_process_environment_counts(tmp_path, monkeypatch):
    cfg = 'mcp_servers:\n  x:\n    headers: {Authorization: "Bearer ${OPS_TEST_ONLY_VAR}"}\n'
    assert "OG011" in ids(write_home(tmp_path, cfg))
    monkeypatch.setenv("OPS_TEST_ONLY_VAR", "set")
    assert "OG011" not in ids(write_home(tmp_path, cfg))


def test_parse_env_handles_quotes_comments_export():
    env = checks.parse_env('# c\nexport A=1\nB="two words"\nC=\'3\'\nnot a line\n')
    assert env == {"A": "1", "B": "two words", "C": "3"}


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX only")
def test_env_permissions(tmp_path):
    assert "OG010" in ids(write_home(tmp_path, "{}\n", mode=0o640))
    assert "OG010" not in ids(write_home(tmp_path, "{}\n", mode=0o600))
