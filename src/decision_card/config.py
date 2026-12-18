"""Local settings for the agents. Secrets stay in an untracked .env file."""
from __future__ import annotations

import os
import secrets
from pathlib import Path

ROLES = ("brief_builder", "decision_desk", "decision_relay")
DEFAULT_DB = ".data/decisions.sqlite3"


def seed_var(role: str) -> str:
    return f"DECISION_CARD_{role.upper()}_SEED"


def load_env(path: str | Path = ".env") -> None:
    """Read KEY=VALUE lines. Values already in the environment win."""
    file = Path(path)
    if not file.is_file():
        return
    for line in file.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() and not key.lstrip().startswith("#") and value.strip():
            os.environ.setdefault(key.strip(), value.strip())


def init_env(path: str | Path = ".env") -> bool:
    """Create .env with fresh random secrets. Never overwrites an existing file."""
    file = Path(path)
    if file.exists():
        return False
    lines = [f"{seed_var(role)}={secrets.token_hex(32)}" for role in ROLES]
    lines += [
        f"DECISION_CARD_SIGNING_SEED_HEX={secrets.token_hex(32)}",
        f"DECISION_CARD_DB={DEFAULT_DB}",
        "DECISION_CARD_PORT=8000",
    ]
    fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return True


def seeds() -> dict[str, str]:
    missing = [seed_var(role) for role in ROLES if not os.environ.get(seed_var(role))]
    if missing:
        raise SystemExit(
            f"Missing {', '.join(missing)}. Run with --init-env to create a local .env."
        )
    values = {role: os.environ[seed_var(role)] for role in ROLES}
    if len(set(values.values())) != len(ROLES):
        raise SystemExit("Use three different seeds.")
    return values
