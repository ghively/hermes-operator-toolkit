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


# --- .env values read the way python-dotenv reads them -------------------------------------------------

def test_parse_env_comments_and_quotes():
    env = checks.parse_env("A=true # temp\nB=x#y\nC=\"a # b\" # c\nD='q' # c\nE= # later\nF=\n")
    assert env == {"A": "true", "B": "x#y", "C": "a # b", "D": "q", "E": "# later", "F": ""}


def test_allow_all_with_a_trailing_comment_is_found(tmp_path):
    assert "OG004" in ids(write_home(tmp_path, "{}\n", "GATEWAY_ALLOW_ALL_USERS=true # temp\n"))


@pytest.mark.parametrize("line", ["TELEGRAM_ALLOWED_USERS=*", "TELEGRAM_ALLOWED_USERS=1, *", "GATEWAY_ALLOWED_USERS='*'"])
def test_star_in_an_allowlist_lets_everyone_in(tmp_path, line):
    found = [f for f in write_home(tmp_path, "terminal: {backend: docker}\n", f"TELEGRAM_BOT_TOKEN=x\n{line}\n") if f.id == "OG004"]
    assert found and line.split("=")[0] in found[0].detail


@pytest.mark.parametrize("value", ["", " # later", "''", " , "])
def test_an_empty_allowlist_is_no_allowlist(tmp_path, value):
    found = write_home(tmp_path, "terminal: {backend: docker}\n", f"TELEGRAM_BOT_TOKEN=x\nTELEGRAM_ALLOWED_USERS={value}\n")
    assert ids(found) == {"OG005"}


# --- bad input is reported, never raised -----------------------------------------------------------------

@pytest.mark.parametrize("raw", [b"a: \xff\xfe\n", b"a: 2026-13-45\n", b"a: [\n", b"- 1\n", b"5\n"])
def test_unreadable_config_is_reported(tmp_path, raw):
    (tmp_path / "config.yaml").write_bytes(raw)
    assert ids(checks.run_checks(checks.load_home(tmp_path))) == {"OG001"}


def test_config_or_env_that_is_a_folder_is_reported(tmp_path):
    (tmp_path / "config.yaml").mkdir()
    (tmp_path / ".env").mkdir()
    found = checks.run_checks(checks.load_home(tmp_path))
    assert [f.id for f in found] == ["OG001", "OG001"]


def test_env_with_odd_bytes_is_still_checked(tmp_path):
    (tmp_path / "config.yaml").write_text("{}\n")
    (tmp_path / ".env").write_bytes(b"\xef\xbb\xbfGATEWAY_ALLOW_ALL_USERS=true\nNAME=caf\xe9\n")
    (tmp_path / ".env").chmod(0o600)
    assert ids(checks.run_checks(checks.load_home(tmp_path))) == {"OG004"}


@pytest.mark.parametrize("plugins", ["{enabled: 5}", "{enabled: x, disabled: x}", "{enabled: [{a: 1}], disabled: [{a: 1}]}", "[a]", "5"])
def test_odd_plugin_lists_do_not_raise(tmp_path, plugins):
    assert "OG009" not in ids(write_home(tmp_path, f"plugins: {plugins}\n"))


def test_mixed_plugin_lists_are_compared(tmp_path):
    assert "OG009" in ids(write_home(tmp_path, "plugins: {enabled: [a, 1, {b: 2}], disabled: [1, a]}\n"))


def test_a_config_that_contains_itself(tmp_path):
    assert "OG003" in ids(write_home(tmp_path, "x: &x\n  y: *x\n  password: hunter2\n"))


# --- what counts as a secret, a context length and an unset variable -----------------------------------

@pytest.mark.parametrize("cfg", [
    "x: {api_keys: [sk-or-v1-abcdef123456]}", "x: {api_keys: [plain]}", "x: {openrouter_key: sk-or-v1-abcdef123456}",
    "x: {args: [--api-key, hunter2]}", "x: {args: [--api-key=hunter2]}", "x: {headers: {Authorization: Basic aHVudGVy}}",
    "x: {password: 123456}", "x: {api_key: 'sk-real${HOME}'}",
])
def test_literal_secrets_are_found(tmp_path, cfg):
    assert "OG003" in ids(write_home(tmp_path, cfg + "\n"))


@pytest.mark.parametrize("cfg", [
    "x: {eos_token: 2, max_tokens: 4096}", "x: {args: [--api-key, '${HOME}']}", "x: {args: ['--token=${HOME}', --port, '80']}",
    "x: {api_key: '${HOME}'}", "x: {headers: {Authorization: 'Basic ${HOME}'}}", "x: {secret: '${HOME}:${HOME}'}",
    "x: {model: sk-learn-helper}", "x: {api_key_env: OPENROUTER_API_KEY}", "x: {password: ''}", "x: {password: false}",
    "x: {require_authorization: 'yes'}",
])
def test_references_and_look_alikes_are_not_secrets(tmp_path, cfg):
    assert ids(write_home(tmp_path, cfg + "\n")) == set()


@pytest.mark.parametrize(("value", "low"), [("'32000'", True), ("32e3", True), ("32000.0", True), ("'128000'", False),
                                            ("auto", False), ("true", False), ("[1]", False)])
def test_context_length_in_other_spellings(tmp_path, value, low):
    assert ("OG002" in ids(write_home(tmp_path, f"model: {{context_length: {value}}}\n"))) is low


@pytest.mark.parametrize("ref", ["${ops_lower_case}", "${env:OPS_NOT_SET}", "${OPS_NOT_SET:-hunter2}"])
def test_unset_variables_in_other_spellings(tmp_path, ref):
    found = [f for f in write_home(tmp_path, f"x: '{ref}'\n") if f.id == "OG011"]
    assert found and "hunter2" not in found[0].detail


def test_references_to_other_secret_stores_are_not_unset_variables(tmp_path):
    assert ids(write_home(tmp_path, "x: '${bitwarden:ITEM}'\ny: '${env:HOME}'\n")) == set()
