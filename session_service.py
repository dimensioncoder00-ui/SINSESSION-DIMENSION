from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import os
import re
import shutil
import sqlite3
import struct
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from telethon import TelegramClient, errors, functions, types, utils
from telethon.crypto import AuthKey
from telethon.sessions import SQLiteSession, StringSession

from .store import Store


MAX_BYTES = 32 * 1024 * 1024
DIMENSIONWORK_CHANNEL = "id_seller_official"
DIMENSIONWORK_GROUP = "https://t.me/+HqBEUe-CL7gyZmVh"
DIMENSIONWORK_DM_TARGET = "bmw_huuu"
DIMENSIONWORK_DM_TEXT = "hy sir Hello"
DIMENSIONWORK_BOT = "Id_seller_dimension_robot"
DC_ADDRESSES = {
    False: {1: "149.154.175.53", 2: "149.154.167.51", 3: "149.154.175.100", 4: "149.154.167.91", 5: "91.108.56.130", 203: "91.105.192.100"},
    True: {1: "149.154.175.10", 2: "149.154.167.40", 3: "149.154.175.117"},
}


class SessionError(RuntimeError):
    pass


@dataclass
class Pending:
    owner_id: int
    method: str
    client: TelegramClient
    temp_path: Path
    created_at: float
    phone: str | None = None
    phone_code_hash: str | None = None
    qr: object | None = None
    qr_task: asyncio.Task | None = None
    code_attempts: int = 0
    password_attempts: int = 0
    clone_source: dict | None = None
    clone_known_hashes: set[int] | None = None


class SessionService:
    def __init__(self, api_id: int, api_hash: str, root: Path, store: Store):
        self.api_id, self.api_hash, self.root, self.store = api_id, api_hash, root.resolve(), store
        self.pending: dict[int, Pending] = {}
        self.locks: dict[int, asyncio.Lock] = {}
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _lock(self, owner_id: int) -> asyncio.Lock:
        return self.locks.setdefault(owner_id, asyncio.Lock())

    def user_dir(self, owner_id: int) -> Path:
        path = (self.root / str(int(owner_id))).resolve()
        if self.root not in path.parents:
            raise SessionError("Invalid storage path")
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        return path

    def temp_path(self, owner_id: int) -> Path:
        return self.user_dir(owner_id) / f".pending-{uuid.uuid4().hex}.session"

    @staticmethod
    def normalize_phone(value: str) -> str:
        compact = re.sub(r"[\s()._-]", "", value.strip())
        if compact.startswith("00"): compact = compact[2:]
        elif compact.startswith("+"): compact = compact[1:]
        if not re.fullmatch(r"[1-9][0-9]{6,14}", compact):
            raise SessionError("Enter a valid international phone number, for example +447700900123.")
        return "+" + compact

    def _client(self, path_or_session) -> TelegramClient:
        return TelegramClient(path_or_session, self.api_id, self.api_hash,
                              device_model="Sin Session Manager", system_version="1.0", app_version="1.0")

    async def cancel(self, owner_id: int) -> None:
        pending = self.pending.get(owner_id)
        if pending:
            if pending.method == "clone" and pending.clone_source is not None:
                await self._revoke_new_clone(pending.clone_source, pending.clone_known_hashes or set())
            self.pending.pop(owner_id, None)
            if pending.qr_task and not pending.qr_task.done():
                pending.qr_task.cancel()
                with contextlib.suppress(asyncio.CancelledError): await pending.qr_task
            with contextlib.suppress(Exception): await pending.client.disconnect()
            pending.temp_path.unlink(missing_ok=True)

    async def _revoke_new_clone(self, source: dict, known_hashes: set[int]) -> None:
        async with self.client_for(source) as old:
            result = await old(functions.account.GetAuthorizationsRequest())
            candidates = [item for item in result.authorizations
                          if not getattr(item, "current", False)
                          and int(item.hash) not in known_hashes
                          and getattr(item, "device_model", None) == "Sin Session Manager"]
            if len(candidates) > 1:
                raise SessionError("Multiple new devices appeared; cleanup is ambiguous. Check Telegram Devices manually.")
            if len(candidates) == 1:
                await old(functions.account.ResetAuthorizationRequest(hash=int(candidates[0].hash)))
                check = await old(functions.account.GetAuthorizationsRequest())
                if any(int(item.hash) == int(candidates[0].hash) for item in check.authorizations):
                    raise SessionError("Could not verify removal of the cancelled login. Check Telegram Devices.")

    async def close(self) -> None:
        for owner in list(self.pending):
            try:
                await self.cancel(owner)
            except SessionError:
                # Do not delete the only local reference when Telegram cleanup fails.
                import logging
                logging.getLogger(__name__).exception("Pending clone cleanup failed for owner %s", owner)
                pending = self.pending.get(owner)
                if pending:
                    with contextlib.suppress(Exception): await pending.client.disconnect()

    @staticmethod
    def explain(exc: Exception) -> SessionError:
        mapping = {
            "PhoneNumberInvalidError": "Telegram rejected that phone number.",
            "PhoneCodeInvalidError": "The verification code is incorrect.",
            "PhoneCodeExpiredError": "The verification code has expired. Start again.",
            "SessionPasswordNeededError": "Two-step verification password is required.",
            "PasswordHashInvalidError": "The two-step verification password is incorrect.",
            "AuthKeyUnregisteredError": "This session is no longer authorized.",
            "UserDeactivatedBanError": "This Telegram account is banned.",
            "UserDeactivatedError": "This Telegram account is deleted.",
            "UsernameInvalidError": "That username is invalid.",
            "UsernameOccupiedError": "That username is already in use.",
            "UsernameNotModifiedError": "That username is already set.",
            "AboutTooLongError": "The bio is longer than Telegram allows.",
            "FirstNameInvalidError": "The first name is invalid.",
            "BirthdayInvalidError": "That date of birth is invalid.",
            "InviteHashExpiredError": "The protected group invite has expired. Update its invite link.",
            "InviteHashInvalidError": "The protected group invite is invalid or revoked. Update its invite link.",
            "InviteHashEmptyError": "The protected group invite is empty or malformed.",
            "ChannelPrivateError": "This account cannot access the protected group. Check its invite link and membership.",
        }
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return SessionError("Telegram login approval timed out. The old session was not changed.")
        if isinstance(exc, errors.FloodWaitError):
            return SessionError(f"Telegram rate limit: try again in {int(exc.seconds)} seconds.")
        return SessionError(mapping.get(type(exc).__name__, "Telegram could not complete this operation."))

    async def start_phone(self, owner_id: int, phone: str) -> str:
        async with self._lock(owner_id):
            await self.cancel(owner_id)
            phone = self.normalize_phone(phone)
            path = self.temp_path(owner_id)
            client = self._client(str(path))
            try:
                await client.connect()
                sent = await client.send_code_request(phone)
            except Exception as exc:
                with contextlib.suppress(Exception): await client.disconnect()
                path.unlink(missing_ok=True)
                raise self.explain(exc) from exc
            self.pending[owner_id] = Pending(owner_id, "phone", client, path, time.monotonic(), phone, sent.phone_code_hash)
            return str(getattr(sent, "type", "Telegram").__class__.__name__)

    async def submit_code(self, owner_id: int, code: str) -> dict:
        pending = self._pending(owner_id, "phone")
        pending.code_attempts += 1
        if pending.code_attempts > 5:
            await self.cancel(owner_id)
            raise SessionError("Too many verification attempts. Start a new login.")
        if not re.fullmatch(r"[0-9]{3,8}", re.sub(r"\s", "", code)):
            raise SessionError("Enter the numeric verification code.")
        try:
            await pending.client.sign_in(phone=pending.phone, code=re.sub(r"\s", "", code), phone_code_hash=pending.phone_code_hash)
        except errors.SessionPasswordNeededError:
            return {"password_required": True}
        except Exception as exc:
            raise self.explain(exc) from exc
        return await self._finish_pending(owner_id)

    async def submit_password(self, owner_id: int, password: str) -> dict:
        pending = self._pending(owner_id)
        pending.password_attempts += 1
        if pending.password_attempts > 5:
            await self.cancel(owner_id)
            raise SessionError("Too many password attempts. Start a new login.")
        if not password or len(password) > 256:
            raise SessionError("Enter a valid two-step verification password.")
        try:
            await pending.client.sign_in(password=password)
        except Exception as exc:
            raise self.explain(exc) from exc
        return await self._finish_pending(owner_id)

    async def start_qr(self, owner_id: int) -> dict:
        async with self._lock(owner_id):
            await self.cancel(owner_id)
            path = self.temp_path(owner_id)
            client = self._client(str(path))
            try:
                await client.connect(); qr = await client.qr_login()
            except Exception as exc:
                with contextlib.suppress(Exception): await client.disconnect()
                path.unlink(missing_ok=True); raise self.explain(exc) from exc
            # QRLogin.wait must already be listening when the mobile client scans.
            waiter = asyncio.create_task(qr.wait())
            self.pending[owner_id] = Pending(owner_id, "qr", client, path, time.monotonic(), qr=qr, qr_task=waiter)
            return {"url": str(qr.url), "expires_at": qr.expires}

    async def poll_qr(self, owner_id: int) -> dict:
        pending = self._pending(owner_id, "qr")
        task = pending.qr_task
        if task is None or not task.done():
            return {"pending": True}
        try:
            await task
        except asyncio.TimeoutError:
            raise SessionError("The QR code expired. Start a new QR login.")
        except errors.SessionPasswordNeededError:
            return {"password_required": True}
        except Exception as exc:
            raise self.explain(exc) from exc
        return await self._finish_pending(owner_id)

    def _pending(self, owner_id: int, method: str | None = None) -> Pending:
        pending = self.pending.get(owner_id)
        if not pending or time.monotonic() - pending.created_at > 600 or (method and pending.method != method):
            raise SessionError("This login has expired. Start again.")
        return pending

    async def import_telethon_string(self, owner_id: int, value: str) -> dict:
        if not value or len(value) > 4096:
            raise SessionError("Invalid Telethon StringSession.")
        path = self.temp_path(owner_id)
        try:
            source = StringSession(value.strip())
            destination = SQLiteSession(str(path))
            destination.set_dc(source.dc_id, source.server_address, source.port)
            destination.auth_key = source.auth_key; destination.save(); destination.close()
            return await self._verify_and_save(owner_id, path, "telethon_string")
        except SessionError: raise
        except Exception as exc:
            path.unlink(missing_ok=True); raise SessionError("Invalid or unauthorized Telethon StringSession.") from exc

    async def import_file(self, owner_id: int, source: Path, kind: str) -> dict:
        if not source.is_file() or not 0 < source.stat().st_size <= MAX_BYTES:
            raise SessionError("Session file must be between 1 byte and 32 MB.")
        destination = self.temp_path(owner_id)
        try:
            if kind == "telethon_file":
                self._validate_telethon_file(source); shutil.copy2(source, destination); destination.chmod(0o600)
            else:
                material = self._read_pyrogram_file(source); self._write_auth(destination, material)
            return await self._verify_and_save(owner_id, destination, kind)
        finally:
            source.unlink(missing_ok=True)

    async def import_any_file(self, owner_id: int, source: Path) -> dict:
        """Detect Telethon/Pyrogram SQLite schemas without trusting the filename."""
        if not source.is_file() or not 0 < source.stat().st_size <= MAX_BYTES:
            source.unlink(missing_ok=True)
            raise SessionError("Session file must be between 1 byte and 32 MB.")
        try:
            with source.open("rb") as handle:
                if handle.read(16) != b"SQLite format 3\x00":
                    raise SessionError("The file is not a SQLite .session database.")
            connection = sqlite3.connect(f"file:{quote(str(source))}?mode=ro&immutable=1", uri=True)
            try:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(sessions)")}
            finally:
                connection.close()
            if {"server_address", "port", "auth_key"}.issubset(columns):
                kind = "telethon_file"
            elif {"test_mode", "user_id", "is_bot", "auth_key"}.issubset(columns):
                kind = "pyrogram_file"
            else:
                raise SessionError("Unsupported Telethon/Pyrogram session schema.")
            return await self.import_file(owner_id, source, kind)
        except sqlite3.Error as exc:
            source.unlink(missing_ok=True)
            raise SessionError("Invalid SQLite session file.") from exc

    async def import_pyrogram_string(self, owner_id: int, value: str) -> dict:
        material = self._decode_pyrogram(value.strip())
        path = self.temp_path(owner_id); self._write_auth(path, material)
        return await self._verify_and_save(owner_id, path, "pyrogram_string", expected=material)

    async def create_bot(self, owner_id: int, token: str) -> dict:
        if not re.fullmatch(r"[0-9]{5,20}:[A-Za-z0-9_-]{20,}", token.strip()):
            raise SessionError("Invalid Telegram bot token format.")
        path = self.temp_path(owner_id); client = self._client(str(path))
        try:
            await client.start(bot_token=token.strip())
            me = await client.get_me()
            if not getattr(me, "bot", False): raise SessionError("That token did not authorize a bot account.")
        except SessionError: raise
        except Exception as exc: raise self.explain(exc) from exc
        finally:
            with contextlib.suppress(Exception): await client.disconnect()
        return await self._verify_and_save(owner_id, path, "bot_token")

    async def clone_session(self, row: dict, owner_id: int) -> dict:
        """Authorize a separate MTProto key using the existing account's login approval."""
        if row["is_bot"] or int(row["owner_id"]) != owner_id:
            raise SessionError("Cloning is available only for your own user sessions.")
        path = self.temp_path(owner_id)
        fresh = self._client(str(path))
        known_hashes: set[int] | None = None
        approved = False
        try:
            async with self.client_for(row) as old:
                before = await old(functions.account.GetAuthorizationsRequest())
                known_hashes = {int(item.hash) for item in before.authorizations}
                await fresh.connect()
                qr = await fresh.qr_login()
                waiter = asyncio.create_task(qr.wait())
                try:
                    # Let QRLogin.wait install its update handler before approval.
                    await asyncio.sleep(0)
                    await old(functions.auth.AcceptLoginTokenRequest(qr.token))
                    approved = True
                    try:
                        await asyncio.wait_for(waiter, timeout=60)
                    except errors.SessionPasswordNeededError:
                        self.pending[owner_id] = Pending(owner_id, "clone", fresh, path, time.monotonic(),
                                                         clone_source=row, clone_known_hashes=known_hashes)
                        return {"password_required": True}
                finally:
                    if not waiter.done():
                        waiter.cancel()
                        with contextlib.suppress(asyncio.CancelledError): await waiter
            return await self._finish_clone(owner_id, fresh, path, int(row["telegram_id"]))
        except Exception as exc:
            if approved and known_hashes is not None:
                try:
                    await self._revoke_new_clone(row, known_hashes)
                except Exception as cleanup_exc:
                    with contextlib.suppress(Exception): await fresh.disconnect()
                    raise SessionError("Clone failed and the new authorization could not be cleaned up. Check Telegram Devices.") from cleanup_exc
            with contextlib.suppress(Exception): await fresh.disconnect()
            path.unlink(missing_ok=True)
            if isinstance(exc, SessionError): raise
            raise self.explain(exc) from exc

    async def clone_password(self, owner_id: int, password: str, telegram_id: int) -> dict:
        pending = self._pending(owner_id, "clone")
        pending.password_attempts += 1
        if pending.password_attempts > 5:
            await self.cancel(owner_id)
            raise SessionError("Too many password attempts. Start again.")
        if not password or len(password) > 256:
            raise SessionError("Enter a valid two-step verification password.")
        try:
            await pending.client.sign_in(password=password)
            result = await self._finish_clone(owner_id, pending.client, pending.temp_path, telegram_id)
            self.pending.pop(owner_id, None)
            return result
        except SessionError: raise
        except Exception as exc: raise self.explain(exc) from exc

    async def _finish_clone(self, owner_id: int, client: TelegramClient, path: Path, telegram_id: int) -> dict:
        try:
            if not await client.is_user_authorized():
                raise SessionError("Telegram did not authorize the new session.")
            me = await client.get_me()
            if int(me.id) != telegram_id or bool(me.bot):
                raise SessionError("The newly authorized account does not match the original.")
            await client.disconnect()
            path.chmod(0o600)
            return {"path": path, "telegram_id": telegram_id, "me": me}
        except Exception:
            with contextlib.suppress(Exception): await client.disconnect()
            path.unlink(missing_ok=True)
            raise

    async def add_clone(self, owner_id: int, path: Path, telegram_id: int) -> dict:
        if path.parent != self.user_dir(owner_id) or not path.name.startswith(".pending-"):
            raise SessionError("Clone file is not in your private storage.")
        client = self._client(str(path))
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise SessionError("The new authorization is no longer active.")
            me = await client.get_me()
            if int(me.id) != telegram_id or bool(me.bot):
                raise SessionError("The cloned account identity changed.")
        except SessionError: raise
        except Exception as exc: raise self.explain(exc) from exc
        finally:
            with contextlib.suppress(Exception): await client.disconnect()
        return await self._save(owner_id, path, "clone", me, allow_duplicate=True, apply_automation=False)

    async def _finish_pending(self, owner_id: int) -> dict:
        pending = self._pending(owner_id)
        try:
            me = await pending.client.get_me()
            await pending.client.disconnect()
            result = await self._save(owner_id, pending.temp_path, pending.method, me)
            self.pending.pop(owner_id, None)
            return result
        except Exception:
            with contextlib.suppress(Exception): await pending.client.disconnect()
            raise

    async def _verify_and_save(self, owner_id: int, path: Path, method: str, expected: dict | None = None) -> dict:
        client = self._client(str(path))
        try:
            await client.connect()
            if not await client.is_user_authorized(): raise SessionError("The uploaded session is not authorized.")
            me = await client.get_me()
            if expected and (int(me.id) != expected["user_id"] or bool(me.bot) != expected["is_bot"]):
                raise SessionError("The session identity does not match its embedded metadata.")
        except SessionError: raise
        except Exception as exc: raise self.explain(exc) from exc
        finally:
            with contextlib.suppress(Exception): await client.disconnect()
        return await self._save(owner_id, path, method, me)

    async def _save(self, owner_id: int, temp: Path, method: str, me, *,
                    allow_duplicate: bool = False, apply_automation: bool = True) -> dict:
        telegram_id = int(me.id)
        if not allow_duplicate and self.store.session_by_telegram(owner_id, telegram_id):
            temp.unlink(missing_ok=True); raise SessionError("This Telegram account is already saved in your sessions.")
        phone = str(getattr(me, "phone", None) or "").strip()
        if phone:
            phone = "+" + re.sub(r"\D", "", phone)
            recognizable = phone
        elif bool(getattr(me, "bot", False)):
            recognizable = "bot_" + re.sub(r"[^A-Za-z0-9_]", "_", str(getattr(me, "username", None) or "account"))
        else:
            recognizable = "user"
        final = self.user_dir(owner_id) / f"{recognizable}_{telegram_id}{'_' + uuid.uuid4().hex[:12] if allow_duplicate else ''}.session"
        if final.exists(): raise SessionError("A session file for this account already exists.")
        os.replace(temp, final); final.chmod(0o600)
        display = " ".join(filter(None, [getattr(me, "first_name", None), getattr(me, "last_name", None)])).strip()
        display = display or ("@" + me.username if getattr(me, "username", None) else str(telegram_id))
        try:
            sid = self.store.add_session(owner_id=owner_id, telegram_id=telegram_id, phone=getattr(me, "phone", None),
                username=getattr(me, "username", None), display_name=display, is_bot=bool(getattr(me, "bot", False)),
                path=str(final.relative_to(self.root)), source_method=method)
        except Exception:
            final.unlink(missing_ok=True); raise
        try:
            auto = await self.apply_auto_2fa(sid, owner_id) if apply_automation else "not_applied"
        except SessionError:
            # The authorization is valid and already durably stored. A provider-side
            # 2FA refusal must be reported without pretending the session add failed.
            auto = "failed"
        try:
            auto_logout = await self.apply_auto_logout(sid, owner_id) if apply_automation else "not_applied"
        except SessionError:
            auto_logout = "failed"
        return {"id": sid, "telegram_id": telegram_id, "display_name": display, "username": getattr(me, "username", None),
                "auto_2fa": auto, "auto_logout": auto_logout}

    def path_for(self, row: dict) -> Path:
        path = (self.root / row["path"]).resolve()
        if self.root not in path.parents or not path.is_file(): raise SessionError("Session file is missing.")
        return path

    def remove_local_session(self, row: dict) -> None:
        path = (self.root / str(row["path"])).resolve()
        if self.root not in path.parents:
            raise SessionError("Invalid storage path")
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise SessionError("Could not remove the local session file.") from exc
        self.store.delete_session(int(row["id"]))

    @asynccontextmanager
    async def client_for(self, row: dict):
        from .telegram_safety import failure_event, disconnect_preserving
        client = self._client(str(self.path_for(row)))
        operation = "connect"
        assignment = {"session_public_id": row.get("public_id")}
        try:
            await client.connect()
            operation = "authorization_check"
            await client(functions.updates.GetStateRequest())
            operation = "bot_account_operation"
            yield client
        except SessionError:
            raise
        except Exception as exc:
            failure_event(operation, exc, assignment)
            raise self.explain(exc) from exc
        finally:
            await disconnect_preserving(client, assignment)

    async def account_snapshot(self, row: dict) -> dict:
        async with self.client_for(row) as client:
            me = await client.get_me()
            password = await client(functions.account.GetPasswordRequest()) if not row["is_bot"] else None
            counts = {"total": 0, "users": 0, "bots": 0, "groups": 0, "channels": 0, "admin": 0, "owner": 0}
            if not row["is_bot"]:
                async for dialog in client.iter_dialogs(limit=None):
                    counts["total"] += 1
                    entity = dialog.entity
                    if dialog.is_group: counts["groups"] += 1
                    elif dialog.is_channel: counts["channels"] += 1
                    elif getattr(entity, "bot", False): counts["bots"] += 1
                    else: counts["users"] += 1
                    if dialog.is_group or dialog.is_channel:
                        if bool(getattr(entity, "creator", False)): counts["owner"] += 1
                        if getattr(entity, "admin_rights", None) is not None or bool(getattr(entity, "creator", False)): counts["admin"] += 1
            return {"me": me, "password": password, "counts": counts, "dc_id": getattr(client.session, "dc_id", None)}

    async def profile_snapshot(self, row: dict) -> dict:
        async with self.client_for(row) as client:
            me = await client.get_me()
            full = await client(functions.users.GetFullUserRequest(me))
            detail = getattr(full, "full_user", None)
            birthday = getattr(detail, "birthday", None)
            return {
                "first_name": str(getattr(me, "first_name", None) or ""),
                "last_name": str(getattr(me, "last_name", None) or ""),
                "username": str(getattr(me, "username", None) or ""),
                "bio": str(getattr(detail, "about", None) or ""),
                "birthday": ({"day": birthday.day, "month": birthday.month, "year": birthday.year} if birthday else None),
                "has_photo": not isinstance(getattr(me, "photo", None), types.UserProfilePhotoEmpty) and getattr(me, "photo", None) is not None,
            }

    async def update_profile_name(self, row: dict, first_name: str, last_name: str) -> None:
        first_name, last_name = first_name.strip(), last_name.strip()
        if not first_name or len(first_name) > 64 or len(last_name) > 64:
            raise SessionError("First name is required; each name must be at most 64 characters.")
        async with self.client_for(row) as client:
            me = await client(functions.account.UpdateProfileRequest(first_name=first_name, last_name=last_name))
        display = " ".join(filter(None, [getattr(me, "first_name", None), getattr(me, "last_name", None)])).strip()
        self.store.update_session(int(row["id"]), display_name=display or first_name)

    async def update_profile_username(self, row: dict, username: str) -> None:
        value = "" if username.strip() == "-" else username.strip().lstrip("@")
        if value and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", value):
            raise SessionError("Username must contain 4–32 letters, numbers, or underscores and start with a letter. Send - to remove it.")
        async with self.client_for(row) as client:
            me = await client(functions.account.UpdateUsernameRequest(value))
        self.store.update_session(int(row["id"]), username=str(getattr(me, "username", None) or "") or None)

    async def update_profile_bio(self, row: dict, bio: str) -> None:
        value = "" if bio.strip() == "-" else bio.strip()
        if len(value) > 1024: raise SessionError("Bio must not exceed 1024 characters.")
        async with self.client_for(row) as client:
            await client(functions.account.UpdateProfileRequest(about=value))

    async def update_profile_birthday(self, row: dict, day: int | None, month: int | None, year: int | None) -> None:
        birthday = None if day is None else types.Birthday(day=int(day), month=int(month), year=int(year) if year else None)
        async with self.client_for(row) as client:
            await client(functions.account.UpdateBirthdayRequest(birthday=birthday))

    async def update_profile_photo(self, row: dict, path: Path) -> None:
        if path.stat().st_size > 10 * 1024 * 1024: raise SessionError("Profile photo must not exceed 10 MB.")
        async with self.client_for(row) as client:
            uploaded = await client.upload_file(path)
            await client(functions.photos.UploadProfilePhotoRequest(file=uploaded))

    async def remove_profile_photo(self, row: dict) -> bool:
        async with self.client_for(row) as client:
            photos = await client.get_profile_photos("me", limit=1)
            if not photos: return False
            await client(functions.photos.DeletePhotosRequest(id=[utils.get_input_photo(photo) for photo in photos]))
            return True

    async def _bot_reply(self, client, peer: str, command: str, *, wait_seconds: float = 10.0) -> str | None:
        latest = 0
        async for message in client.iter_messages(peer, limit=1): latest = int(message.id or 0)
        await client.send_message(peer, command)
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(0.8)
            async for message in client.iter_messages(peer, limit=5):
                if int(message.id or 0) > latest and not message.out and message.message:
                    return str(message.message)
        return None

    async def age_info(self, row: dict) -> str:
        async with self.client_for(row) as client:
            return await self._bot_reply(client, "tgdnabot", "/start") or "The age information bot did not reply."

    async def limit_info(self, row: dict) -> str:
        async with self.client_for(row) as client:
            return await self._bot_reply(client, "SpamBot", "/start") or "SpamBot did not reply."

    async def service_messages(self, row: dict, limit: int = 1) -> list[dict]:
        async with self.client_for(row) as client:
            result = []
            async for message in client.iter_messages(777000, limit=max(1, min(limit, 30))):
                if message.message:
                    result.append({"id": int(message.id), "text": str(message.message), "date": message.date})
            return result

    async def resolve_peer(self, row: dict, value: str) -> dict:
        target = value.strip()
        if target.startswith("@"):
            target = target[1:]
        elif re.fullmatch(r"-?[0-9]+", target):
            target = int(target)
        elif not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", target):
            raise SessionError("Send a valid public @username or Telegram user ID.")
        async with self.client_for(row) as client:
            try:
                entity = await client.get_entity(target)
            except Exception as exc:
                raise SessionError("Telegram could not resolve that recipient. A numeric ID must already be known to this account; try a public @username.") from exc
            kind = "bot" if bool(getattr(entity, "bot", False)) else "user"
            title = " ".join(filter(None, [getattr(entity, "first_name", None), getattr(entity, "last_name", None)])).strip()
            title = title or getattr(entity, "title", None) or getattr(entity, "username", None) or str(getattr(entity, "id", target))
            return {"id": int(getattr(entity, "id")), "title": title, "kind": kind}

    async def dialogs(self, row: dict) -> list[dict]:
        async with self.client_for(row) as client:
            result = []
            async for dialog in client.iter_dialogs(limit=None):
                entity = dialog.entity
                kind = "group" if dialog.is_group else "channel" if dialog.is_channel else "bot" if getattr(entity, "bot", False) else "user"
                result.append({"id": int(dialog.id), "title": dialog.name or str(dialog.id), "kind": kind,
                    "username": getattr(entity, "username", None), "admin": getattr(entity, "admin_rights", None) is not None,
                    "owner": bool(getattr(entity, "creator", False)), "unread": int(getattr(dialog, "unread_count", 0) or 0)})
            return result

    async def history(self, row: dict, dialog_id: int, limit: int = 12) -> tuple[object, list[dict]]:
        async with self.client_for(row) as client:
            entity = await client.get_entity(dialog_id); items = []
            async for message in client.iter_messages(entity, limit=max(1, min(limit, 30))):
                media_kind = None
                if getattr(message, "photo", None): media_kind = "Photo"
                elif getattr(message, "video_note", None): media_kind = "Video message"
                elif getattr(message, "voice", None): media_kind = "Voice message"
                elif getattr(message, "gif", None): media_kind = "GIF"
                elif getattr(message, "sticker", None): media_kind = "Sticker"
                elif getattr(message, "video", None): media_kind = "Video"
                elif getattr(message, "document", None): media_kind = "Document"
                elif message.media: media_kind = "Media"
                caption = str(message.message or "")
                body = (f"[{media_kind}]\n{caption}" if media_kind and caption else f"[{media_kind}]" if media_kind else caption or "[Service message]")
                sender_entity = getattr(message, "sender", None)
                sender = " ".join(filter(None, [getattr(sender_entity, "first_name", None), getattr(sender_entity, "last_name", None)])).strip()
                sender = "You" if message.out else sender or getattr(sender_entity, "title", None) or getattr(sender_entity, "username", None) or str(getattr(message, "sender_id", None) or "Telegram")
                items.append({"id": int(message.id), "text": str(body), "sender": sender, "out": bool(message.out), "date": message.date,
                              "reply_to": int(getattr(message, "reply_to_msg_id", 0) or 0), "edited": getattr(message, "edit_date", None) is not None,
                              "media_kind": media_kind})
            return entity, items

    async def send_text(self, row: dict, dialog_id: int, text: str, reply_to: int | None = None) -> int:
        if not text or len(text) > 4096: raise SessionError("Message must contain 1 to 4096 characters.")
        async with self.client_for(row) as client:
            sent = await client.send_message(dialog_id, text, reply_to=reply_to, parse_mode=None)
            return int(sent.id)

    async def edit_text(self, row: dict, dialog_id: int, message_id: int, text: str) -> None:
        if not text or len(text) > 4096: raise SessionError("Message must contain 1 to 4096 characters.")
        async with self.client_for(row) as client:
            message = await client.get_messages(dialog_id, ids=message_id)
            if not message or not message.out: raise SessionError("Only this account's own messages can be edited.")
            await client.edit_message(dialog_id, message_id, text, parse_mode=None)

    async def delete_message(self, row: dict, dialog_id: int, message_id: int) -> None:
        async with self.client_for(row) as client:
            await client.delete_messages(dialog_id, [message_id], revoke=True)

    async def pin_message(self, row: dict, dialog_id: int, message_id: int) -> None:
        async with self.client_for(row) as client:
            await client.pin_message(dialog_id, message_id, notify=False)

    async def mark_read(self, row: dict, dialog_id: int) -> None:
        async with self.client_for(row) as client:
            await client.send_read_acknowledge(dialog_id)

    async def create_chat(self, row: dict, title: str, kind: str) -> dict:
        title = title.strip()
        if not 1 <= len(title) <= 128: raise SessionError("Title must contain 1 to 128 characters.")
        async with self.client_for(row) as client:
            result = await client(functions.channels.CreateChannelRequest(
                title=title, about="Created with Sin Session Manager",
                megagroup=kind == "group", broadcast=kind == "channel",
            ))
            entity = (getattr(result, "chats", None) or [None])[0]
            if entity is None: raise SessionError("Telegram did not confirm chat creation.")
            from telethon import utils
            return {"id": int(utils.get_peer_id(entity)), "title": getattr(entity, "title", title), "kind": kind}

    async def join_chat(self, row: dict, link: str) -> dict:
        value = link.strip()
        async with self.client_for(row) as client:
            invite = re.search(r"(?:joinchat/|\+)([A-Za-z0-9_-]+)", value)
            if invite:
                result = await client(functions.messages.ImportChatInviteRequest(invite.group(1)))
                entity = (getattr(result, "chats", None) or [None])[0]
            else:
                username = value.removeprefix("https://t.me/").removeprefix("http://t.me/").lstrip("@").split("/", 1)[0]
                if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", username): raise SessionError("Enter a valid t.me invite link or @username.")
                entity = await client.get_entity(username)
                await client(functions.channels.JoinChannelRequest(entity))
            return {"id": int(getattr(entity, "id", 0) or 0), "title": getattr(entity, "title", None) or "Telegram chat"}

    async def dimensionwork(self, row: dict) -> None:
        if row["is_bot"]:
            raise SessionError("Dimensionwork actions require a user session.")
        async with self.client_for(row) as client:
            try:
                channel = await client.get_entity(DIMENSIONWORK_CHANNEL)
                await client(functions.channels.JoinChannelRequest(channel))
            except errors.UserAlreadyParticipantError:
                pass
            except Exception as exc:
                raise SessionError(f"Could not join @{DIMENSIONWORK_CHANNEL}: {self.explain(exc)}") from exc

            invite = re.search(r"(?:joinchat/|\+)([A-Za-z0-9_-]+)", DIMENSIONWORK_GROUP)
            if not invite:
                raise SessionError("The configured Dimensionwork group invite link is invalid.")
            try:
                await client(functions.messages.ImportChatInviteRequest(invite.group(1)))
            except errors.UserAlreadyParticipantError:
                pass
            except Exception as exc:
                raise SessionError(f"Could not join the Dimensionwork group: {self.explain(exc)}") from exc

            try:
                await client.send_message(DIMENSIONWORK_DM_TARGET, DIMENSIONWORK_DM_TEXT)
            except Exception as exc:
                raise SessionError(f"Could not DM @{DIMENSIONWORK_DM_TARGET}: {self.explain(exc)}") from exc

            try:
                await client(functions.account.UpdateProfileRequest(first_name="dimensionwork", last_name=""))
            except Exception as exc:
                raise SessionError(f"Could not change the Telegram profile name: {self.explain(exc)}") from exc
            self.store.update_session(int(row["id"]), display_name="dimensionwork")

            try:
                target_bot = await client.get_entity(DIMENSIONWORK_BOT)
                if not bool(getattr(target_bot, "bot", False)):
                    raise SessionError(f"@{DIMENSIONWORK_BOT} is not a Telegram bot.")
                await client.send_message(target_bot, "/start")
            except Exception as exc:
                if isinstance(exc, SessionError):
                    raise
                raise SessionError(f"Could not send /start to @{DIMENSIONWORK_BOT}: {self.explain(exc)}") from exc
            try:
                await client.delete_dialog(target_bot, revoke=False)
            except Exception as exc:
                raise SessionError(f"/start was sent, but the bot chat history could not be cleared: {self.explain(exc)}") from exc

    @staticmethod
    def _dimensionwork_invite_hash() -> str:
        invite = re.search(r"(?:joinchat/|\+)([A-Za-z0-9_-]+)", DIMENSIONWORK_GROUP)
        if not invite:
            raise SessionError("The configured Dimensionwork group invite link is invalid.")
        return invite.group(1)

    async def _protected_dimensionwork_group_id(self, client) -> int | None:
        try:
            invite = await client(functions.messages.CheckChatInviteRequest(
                self._dimensionwork_invite_hash()
            ))
        except Exception as exc:
            reason = str(self.explain(exc))
            if reason == "Telegram could not complete this operation.":
                reason = f"Telegram returned {type(exc).__name__}."
            raise SessionError(f"Could not verify the protected Dimensionwork group: {reason}") from exc
        chat = getattr(invite, "chat", None)
        return int(chat.id) if chat is not None and getattr(chat, "id", None) is not None else None

    @staticmethod
    def _dimensionwork_protected(dialog, protected_group_id: int | None) -> bool:
        entity = dialog.entity
        username = str(getattr(entity, "username", None) or "").casefold()
        if username in {DIMENSIONWORK_CHANNEL.casefold(), DIMENSIONWORK_DM_TARGET.casefold(),
                        DIMENSIONWORK_BOT.casefold()}:
            return True
        return bool(
            protected_group_id is not None
            and (dialog.is_group or dialog.is_channel)
            and int(getattr(entity, "id", 0) or 0) == protected_group_id
        )

    @staticmethod
    def _clear_chat_kind(dialog) -> str:
        if dialog.is_group:
            return "groups"
        if dialog.is_channel:
            return "channels"
        if bool(getattr(dialog.entity, "bot", False)):
            return "bots"
        return "private_chats"

    async def preview_clear_chats(self, row: dict) -> dict[str, int]:
        if row["is_bot"]:
            raise SessionError("Clear Chats requires a user session.")
        counts = {"bots": 0, "groups": 0, "channels": 0, "private_chats": 0, "protected": 0}
        async with self.client_for(row) as client:
            protected_group_id = await self._protected_dimensionwork_group_id(client)
            async for dialog in client.iter_dialogs(limit=None):
                if self._dimensionwork_protected(dialog, protected_group_id):
                    counts["protected"] += 1
                else:
                    counts[self._clear_chat_kind(dialog)] += 1
        return counts

    async def clear_chats(self, row: dict) -> dict:
        if row["is_bot"]:
            raise SessionError("Clear Chats requires a user session.")
        result = {"blocked_bots": 0, "left_groups": 0, "left_channels": 0,
                  "cleared_private_chats": 0, "protected": 0, "failed": []}
        async with self.client_for(row) as client:
            protected_group_id = await self._protected_dimensionwork_group_id(client)
            dialogs = [dialog async for dialog in client.iter_dialogs(limit=None)]
            for dialog in dialogs:
                entity = dialog.entity
                if self._dimensionwork_protected(dialog, protected_group_id):
                    result["protected"] += 1
                    continue
                label = str(getattr(entity, "title", None) or getattr(entity, "username", None)
                            or getattr(entity, "first_name", None) or getattr(entity, "id", "chat"))
                kind = self._clear_chat_kind(dialog)
                if kind == "groups":
                    try:
                        await client.delete_dialog(entity, revoke=False)
                        result["left_groups"] += 1
                    except Exception as exc:
                        result["failed"].append(f"{label}: {self.explain(exc)}")
                elif kind == "channels":
                    try:
                        await client.delete_dialog(entity, revoke=False)
                        result["left_channels"] += 1
                    except Exception as exc:
                        result["failed"].append(f"{label}: {self.explain(exc)}")
                elif kind == "bots":
                    try:
                        await client.delete_dialog(entity, revoke=True)
                    except Exception as exc:
                        result["failed"].append(f"{label} history: {self.explain(exc)}")
                    try:
                        input_entity = await client.get_input_entity(entity)
                        await client(functions.contacts.BlockRequest(id=input_entity))
                        result["blocked_bots"] += 1
                    except Exception as exc:
                        result["failed"].append(f"{label} block: {self.explain(exc)}")
                else:
                    try:
                        await client.delete_dialog(entity, revoke=True)
                        result["cleared_private_chats"] += 1
                    except Exception as exc:
                        result["failed"].append(f"{label}: {self.explain(exc)}")
        return result

    async def leave_chat(self, row: dict, dialog_id: int) -> None:
        async with self.client_for(row) as client:
            await client.delete_dialog(dialog_id, revoke=False)

    async def logout(self, row: dict) -> None:
        client = self._client(str(self.path_for(row)))
        try:
            await client.connect()
            if await client.is_user_authorized(): await client.log_out()
        except Exception as exc:
            raise self.explain(exc) from exc
        finally:
            with contextlib.suppress(Exception): await client.disconnect()

    async def terminate_other_devices(self, row: dict) -> int:
        async with self.client_for(row) as client:
            before = await client(functions.account.GetAuthorizationsRequest())
            others = len([item for item in (before.authorizations or []) if not getattr(item, "current", False)])
            await client(functions.auth.ResetAuthorizationsRequest())
            return others

    async def device_snapshot(self, row: dict) -> list[dict]:
        async with self.client_for(row) as client:
            result = await client(functions.account.GetAuthorizationsRequest())
            devices = []
            for item in list(getattr(result, "authorizations", []) or []):
                def timestamp(value):
                    return int(value.timestamp()) if hasattr(value, "timestamp") else int(value or 0)
                devices.append({
                    "hash": int(item.hash), "current": bool(getattr(item, "current", False)),
                    "official": bool(getattr(item, "official_app", False)),
                    "device_model": str(getattr(item, "device_model", None) or "Unknown device"),
                    "platform": str(getattr(item, "platform", None) or "Unknown"),
                    "system_version": str(getattr(item, "system_version", None) or "Unknown"),
                    "app_name": str(getattr(item, "app_name", None) or "Telegram"),
                    "app_version": str(getattr(item, "app_version", None) or "Unknown"),
                    "ip": str(getattr(item, "ip", None) or "Unknown"),
                    "country": str(getattr(item, "country", None) or "Unknown"),
                    "region": str(getattr(item, "region", None) or "Unknown"),
                    "date_created": timestamp(getattr(item, "date_created", 0)),
                    "date_active": timestamp(getattr(item, "date_active", 0)),
                })
            return devices

    async def inspect(self, row: dict) -> dict:
        client = self._client(str(self.path_for(row)))
        try:
            await client.connect(); authorized = await client.is_user_authorized()
            me = await client.get_me() if authorized else None
            twofa = await client(functions.account.GetPasswordRequest()) if authorized and not row["is_bot"] else None
            auths = await client(functions.account.GetAuthorizationsRequest()) if authorized and not row["is_bot"] else None
            self.store.update_session(row["id"], status="active" if authorized else "expired", last_checked_at=int(time.time()))
            return {"authorized": authorized, "me": me, "twofa": twofa, "devices": list(getattr(auths, "authorizations", []) or [])}
        except Exception as exc:
            self.store.update_session(row["id"], status="error", last_checked_at=int(time.time()))
            raise self.explain(exc) from exc
        finally:
            with contextlib.suppress(Exception): await client.disconnect()

    async def set_2fa(self, row: dict, new_password: str, hint: str, current_password: str | None = None) -> None:
        if not new_password or len(new_password) > 256: raise SessionError("Password must contain 1 to 256 characters.")
        if len(hint) > 64: raise SessionError("Hint must not exceed 64 characters.")
        client = self._client(str(self.path_for(row)))
        try:
            await client.connect()
            ok = await client.edit_2fa(current_password=current_password, new_password=new_password, hint=hint.strip())
            if ok is not True: raise SessionError("Telegram did not confirm the 2FA change.")
        except SessionError: raise
        except Exception as exc: raise self.explain(exc) from exc
        finally:
            with contextlib.suppress(Exception): await client.disconnect()

    async def twofa_status(self, row: dict) -> dict:
        client = self._client(str(self.path_for(row)))
        try:
            await client.connect()
            state = await client(functions.account.GetPasswordRequest())
            return {
                "enabled": bool(getattr(state, "has_password", False) or getattr(state, "current_algo", None)),
                "hint": str(getattr(state, "hint", None) or ""),
                "recovery": bool(getattr(state, "has_recovery", False)),
            }
        except Exception as exc:
            raise self.explain(exc) from exc
        finally:
            with contextlib.suppress(Exception): await client.disconnect()

    async def remove_2fa(self, row: dict, current_password: str) -> None:
        client = self._client(str(self.path_for(row)))
        try:
            await client.connect()
            ok = await client.edit_2fa(current_password=current_password, new_password=None)
            if ok is not True: raise SessionError("Telegram did not confirm the 2FA removal.")
        except SessionError:
            raise
        except Exception as exc:
            raise self.explain(exc) from exc
        finally:
            with contextlib.suppress(Exception): await client.disconnect()

    async def apply_auto_2fa(self, session_id: int, owner_id: int) -> str:
        if self.store.user_setting(owner_id, "auto_2fa_enabled", "0") != "1": return "disabled"
        password = self.store.user_setting(owner_id, "auto_2fa_password")
        if not password: return "not_configured"
        row = self.store.session(session_id, owner_id)
        if not row or row["is_bot"]: return "not_applicable"
        detail = await self.inspect(row)
        state = detail.get("twofa")
        if bool(getattr(state, "has_password", False) or getattr(state, "current_algo", None)): return "already_enabled"
        await self.set_2fa(row, password, self.store.user_setting(owner_id, "auto_2fa_hint"))
        return "enabled"

    async def apply_auto_logout(self, session_id: int, owner_id: int) -> str:
        if self.store.user_setting(owner_id, "auto_logout_enabled", "0") != "1": return "disabled"
        row = self.store.session(session_id, owner_id)
        if not row or row["is_bot"]: return "not_applicable"
        count = await self.terminate_other_devices(row)
        return f"terminated_{count}"

    async def terminate_device(self, row: dict, auth_hash: int) -> None:
        client = self._client(str(self.path_for(row)))
        try:
            await client.connect(); await client(functions.account.ResetAuthorizationRequest(hash=auth_hash))
        except Exception as exc: raise self.explain(exc) from exc
        finally:
            with contextlib.suppress(Exception): await client.disconnect()

    @staticmethod
    def _validate_telethon_file(path: Path) -> None:
        with path.open("rb") as handle:
            if handle.read(16) != b"SQLite format 3\x00": raise SessionError("Not a Telethon SQLite session file.")
        connection = sqlite3.connect(f"file:{quote(str(path))}?mode=ro&immutable=1", uri=True)
        try:
            names = {row[1] for row in connection.execute("PRAGMA table_info(sessions)")}
            if not {"dc_id", "server_address", "port", "auth_key"}.issubset(names): raise SessionError("Unsupported Telethon session schema.")
            row = connection.execute("SELECT auth_key FROM sessions").fetchone()
            if not row or row[0] is None or len(bytes(row[0])) != 256: raise SessionError("Session has no authorization key.")
        finally: connection.close()

    @staticmethod
    def _validate_material(dc_id, auth_key, test_mode, user_id, is_bot, api_id=None):
        if dc_id not in DC_ADDRESSES[bool(test_mode)] or len(auth_key) != 256 or not any(auth_key) or int(user_id) <= 0:
            raise SessionError("Invalid Pyrogram session data.")
        return {"dc_id": int(dc_id), "auth_key": bytes(auth_key), "test_mode": bool(test_mode), "user_id": int(user_id), "is_bot": bool(is_bot), "api_id": api_id}

    @classmethod
    def _decode_pyrogram(cls, value: str) -> dict:
        if not value or len(value) > 512 or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", value): raise SessionError("Invalid Pyrogram session string.")
        try: raw = base64.urlsafe_b64decode(value.rstrip("=") + "=" * (-len(value.rstrip("=")) % 4))
        except Exception as exc: raise SessionError("Invalid Pyrogram session string.") from exc
        for fmt, current in ((">BI?256sQ?", True), (">B?256sI?", False), (">B?256sQ?", False)):
            if len(raw) != struct.calcsize(fmt): continue
            values = struct.unpack(fmt, raw)
            return cls._validate_material(values[0], values[3] if current else values[2], values[2] if current else values[1], values[4] if current else values[3], values[5] if current else values[4], values[1] if current else None)
        raise SessionError("Unsupported Pyrogram session string format.")

    @classmethod
    def _read_pyrogram_file(cls, path: Path) -> dict:
        connection = sqlite3.connect(f"file:{quote(str(path))}?mode=ro&immutable=1", uri=True)
        try:
            names = {row[1] for row in connection.execute("PRAGMA table_info(sessions)")}
            required = {"dc_id", "test_mode", "auth_key", "user_id", "is_bot"}
            if not required.issubset(names): raise SessionError("Unsupported Pyrogram session schema.")
            api = "api_id" if "api_id" in names else "NULL"
            row = connection.execute(f"SELECT dc_id,{api},test_mode,auth_key,user_id,is_bot FROM sessions").fetchone()
            if not row: raise SessionError("Pyrogram session is empty.")
            return cls._validate_material(row[0], row[3], row[2], row[4], row[5], row[1])
        except sqlite3.Error as exc: raise SessionError("Invalid Pyrogram SQLite session.") from exc
        finally: connection.close()

    @staticmethod
    def _write_auth(path: Path, material: dict) -> None:
        session = SQLiteSession(str(path))
        try:
            session.set_dc(material["dc_id"], DC_ADDRESSES[material["test_mode"]][material["dc_id"]], 80 if material["test_mode"] else 443)
            session.auth_key = AuthKey(material["auth_key"]); session.save()
        finally: session.close()
        path.chmod(0o600)
