"""Where machine-local state files live (stdlib only: the session-start hook imports this).

`state_dir()` resolves, first match wins:
  1. env `STATE_DIR` (when set and non-empty)
  2. a `STATE_DIR=` line in ~/.config/transcript-analyzer/.env, parsed here rather than via
     config.py's load_dotenv so import order doesn't matter and bare-python callers work
  3. ~/.cache/transcript-analyzer

Values get `$VAR`/`${VAR}` then `~` expansion; a .env value also loses an unquoted trailing
` #comment`, as with python-dotenv. Evaluated at call time, never cached by this module (the
UI and analyzer bind their paths once at import, so they need a restart after an edit). Any
error reading the .env falls through to the default.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

_DEFAULT = "~/.cache/transcript-analyzer"
_ENV_FILE = "~/.config/transcript-analyzer/.env"


def _dotenv_value(name: str) -> str:
    try:
        text = Path(_ENV_FILE).expanduser().read_text(encoding="utf-8")
    except Exception:
        return ""
    value = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if line.startswith("#") or "=" not in line:
            continue
        key, _, rest = line.partition("=")
        if key.strip() != name:
            continue
        rest = rest.strip()
        if rest[:1] in ("'", '"') and rest.find(rest[0], 1) > 0:
            rest = rest[1:rest.find(rest[0], 1)]
        else:
            rest = re.sub(r"\s+#.*", "", rest)
        value = rest.strip()
    return value


def _expand(value: str) -> Path:
    return Path(os.path.expanduser(os.path.expandvars(value)))


def state_dir() -> Path:
    env = os.environ.get("STATE_DIR")
    if env is not None:
        return _expand(env.strip() or _DEFAULT)
    return _expand(_dotenv_value("STATE_DIR") or _DEFAULT)
