"""Environment defaults for a single CLI invocation."""

import os
import sys


def env_int(name: str, default: int) -> int:
    """Read a non-negative number of seconds. Zero disables a timer."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
        if value >= 0:
            return value
    except ValueError:
        pass
    print(
        f"[codex-ctl] warning: invalid {name}, using {default} (expected a non-negative integer)",
        file=sys.stderr,
    )
    return default


def codex_bin() -> str:
    return os.path.expanduser(os.environ.get("CODEX_CTL_BIN") or "codex")


def sessions_root() -> str:
    return os.path.expanduser(os.environ.get("CODEX_CTL_SESSIONS_ROOT") or "~/.codex/sessions")


CODEX_CTL_BIN = codex_bin()
DEFAULT_MODEL = os.environ.get("CODEX_CTL_MODEL") or None
DEFAULT_EFFORT = os.environ.get("CODEX_CTL_EFFORT") or None
DEFAULT_TIMEOUT = env_int("CODEX_CTL_TIMEOUT", 1800)
DEFAULT_IDLE_TIMEOUT = env_int("CODEX_CTL_IDLE_TIMEOUT", 600)
DEFAULT_HEARTBEAT = env_int("CODEX_CTL_HEARTBEAT", 60)
DEFAULT_SOCKET = os.path.expanduser("~/.codex/app-server-control/app-server-control.sock")
SESSIONS_ROOT = sessions_root()
