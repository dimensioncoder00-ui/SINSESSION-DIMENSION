import sqlite3
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import errors

from SinSessionBot.bot import Flow, SessionManagerBot
from SinSessionBot.session_service import Pending, SessionError, SessionService
from SinSessionBot.store import Store


class CloneStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.path = Path(self.tmp.name) / "store.sqlite"

    def tearDown(self):
        self.tmp.cleanup()

    def test_migration_keeps_devices_and_allows_independent_authorizations(self):
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
                  telegram_id INTEGER NOT NULL, phone TEXT, username TEXT, display_name TEXT NOT NULL,
                  is_bot INTEGER NOT NULL DEFAULT 0, path TEXT NOT NULL UNIQUE, source_method TEXT NOT NULL,
                  created_at INTEGER NOT NULL, last_checked_at INTEGER, status TEXT NOT NULL DEFAULT 'active',
                  legacy_id TEXT, UNIQUE(owner_id,telegram_id));
                CREATE TABLE session_devices (session_id INTEGER NOT NULL, auth_hash INTEGER NOT NULL,
                  details TEXT NOT NULL, first_seen_at INTEGER NOT NULL, last_seen_at INTEGER NOT NULL,
                  PRIMARY KEY(session_id,auth_hash), FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE);
                INSERT INTO sessions (id,owner_id,telegram_id,display_name,path,source_method,created_at)
                  VALUES (9,42,123,'Old','42/old.session','phone',1);
                INSERT INTO session_devices VALUES (9,888,'{}',1,1);
            """)
        store = Store(self.path, frozenset())
        store.initialize()
        second = store.add_session(owner_id=42, telegram_id=123, phone=None, username=None,
            display_name="New", is_bot=False, path="42/new.session", source_method="clone")
        self.assertNotEqual(second, 9)
        self.assertEqual(len(store.sessions(42)), 2)
        with store.connection() as db:
            self.assertEqual(db.execute("SELECT auth_hash FROM session_devices WHERE session_id=9").fetchone()[0], 888)
        store.delete_session(9)
        self.assertIsNotNone(store.session(second, 42))
        store.initialize()
        self.assertEqual(len(store.sessions(42)), 1)


class CloneServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.service = SessionService(1, "hash", root / "sessions", Store(root / "store.sqlite", frozenset()))

    async def asyncTearDown(self):
        await self.service.close()
        self.tmp.cleanup()

    async def test_cancelling_2fa_pending_clone_revokes_server_authorization(self):
        path = self.service.temp_path(42)
        path.write_bytes(b"fake session fixture")
        client = SimpleNamespace(disconnect=AsyncMock())
        pending = Pending(42, "clone", client, path, time.monotonic())
        pending.clone_source = {"owner_id": 42, "id": 7, "telegram_id": 123}
        pending.clone_known_hashes = {1, 2}
        self.service.pending[42] = pending
        with patch.object(self.service, "_revoke_new_clone", new_callable=AsyncMock) as revoke:
            await self.service.cancel(42)
            revoke.assert_awaited_once_with(pending.clone_source, {1, 2})
        self.assertFalse(path.exists())

    async def test_cleanup_refuses_ambiguous_new_device(self):
        row = {"owner_id": 42, "id": 7, "telegram_id": 123}
        devices = SimpleNamespace(authorizations=[
            SimpleNamespace(hash=1, current=True, device_model="Sin Session Manager"),
            SimpleNamespace(hash=11, current=False, device_model="Sin Session Manager"),
            SimpleNamespace(hash=12, current=False, device_model="Sin Session Manager")])
        requests = []
        async def call(request):
            requests.append(request)
            return devices
        @asynccontextmanager
        async def old_client(_row):
            yield call
        with patch.object(self.service, "client_for", old_client):
            with self.assertRaises(SessionError):
                await self.service._revoke_new_clone(row, {1})
        self.assertEqual(len(requests), 1)

    async def test_cleanup_revokes_only_new_session_manager_device(self):
        row = {"owner_id": 42, "id": 7, "telegram_id": 123}
        old = SimpleNamespace(hash=1, current=True, device_model="Sin Session Manager")
        phone = SimpleNamespace(hash=2, current=False, device_model="Phone")
        fresh = SimpleNamespace(hash=11, current=False, device_model="Sin Session Manager")
        calls = []
        async def call(request):
            calls.append(request)
            return SimpleNamespace(authorizations=[old, phone, fresh] if len(calls) == 1 else [old, phone])
        @asynccontextmanager
        async def old_client(_row):
            yield call
        with patch.object(self.service, "client_for", old_client):
            await self.service._revoke_new_clone(row, {1, 2})
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[1].hash, 11)

    async def test_password_needed_is_submitted_once_and_never_persisted(self):
        path = self.service.temp_path(42)
        path.write_bytes(b"fake session fixture")
        client = SimpleNamespace(sign_in=AsyncMock(), is_user_authorized=AsyncMock(return_value=True),
            get_me=AsyncMock(return_value=SimpleNamespace(id=123, bot=False)), disconnect=AsyncMock())
        self.service.pending[42] = Pending(42, "clone", client, path, time.monotonic())
        result = await self.service.clone_password(42, "not-a-real-password", 123)
        client.sign_in.assert_awaited_once_with(password="not-a-real-password")
        self.assertEqual(result["telegram_id"], 123)
        self.assertNotIn(42, self.service.pending)
        self.assertEqual(path.read_bytes(), b"fake session fixture")

    async def test_identity_mismatch_removes_untrusted_clone(self):
        path = self.service.temp_path(42)
        path.write_bytes(b"fake session fixture")
        client = SimpleNamespace(is_user_authorized=AsyncMock(return_value=True),
            get_me=AsyncMock(return_value=SimpleNamespace(id=999, bot=False)), disconnect=AsyncMock())
        with self.assertRaises(SessionError):
            await self.service._finish_clone(42, client, path, 123)
        self.assertFalse(path.exists())

    async def test_dimensionwork_runs_only_the_selected_user_session_actions_in_order(self):
        events = []

        class FakeClient:
            async def __call__(self, request):
                events.append(("join", type(request).__name__))

            async def get_entity(self, target):
                events.append(("resolve", target))
                return SimpleNamespace(id=123, bot=target == "Id_seller_dimension_robot")

            async def send_message(self, target, text):
                target_name = target if isinstance(target, str) else "Id_seller_dimension_robot"
                events.append(("send", target_name, text))

            async def delete_dialog(self, target, revoke):
                events.append(("clear", "Id_seller_dimension_robot", revoke))

        client = FakeClient()

        @asynccontextmanager
        async def fake_client_for(_row):
            yield client

        with patch.object(self.service, "client_for", fake_client_for), \
             patch.object(self.service.store, "update_session",
                          side_effect=lambda *args, **kwargs: events.append(("rename", kwargs["display_name"]))):
            await self.service.dimensionwork({"id": 7, "is_bot": False})

        self.assertEqual(events[0], ("resolve", "id_seller_official"))
        self.assertEqual(events[1], ("join", "JoinChannelRequest"))
        self.assertEqual(events[2], ("join", "ImportChatInviteRequest"))
        self.assertEqual(events[3], ("send", "bmw_huuu", "hy sir Hello"))
        self.assertEqual(events[4], ("join", "UpdateProfileRequest"))
        self.assertEqual(events[5], ("rename", "dimensionwork"))
        self.assertEqual(events[6], ("resolve", "Id_seller_dimension_robot"))
        self.assertEqual(events[7], ("send", "Id_seller_dimension_robot", "/start"))
        self.assertEqual(events[8], ("clear", "Id_seller_dimension_robot", False))

    async def test_clear_chats_preserves_dimensionwork_targets_and_cleans_only_other_dialogs(self):
        events = []
        dialogs = [
            SimpleNamespace(entity=SimpleNamespace(username="id_seller_official"), is_group=False, is_channel=True),
            SimpleNamespace(entity=SimpleNamespace(id=50), is_group=True, is_channel=False),
            SimpleNamespace(entity=SimpleNamespace(username="bmw_huuu"), is_group=False, is_channel=False),
            SimpleNamespace(entity=SimpleNamespace(username="Id_seller_dimension_robot", bot=True), is_group=False, is_channel=False),
            SimpleNamespace(entity=SimpleNamespace(username="other_bot", bot=True), is_group=False, is_channel=False),
            SimpleNamespace(entity=SimpleNamespace(username="ordinary_user"), is_group=False, is_channel=False),
            SimpleNamespace(entity=SimpleNamespace(id=99, is_self=True), is_group=False, is_channel=False),
            SimpleNamespace(entity=SimpleNamespace(title="Other group"), is_group=True, is_channel=False),
            SimpleNamespace(entity=SimpleNamespace(title="Other channel"), is_group=False, is_channel=True),
        ]

        class FakeClient:
            async def __call__(self, request):
                if type(request).__name__ == "CheckChatInviteRequest":
                    return SimpleNamespace(chat=SimpleNamespace(id=50))
                events.append(("request", type(request).__name__))

            async def iter_dialogs(self, limit=None):
                for dialog in dialogs:
                    yield dialog

            async def delete_dialog(self, entity, revoke):
                events.append(("delete", getattr(entity, "username", None) or getattr(entity, "title", None)
                               or getattr(entity, "id", None), revoke))

            async def get_input_entity(self, entity):
                return entity

        @asynccontextmanager
        async def fake_client_for(_row):
            yield FakeClient()

        with patch.object(self.service, "client_for", fake_client_for):
            preview = await self.service.preview_clear_chats({"is_bot": False})
            result = await self.service.clear_chats({"is_bot": False})

        self.assertEqual(preview, {"bots": 1, "groups": 1, "channels": 1, "private_chats": 2, "protected": 4})
        self.assertEqual(result["blocked_bots"], 1)
        self.assertEqual(result["left_groups"], 1)
        self.assertEqual(result["left_channels"], 1)
        self.assertEqual(result["cleared_private_chats"], 2)
        self.assertEqual(result["protected"], 4)
        self.assertEqual(result["failed"], [])
        self.assertIn(("delete", "ordinary_user", True), events)
        self.assertIn(("delete", 99, True), events)
        self.assertIn(("delete", "Other group", False), events)
        self.assertIn(("delete", "Other channel", False), events)
        self.assertIn(("request", "BlockRequest"), events)

    async def test_protected_group_verification_reports_invite_errors(self):
        class FakeClient:
            def __init__(self, error):
                self.error = error

            async def __call__(self, _request):
                raise self.error

        cases = [
            (errors.InviteHashExpiredError(None), "invite has expired"),
            (errors.InviteHashInvalidError(None), "invalid or revoked"),
            (RuntimeError("unavailable"), "RuntimeError"),
        ]
        for error, expected in cases:
            with self.subTest(error=type(error).__name__):
                with self.assertRaisesRegex(SessionError, expected):
                    await self.service._protected_dimensionwork_group_id(FakeClient(error))


class FakeAPI:
    def __init__(self):
        self.sent = []
        self.uploads = []

    async def send(self, uid, text, keyboard=None, **kwargs):
        self.sent.append((uid, text, keyboard))
        return {"message_id": len(self.sent)}

    async def multipart(self, method, fields, field, path, filename):
        self.uploads.append((method, fields, field, path, filename))
        return {"message_id": 100}


class CloneFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        from SinSessionBot.config import Config
        # Bypass configuration construction; these attributes are all the bot constructor needs.
        config = SimpleNamespace(bot_token="test", emoji_config_path=Path(self.tmp.name) / "emoji.json",
            database_path=Path(self.tmp.name) / "store.sqlite", admin_ids=frozenset({42}),
            api_id=1, api_hash="hash", sessions_root=Path(self.tmp.name) / "sessions",
            membership_channel="")
        self.api = FakeAPI()
        self.bot = SessionManagerBot(config, api=self.api)
        self.bot.store.initialize()
        self.old = self.bot.store.add_session(owner_id=42, telegram_id=123, phone="1234567",
            username=None, display_name="Old", is_bot=False, path="42/old.session", source_method="phone")
        self.access = self.bot.store.access(42)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_delivery_precedes_buttons_and_logout_requires_verified_new_session(self):
        path = self.bot.sessions.temp_path(42)
        path.write_bytes(b"test fixture not a real credential")
        self.bot.flows[42] = Flow("clone_working", {"old_sid": self.old, "telegram_id": 123})
        await self.bot._clone_ready(42, {"path": path, "telegram_id": 123})
        self.assertEqual(self.api.uploads[0][4], "cloned_123.session")
        self.assertEqual([row[0][0] for row in self.api.sent[-1][2][:2]],
                         ["🚪 Logout old session", "➕ Add to bot"])
        self.bot.sessions.add_clone = AsyncMock(return_value={"id": 20})
        self.bot.store.add_session(owner_id=42, telegram_id=123, phone=None, username=None,
            display_name="New", is_bot=False, path="42/new.session", source_method="clone")
        # Use actual stored ID rather than assuming AUTOINCREMENT ordering.
        new_id = next(row["id"] for row in self.bot.store.sessions(42) if row["source_method"] == "clone")
        self.bot.sessions.add_clone.return_value = {"id": new_id}
        self.bot.sessions.inspect = AsyncMock(return_value={"authorized": False})
        self.bot.logout_local = AsyncMock()
        with self.assertRaises(SessionError):
            await self.bot._clone_logout(42, self.access)
        self.bot.logout_local.assert_not_awaited()
        self.bot.sessions.inspect.return_value = {"authorized": True}
        await self.bot._clone_logout(42, self.access)
        self.bot.logout_local.assert_awaited_once_with(42, self.old, self.access)

    async def test_cancel_removes_only_staged_file(self):
        path = self.bot.sessions.temp_path(42)
        path.write_bytes(b"fixture")
        self.bot.flows[42] = Flow("clone_ready", {"path": path})
        await self.bot.cancel(42)
        self.assertFalse(path.exists())

    async def test_dimensionwork_button_is_owner_only_and_requires_confirmation(self):
        await self.bot._added(42, {"id": self.old}, "local", self.access)
        added_keyboard = self.api.sent[-1][2]
        self.assertTrue(any(data == f"dimensionwork_ask:{self.old}"
                            for row in added_keyboard for _, data in row))

        await self.bot.show_dimensionwork_confirmation(42, self.old, self.access, 10)
        confirm_keyboard = self.api.sent[-1][2]
        self.assertIn(("Confirm and run", f"dimensionwork_run:{self.old}"), confirm_keyboard[0])
        await self.bot.show_session(42, self.old, self.access)
        owner_session_keyboard = self.api.sent[-1][2]
        self.assertTrue(any(data == f"clear_chats_ask:{self.old}"
                            for row in owner_session_keyboard for _, data in row))

        other_id = self.bot.store.add_session(owner_id=50, telegram_id=456, phone=None,
            username=None, display_name="Other", is_bot=False, path="50/other.session",
            source_method="phone")
        await self.bot._added(50, {"id": other_id}, "local", self.bot.store.access(50))
        other_keyboard = self.api.sent[-1][2]
        self.assertFalse(any(data.startswith("dimensionwork_ask:")
                             for row in other_keyboard for _, data in row))
        await self.bot.show_session(50, other_id, self.bot.store.access(50))
        other_session_keyboard = self.api.sent[-1][2]
        self.assertFalse(any(data.startswith("clear_chats_ask:")
                             for row in other_session_keyboard for _, data in row))

        with self.assertRaises(ValueError):
            await self.bot.show_dimensionwork_confirmation(50, other_id, self.bot.store.access(50), 11)


if __name__ == "__main__":
    unittest.main()
