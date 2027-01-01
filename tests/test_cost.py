"""API の中身のない応答への備えと、キャッシュ（割引）を崩さない送り方。DeepSeek は呼ばない。"""

import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from openai import OpenAIError

from oniya_bot.ai import api
from oniya_bot.ai.llm import DeepSeek, LLMConfig
from oniya_bot.ai.planning import Plan
from oniya_bot.ai.prompts import load_profile
from oniya_bot.discord_app import reports
from oniya_bot.discord_app.client import OniyaBot
from oniya_bot.discord_app.conversation import ChannelState
from oniya_bot.discord_app.text import describe_api_error
from oniya_bot.tools.context import ToolContext
from tests.support import msg, new_store
from tests.test_tasks import calls, says


def client(*answers):
    """決めた応答を順に返す API の代わり。"""
    left = list(answers)

    async def create(**kwargs):
        return left.pop(0)

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), left=left)


GOOD = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="はい"))])
EMPTY = SimpleNamespace(choices=None)


class EmptyResponse(unittest.IsolatedAsyncioTestCase):
    async def test_asks_again(self):
        c = client(None, EMPTY, GOOD)  # 12/29 には、応答そのものがない形と、choices がない形の両方があった
        with self.assertLogs("oniya-bot.api", "WARNING"):
            self.assertIs(await api.complete(c, waits=(0, 0), model="m"), GOOD)

    async def test_gives_up_as_an_api_error(self):
        c = client(None, None, GOOD)
        with self.assertLogs("oniya-bot.api", "WARNING"), self.assertRaises(OpenAIError) as caught:
            await api.complete(c, waits=(0,), model="m")
        self.assertEqual(c.left, [GOOD])
        self.assertIn("中身のない応答", describe_api_error(caught.exception))


class KeepsCache(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = new_store(f"cost-{self._testMethodName}.db")
        self.ds = DeepSeek("dummy", self.store, LLMConfig(max_tool_rounds=2), load_profile("oniya"))
        self.addAsyncCleanup(self.ds.tools.close)
        self.ctx = ToolContext(guild_id=1, channel_id=1, user_id=7, user_name="たけし")
        self.sent = []

    def script(self, *choices):
        left = list(choices)

        async def create(messages, **kw):
            self.sent.append(kw)
            return left.pop(0)

        async def run(name, arguments, ctx):
            return "{}"

        self.ds._create, self.ds.tools.run = create, run

    async def test_last_answer_keeps_the_tool_list(self):
        self.script(calls("list_events"), calls("list_events"), says("分かったぞ"))
        text = await self.ds.answer([msg("調べて")], self.ctx, plan=Plan(True))
        self.assertEqual(text, "分かったぞ")
        self.assertTrue(all(kw["tools"] for kw in self.sent))

    async def test_drops_the_tool_list_only_if_it_still_calls(self):
        self.script(calls("list_events"), calls("list_events"), calls("list_events"), says("分かったぞ"))
        text = await self.ds.answer([msg("調べて")], self.ctx, plan=Plan(True))
        self.assertEqual(text, "分かったぞ")
        self.assertEqual([bool(kw["tools"]) for kw in self.sent], [True, True, True, False])

    async def test_thinking_stays_on_until_the_conversation_ends(self):
        bot = SimpleNamespace(deepseek=self.ds, store=self.store)
        state = ChannelState(1)

        async def turn(think):
            self.script(says("おう"))
            await OniyaBot.generate(bot, state, [msg("どう思う")], self.ctx, Plan(think))
            return self.sent[-1]["think"]

        self.assertEqual([await turn(t) for t in (False, True, False)], [False, True, True])
        await OniyaBot.end_conversation(bot, state, 1)
        self.assertFalse(await turn(False))


class ReportNotRead(unittest.IsolatedAsyncioTestCase):
    async def test_keeps_what_was_read_and_marks_the_rest(self):
        async def benefits(*_, **__):
            return []

        async def crosses(*_, **__):
            raise api.EmptyResponse("空")

        applied, marks = [], []

        async def apply(message, events, *, remind):
            applied.append(events)
            return 0

        async def images(message):
            return ""

        async def react(mark):
            marks.append(mark)

        bot = SimpleNamespace(
            store=new_store("report.db"), read_images=images, apply_cross_events=apply,
            deepseek=SimpleNamespace(extract_benefits=benefits, extract_cross_events=crosses),
        )
        message = SimpleNamespace(
            guild=SimpleNamespace(id=1), id=5, created_at=datetime(2026, 12, 29), add_reaction=react,
            author=SimpleNamespace(display_name="たけし", id=7), channel=SimpleNamespace(id=1),
        )
        with mock.patch.object(reports, "message_text", return_value="クロス建てた"), self.assertLogs("oniya-bot", "ERROR"):
            await OniyaBot.ingest_benefit_report(bot, message)
        self.assertEqual((applied, marks), ([[]], ["⚠️"]))


if __name__ == "__main__":
    unittest.main()
