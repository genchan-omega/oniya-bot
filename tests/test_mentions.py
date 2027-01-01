"""全員メンション: 返事では `…` で囲んで見た目もメンションにせず、リマインダーの本文では必ず通知が届く形で残す。"""

import asyncio
import json
import unittest
from datetime import timedelta
from types import SimpleNamespace

from oniya_bot.discord_app import mentions
from oniya_bot.discord_app.client import OniyaBot
from oniya_bot.discord_app.mentions import TASK_MENTIONS
from oniya_bot.tools.context import ToolContext
from oniya_bot.tools.runner import ToolRunner
from tests.support import new_store


class Quote(unittest.TestCase):
    def test_wraps_only_outside_code(self):
        for text, want in (
            ("@everyone（全員メンション）のことだよ", "`@everyone`（全員メンション）のことだよ"),  # 12/22 に実際に出た返事
            ("どっちも@everyone付き。@here も", "どっちも`@everyone`付き。`@here` も"),
            ("**@everyone**", "**`@everyone`**"),
            ("`@everyone` は使わない", "`@everyone` は使わない"),
            ("```\n@everyone 今日は\n``` @everyone", "```\n@everyone 今日は\n``` `@everyone`"),
            ("普通の返事 @たけし", "普通の返事 @たけし"),
        ):
            self.assertEqual(mentions.quote(text), want)
            self.assertEqual(mentions.quote(want), want)  # 2回かけても変わらない

    def test_unquote_restores_mentions_only(self):
        self.assertEqual(mentions.unquote("`@everyone` 現渡し忘れるな"), "@everyone 現渡し忘れるな")
        self.assertEqual(mentions.unquote("`/update` を打て"), "`/update` を打て")
        self.assertEqual(mentions.unquote(mentions.quote("@everyone と @here")), "@everyone と @here")


class Reminders(unittest.TestCase):
    """返事から写して囲みが付いてきても、登録される本文では通知が届く。"""

    def setUp(self):
        self.store = new_store("mentions.db")
        self.runner = ToolRunner("", self.store)
        self.ctx = ToolContext(guild_id=1, channel_id=1, user_id=7, user_name="たけし")

    def call(self, name, **a):
        out = json.loads(asyncio.run(self.runner.run(name, json.dumps(a), self.ctx)))
        self.assertTrue(out.get("ok"), out)
        return out

    def text(self, rid):
        return self.store.get_reminder(1, rid)["text"]

    def test_registered_text_keeps_real_mention(self):
        due = self.store.now() + timedelta(days=2)
        basis = f"{due:%Y/%m/%d}({'月火水木金土日'[due.weekday()]}) {due:%H:%M}"
        rid = self.call("create_reminder", when=f"{due:%Y-%m-%dT%H:%M}", date_basis=basis, text="`@everyone` 現渡し忘れるな")["id"]
        self.assertEqual(self.text(rid), "@everyone 現渡し忘れるな")
        self.call("update_reminder", id=rid, text="`@everyone` 現引しとけ")
        self.assertEqual(self.text(rid), "@everyone 現引しとけ")
        rid = self.call("create_recurring_post", text="`@everyone` 定例", freq="daily", time="09:00")["id"]
        self.assertEqual(self.text(rid), "@everyone 定例")


class Sending(unittest.TestCase):
    def test_reminder_posts_as_is_and_can_notify(self):
        sent = []

        async def send(text, **kw):
            sent.append((text, kw))

        bot = SimpleNamespace(get_channel=lambda cid: SimpleNamespace(send=send))
        asyncio.run(OniyaBot.send_to(bot, 1, "⏰ リマインダー: @everyone 現渡し忘れるな"))
        self.assertEqual(sent, [("⏰ リマインダー: @everyone 現渡し忘れるな", {})])  # 既定（通知を許す）で、文も変えない
        sent.clear()
        asyncio.run(OniyaBot.send_to(bot, 1, "結果", allowed=TASK_MENTIONS))
        self.assertIs(sent[0][1]["allowed_mentions"], TASK_MENTIONS)


if __name__ == "__main__":
    unittest.main()
