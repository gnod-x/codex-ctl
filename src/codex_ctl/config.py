"""Environment defaults for a single CLI invocation."""

import os
import sys


def env_int(name: str, default: int, *, quiet: bool = False) -> int:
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
    if not quiet:
        print(
            f"[codex-ctl] warning: invalid {name}, using {default} (expected a non-negative integer)",
            file=sys.stderr,
        )
    return default


def codex_bin() -> str:
    return os.path.expanduser(os.environ.get("CODEX_CTL_BIN") or "codex")


def sessions_root() -> str:
    return os.path.expanduser(os.environ.get("CODEX_CTL_SESSIONS_ROOT") or "~/.codex/sessions")


def default_model() -> str | None:
    return os.environ.get("CODEX_CTL_MODEL") or None


def default_effort() -> str | None:
    return os.environ.get("CODEX_CTL_EFFORT") or None


def default_timeout(*, quiet: bool = False) -> int:
    return env_int("CODEX_CTL_TIMEOUT", 1800, quiet=quiet)


def default_timeout_grace(*, quiet: bool = False) -> int:
    return env_int("CODEX_CTL_TIMEOUT_GRACE", 120, quiet=quiet)


def default_idle_timeout(*, quiet: bool = False) -> int:
    return env_int("CODEX_CTL_IDLE_TIMEOUT", 600, quiet=quiet)


def default_heartbeat(*, quiet: bool = False) -> int:
    return env_int("CODEX_CTL_HEARTBEAT", 60, quiet=quiet)


def default_socket() -> str:
    return os.path.expanduser(
        os.environ.get("CODEX_CTL_SOCKET") or "~/.codex/app-server-control/app-server-control.sock"
    )


def auto_socket() -> bool:
    return os.environ.get("CODEX_CTL_AUTO_SOCKET", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def default_compact_at(*, quiet: bool = False) -> float | None:
    raw = os.environ.get("CODEX_CTL_COMPACT_AT", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
        if 0.0 < value <= 1.0:
            return value
    except ValueError:
        pass
    if not quiet:
        print(
            "[codex-ctl] warning: invalid CODEX_CTL_COMPACT_AT, ignoring "
            "(expected a number in (0, 1])",
            file=sys.stderr,
        )
    return None


_LEGACY_DEFAULTS = {
    "CODEX_CTL_BIN": codex_bin,
    "SESSIONS_ROOT": sessions_root,
    "DEFAULT_MODEL": default_model,
    "DEFAULT_EFFORT": default_effort,
    "DEFAULT_TIMEOUT": default_timeout,
    "DEFAULT_TIMEOUT_GRACE": default_timeout_grace,
    "DEFAULT_IDLE_TIMEOUT": default_idle_timeout,
    "DEFAULT_HEARTBEAT": default_heartbeat,
    "DEFAULT_SOCKET": default_socket,
    "DEFAULT_COMPACT_AT": default_compact_at,
}


def __getattr__(name: str) -> str | int | float | None:
    """Keep the original public names without freezing the environment on import."""
    if name not in _LEGACY_DEFAULTS:
        raise AttributeError(name)
    return _LEGACY_DEFAULTS[name]()
