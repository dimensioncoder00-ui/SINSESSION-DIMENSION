import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from SinSessionBot.bot import Flow, SessionManagerBot


class FileDestinationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot: Any = object.__new__(SessionManagerBot)
        self.bot.api = SimpleNamespace(send=AsyncMock())
        self.bot.cancel = AsyncMock()
        self.bot._flow_message = AsyncMock()
        self.bot._import_dropped_document = AsyncMock()
        self.access = SimpleNamespace(is_admin=True)
        self.message = {'document': {'file_id': 'test-file', 'file_name': 'test.session'}}

    async def test_explicit_local_upload_keeps_selected_destination(self):
        flow = Flow('telethon_file', {'target': 'local', 'method': 'telethon_file'})
        self.bot.flows = {1: flow}
        await self.bot._message(1, self.message, self.access)
        self.bot._flow_message.assert_awaited_once_with(1, self.message, '', flow, self.access)
        self.bot.cancel.assert_not_awaited()
        self.bot._import_dropped_document.assert_not_awaited()

    async def test_unsolicited_file_keeps_local_quick_import(self):
        self.bot.flows = {}
        await self.bot._message(1, self.message, self.access)
        self.bot._import_dropped_document.assert_awaited_once_with(1, self.message['document'], self.access)
        self.bot._flow_message.assert_not_awaited()
