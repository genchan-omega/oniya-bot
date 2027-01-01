"""/mute で黙らせ、/unmute で戻す。DeepSeek は呼ばない。"""

import asyncio
import sqlite3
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
from oniya_bot.discord_app.command_texts import COMMANDS
from oniya_bot.storage.store import Store
from tests.support import TMP, TZ, new_store

BOT_USER = SimpleNamespace(id=999, name="oniya", display_name="おにや")
GUILD = SimpleNamespace(id=1, me=BOT_USER)


class Typing:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class MuteTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = new_store(f"mute-{self._testMethodName}.db")
        ds = DeepSeek("dummy", self.store, LLMConfig(), load_profile("oniya"))
        self.addAsyncCleanup(ds.tools.close)
        self.bot = create_bot(ds, self.store, mock.Mock(spec=Vision, enabled=False))
        self.bot.backfill = mock.AsyncMock()
        self.bot.generate = mock.AsyncMock(return_value="返事")
        ds.should_reply = mock.AsyncMock(return_value=(True, False, Plan(False)))
        self.said = []

        async def say(ctx, what, *, keep=()):
            self.said.append((what, self.store.is_muted(ctx.guild_id)))
            return what

        ds.say = say
        self.sent = []

        async def send(text, **kw):
            self.sent.append(text)

        self.channel = SimpleNamespace(id=60, send=send, typing=Typing, last_message_id=None)
        for p in (mock.patch.object(OniyaBot, "user", BOT_USER), mock.patch.object(events, "JUDGE_DELAY", 0),
                  mock.patch.object(events, "REPLY_MODE", "auto"), mock.patch.object(self.bot, "can_speak", return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    async def mention(self, text, mid):
        """サーバーで、bot をメンションして話しかける。"""
        self.channel.last_message_id = mid
        await self.bot.on_message(SimpleNamespace(
            id=mid, type=discord.MessageType.default, content=text, clean_content=text, mentions=[BOT_USER], guild=GUILD,
            author=SimpleNamespace(id=7, name="takeshi", display_name="たけし", bot=False), channel=self.channel, reference=None,
            attachments=[], embeds=[], stickers=[], message_snapshots=[], poll=None, created_at=datetime.now(timezone.utc)))

    async def command(self, name, guild_id=1, channel_id=60):
        """持ち主ではない人が、スラッシュコマンドを使う。"""
        out = mock.AsyncMock()
        await self.bot.tree.get_command(COMMANDS[name]["name"]).callback(SimpleNamespace(
            guild=GUILD if guild_id else None, guild_id=guild_id, channel_id=channel_id, channel=SimpleNamespace(id=channel_id),
            response=mock.AsyncMock(), followup=SimpleNamespace(send=out),
            user=SimpleNamespace(id=7, name="takeshi", display_name="たけし")))
        self.assertFalse(out.await_args.kwargs.get("ephemeral"))  # みんなに見える返事
        return out.await_args.args[0]

    async def test_silent_until_unmuted(self):
        self.assertIn("/" + COMMANDS["unmute"]["name"], await self.command("mute"))
        self.assertTrue(self.said[0][1])  # 返事の一言を作る前に、もう黙っている
        with mock.patch("time.time", return_value=4_000_000_000):  # 何十年たっても、時間では戻らない
            self.assertTrue(self.store.is_muted(1))
        self.assertTrue(Store(TMP / f"mute-{self._testMethodName}.db", TZ).is_muted(1))  # 起動し直しても続く
        await self.mention("おい", 1)
        self.assertEqual(self.sent, [])
        self.bot.generate.assert_not_awaited()  # 黙っている間は料金もかけない
        self.bot.deepseek.should_reply.assert_not_awaited()
        self.assertIn("また普通に話す", await self.command("unmute"))
        await self.mention("おい", 2)
        self.assertEqual(self.sent, ["返事"])

    async def test_reply_being_written_is_dropped(self):
        async def slow(*a):
            await self.command("mute")
            return "もう遅い"

        self.bot.generate = slow
        await self.mention("長い話して", 1)
        self.assertEqual(self.sent, [])

    async def test_long_reply_stops_halfway(self):
        async def send(text, **kw):
            self.sent.append(text)
            self.store.set_muted(1, True)

        self.channel.send = send
        self.bot.generate = mock.AsyncMock(return_value="\n".join(["あ" * 100] * 60))
        await self.mention("長い話して", 1)
        self.assertEqual(len(self.sent), 1)

    async def test_waiting_messages_are_dropped(self):
        state = self.bot.state(60, 1)
        async with state.lock:  # 前の返事を作っている間に、次の発言が順番を待っている
            waiting = asyncio.create_task(self.mention("次", 1))
            await asyncio.sleep(0.01)
            await self.command("mute")
        await waiting
        self.bot.generate.assert_not_awaited()

    async def test_reminders_are_still_sent(self):
        self.store.set_muted(1, True)
        self.store.add_reminder(guild_id=1, channel_id=60, user_id=7, text="現渡し", due_at=1, mention_user=False)
        self.bot.send_to = mock.AsyncMock()
        await self.bot.scheduler.coro(self.bot)
        self.assertIn("現渡し", self.bot.send_to.await_args.args[1])

    async def test_other_servers_are_not_muted(self):
        await self.command("mute", guild_id=None, channel_id=50)  # DM で使った
        self.assertFalse(self.store.is_muted(1))

    async def test_says_so_when_nothing_changes(self):
        self.assertIn("今は黙っていない", await self.command("unmute"))
        await self.command("mute")
        self.assertIn("もう黙っている", await self.command("mute"))

    def test_old_commands_are_gone(self):
        names = {c.name for c in self.bot.tree.get_commands()}
        self.assertLessEqual({COMMANDS["mute"]["name"], COMMANDS["unmute"]["name"]}, names)
        self.assertFalse({"quiet", "resume"} & names)
        self.assertEqual(self.bot.tree.get_command(COMMANDS["mute"]["name"]).parameters, [])

    def test_old_database_gets_the_new_column(self):
        path = TMP / "old-mute.db"
        Store(path, TZ).db.close()
        db = sqlite3.connect(path)
        db.execute("ALTER TABLE guild_settings DROP COLUMN muted")
        db.execute("INSERT INTO guild_settings (guild_id, reply_style) VALUES (1, 'x')")
        db.commit()
        db.close()
        self.assertFalse(Store(path, TZ).is_muted(1))


if __name__ == "__main__":
    unittest.main()
