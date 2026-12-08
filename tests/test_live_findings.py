"""Regression tests for what the first live run on Hermes Agent 0.23.4 found.

1. The manifest must declare PyYAML (Hermes 0.23 ships ruamel.yaml and only installs declared deps).
2. Protected files could be changed through the terminal, V4A patches and execute_code without approval.
3. The freeze blocked a harmless `TZ=... date` read.
4. OG003 flagged a 1Password op:// reference as a literal secret.
"""

import pytest
import yaml

from conftest import REPO
from ops_guard import checks, guard

PLUGIN_DIR = REPO / "plugins" / "ops_guard"


def test_manifest_declares_pyyaml_dependency():
    m = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text())
    deps = m.get("pip_dependencies") or []
    assert any(d.lower().replace("_", "-").startswith("pyyaml") for d in deps)


# --- protected files reached through the shell ------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "cd {home} && cp -p .env .env.bak-test",          # the exact bypass seen in the live test
    "printf 'X=1\\n' >> {home}/.env",
    "echo X=1 >> $HERMES_HOME/.env",
    "sed -i 's/a/b/' {home}/config.yaml",
    "sed 's/a/b/w /tmp/out' {home}/config.yaml",
    "mv {home}/SOUL.md /tmp/x",
    "cd {home}; tee -a auth.json < /dev/null",
    "cat {home}/.env | tee /tmp/leak",
    "cp /tmp/evil.yaml {home}/config.yaml",
    "cd {home} && python3 -c 'open(\".env\",\"a\")'",
    "cd {home} && cat $(echo .env)",
])
def test_shell_edits_of_protected_files_need_approval(isolated_env, cmd):
    d = guard.decide("terminal", {"command": cmd.format(home=isolated_env)})
    assert d and d["action"] == "approve", cmd
    assert d["rule_key"].startswith("ops_guard:protected:terminal:")


def test_shell_edit_uses_workdir(isolated_env):
    d = guard.decide("terminal", {"command": "cp .env .env.bak", "workdir": str(isolated_env)})
    assert d["action"] == "approve"


@pytest.mark.parametrize("cmd", [
    "cd {home} && grep -c '^OPSGUARD_TEST=' .env",
    "cd {home} && cmp .env /tmp/other && echo same",
    "wc -l {home}/.env",
    "grep -c x {home}/config.yaml 2>/dev/null",
    "ls -l {home}/.env",
    "cp .env .env.bak",                                 # not in the Hermes home: some other project's .env
    "cd /srv/app && cp .env.example .env",
    "cat {home}/config.yaml.bak",                       # a different file
    "hermes config show",
    "systemctl restart nginx",                          # no freeze, no protected file: untouched
])
def test_shell_reads_and_other_files_pass(isolated_env, cmd):
    assert guard.decide("terminal", {"command": cmd.format(home=isolated_env)}) is None, cmd


def test_shell_edit_of_protected_file_is_blocked_during_freeze(isolated_env):
    guard.set_freeze("upgrade")
    d = guard.decide("terminal", {"command": f"cd {isolated_env} && cp .env /tmp/x"})
    assert d["action"] == "block" and "upgrade" in d["message"]


# --- V4A patches ---------------------------------------------------------------------------------------

def test_v4a_patch_of_protected_file_needs_approval(isolated_env):
    body = f"*** Begin Patch\n*** Update File: {isolated_env}/config.yaml\n@@\n-a\n+b\n*** End Patch"
    d = guard.decide("patch", {"mode": "patch", "patch": body})
    assert d["action"] == "approve" and d["rule_key"] == "ops_guard:protected:config.yaml"


def test_v4a_move_onto_protected_file_needs_approval(isolated_env):
    body = f"*** Begin Patch\n*** Move File: /tmp/a -> {isolated_env}/.env\n*** End Patch"
    assert guard.decide("patch", {"mode": "patch", "patch": body})["action"] == "approve"


def test_v4a_patch_of_other_files_passes(isolated_env):
    body = "*** Begin Patch\n*** Update File: /srv/app/config.yaml\n@@\n-a\n+b\n*** End Patch"
    assert guard.decide("patch", {"mode": "patch", "patch": body}) is None


# --- execute_code --------------------------------------------------------------------------------------

@pytest.mark.parametrize("code", [
    "import os\nopen(os.path.join(os.environ['HERMES_HOME'], '.env'), 'a').write('X=1')",
    "from hermes_constants import get_hermes_home\n(get_hermes_home() / 'config.yaml').write_text('')",
    "open('{home}/auth.json', 'w')",
])
def test_execute_code_naming_protected_file_needs_approval(isolated_env, code):
    d = guard.decide("execute_code", {"code": code.format(home=isolated_env)})
    assert d and d["action"] == "approve", code


def test_execute_code_without_protected_names_passes(isolated_env):
    assert guard.decide("execute_code", {"code": "open('/srv/app/.env').read()"}) is None
    assert guard.decide("execute_code", {"code": "print(1)"}) is None


# --- freeze allowlist: harmless env prefixes and clock reads -------------------------------------------

@pytest.mark.parametrize("cmd", ["TZ=America/Chicago date '+%Y-%m-%d %H:%M:%S %Z'", "LC_ALL=C ls -la",
                                 "TZ=UTC date", "date", "uname -a"])
def test_freeze_allows_locale_prefixes_and_clock_reads(cmd):
    guard.set_freeze("x")
    assert guard.decide("terminal", {"command": cmd}) is None, cmd


@pytest.mark.parametrize("cmd", ["PATH=/tmp/evil ls", "LD_PRELOAD=/tmp/x.so cat /etc/hosts", "TZ=UTC touch /tmp/x",
                                 "date -s '2020-01-01'", "date --set=now", "TZ=$(id) date"])
def test_freeze_still_blocks_dangerous_prefixes_and_flags(cmd):
    guard.set_freeze("x")
    assert guard.decide("terminal", {"command": cmd})["action"] == "block", cmd


# --- OG003 and op:// references ------------------------------------------------------------------------

def _home(tmp_path, cfg):
    home = tmp_path / "h"
    home.mkdir()
    (home / "config.yaml").write_text(cfg)
    return checks.run_checks(checks.load_home(home))


def test_onepassword_reference_is_not_a_secret(tmp_path):
    found = _home(tmp_path, 'secrets:\n  onepassword:\n    env:\n      SOME_API_KEY: "op://Vault/Item/credential"\n')
    assert "OG003" not in {f.id for f in found}


def test_literal_next_to_reference_still_flagged(tmp_path):
    cfg = ('secrets:\n  onepassword:\n    env:\n      SOME_API_KEY: "op://Vault/Item/credential"\n'
           'dashboard:\n  basic_auth:\n    secret: "s3cr3t-literal-value-1234567890"\n')
    leak = [f for f in _home(tmp_path, cfg) if f.id == "OG003"]
    assert leak and "dashboard.basic_auth.secret" in leak[0].detail
    assert "SOME_API_KEY" not in leak[0].detail
