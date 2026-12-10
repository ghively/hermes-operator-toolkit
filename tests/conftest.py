import os
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for p in (REPO / "src", REPO / "plugins"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

TEMPLATE = REPO / "templates" / "production-gateway"
BROKEN = REPO / "examples" / "broken-home"
SKILLS = REPO / "plugins" / "ops_guard" / "skills"


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Every test gets its own empty Hermes home and no ops_guard overrides."""
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    # By default a test stands in for an interactive session with a person at the prompt.
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    for k in ("HERMES_SINGLE_QUERY_SESSION", "HERMES_CRON_SESSION", "HERMES_GATEWAY_SESSION", "HERMES_EXEC_ASK"):
        monkeypatch.delenv(k, raising=False)
    for k in ("OPS_GUARD_AUDIT", "OPS_GUARD_AUDIT_LOG", "OPS_GUARD_FREEZE_FILE", "OPS_GUARD_FREEZE_ALLOW",
              "OPS_GUARD_FREEZE_TOOLS", "TERMINAL_CWD"):
        monkeypatch.delenv(k, raising=False)
    return home


def make_home(src: Path, dst: Path, env_name: str = ".env", mode: int = 0o600) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copy(src / "config.yaml", dst / "config.yaml")
    shutil.copy(src / env_name, dst / ".env")
    os.chmod(dst / ".env", mode)
    return dst
