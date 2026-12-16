from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path




def _read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def _int(value: str, name: str, *, minimum: int = 1) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a whole number") from exc
    if parsed < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return parsed


@dataclass(frozen=True)
class Config:
    root: Path
    bot_token: str
    api_id: int
    api_hash: str
    admin_ids: frozenset[int]
    database_path: Path
    sessions_root: Path
    emoji_config_path: Path
    membership_channel: str = ""


def load_config(root: Path | None = None) -> Config:
    root = (root or Path(__file__).resolve().parent).resolve()
    values = {**_read_env(root / ".env"), **os.environ}
    token = values.get("BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("BOT_TOKEN is missing from SinSessionBot/.env")
    if not re.fullmatch(r"[0-9]{5,20}:[A-Za-z0-9_-]{20,}", token):
        raise ValueError("BOT_TOKEN has an invalid BotFather token format")
    api_id = _int(values.get("TELEGRAM_API_ID", ""), "TELEGRAM_API_ID")
    api_hash = (values.get("TELEGRAM_API_HASH", "")).strip()
    if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        raise ValueError("TELEGRAM_API_HASH must be a 32-character hexadecimal value")
    extra_admins = values.get("ADMIN_USER_IDS", "")
    admins = set()
    for item in re.split(r"[\s,]+", extra_admins.strip()):
        if item:
            admins.add(_int(item, "ADMIN_USER_IDS"))
    if not admins:
        raise ValueError("ADMIN_USER_IDS must contain at least one administrator ID")
    return Config(
        root=root,
        bot_token=token,
        api_id=api_id,
        api_hash=api_hash,
        admin_ids=frozenset(admins),
        database_path=(root / values.get("BOT_DATABASE", "data/bot.sqlite3")).resolve(),
        sessions_root=(root / values.get("BOT_SESSIONS_ROOT", "sessions")).resolve(),
        emoji_config_path=(root / values.get("BOT_EMOJI_CONFIG", "emoji_config.json")).resolve(),
        membership_channel=values.get("MEMBERSHIP_CHANNEL", "").strip(),
    )
