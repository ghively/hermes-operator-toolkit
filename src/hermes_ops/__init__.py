"""hermes-ops: the operator CLI that ships with the ops_guard Hermes plugin."""

from __future__ import annotations

import sys
from pathlib import Path

__version__ = "0.1.0"

# Running from a clone without `pip install`: make the plugin importable.
_PLUGINS = Path(__file__).resolve().parents[2] / "plugins"
if _PLUGINS.is_dir() and str(_PLUGINS) not in sys.path:
    sys.path.insert(0, str(_PLUGINS))
