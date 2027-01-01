"""覚えていること: remember の置き換えと、夜の整理（食い違いは新しい方を正とし、怪しい整理は捨てる）。"""

import asyncio
import json
import unittest

from oniya_bot.ai.llm import DeepSeek, LLMConfig
from oniya_bot.ai.prompts import PROMPTS_DIR, Profile, load
from oniya_bot.discord_app.mentions import NO_MENTIONS, TASK_MENTIONS
from oniya_bot.tools.context import ToolContext
from oniya_bot.tools.runner import ToolRunner
from tests.support import new_store

DAY = 86400


def make_llm(store, answer):
    d = DeepSeek("test-key", store, LLMConfig(model="m"), Profile("oniya", "おにや"))

    async def plain(system, user, **kw):
        d.seen = user
        return json.dumps(answer, ensure_ascii=False) if not isinstance(answer, str) else answer

    d._plain = plain
    return d


class Replace(unittest.TestCase):
    def setUp(self):
        self.store = new_store("memory_replace.db")
        self.store.db.execute("DELETE FROM memories")
        self.runner = ToolRunner("", self.store)
        self.ctx = ToolContext(guild_id=1, channel_id=1, user_id=7, user_name="たけし")

    def remember(self, **a):
        return json.loads(asyncio.run(self.runner.run("remember", json.dumps(a), self.ctx)))

    def test_replaces_old_memories(self):
        old = self.store.add_memory(1, "fact", "定例は9:00に出す", 7)
        out = self.remember(content="定例は11:30と16:00に出す", replaces=[old])
        self.assertEqual(out["replaced"], [old])
        self.assertEqual([m["content"] for m in self.store.list_memories(1, "fact", 10)], ["定例は11:30と16:00に出す"])

    def test_unknown_id_saves_nothing(self):
        out = self.remember(content="新しい決まり", replaces=[99999])
        self.assertIn("error", out)
        self.assertEqual(self.store.list_memories(1, "fact", 10), [])


class Tidy(unittest.TestCase):
    def setUp(self):
        self.store = new_store("memory_tidy.db")
        self.store.db.execute("DELETE FROM memories")
        t = 1_797_000_000
        self.a = self.store.add_memory(1, "fact", "定例リマインダーはメンションなしで流す", 7, created_at=t)
        self.b = self.store.add_memory(1, "fact", "定例リマインダーは@everyone付きで出す", 7, created_at=t + DAY)
        self.c = self.store.add_memory(1, "fact", "毎週金曜は配信日", 7, created_at=t)
        self.d = self.store.add_memory(1, "fact", "金曜は配信の日", 7, created_at=t + 60)

    def contents(self):
        return sorted(m["content"] for m in self.store.list_memories(1, "fact", 10))

    def test_newer_wins_and_duplicates_merge(self):
        d = make_llm(self.store, {"delete": [{"id": self.a, "by": self.b}], "merge": [{"ids": [self.c, self.d], "content": "毎週金曜は配信日"}]})
        done = asyncio.run(d.tidy_memories(1))
        self.assertEqual(len(done), 2)
        self.assertEqual(self.contents(), ["定例リマインダーは@everyone付きで出す", "毎週金曜は配信日"])
        merged = [m for m in self.store.list_memories(1, "fact", 10) if m["content"] == "毎週金曜は配信日"][0]
        self.assertEqual(merged["created_at"], 1_797_000_060)  # まとめた記憶は、元の新しい方の日付を引き継ぐ
        self.assertIn("保存した日時", load(PROMPTS_DIR / "MEMORY_TIDY.md"))
        self.assertRegex(d.seen, r"\[\d+\] \d{4}-\d{2}-\d{2} \d{2}:\d{2} ")  # 日付つきで渡す

    def test_rejects_unsafe_plans(self):
        before = self.contents()
        for bad in (
            {"delete": [{"id": 99999, "by": self.b}]},  # 知らない id
            {"delete": [{"id": self.a, "by": self.b}], "merge": [{"ids": [self.a, self.b], "content": "x"}]},  # 同じ id を2回
            {"delete": [{"id": self.b, "by": self.a}]},  # 新しい方を消す（12/21 の試しで実際に出た）
            {"delete": [{"id": self.a, "by": self.b}, {"id": self.b, "by": self.d}]},  # 置き換える方も消える
            {"merge": [{"ids": [self.c], "content": "1件だけ"}]},
            {"delete": [{"id": i, "by": self.d} for i in (self.a, self.b, self.c)]},  # 消しすぎ
            "json ではない",
        ):
            d = make_llm(self.store, bad)
            self.assertEqual(asyncio.run(d.tidy_memories(1)), [], bad)
        self.assertEqual(self.contents(), before)

    def test_prompt_shows_dates(self):
        d = make_llm(self.store, {})
        text = d.server_prompt(ToolContext(guild_id=1, channel_id=1, user_id=7, user_name="たけし"))
        self.assertIn("新しい方に従う", text)
        self.assertRegex(text, rf"\[{self.b}\] \d{{4}}-\d{{2}}-\d{{2}} \d{{2}}:\d{{2}} 定例リマインダーは@everyone付きで出す")

    def test_nothing_to_change(self):
        d = make_llm(self.store, {"merge": [], "delete": []})
        self.assertEqual(asyncio.run(d.tidy_memories(1)), [])


class Mentions(unittest.TestCase):
    def test_replies_never_mention(self):

        self.assertFalse(NO_MENTIONS.everyone or NO_MENTIONS.roles or NO_MENTIONS.users)
        self.assertFalse(TASK_MENTIONS.everyone or TASK_MENTIONS.roles)
        self.assertTrue(TASK_MENTIONS.users)


if __name__ == "__main__":
    unittest.main()
