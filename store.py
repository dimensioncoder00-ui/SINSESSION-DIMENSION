from __future__ import annotations

import sqlite3
import threading
import time
import json
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Access:
    user_id: int
    username: str | None
    first_name: str | None
    expires_at: int | None
    is_admin: bool
    active: bool


class Store:
    def __init__(self, path: Path, admin_ids: frozenset[int]):
        self.path = path
        self.admin_ids = admin_ids
        self._lock = threading.RLock()

    @contextmanager
    def connection(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=10000")
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def _migrate_duplicate_accounts(self) -> None:
        """Drop only the legacy account-uniqueness constraint; preserve IDs and devices."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._lock, sqlite3.connect(self.path, timeout=10) as db:
            indexes = db.execute("PRAGMA index_list(sessions)").fetchall() if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone() else []
            legacy = any(index[2] and [column[2] for column in db.execute(
                f"PRAGMA index_info('{index[1]}')")] == ["owner_id", "telegram_id"] for index in indexes)
            if not legacy:
                return
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("""CREATE TABLE sessions_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
                    telegram_id INTEGER NOT NULL, phone TEXT, username TEXT,
                    display_name TEXT NOT NULL, is_bot INTEGER NOT NULL DEFAULT 0,
                    path TEXT NOT NULL UNIQUE, source_method TEXT NOT NULL,
                    created_at INTEGER NOT NULL, last_checked_at INTEGER,
                    status TEXT NOT NULL DEFAULT 'active')""")
                db.execute("""INSERT INTO sessions_new SELECT id,owner_id,telegram_id,phone,username,
                    display_name,is_bot,path,source_method,created_at,last_checked_at,status FROM sessions""")
                db.execute("DROP TABLE sessions")
                db.execute("ALTER TABLE sessions_new RENAME TO sessions")
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise sqlite3.IntegrityError("Session migration would break device references")
            except Exception:
                db.rollback()
                raise

    def initialize(self) -> None:
        self._migrate_duplicate_accounts()
        with self._lock, self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT, first_name TEXT,
                    expires_at INTEGER, enabled INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL,
                    telegram_id INTEGER NOT NULL,
                    phone TEXT, username TEXT, display_name TEXT NOT NULL,
                    is_bot INTEGER NOT NULL DEFAULT 0,
                    path TEXT NOT NULL UNIQUE,
                    source_method TEXT NOT NULL,
                    created_at INTEGER NOT NULL, last_checked_at INTEGER,
                    status TEXT NOT NULL DEFAULT 'active'
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS session_devices (
                    session_id INTEGER NOT NULL,
                    auth_hash INTEGER NOT NULL,
                    details TEXT NOT NULL,
                    first_seen_at INTEGER NOT NULL,
                    last_seen_at INTEGER NOT NULL,
                    PRIMARY KEY(session_id, auth_hash),
                    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS dimensionwork_names (
                    session_id INTEGER PRIMARY KEY,
                    owner_id INTEGER NOT NULL,
                    display_name TEXT NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_id INTEGER NOT NULL, action TEXT NOT NULL,
                    target TEXT, detail TEXT, created_at INTEGER NOT NULL
                );
            """)
            now = int(time.time())
            for admin in self.admin_ids:
                db.execute("""INSERT INTO users(user_id, expires_at, enabled, created_at, updated_at)
                    VALUES (?, NULL, 1, ?, ?) ON CONFLICT(user_id) DO UPDATE SET enabled=1, expires_at=NULL, updated_at=excluded.updated_at""",
                    (admin, now, now))
                # Preserve the former admin-global automation configuration while
                # moving automation to isolated per-user settings.
                for key in ("auto_2fa_enabled", "auto_2fa_password", "auto_2fa_hint"):
                    old = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
                    if old:
                        db.execute("INSERT OR IGNORE INTO settings(key,value,updated_at) VALUES(?,?,?)",
                                   (f"user:{admin}:{key}", str(old[0]), now))
            try:
                self.path.chmod(0o600)
            except OSError:
                pass

    def touch(self, user: dict) -> None:
        uid = int(user.get("id", 0))
        if uid <= 0:
            return
        now = int(time.time())
        with self._lock, self.connection() as db:
            row = db.execute("SELECT 1 FROM users WHERE user_id=?", (uid,)).fetchone()
            if row:
                db.execute("UPDATE users SET username=?, first_name=?, updated_at=? WHERE user_id=?",
                           (user.get("username"), user.get("first_name"), now, uid))

    def access(self, user_id: int) -> Access:
        with self.connection() as db:
            row = db.execute("SELECT * FROM users WHERE user_id=?", (int(user_id),)).fetchone()
        admin = int(user_id) in self.admin_ids
        now = int(time.time())
        active = bool(admin or (row and row["enabled"] and (row["expires_at"] is None or row["expires_at"] > now)))
        return Access(int(user_id), row["username"] if row else None, row["first_name"] if row else None,
                      row["expires_at"] if row else None, admin, active)

    def grant(self, user_id: int, expires_at: int | None, actor_id: int) -> None:
        if user_id <= 0:
            raise ValueError("Invalid Telegram user ID")
        now = int(time.time())
        with self._lock, self.connection() as db:
            db.execute("""INSERT INTO users(user_id, expires_at, enabled, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?) ON CONFLICT(user_id) DO UPDATE SET expires_at=excluded.expires_at, enabled=1, updated_at=excluded.updated_at""",
                (user_id, expires_at, now, now))
            self._audit(db, actor_id, "access_granted", str(user_id), str(expires_at or "lifetime"))

    def revoke(self, user_id: int, actor_id: int) -> None:
        if user_id in self.admin_ids:
            raise ValueError("Built-in administrators cannot be removed")
        with self._lock, self.connection() as db:
            changed = db.execute("UPDATE users SET enabled=0, updated_at=? WHERE user_id=?", (int(time.time()), user_id)).rowcount
            if not changed:
                raise ValueError("User was not found")
            self._audit(db, actor_id, "access_revoked", str(user_id), None)

    def users(self) -> list[dict]:
        with self.connection() as db:
            rows = db.execute("SELECT * FROM users ORDER BY enabled DESC, created_at DESC").fetchall()
        return [dict(row) | {"is_admin": row["user_id"] in self.admin_ids} for row in rows]

    def user_info(self, user_id: int) -> dict | None:
        with self.connection() as db:
            row = db.execute("SELECT * FROM users WHERE user_id=?", (int(user_id),)).fetchone()
        return dict(row) if row else None

    def expired_users(self, now: int | None = None) -> list[int]:
        now = now or int(time.time())
        with self._lock, self.connection() as db:
            rows = db.execute("SELECT user_id FROM users WHERE enabled=1 AND expires_at IS NOT NULL AND expires_at<=?", (now,)).fetchall()
            ids = [int(row[0]) for row in rows if int(row[0]) not in self.admin_ids]
            if ids:
                db.executemany("UPDATE users SET enabled=0, updated_at=? WHERE user_id=?", [(now, uid) for uid in ids])
        return ids

    def add_session(self, *, owner_id: int, telegram_id: int, phone: str | None, username: str | None,
                    display_name: str, is_bot: bool, path: str, source_method: str) -> int:
        now = int(time.time())
        with self._lock, self.connection() as db:
            mode = db.execute("SELECT value FROM settings WHERE key=?",
                              (f"user:{owner_id}:dimensionwork_enabled",)).fetchone()
            original_name = display_name
            if mode and mode[0] == "1":
                display_name = "dimensionwork"
            cursor = db.execute("""INSERT INTO sessions(owner_id, telegram_id, phone, username, display_name, is_bot, path, source_method, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (owner_id, telegram_id, phone, username, display_name, int(is_bot), path, source_method, now))
            if mode and mode[0] == "1":
                db.execute("INSERT INTO dimensionwork_names(session_id,owner_id,display_name) VALUES(?,?,?)",
                           (cursor.lastrowid, owner_id, original_name))
            return int(cursor.lastrowid)

    def set_dimensionwork_enabled(self, owner_id: int, enabled: bool) -> None:
        now = int(time.time())
        key = f"user:{owner_id}:dimensionwork_enabled"
        with self._lock, self.connection() as db:
            if enabled:
                db.execute("""INSERT OR IGNORE INTO dimensionwork_names(session_id,owner_id,display_name)
                    SELECT id,owner_id,display_name FROM sessions WHERE owner_id=?""", (owner_id,))
                db.execute("UPDATE sessions SET display_name='dimensionwork' WHERE owner_id=?", (owner_id,))
            else:
                originals = db.execute(
                    "SELECT session_id,display_name FROM dimensionwork_names WHERE owner_id=?",
                    (owner_id,),
                ).fetchall()
                db.executemany("UPDATE sessions SET display_name=? WHERE id=? AND owner_id=?",
                               [(row["display_name"], row["session_id"], owner_id) for row in originals])
                db.execute("DELETE FROM dimensionwork_names WHERE owner_id=?", (owner_id,))
            db.execute("""INSERT INTO settings(key,value,updated_at) VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                (key, "1" if enabled else "0", now))
            self._audit(db, owner_id, "setting_changed", key, "enabled" if enabled else "disabled")

    def sessions(self, owner_id: int) -> list[dict]:
        with self.connection() as db:
            rows = db.execute("SELECT * FROM sessions WHERE owner_id=? ORDER BY created_at DESC", (owner_id,)).fetchall()
        return [dict(row) for row in rows]

    def all_sessions(self) -> list[dict]:
        with self.connection() as db:
            rows = db.execute("SELECT * FROM sessions ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def session(self, session_id: int, owner_id: int | None = None) -> dict | None:
        query, args = "SELECT * FROM sessions WHERE id=?", [session_id]
        if owner_id is not None:
            query += " AND owner_id=?"; args.append(owner_id)
        with self.connection() as db:
            row = db.execute(query, args).fetchone()
        return dict(row) if row else None

    def session_by_telegram(self, owner_id: int, telegram_id: int) -> dict | None:
        with self.connection() as db:
            row = db.execute("SELECT * FROM sessions WHERE owner_id=? AND telegram_id=?", (owner_id, telegram_id)).fetchone()
        return dict(row) if row else None

    def update_session(self, session_id: int, **fields) -> None:
        allowed = {"status", "last_checked_at", "path", "display_name", "username", "phone"}
        values = {key: value for key, value in fields.items() if key in allowed}
        if not values:
            return
        assignments = ", ".join(f"{key}=?" for key in values)
        with self._lock, self.connection() as db:
            db.execute(f"UPDATE sessions SET {assignments} WHERE id=?", (*values.values(), session_id))

    def delete_session(self, session_id: int) -> None:
        with self._lock, self.connection() as db:
            db.execute("DELETE FROM sessions WHERE id=?", (session_id,))

    def sync_devices(self, session_id: int, devices: list[dict]) -> list[dict]:
        now = int(time.time())
        with self._lock, self.connection() as db:
            known = {int(row[0]) for row in db.execute("SELECT auth_hash FROM session_devices WHERE session_id=?", (session_id,)).fetchall()}
            baseline = not known
            new_devices = []
            for device in devices:
                auth_hash = int(device["hash"])
                if not baseline and auth_hash not in known and not device.get("current"):
                    new_devices.append(device)
                payload = json.dumps(device, ensure_ascii=True, separators=(",", ":"))
                db.execute("""INSERT INTO session_devices(session_id,auth_hash,details,first_seen_at,last_seen_at)
                    VALUES(?,?,?,?,?) ON CONFLICT(session_id,auth_hash) DO UPDATE SET details=excluded.details,last_seen_at=excluded.last_seen_at""",
                    (session_id, auth_hash, payload, now, now))
            return new_devices

    def setting(self, key: str, default: str = "") -> str:
        with self.connection() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return str(row[0]) if row else default

    def set_setting(self, key: str, value: str, actor_id: int) -> None:
        now = int(time.time())
        with self._lock, self.connection() as db:
            db.execute("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at", (key, value, now))
            self._audit(db, actor_id, "setting_changed", key, "updated")

    def user_setting(self, user_id: int, key: str, default: str = "") -> str:
        return self.setting(f"user:{int(user_id)}:{key}", default)

    def set_user_setting(self, user_id: int, key: str, value: str) -> None:
        self.set_setting(f"user:{int(user_id)}:{key}", value, int(user_id))

    @staticmethod
    def _audit(db, actor_id: int, action: str, target: str | None, detail: str | None) -> None:
        db.execute("INSERT INTO audit(actor_id,action,target,detail,created_at) VALUES(?,?,?,?,?)",
                   (actor_id, action, target, detail, int(time.time())))

    def stats(self) -> dict:
        now = int(time.time())
        with self.connection() as db:
            users = db.execute("SELECT COUNT(*) FROM users WHERE enabled=1 AND (expires_at IS NULL OR expires_at>?)", (now,)).fetchone()[0]
            sessions = db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        return {"users": int(users), "sessions": int(sessions)}
