import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from SinSessionBot.config import load_config
from SinSessionBot.bot import SessionManagerBot
from SinSessionBot.store import Access


class StandaloneTests(unittest.TestCase):
    def test_admin_configuration_is_explicit_and_isolated(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {'BOT_TOKEN': '123456:abcdefghijklmnopqrstuvwx', 'TELEGRAM_API_ID': '123', 'TELEGRAM_API_HASH': 'a'*32}, clear=True):
            with self.assertRaisesRegex(ValueError, 'ADMIN_USER_IDS'):
                load_config(Path(d))
            os.environ['ADMIN_USER_IDS'] = '42'
            config = load_config(Path(d))
            self.assertEqual(config.admin_ids, frozenset({42}))

    def test_admin_home_has_no_web_integration(self):
        bot = SessionManagerBot.__new__(SessionManagerBot)
        keyboard = bot._home_keyboard(Access(42, None, None, None, True, True))
        self.assertNotIn('sin:', repr(keyboard).lower())
