"""手元から記録を直す入口（dashboard/edit.py と cli/edit.py）。Cloudflare の署名は手元で作った鍵でまねる。外にはつながない。"""

import asyncio
import json
import time
import types
import unittest
from datetime import timedelta
from unittest import mock

import jwt
from aiohttp import web as aioweb
from cryptography.hazmat.primitives.asymmetric import rsa

from cli import edit, peek
from oniya_bot.dashboard.server import Dashboard
from oniya_bot.tools.runner import ToolRunner
from tests.support import new_store

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
TEAM, AUD = "team.cloudflareaccess.com", "aud"
EDITOR = {"common_name": "edit.access", "sub": ""}


class EditTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = new_store(f"edit-{self._testMethodName}.db")
        self.store.set_note(1, 7, "たけし", None)
        self.store.set_note(1, 8, "はなこ", None)
        self.store.db.execute("INSERT INTO channel_settings (guild_id, channel_id, home) VALUES (1, 5, 1)")
        runner = ToolRunner("", self.store)

        async def no_data(code):  # 銘柄データはネットに取りに行かない
            raise RuntimeError("offline")

        runner.market.stock = no_data

        async def application_info():
            return types.SimpleNamespace(team=None, owner=types.SimpleNamespace(id=99, display_name="持ち主"))

        self.bot = types.SimpleNamespace(
            store=self.store, user=None, latency=float("nan"), guilds=[types.SimpleNamespace(id=1, name="テスト")],
            application_info=application_info, deepseek=types.SimpleNamespace(name="おにや", tools=runner),
        )
        self.base = await self.serve("edit.access")
        self.record = (self.store.now().date() + timedelta(days=40)).isoformat()

    async def serve(self, edit_client_id, claims=EDITOR, **env):
        """claims の人・鍵が Cloudflare Access を通ってきたことにして、本物のダッシュボード を動かす。"""
        names = {"CF_ACCESS_TEAM_DOMAIN": TEAM, "CF_ACCESS_AUD": AUD, "DASHBOARD_EDIT_CLIENT_ID": edit_client_id,
                 "DASHBOARD_INSECURE": "", **env}
        with mock.patch.dict("os.environ", names):
            board = Dashboard(self.bot)
        board.avatar_checked = float("inf")
        board.jwks = types.SimpleNamespace(get_signing_key_from_jwt=lambda token: types.SimpleNamespace(key=KEY.public_key()))
        token = jwt.encode({"aud": [AUD], "iss": f"https://{TEAM}", "exp": int(time.time()) + 60, **claims}, KEY, algorithm="RS256")

        @aioweb.middleware
        async def cloudflare(request, handler):
            return await handler(request.clone(headers={**request.headers, "Cf-Access-Jwt-Assertion": token}))

        board.app.middlewares.insert(0, cloudflare)
        runner = aioweb.AppRunner(board.app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = aioweb.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        return f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def send(self, tool, who=None, base=None, **args):
        return json.loads(await asyncio.to_thread(edit.send, base or self.base, "id", "himitsu", tool, args, who))

    async def refused(self, reason, tool, **kw):
        with self.assertRaisesRegex(peek.PeekError, reason) as caught:
            await self.send(tool, **kw)
        self.assertNotIn("himitsu", str(caught.exception))

    def crosses(self):
        return [(r["user_name"], r["status"]) for r in self.store.list_crosses(1, statuses=None)]

    # ---- 誰が直せるか ----
    async def test_only_the_edit_key_can_change(self):
        add = dict(about="たけし", code="4755", record_date=self.record)
        for why, base in {
            "読み取り用の鍵": await self.serve("edit.access", {"common_name": "peek.access", "sub": ""}),
            "ブラウザのログイン": await self.serve("edit.access", {"email": "a@example.com", "sub": "u1"}),
            "名前だけ同じ人": await self.serve("edit.access", {"common_name": "edit.access", "sub": "u1"}),
            "ラズパイが未設定": await self.serve("", {"sub": ""}),
            "認証なしの設定": await self.serve("edit.access", DASHBOARD_INSECURE="true"),
        }.items():
            with self.subTest(why):
                await self.refused("この鍵では記録を変えられない", "add_cross", base=base, **add)
                await self.refused("この鍵では記録を変えられない", "list_crosses", base=base)
        self.assertEqual(self.crosses(), [])
        await self.send("add_cross", **add)
        self.assertEqual(self.crosses(), [("たけし", "open")])

    async def test_bad_signature_is_refused(self):
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with mock.patch(f"{__name__}.KEY", other):
            base = await self.serve("edit.access")
        # 署名は other、確かめる公開鍵も呼ばれた時点の KEY（元の鍵）なので合わない
        await self.refused("認証に失敗しました", "list_crosses", base=base)

    # ---- クロス ----
    async def test_planned_cross_becomes_open_without_new_reminders(self):
        made = await self.send("add_cross", about="たけし", code="4755", record_date=self.record, status="planned")
        self.assertEqual(self.store.list_reminders(1), [])  # 頼まれていないリマインドは入れない
        cid = made["cross"]["id"]
        with self.assertLogs("oniya-bot.web", "INFO") as logs:
            out = await self.send("update_cross", id=cid, status="open")
        self.assertEqual((out["before"]["status"], out["result"]["cross"]["status"]), ("planned", "open"))
        self.assertIn('"status": "planned"', "".join(logs.output))  # 戻せるよう、変える前もログに残る
        self.assertEqual(self.store.list_reminders(1), [])

    async def test_existing_cross_reminders_are_kept(self):
        made = await self.send("add_cross", about="たけし", code="4755", record_date=self.record, status="planned", remind=True)
        self.assertEqual(len(self.store.list_reminders(1)), 2)
        await self.send("update_cross", id=made["cross"]["id"], status="open")
        self.assertEqual(len(self.store.list_reminders(1)), 1)  # 権利落ち日の分だけ入れ直す

    async def test_list_shows_everyone_or_one_person(self):
        for name, code in (("たけし", "4755"), ("はなこ", "3053")):
            await self.send("add_cross", about=name, code=code, record_date=self.record)
        self.assertEqual(len(await self.send("list_crosses")), 2)
        self.assertEqual([c["code"] for c in await self.send("list_crosses", who="はなこ")], ["3053"])

    # ---- リマインダー ----
    async def test_reminder_goes_to_the_home_channel(self):
        day = self.store.now().date() + timedelta(days=3)
        args = dict(when=f"{day}T16:00", date_basis=f"{day.month}/{day.day}の16:00", text="現渡し")
        await self.send("create_reminder", **args)
        made = await self.send("create_reminder", who="たけし", **args)
        plain, to_person = self.store.list_reminders(1)
        self.assertEqual((plain["channel_id"], plain["mention_user_id"]), (5, None))  # 名前を言わなければ誰にも通知しない
        self.assertEqual(to_person["mention_user_id"], 7)
        out = await self.send("cancel_reminder", id=made["id"])
        self.assertEqual(out["before"]["text"], "現渡し")
        self.assertEqual(len(self.store.list_reminders(1)), 1)

    async def test_wrong_weekday_is_refused(self):
        day = self.store.now().date() + timedelta(days=3)
        wrong = "月火水木金土日"[(day.weekday() + 1) % 7]
        await self.refused("受け付けなかった", "create_reminder", when=f"{day}T16:00", date_basis=f"{day.month}/{day.day}({wrong})", text="x")
        self.assertEqual(self.store.list_reminders(1), [])

    # ---- 書き間違い ----
    async def test_mistakes_change_nothing(self):
        made = await self.send("add_cross", about="たけし", code="4755", record_date=self.record)
        cid = made["cross"]["id"]
        for reason, tool, kw in (
            ("だけ", "remember", {"text": "x"}),
            ("だけ", "schedule_task", {"instruction": "x"}),
            ("id がない", "update_cross", {"status": "open"}),
            ("statu という項目はない", "update_cross", {"id": cid, "statu": "closed"}),
            ("どれか", "update_cross", {"id": cid, "status": "クロス中"}),
            ("integer で渡す", "update_cross", {"id": str(cid), "status": "closed"}),
            ("integer で渡す", "update_cross", {"id": True, "status": "closed"}),
            ("有効な記録はない", "update_cross", {"id": cid + 1, "status": "closed"}),
            ("有効な記録はない", "cancel_reminder", {"id": 1}),
            ("誰のクロスか", "add_cross", {"code": "3053", "record_date": self.record}),
            ("という人は記録にない", "add_cross", {"who": "だれか", "code": "3053", "record_date": self.record}),
        ):
            with self.subTest(reason):
                await self.refused(reason, tool, **kw)
        self.assertEqual(self.crosses(), [("たけし", "open")])

    async def test_other_servers_records_are_out_of_reach(self):
        cid = self.store.add_cross(guild_id=-5, user_id=7, user_name="たけし", code="4755", record_date=self.record,
                                   last_cum_date=self.record, ex_date=self.record)
        await self.refused("有効な記録はない", "update_cross", id=cid, status="closed")  # DM の記録
        self.bot.guilds.append(types.SimpleNamespace(id=2, name="別"))
        await self.refused("決められない", "list_crosses")


if __name__ == "__main__":
    unittest.main()
