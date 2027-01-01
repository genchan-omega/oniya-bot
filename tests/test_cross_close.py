"""現渡しの報告で、クロスの記録が正しく閉じるか（一部だけ・複数の証券会社・読み直し・報告忘れ）。DeepSeek は呼ばない。"""

import json
import sqlite3
import types
import unittest
from datetime import datetime, timedelta

from oniya_bot.ai.llm import DeepSeek, LLMConfig
from oniya_bot.ai.prompts import load_profile
from oniya_bot.discord_app.client import OniyaBot
from oniya_bot.storage.store import Store
from oniya_bot.tools.context import ToolContext
from oniya_bot.tools.crosses import overdue_line
from oniya_bot.tools.runner import ToolRunner
from tests.support import TMP, TZ, new_store
from tests.test_tasks import says


class CloseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = new_store(f"close-{self._testMethodName}.db")
        self.runner = ToolRunner("", self.store)

        async def no_data(code):  # 銘柄データはネットに取りに行かない
            raise RuntimeError("offline")

        self.runner.market.stock = no_data
        self.today = self.store.now().date()
        self.record = (self.today + timedelta(days=40)).isoformat()

    def ctx(self, **kw):
        return ToolContext(guild_id=1, channel_id=1, user_id=7, user_name="たけし", participants={"たけし": 7}, **kw)

    async def call(self, name, ctx=None, **a):
        return json.loads(await self.runner.run(name, json.dumps(a), ctx or self.ctx()))

    async def add(self, ctx=None, **a):
        return await self.call("add_cross", ctx, **{"code": "4755", "record_date": self.record, "short_type": "一般", **a})

    async def report(self, **event):
        """「報告する場」に投稿されたときの記録。"""
        bot = types.SimpleNamespace(store=self.store, deepseek=types.SimpleNamespace(tools=self.runner))
        message = types.SimpleNamespace(
            guild=types.SimpleNamespace(id=1), author=types.SimpleNamespace(id=7, display_name="たけし"),
            channel=types.SimpleNamespace(id=1), created_at=self.store.now(),
        )
        return await OniyaBot.apply_cross_events(bot, message, [{"code": "4755", **event}])

    def rows(self):
        return sorted((r["broker"], r["shares"], r["status"]) for r in self.store.list_crosses(1, statuses=None))

    # ---- 一部だけの現渡し ----
    async def test_part_is_split_off(self):
        await self.add(shares=300, broker="SBI")
        self.assertEqual(await self.report(action="closed", shares=100, broker="SBI証券"), 1)
        self.assertEqual(self.rows(), [("SBI", 100, "closed"), ("SBI", 200, "open")])
        reminders = self.store.list_reminders(1)
        self.assertEqual(len(reminders), 1)  # 残りの分のリマインドは、残りの株数で入れ直す
        self.assertIn("200株", reminders[0]["text"])

    async def test_reading_the_same_report_again_does_not_subtract_twice(self):
        cid = (await self.add(shares=300, broker="SBI"))["cross"]["id"]
        await self.report(action="closed", shares=100, broker="SBI")
        ctx = self.ctx(in_task=True)
        out = await self.call("update_cross", ctx, id=cid, status="closed", shares=100, on_date=self.today.isoformat())
        self.assertTrue(out["already_recorded"])
        await self.add(ctx, shares=300, broker="SBI", status="open")  # 建てたときの投稿も読み直す
        self.assertEqual(self.rows(), [("SBI", 100, "closed"), ("SBI", 200, "open")])
        self.assertEqual(ctx.cross_changes, [])  # 変えていないので、投稿にも書かない

    async def test_rest_can_be_closed_later(self):
        cid = (await self.add(shares=300, broker="SBI"))["cross"]["id"]
        ctx = self.ctx()
        await self.call("update_cross", ctx, id=cid, status="closed", shares=100)
        self.assertIn("残り200株", ctx.cross_changes[0].line)
        await self.call("update_cross", ctx, id=cid, status="closed", shares=200)
        self.assertEqual(self.store.list_crosses(1), [])
        self.assertEqual(self.store.list_reminders(1), [])

    # ---- 複数の証券会社 ----
    async def test_each_broker_has_its_own_record(self):
        await self.add(shares=100, broker="楽天")
        await self.add(shares=100, broker="SBI")
        await self.add(shares=100, broker="ＳＢＩ証券")  # 書き方が違うだけなら同じもの
        self.assertEqual(len(self.rows()), 2)
        await self.report(action="closed", shares=100, broker="SBI")
        self.assertEqual({(b, s) for b, _, s in self.rows()}, {("楽天", "open"), ("ＳＢＩ証券", "closed")})

    async def test_unknown_broker_closes_nothing_when_unclear(self):
        await self.add(shares=100, broker="楽天")
        await self.add(shares=100, broker="SBI")
        with self.assertLogs("oniya-bot", "WARNING"):
            self.assertEqual(await self.report(action="closed", shares=100), 0)
        self.assertEqual(len(self.store.list_crosses(1)), 2)

    async def test_broker_learned_later_updates_the_same_record(self):
        await self.add(shares=100)
        await self.add(shares=100, broker="楽天")
        self.assertEqual(self.rows(), [("楽天", 100, "open")])

    # ---- 終わった記録の復活 ----
    async def test_closed_cross_does_not_come_back(self):
        cid = (await self.add(shares=100, broker="楽天"))["cross"]["id"]
        await self.report(action="closed", shares=100, broker="楽天")
        for ctx in (self.ctx(), self.ctx(in_task=True)):
            out = await self.add(ctx, shares=100, broker="楽天")
            self.assertTrue(out["already_recorded"])
            self.assertIn("現渡し済み", out["note"])
            self.assertEqual(ctx.cross_changes, [])
        self.assertEqual(self.rows(), [("楽天", 100, "closed")])
        await self.call("update_cross", id=cid, status="open")  # 本人が違うと言えば戻せる
        self.assertEqual(self.rows(), [("楽天", 100, "open")])
        self.assertIsNone(self.store.get_cross(1, cid)["closed_on"])

    async def test_cancelled_cross_comes_back_only_when_told(self):
        cid = (await self.add(shares=100))["cross"]["id"]
        await self.call("update_cross", id=cid, status="cancelled")
        await self.add(self.ctx(in_task=True), shares=100)  # 見回りが、誤りと言われた投稿を読み直した
        self.assertEqual(self.store.list_crosses(1), [])
        await self.add(shares=100)  # 会話で「やっぱり建てた」
        self.assertEqual(len(self.store.list_crosses(1)), 1)

    async def test_old_plan_does_not_undo_open(self):
        await self.add(shares=100, status="open")
        await self.add(self.ctx(in_task=True), shares=100, status="planned")
        self.assertEqual(self.store.list_crosses(1)[0]["status"], "open")

    # ---- 報告忘れ ----
    def held_cross(self, **kw):
        """権利付最終日が金曜（2027-01-29）、権利落ち日が翌週の月曜（2027-02-01）のクロス。"""
        return self.store.add_cross(guild_id=1, user_id=7, user_name="たけし", code="4755", company="楽天グループ", shares=100,
                                    record_date="2027-02-02", last_cum_date="2027-01-29", ex_date="2027-02-01", **kw)

    def at(self, text):
        self.store.now = lambda: datetime.fromisoformat(text).replace(tzinfo=TZ)

    async def patrol(self, instruction, reply="なし"):
        ds = DeepSeek("dummy", self.store, LLMConfig(), load_profile("oniya"))
        self.addAsyncCleanup(ds.tools.close)

        async def create(messages, **kw):
            return says(reply)

        ds._create = create
        return await ds.run_task(self.ctx(in_task=True), instruction=instruction, owner="たけし", registered_at=0, repeat="毎日 21:00")

    async def test_patrol_asks_only_twice(self):
        self.held_cross()
        look = "「報告する場」チャンネルを cross-status の手順で確認する"
        asked = []
        for day in range(28, 28 + 70):  # 権利付最終日の前日から70日間、毎晩21:00に見回る
            when = (datetime(2027, 1, 1, 21) + timedelta(days=day - 1)).isoformat()
            self.at(when)
            if line := overdue_line(self.store, 1):
                asked.append((when[:10], line))
        line = "⚠️ 現渡しの報告がまだ: 〈たけし〉楽天グループ(4755) 100株"
        self.assertEqual(asked, [("2027-01-29", line), ("2027-02-01", line)])
        self.store.update_cross(1, 1, asked_on=None)
        self.at("2027-02-01T21:00")
        self.assertEqual(await self.patrol(look), line)
        self.assertIsNone(await self.patrol(look))  # 同じ日に2回は言わない

    async def test_only_open_crosses_and_only_in_the_patrol(self):
        for status in ("closed", "cancelled", "planned"):
            self.held_cross(status=status)
        self.at("2027-02-01T21:00")
        self.assertEqual(overdue_line(self.store, 1), "")
        self.held_cross()
        self.assertIsNone(await self.patrol("今日の相場を3行で投稿する"))
        self.at("2027-01-29T15:59")  # まだ現渡しを出せない時刻
        self.assertEqual(overdue_line(self.store, 1), "")

    def test_old_database_gets_the_new_columns(self):
        path = TMP / "old-crosses.db"
        Store(path, TZ).db.close()
        db = sqlite3.connect(path)
        for col in ("closed_on", "asked_on"):
            db.execute(f"ALTER TABLE crosses DROP COLUMN {col}")
        db.commit()
        db.close()
        cols = {r["name"] for r in Store(path, TZ).db.execute("PRAGMA table_info(crosses)")}
        self.assertLessEqual({"closed_on", "asked_on"}, cols)


if __name__ == "__main__":
    unittest.main()
