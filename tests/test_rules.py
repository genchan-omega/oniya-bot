"""頼まれた決まりを最初から守れるように、DeepSeek に渡す文章が組み立てられているか。DeepSeek は呼ばない。"""

import json
import re
import unittest
from pathlib import Path

from oniya_bot.ai.llm import DeepSeek, LLMConfig
from oniya_bot.ai.planning import Plan
from oniya_bot.ai.prompts import PROMPTS_DIR, load, load_profile
from oniya_bot.discord_app import schedule
from oniya_bot.tools.context import ToolContext
from tests.support import msg, new_store
from tests.test_tasks import calls, says


class RulesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = new_store(f"rules-{self._testMethodName}.db")
        self.ds = DeepSeek("dummy", self.store, LLMConfig(), load_profile("oniya"))
        self.addAsyncCleanup(self.ds.tools.close)
        self.ctx = ToolContext(guild_id=1, channel_id=1, user_id=7, user_name="たけし", participants={"たけし": 7})

    async def ask(self, said, *choices):
        """said への返事を作らせ、(返事, 渡した文章, thinking) を返す。"""
        sent = {}

        async def create(messages, **kw):
            sent.setdefault("messages", [m.get("content") for m in messages])
            sent.setdefault("think", kw.get("think"))
            return left.pop(0)

        left = list(choices)
        self.ds._create = create
        text = await self.ds.answer([msg(said)], self.ctx, plan=Plan(False))
        self.assertEqual(left, [])
        return text, sent["messages"], sent["think"]

    async def test_rules_come_last_before_the_conversation(self):
        self.store.set_style(1, "短く書く")
        self.store.add_memory(1, "fact", "絵文字を使わない", 7)
        self.store.add_memory(1, "summary", "昔の話", None)
        self.store.set_note(1, 7, "たけし", "株が好き")
        server = self.ds.server_prompt(self.ctx)
        rules = server.index("# 必ず守る決まり")
        self.assertGreater(rules, server.index("昔の話"))
        self.assertGreater(rules, server.index("株が好き"))
        self.assertIn("短く書く", server[rules:])
        self.assertIn("絵文字を使わない", server[rules:])

    async def test_new_rule_gets_the_steps_and_time_to_think(self):
        note = json.dumps({"request": "⏰を出さない", "reason": "プログラムが付ける"})
        with self.assertLogs("oniya-bot.tools", "WARNING") as logs:
            text, sent, think = await self.ask("これいらん。今後出力しないようにしろ", calls("note_code_fix", note), says("コードの修正がいる。"))
        self.assertEqual(text, "コードの修正がいる。")  # 記録したので、「登録していない」の確かめ直しは起きない
        self.assertTrue(think)
        self.assertIn("これからのやり方の頼み", sent[-1])
        self.assertIn("あなたには変えられないこと", sent[0])
        self.assertIn("コードの修正が必要な頼み", logs.output[0])

    async def test_other_messages_do_not_get_the_steps(self):
        _, sent, think = await self.ask("今日の日経どう？", says("下げた。"))
        self.assertNotIn("これからのやり方の頼み", sent[-1])
        self.assertFalse(think)

    def test_limits_cover_what_the_program_writes(self):
        """プログラムが付ける文が一覧にないと、守れない約束をする。"""
        limits = load(PROMPTS_DIR / "LIMITS.md")
        source = Path(schedule.__file__).read_text(encoding="utf-8")
        labels = re.search(r'label = "(.+?)" if row\["rule"\] else "(.+?)"', source).groups()
        for label in labels:
            self.assertIn(f"⏰ {label}:", limits)
        self.assertIn("適時開示", limits)
        self.assertIn("note_code_fix", limits)


if __name__ == "__main__":
    unittest.main()
