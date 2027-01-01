"""/reset: Yes を押したときだけ、そのチャンネルの会話を忘れる。長期の記憶は消さない。外にはつながない。"""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from oniya_bot.ai.llm import DeepSeek, LLMConfig
from oniya_bot.ai.prompts import load_profile
from oniya_bot.ai.vision import Vision
from oniya_bot.app import create_bot
from oniya_bot.discord_app.command_texts import COMMANDS
from oniya_bot.storage.models import LoggedMessage
from tests.support import new_store

GUILD, CHANNEL, OTHER, OWNER = 1, 10, 20, 7


def message(mid: int, channel: int = CHANNEL) -> LoggedMessage:
    return LoggedMessage(mid, GUILD, channel, OWNER, "たけし", False, False, f"発言{mid}", None, None, mid)


class ResetTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = store = new_store(f"{self._testMethodName}.db")
        ds = DeepSeek("dummy", store, LLMConfig(), load_profile("oniya"))
        ds.say = mock.AsyncMock(side_effect=lambda ctx, what, keep=(): what)
        ds.summarize = mock.AsyncMock(return_value="要約")
        self.bot = create_bot(ds, store, mock.Mock(spec=Vision, enabled=False))
        store.add_memory(GUILD, "fact", "決まり", OWNER)
        store.add_memory(GUILD, "summary", "前の会話", None)
        store.set_style(GUILD, "敬語")
        store.set_note(GUILD, OWNER, "たけし", "株が好き")
        store.set_channel_flag(GUILD, CHANNEL, "proactive", True)
        store.log_messages([message(101), message(102), message(103, OTHER)])
        self.state, self.other = self.bot.state(CHANNEL, GUILD), self.bot.state(OTHER, GUILD)
        for state in (self.state, self.other):
            state.extend(50)
            state.history_from, state.thinking = 101, True

    def interaction(self, user: int = OWNER) -> SimpleNamespace:
        return SimpleNamespace(
            id=500, user=SimpleNamespace(id=user, name="takeshi", display_name="たけし"), guild_id=GUILD, channel_id=10,
            response=SimpleNamespace(defer=mock.AsyncMock(), edit_message=mock.AsyncMock()),
            followup=SimpleNamespace(send=mock.AsyncMock(return_value=SimpleNamespace(edit=mock.AsyncMock()))),
            edit_original_response=mock.AsyncMock(),
        )

    async def ask(self, owner: bool = True):
        it = self.interaction()
        with mock.patch.object(self.bot, "is_admin", mock.AsyncMock(return_value=owner)), \
                mock.patch("oniya_bot.discord_app.commands.space_of", return_value=GUILD):
            await self.bot.tree.get_command(COMMANDS["reset"]["name"]).callback(it)
        return it.followup.send.call_args

    async def press(self, view, label: str):
        it = self.interaction()
        with mock.patch("oniya_bot.discord_app.commands.space_of", return_value=GUILD):
            await next(b for b in view.children if b.label == label).callback(it)
        return it

    def ids(self, channel: int = CHANNEL) -> list[int]:
        return [m.id for m in self.store.recent_messages(channel, 10)]

    def long_term(self) -> tuple:
        s = self.store
        return (*(m["content"] for k in ("fact", "summary") for m in s.list_memories(GUILD, k, 10)), s.get_style(GUILD),
                s.get_people(GUILD, [OWNER])[0]["note"], s.is_proactive(CHANNEL))

    async def test_asks_first(self):
        sent = await self.ask()
        self.assertTrue(sent.kwargs["ephemeral"])
        self.assertEqual([b.label for b in sent.kwargs["view"].children], ["Yes", "No"])
        self.assertIn("元には戻せない", sent.args[0])
        self.assertEqual(self.ids(), [101, 102])

    async def test_no_and_timeout_change_nothing(self):
        view = (await self.ask()).kwargs["view"]
        await self.press(view, "No")
        await self.press(view, "Yes")  # No の後に押しても効かない
        late = (await self.ask()).kwargs["view"]
        await late.on_timeout()
        late.shown.edit.assert_awaited_once()
        self.assertEqual(self.ids(), [101, 102])
        self.assertTrue(self.state.is_active())

    async def test_yes_forgets_only_this_channel(self):
        before = self.long_term()
        it = await self.press((await self.ask()).kwargs["view"], "Yes")
        self.assertEqual((self.ids(), self.ids(OTHER)), ([], [103]))
        self.assertEqual(self.long_term(), before)  # 長期の記憶とチャンネルの役割は変わらない
        self.assertFalse(self.state.is_active() or self.state.thinking)
        self.assertEqual((self.state.session_start, self.state.history_from), (None, None))
        self.assertTrue(self.other.is_active())
        self.bot.deepseek.summarize.assert_not_called()  # 忘れた会話を、要約として残さない
        self.assertNotIn("ephemeral", it.followup.send.call_args.kwargs)  # 忘れたことは、みんなに知らせる

    async def test_old_messages_do_not_come_back(self):
        await self.press((await self.ask()).kwargs["view"], "Yes")  # 押した操作の ID は 500
        self.store.log_message(message(102))
        self.assertEqual(self.store.log_messages([message(101), message(500), message(501), message(104, OTHER)]), 2)
        self.assertEqual((self.ids(), self.ids(OTHER)), ([501], [103, 104]))

    async def test_waits_for_the_reply_being_written(self):
        view = (await self.ask()).kwargs["view"]
        async with self.state.lock:
            pressed = asyncio.create_task(self.press(view, "Yes"))
            await asyncio.sleep(0.01)
            self.store.log_message(message(600))  # 途中の返事は、押した後に届く
            self.assertFalse(pressed.done())
        await pressed
        self.assertEqual(self.ids(), [])

    async def test_only_the_owner(self):
        sent = await self.ask(owner=False)
        self.assertNotIn("view", sent.kwargs)
        view = (await self.ask()).kwargs["view"]
        self.assertFalse(await view.interaction_check(self.interaction(user=8)))


if __name__ == "__main__":
    unittest.main()
