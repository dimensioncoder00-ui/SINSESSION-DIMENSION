import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from SinSessionBot.emojis import EmojiConfig
from SinSessionBot.telegram_api import BotAPI, BotAPIError


class EmojiConfigTests(unittest.TestCase):
    def config(self, values):
        temp = TemporaryDirectory()
        path = Path(temp.name) / "emoji_config.json"
        path.write_text(json.dumps(values), encoding="utf-8")
        return temp, EmojiConfig(path)

    def test_blank_id_keeps_plain_message_and_button_emoji(self):
        temp, config = self.config({})
        try:
            self.assertEqual(config.render_text("✅ Ready"), "✅ Ready")
            self.assertEqual(config.button("🗑 Delete", "del:1")["text"], "🗑 Delete")
        finally:
            temp.cleanup()

    def test_configured_id_upgrades_message_and_button(self):
        temp, config = self.config({"success_emojid": "5368324170671202286"})
        try:
            self.assertIn('emoji-id="5368324170671202286"', config.render_text("✅ Ready"))
            button = config.button("✅ Save", "save")
            self.assertEqual(button["text"], "Save")
            self.assertEqual(button["icon_custom_emoji_id"], "5368324170671202286")
            self.assertEqual(button["style"], "success")
        finally:
            temp.cleanup()

    def test_button_styles(self):
        temp, config = self.config({})
        try:
            self.assertEqual(config.button("Remove", "del:x")["style"], "danger")
            self.assertEqual(config.button("Add", "add")["style"], "success")
            self.assertEqual(config.button("Back", "home")["style"], "danger")
            copied = config.button("Copy phone", "copytext:+447700900123")
            self.assertEqual(copied["copy_text"]["text"], "+447700900123")
            self.assertNotIn("callback_data", copied)
            linked = config.button("Updates", "url:https://t.me/ExampleChannel")
            self.assertEqual(linked["url"], "https://t.me/ExampleChannel")
            self.assertNotIn("callback_data", linked)
            self.assertEqual(config.button("Groups", "chats:1:group:0")["style"], "success")
            self.assertEqual(config.button("Country / region", "sessionregions")["style"], "success")
            self.assertEqual(config.button("Next", "list:all:1")["style"], "success")
            self.assertEqual(config.button("Bulk health", "bulkhealth")["style"], "success")
            self.assertEqual(config.button("Export multiple", "multiexport")["style"], "success")
        finally:
            temp.cleanup()

    def test_invalid_id_is_rejected(self):
        temp = TemporaryDirectory()
        try:
            path = Path(temp.name) / "emoji_config.json"
            path.write_text('{"success_emojid":"not-an-id"}', encoding="utf-8")
            with self.assertRaises(ValueError):
                EmojiConfig(path)
        finally:
            temp.cleanup()


if __name__ == "__main__":
    unittest.main()


class BotAPIFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_unavailable_custom_emoji_falls_back_to_plain(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "emoji_config.json"
            path.write_text(json.dumps({"success_emojid": "5368324170671202286"}), encoding="utf-8")
            api = BotAPI("12345:abcdefghijklmnopqrstuvwxyz", path)
            calls = []

            async def fake_call(method, payload=None):
                calls.append((method, payload))
                if len(calls) == 1: raise BotAPIError("custom emoji rejected")
                return {"message_id": 42}

            api.call = fake_call
            await api.send(7, "✅ Ready", [[("✅ Save", "save")]])
            self.assertIn("tg-emoji", calls[0][1]["text"])
            self.assertEqual(calls[1][1]["text"], "✅ Ready")
            self.assertNotIn("style", calls[1][1]["reply_markup"]["inline_keyboard"][0][0])

    async def test_new_keyboard_messages_do_not_rewrite_or_delete_old_panel(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "emoji_config.json"
            path.write_text("{}", encoding="utf-8")
            api = BotAPI("12345:abcdefghijklmnopqrstuvwxyz", path)
            calls = []

            async def fake_call(method, payload=None):
                calls.append((method, payload))
                return {"message_id": len(calls)}

            api.call = fake_call
            await api.send(7, "First", [[("Menu", "home")]])
            await api.send(7, "Second", [[("Menu", "home")]])
            self.assertEqual([method for method, _ in calls], ["sendMessage", "sendMessage"])

    async def test_explicit_inline_navigation_edits_requested_message(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "emoji_config.json"
            path.write_text("{}", encoding="utf-8")
            api = BotAPI("12345:abcdefghijklmnopqrstuvwxyz", path)
            calls = []

            async def fake_call(method, payload=None):
                calls.append((method, payload))
                return {"message_id": 44}

            api.call = fake_call
            await api.send(7, "Sessions", [[("Back", "home")]], edit_message_id=44)
            self.assertEqual(calls[0][0], "editMessageText")
            self.assertEqual(calls[0][1]["message_id"], 44)
