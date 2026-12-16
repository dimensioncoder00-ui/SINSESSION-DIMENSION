import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from SinSessionBot.bot import SessionManagerBot, calling_code, datetime_ist, region_label, stamp
from SinSessionBot.session_service import SessionService
from SinSessionBot.store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "bot.sqlite3", frozenset({10}))
        self.store.initialize()

    def tearDown(self):
        self.temp.cleanup()

    def test_access_subscription_and_admin(self):
        self.assertTrue(self.store.access(10).active)
        self.assertTrue(self.store.access(10).is_admin)
        self.assertFalse(self.store.access(20).active)
        self.store.grant(20, None, 10)
        self.assertTrue(self.store.access(20).active)
        self.store.revoke(20, 10)
        self.assertFalse(self.store.access(20).active)

    def test_expiry_is_enforced(self):
        self.store.grant(20, int(time.time()) - 1, 10)
        self.assertFalse(self.store.access(20).active)
        self.assertEqual(self.store.expired_users(), [20])

    def test_session_is_scoped_to_owner(self):
        sid = self.store.add_session(owner_id=20, telegram_id=99, phone=None, username="x",
            display_name="X", is_bot=False, path="20/99.session", source_method="phone")
        self.assertIsNotNone(self.store.session(sid, 20))
        self.assertIsNone(self.store.session(sid, 21))

    def test_removing_local_session_deletes_file_and_database_record(self):
        root = Path(self.temp.name) / "sessions"
        path = root / "20" / "99.session"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"local session")
        sid = self.store.add_session(owner_id=20, telegram_id=99, phone=None, username=None,
            display_name="Account", is_bot=False, path="20/99.session", source_method="phone")
        service = SessionService(1, "hash", root, self.store)

        service.remove_local_session(self.store.session(sid, 20))

        self.assertFalse(path.exists())
        self.assertIsNone(self.store.session(sid, 20))

    def test_automation_settings_are_scoped_to_each_user(self):
        self.store.set_user_setting(20, "auto_2fa_password", "one")
        self.store.set_user_setting(21, "auto_2fa_password", "two")
        self.assertEqual(self.store.user_setting(20, "auto_2fa_password"), "one")
        self.assertEqual(self.store.user_setting(21, "auto_2fa_password"), "two")
        self.assertEqual(self.store.user_setting(22, "auto_2fa_password"), "")
        self.assertEqual(self.store.user_setting(20, "device_alerts_enabled", "0"), "0")

    def test_dimensionwork_renames_existing_and_future_sessions_and_restores_names(self):
        first_id = self.store.add_session(owner_id=20, telegram_id=99, phone=None, username=None,
            display_name="Original name", is_bot=False, path="20/99.session", source_method="phone")
        other_id = self.store.add_session(owner_id=21, telegram_id=100, phone=None, username=None,
            display_name="Other user", is_bot=False, path="21/100.session", source_method="phone")

        self.store.set_dimensionwork_enabled(20, True)
        self.assertEqual(self.store.session(first_id, 20)["display_name"], "dimensionwork")
        new_id = self.store.add_session(owner_id=20, telegram_id=101, phone=None, username=None,
            display_name="New account", is_bot=False, path="20/101.session", source_method="phone")
        self.assertEqual(self.store.session(new_id, 20)["display_name"], "dimensionwork")
        self.assertEqual(self.store.session(other_id, 21)["display_name"], "Other user")

        self.store.set_dimensionwork_enabled(20, False)
        self.assertEqual(self.store.session(first_id, 20)["display_name"], "Original name")
        self.assertEqual(self.store.session(new_id, 20)["display_name"], "New account")
        self.assertEqual(self.store.user_setting(20, "dimensionwork_enabled", "0"), "0")

    def test_device_snapshot_baseline_and_new_device_detection(self):
        sid = self.store.add_session(owner_id=20, telegram_id=99, phone="919999999999", username="x",
            display_name="X", is_bot=False, path="20/99.session", source_method="phone")
        first = {"hash": 1, "current": True, "device_model": "Stored session"}
        other = {"hash": 2, "current": False, "device_model": "New phone"}
        self.assertEqual(self.store.sync_devices(sid, [first]), [])
        self.assertEqual(self.store.sync_devices(sid, [first, other]), [other])
        self.assertEqual(self.store.sync_devices(sid, [first, other]), [])

    def test_country_calling_code_grouping(self):
        self.assertEqual(calling_code("+91 99999 99999"), "+91")
        self.assertEqual(calling_code("+1 202 555 0100"), "+1")
        self.assertEqual(calling_code("+358 40 1234567"), "+358")
        self.assertEqual(calling_code(None), "unknown")
        self.assertEqual(region_label("+91"), "India")
        self.assertEqual(region_label("+1"), "United States / Canada")

    def test_callback_loading_notices_are_contextual(self):
        self.assertEqual(SessionManagerBot._callback_notice("bulkhealth"), "Checking session health…")
        self.assertEqual(SessionManagerBot._callback_notice("chat:1:22"), "")
        self.assertEqual(SessionManagerBot._callback_notice("chats:1:all:0"), "Loading your chat inventory…")
        self.assertEqual(SessionManagerBot._callback_notice("export:1"), "Preparing your export…")

    def test_duration_parser(self):
        self.assertIsNone(SessionManagerBot._duration("lifetime"))
        remaining = SessionManagerBot._duration("7d") - int(time.time())
        self.assertGreaterEqual(remaining, 7 * 86400 - 1)
        with self.assertRaises(ValueError):
            SessionManagerBot._duration("seven days")

    def test_all_display_times_use_12_hour_ist(self):
        value = datetime(2026, 9, 4, 18, 45, tzinfo=UTC)
        self.assertEqual(datetime_ist(value), "05 Sep 2026, 12:15 AM IST")
        self.assertEqual(stamp(int(value.timestamp())), "05 Sep 2026, 12:15 AM IST")


if __name__ == "__main__":
    unittest.main()
