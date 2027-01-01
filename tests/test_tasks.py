"""タスク（時刻が来たら考えて動く予定）の実行のテスト。DeepSeek は呼ばず、返事を決めておく。"""

import unittest
from types import SimpleNamespace

from oniya_bot.ai.llm import DeepSeek, LLMConfig
from oniya_bot.ai.prompts import load_profile
from oniya_bot.tools.context import ToolContext
from tests.support import new_store


def says(text):
    return SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=text, tool_calls=None))


def calls(name, arguments="{}"):
    fn = SimpleNamespace(name=name, arguments=arguments)
    dump = {"role": "assistant", "tool_calls": [{"id": "c", "type": "function", "function": {"name": name, "arguments": arguments}}]}
    return SimpleNamespace(finish_reason="tool_calls", message=SimpleNamespace(
        content="", tool_calls=[SimpleNamespace(id="c", function=fn)], model_dump=lambda **_: dump))


class TaskRunTest(unittest.IsolatedAsyncioTestCase):
    REGISTER = "権利付最終日を調べ、その日の16:00にリマインダーを1件登録する"

    async def run_task(self, instruction, choices, *, works=True):
        store = new_store("tasks.db")
        ds = DeepSeek("dummy", store, LLMConfig(), load_profile("oniya"))
        self.addAsyncCleanup(ds.tools.close)
        self.asked = 0
        left = list(choices)

        async def create(messages, **kw):
            self.asked += 1
            return left.pop(0)

        async def run(name, arguments, ctx):
            if name == "create_reminder" and works:
                ctx.scheduled.append("リマインダー")
            return "{}"

        ds._create, ds.tools.run = create, run
        ctx = ToolContext(guild_id=1, channel_id=1, user_id=7, user_name="たけし", in_task=True)
        text = await ds.run_task(ctx, instruction=instruction, owner="たけし", registered_at=0, repeat="毎月1日")
        self.assertEqual(left, [])
        return text, ctx

    async def test_registering_quietly_posts_nothing(self):
        text, _ = await self.run_task(self.REGISTER, [calls("create_reminder"), says("なし。")])
        self.assertIsNone(text)
        self.assertEqual(self.asked, 2)

    async def test_forgotten_registration_is_sent_back(self):
        text, ctx = await self.run_task(self.REGISTER, [says("なし"), calls("create_reminder"), says("なし")])
        self.assertIsNone(text)
        self.assertEqual(len(ctx.scheduled), 1)

    async def test_false_claim_is_sent_back(self):
        text, _ = await self.run_task("権利付最終日を調べて知らせる", [says("1/27だ。リマインダー入れといた"), says("1/27だ。")])
        self.assertEqual(text, "1/27だ。")

    async def test_failure_is_posted_without_asking_again(self):
        text, _ = await self.run_task(self.REGISTER, [calls("create_reminder"), says("登録できなかった")], works=False)
        self.assertEqual(text, "登録できなかった")

    async def test_plain_answer_is_not_asked_again(self):
        await self.run_task("今日の相場を3行で投稿する", [says("日経は下げた。")])
        self.assertEqual(self.asked, 1)
