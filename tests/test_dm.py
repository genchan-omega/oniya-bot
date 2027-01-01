"""DM では、メンションがなくても最初の発言から返事をする。サーバーのチャンネルでは今までどおり。"""

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import discord

from oniya_bot.ai.llm import DeepSeek, LLMConfig
from oniya_bot.ai.planning import Plan
from oniya_bot.ai.prompts import load_profile
from oniya_bot.ai.vision import Vision
from oniya_bot.app import create_bot
from oniya_bot.discord_app import events
from oniya_bot.discord_app.client import OniyaBot
from tests.support import new_store

BOT_USER = SimpleNamespace(id=999, name="oniya", display_name="おにや")


class DirectMessage(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = new_store(f"dm-{self._testMethodName}.db")
        ds = DeepSeek("dummy", self.store, LLMConfig(), load_profile("oniya"))
        self.bot = create_bot(ds, self.store, mock.Mock(spec=Vision, enabled=False))
        self.addAsyncCleanup(ds.tools.close)
        self.bot.respond, self.bot.backfill = mock.AsyncMock(), mock.AsyncMock()
        ds.should_reply = mock.AsyncMock(return_value=(False, False, Plan(False)))
        for p in (mock.patch.object(OniyaBot, "user", BOT_USER), mock.patch.object(events, "JUDGE_DELAY", 0),
                  mock.patch.object(events, "REPLY_MODE", "auto"), mock.patch.object(self.bot, "can_speak", return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    async def say(self, text, *, mid, guild=None, mentions=()):
        author = SimpleNamespace(id=7, name="takeshi", display_name="たけし", bot=False)
        await self.bot.on_message(SimpleNamespace(
            id=mid, type=discord.MessageType.default, content=text, clean_content=text, author=author, mentions=list(mentions), guild=guild,
            channel=SimpleNamespace(id=50 if guild is None else 60), reference=None, attachments=[], embeds=[], stickers=[],
            message_snapshots=[], poll=None, created_at=datetime.now(timezone.utc)))

    async def test_first_message_is_answered_without_judging(self):
        await self.say("今日の日経どう？", mid=1)
        self.bot.respond.assert_awaited_once()
        self.bot.deepseek.should_reply.assert_not_awaited()

    async def test_naming_someone_else_is_still_for_the_bot(self):
        await self.say("この人のクロス教えて", mid=2, mentions=[SimpleNamespace(id=8)])
        self.bot.respond.assert_awaited_once()

    async def test_during_a_conversation_it_is_judged_as_before(self):
        self.bot.state(50, -50).extend(int(datetime.now().timestamp()))
        await self.say("なるほど", mid=3)
        self.bot.deepseek.should_reply.assert_awaited_once()
        self.bot.respond.assert_not_awaited()

    async def test_server_channel_still_needs_a_mention(self):
        await self.say("今日の日経どう？", mid=4, guild=SimpleNamespace(id=1, me=BOT_USER))
        self.bot.respond.assert_not_awaited()
        self.bot.deepseek.should_reply.assert_not_awaited()

    async def test_mute_works_in_dm(self):
        self.store.set_muted(-50, True)
        await self.say("今日の日経どう？", mid=5)
        self.bot.respond.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
