"""/update: 成功したら、新しいコードがなくても必ず再起動する。失敗したら動いているまま残す。外にはつながない。"""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest import mock

from oniya_bot.ai.llm import DeepSeek, LLMConfig
from oniya_bot.ai.prompts import load_profile
from oniya_bot.ai.vision import Vision
from oniya_bot.app import create_bot
from oniya_bot.discord_app import commands
from oniya_bot.discord_app.command_texts import COMMANDS
from oniya_bot.updater import UpdateResult
from tests import TMP
from tests.support import new_store


class UpdateTest(unittest.IsolatedAsyncioTestCase):
    async def run_update(self, result: UpdateResult) -> tuple[bool, bool, str]:
        """(再起動を頼んだか, bot を閉じたか, 返事に伝えさせたこと)。"""
        store = new_store(f"{self._testMethodName}.db")
        ds = DeepSeek("dummy", store, LLMConfig(), load_profile("oniya"))
        ds.say = mock.AsyncMock(side_effect=lambda ctx, what, keep=(): what)
        bot = create_bot(ds, store, mock.Mock(spec=Vision, enabled=False))
        self.note = TMP / f"{self._testMethodName}.json"
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=7, name="takeshi", display_name="たけし"), guild=SimpleNamespace(id=1), guild_id=1, channel_id=5,
            application_id=9, token="t", response=SimpleNamespace(defer=mock.AsyncMock()), followup=SimpleNamespace(send=mock.AsyncMock()),
        )
        with mock.patch.object(bot, "is_admin", mock.AsyncMock(return_value=True)), mock.patch.object(bot, "close", mock.AsyncMock()) as close, \
                mock.patch.object(commands, "RESTART_NOTE", self.note), mock.patch.object(commands, "space_of", return_value=1), \
                mock.patch.object(commands.updater, "update", mock.AsyncMock(return_value=result)):
            await bot.tree.get_command(COMMANDS["update"]["name"]).callback(interaction)
        return bot.restart_requested, close.await_count == 1, ds.say.call_args.args[1]

    async def test_restarts_even_when_already_latest(self):
        asked, closed, said = await self.run_update(UpdateResult(True, old="aaa", new="aaa", message="すでに最新です"))
        self.assertTrue(asked and closed)
        self.assertIn("再起動", said)
        self.assertEqual(json.loads(self.note.read_text())["new"], "aaa")

    async def test_restarts_after_update(self):
        asked, closed, _ = await self.run_update(UpdateResult(True, changed=True, old="aaa", new="bbb", message="更新しました"))
        self.assertTrue(asked and closed)

    async def test_failure_keeps_running(self):
        asked, closed, said = await self.run_update(UpdateResult(False, old="aaa", message="GitHub から取得できませんでした"))
        self.assertFalse(asked or closed or self.note.exists())
        self.assertNotIn("再起動", said)


if __name__ == "__main__":
    unittest.main()
