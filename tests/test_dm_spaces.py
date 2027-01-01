"""DM は相手ごとに別の場所として扱い、ある人の記憶・リマインダー・設定が他の人の DM に出ない。"""

import json
import sqlite3
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import discord

from oniya_bot.ai.llm import DeepSeek, LLMConfig
from oniya_bot.ai.prompts import load_profile
from oniya_bot.ai.vision import Vision
from oniya_bot.app import create_bot
from oniya_bot.discord_app.command_texts import COMMANDS
from oniya_bot.discord_app.text import space_of
from oniya_bot.storage.models import space_id
from oniya_bot.storage.schema import SCHEMA
from oniya_bot.storage.store import Store
from oniya_bot.tools.context import ToolContext
from tests.support import TMP, TZ, new_store

# たけし（7）の DM は 50、はなこ（8）の DM は 51
A, B = space_id(None, 50), space_id(None, 51)
LATER = int(time.time()) + 86400


def ctx(space: int, channel: int, user: int, name: str) -> ToolContext:
    return ToolContext(guild_id=space, channel_id=channel, user_id=user, user_name=name, participants={name: user})


class Spaces(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = new_store(f"spaces-{self._testMethodName}.db")
        self.ds = DeepSeek("dummy", self.store, LLMConfig(), load_profile("oniya"))
        self.addAsyncCleanup(self.ds.tools.close)
        self.a, self.b = ctx(A, 50, 7, "たけし"), ctx(B, 51, 8, "はなこ")

    async def call(self, name: str, args: dict, c: ToolContext):
        return await getattr(self.ds.tools, f"_t_{name}")(args, c)

    def test_numbers_do_not_collide(self):
        self.assertEqual(space_id(123, 50), 123)
        self.assertEqual(len({A, B, 0, 50, 51}), 5)

    async def test_nothing_reaches_another_persons_dm(self):
        s = self.store
        await self.call("remember", {"content": "ひみつの記憶"}, self.a)
        s.add_memory(A, "summary", "ひみつの要約", None)
        s.set_style(A, "ひみつの口調")
        s.set_note(A, 7, "たけし", "ひみつのノート")
        rid = s.add_reminder(guild_id=A, channel_id=50, user_id=7, text="ひみつの予定", due_at=LATER, rule=None, mention_user=False)
        s.watch(A, 7, "7203", "ひみつの監視")
        s.set_muted(A, True)
        self.assertEqual(self.ds.server_prompt(self.a).count("ひみつ"), 4)
        self.assertNotIn("ひみつ", self.ds.server_prompt(self.b) or "")
        # はなこの DM に、たけしが参加者として紛れても出ない
        self.b.participants["たけし"] = 7
        self.assertNotIn("ひみつ", self.ds.server_prompt(self.b) or "")
        self.assertEqual(s.upcoming_reminders(B), [])
        self.assertFalse(s.cancel_reminder(B, rid))
        self.assertEqual(s.list_watchlist(B), [])
        self.assertFalse(s.is_muted(B))
        for table in ("reminders", "watchlist"):
            self.assertEqual(s.query_readonly(B, f"SELECT * FROM {table}")["rows"], [])
            self.assertEqual(len(s.query_readonly(A, f"SELECT * FROM {table}")["rows"]), 1)

    async def test_notices_go_to_the_dm_itself(self):
        self.assertEqual(self.store.home_channel(A), 50)
        self.assertIsNone(self.store.home_channel(1))

    async def test_night_tidy_covers_dms(self):
        self.store.add_memory(A, "fact", "覚えたこと", 7)
        self.store.add_memory(B, "fact", "昔のこと", 8, created_at=1)
        bot = create_bot(self.ds, self.store, mock.Mock(spec=Vision, enabled=False))
        self.ds.tidy_memories = mock.AsyncMock(return_value=[])
        await bot.tidy_memories(int(time.time()))
        self.ds.tidy_memories.assert_awaited_once_with(A)

    async def test_message_and_command_use_the_same_number(self):
        message = SimpleNamespace(guild=None, channel=SimpleNamespace(id=50))
        command = mock.Mock(spec=discord.Interaction, guild_id=None, channel_id=50)
        self.assertEqual({space_of(message), space_of(command)}, {A})
        self.assertEqual(space_of(mock.Mock(spec=discord.Interaction, guild_id=9, channel_id=50)), 9)

    async def test_reminders_command_lists_only_this_dm(self):
        for space, cid, uid, text in ((A, 50, 7, "たけしの予定"), (B, 51, 8, "はなこの予定")):
            self.store.add_reminder(guild_id=space, channel_id=cid, user_id=uid, text=text, due_at=LATER, rule=None, mention_user=False)
        bot = create_bot(self.ds, self.store, mock.Mock(spec=Vision, enabled=False))
        self.ds.say = mock.AsyncMock(return_value="一覧だ")
        it = mock.Mock(spec=discord.Interaction, guild_id=None, channel_id=51)
        it.user = SimpleNamespace(id=8, name="hanako", display_name="はなこ")
        it.response.defer, it.followup.send = mock.AsyncMock(), mock.AsyncMock()
        await bot.tree.get_command(COMMANDS["reminders"]["name"]).callback(it)
        sent = "".join(c.args[0] for c in it.followup.send.await_args_list)
        self.assertIn("はなこの予定", sent)
        self.assertNotIn("たけしの予定", sent)


class Split(unittest.TestCase):
    """全ての DM が 0 だった頃のデータベースを開くと、相手ごとに分かれる。"""

    def old(self, name: str, users: dict[int, int]):
        path = TMP / name
        db = sqlite3.connect(path)
        db.executescript(SCHEMA)
        for uid, cid in users.items():
            db.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, author_name, is_bot, is_self, content, created_at)"
                       " VALUES (?, 0, ?, ?, 'x', 0, 0, 'やあ', 1)", (cid * 10, cid, uid))
            db.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, author_name, is_bot, is_self, content, created_at)"
                       " VALUES (?, 0, ?, 999, 'おにや', 1, 1, 'おう', 1)", (cid * 10 + 1, cid))
            db.execute("INSERT INTO reminders (guild_id, channel_id, user_id, mention_user, text, due_at, created_at)"
                       " VALUES (0, ?, ?, 0, 'r', ?, 1)", (cid, uid, LATER))
            db.execute("INSERT INTO people (guild_id, user_id, name, note, updated_at) VALUES (0, ?, 'x', 'n', 1)", (uid,))
            db.execute("INSERT INTO watchlist (guild_id, user_id, code, created_at) VALUES (0, ?, '7203', 1)", (uid,))
        for uid in (*users, None):
            db.execute("INSERT INTO memories (guild_id, kind, content, user_id, created_at) VALUES (0, ?, 'm', ?, 1)",
                       ("fact" if uid else "summary", uid))
        db.execute("INSERT INTO memories (guild_id, kind, content, user_id, created_at) VALUES (1, 'fact', 'サーバー', 7, 1)")
        db.execute("INSERT INTO guild_settings (guild_id, reply_style) VALUES (0, '関西弁')")
        db.commit()
        return path, db

    def spaces(self, store: Store, table: str) -> list[int]:
        return sorted(r[0] for r in store.db.execute(f"SELECT guild_id FROM {table}"))

    def test_two_people(self):
        path, db = self.old("split2.db", {7: 50, 8: 51})
        db.close()
        with self.assertLogs("oniya-bot.store", "INFO"):
            s = Store(path, TZ)
        for table in ("reminders", "people", "watchlist"):
            self.assertEqual(self.spaces(s, table), [B, A], table)
        self.assertEqual(self.spaces(s, "messages"), [B, B, A, A])
        self.assertEqual(self.spaces(s, "memories"), [B, A, 0, 1])  # 要約は誰のものか分からないので残す。サーバーの分は動かさない
        self.assertIsNone(s.get_style(A) or s.get_style(B))

    def test_leftovers_are_not_given_away_later(self):
        path, db = self.old("split3.db", {7: 50, 8: 51})
        db.close()
        s = Store(path, TZ)
        s.db.execute("DELETE FROM messages")
        s.db.execute("DELETE FROM reminders WHERE user_id = 8")
        s.db.commit()
        s.db.close()
        self.assertEqual(self.spaces(Store(path, TZ), "memories"), [B, A, 0, 1])

    def test_one_person(self):
        path, db = self.old("split1.db", {7: 50})
        db.close()
        s = Store(path, TZ)
        self.assertEqual(self.spaces(s, "memories"), [A, A, 1])
        self.assertEqual(s.get_style(A), "関西弁")

    def test_unknown_person_blocks_the_guess(self):
        path, db = self.old("split4.db", {7: 50})
        db.execute("INSERT INTO memories (guild_id, kind, content, user_id, created_at) VALUES (0, 'fact', 'm', 8, 1)")
        db.commit()
        db.close()
        self.assertEqual(self.spaces(Store(path, TZ), "memories"), [A, 0, 0, 1])

    def test_records_follow_the_dm_they_were_made_in(self):
        path, db = self.old("split5.db", {7: 50, 8: 51})
        db.execute("INSERT INTO benefits (guild_id, user_id, user_name, company, content, source_channel_id, reminder_ids, created_at, updated_at)"
                   " VALUES (0, 8, 'はなこ', '仮の会社', '食事券', 50, ?, 1, 1)", (json.dumps([1]),))
        db.commit()
        db.close()
        self.assertEqual(self.spaces(Store(path, TZ), "benefits"), [A])


if __name__ == "__main__":
    unittest.main()
