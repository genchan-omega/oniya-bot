"""関数（oniya_bot/tools/）の守り: 他のチャンネルを読んだ後に about を省いた記録は止める。"""

import asyncio
import json
import unittest
from datetime import timedelta

from oniya_bot.tools.channels import (
    CLIPPED_NOTE,
    MESSAGE_MAX_CHARS,
    READ_CHANNEL_MIN_CHARS,
    READ_CHANNEL_TEXT_BUDGET,
    fit_chars,
)
from oniya_bot.tools.context import CrossChange, ToolContext
from oniya_bot.tools.crosses import add_missing_changes
from oniya_bot.tools.definitions import FOLLOWUP_TOOL_NAMES, FOLLOWUPS_ENABLED, NOTE_MAX_CHARS, TOOL_DEFS
from oniya_bot.tools.memory import fit_note
from oniya_bot.tools.runner import ToolRunner
from oniya_bot.tools.web import result_age
from tests.support import new_store


class OwnerGuard(unittest.TestCase):
    def setUp(self):
        self.runner = ToolRunner("", new_store("tools.db"))

    def ctx(self, read=()):
        return ToolContext(guild_id=1, channel_id=1, user_id=7, user_name="たけし", read_authors=set(read))

    def test_about_can_be_omitted_in_plain_chat(self):
        self.assertEqual(self.runner._resolve_owner("", self.ctx()), (7, "たけし"))

    def test_about_required_after_reading_others(self):
        with self.assertRaises(ValueError):
            self.runner._resolve_owner("", self.ctx(read={"譲"}))

    def test_explicit_self_is_fine_after_reading(self):
        self.assertEqual(self.runner._resolve_owner("たけし", self.ctx(read={"譲"})), (7, "たけし"))


if __name__ == "__main__":
    unittest.main()


class ChannelLines(unittest.TestCase):
    """他のチャンネルの発言の渡し方: 画像の書き起こしつきの長い投稿を、途中で切らない。"""

    def setUp(self):
        self.runner = ToolRunner("", new_store("lines.db"))

    def test_long_post_with_image_is_kept_when_reading_a_few(self):
        from tests.support import msg
        post = msg("楽天無期限最終日\n[画像の内容]\n" + "\n".join(f"注文番号：{n:04d} 信用新規売建 一般(無期限) 100株" * 3 for n in range(670, 686)))
        cap = fit_chars([len(self.runner._flat(post))], READ_CHANNEL_TEXT_BUDGET,
                              READ_CHANNEL_MIN_CHARS, MESSAGE_MAX_CHARS)
        line = self.runner._line(post, cap)
        self.assertIn("0685", line)  # 最後の注文まで渡す（以前は700字で切れて、後ろの注文が無いと答えた）
        self.assertNotIn(CLIPPED_NOTE, line)

    def test_clipped_lines_say_so(self):
        from tests.support import msg
        line = self.runner._line(msg("あ" * 50), 10)
        self.assertTrue(line.endswith(CLIPPED_NOTE))

    def test_fit_keeps_short_messages_and_total_budget(self):
        lengths = [100] * 50 + [5000]
        cap = fit_chars(lengths, 14000, 700, 4000)
        self.assertLessEqual(sum(min(n, cap) for n in lengths), 14000)
        self.assertGreaterEqual(cap, 700)
        self.assertEqual(fit_chars([3000], 14000, 700, 4000), 4000)
        self.assertEqual(fit_chars([3000] * 300, 14000, 700, 4000), 700)  # 多すぎるときは下限まで


class RecordNames(unittest.TestCase):
    """記録は ID で持ち、表示名は写し。サーバーのニックネームに揃える（「あずき」ではなく「かずき」）。"""

    def test_names_follow_the_person(self):
        import time as _t
        store = new_store(f"names-{_t.time_ns()}.db")
        store.touch_person(1, 6538, "かずき")
        store.add_cross(guild_id=1, user_id=6538, user_name="あずき", code="3053", record_date="2026-12-31",
                        last_cum_date="2026-12-28", ex_date="2026-12-29")
        store.sync_record_names()  # 起動のとき
        self.assertEqual([r["user_name"] for r in store.list_crosses(1)], ["かずき"])
        store.touch_person(1, 6538, "かずき改")  # 名前が変わったとき
        self.assertEqual([r["user_name"] for r in store.list_crosses(1)], ["かずき改"])

    def test_name_lookup_uses_the_people_table(self):
        store = new_store("names-lookup.db")
        store.touch_person(1, 6538, "かずき")
        runner = ToolRunner("", store)
        ctx = ToolContext(guild_id=1, channel_id=1, user_id=7, user_name="たけし")
        self.assertEqual(runner._resolve("かずき", ctx), (6538, "かずき"))


class PersonNotes(unittest.TestCase):
    """人物ノートを上限で切るときに、行の途中で終わらせない（「12/16、ペッ」になっていた）。"""

    NOTE = "\n".join(["- 〈はだしのゲンちゃんω〉と呼ばれている"] + [f"- 12/{d:02d}、クロスの指示についての長めのメモ" + "あ" * 20 for d in range(1, 17)])

    def test_cut_keeps_first_and_newest_whole_lines(self):
        short = fit_note(self.NOTE)
        self.assertLessEqual(len(short), NOTE_MAX_CHARS)
        lines = short.splitlines()
        self.assertEqual(lines[0], "- 〈はだしのゲンちゃんω〉と呼ばれている")
        self.assertTrue(lines[-1].startswith("- 12/16、"))
        self.assertTrue(all(line in self.NOTE.splitlines() for line in lines))  # どの行も途中で切れていない

    def test_tool_asks_to_rewrite_long_notes(self):
        runner = ToolRunner("", new_store("notes.db"))
        ctx = ToolContext(guild_id=1, channel_id=1, user_id=7, user_name="たけし")
        with self.assertRaises(ValueError):
            asyncio.run(runner._t_update_person_note({"note": self.NOTE}, ctx))


class SearchAge(unittest.TestCase):
    """検索結果の新しさ（ニュースを聞かれたとき、直近の報道を見分けるため）。"""

    def test_age(self):
        from datetime import date
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("Asia/Tokyo")
        today = date(2026, 12, 20)
        # API は日本の日付の0時を UTC で返す（2026-12-16T16:00:00+00:00 = 12/17）
        self.assertEqual(result_age("2026-12-16T16:00:00+00:00", today, tz), "3日前")
        self.assertEqual(result_age("2026-12-19T16:00:00+00:00", today, tz), "今日")
        self.assertEqual(result_age(None, today, tz), "")
        self.assertEqual(result_age("not a date", today, tz), "")
        self.assertEqual(result_age("2026-12-25T00:00:00+00:00", today, tz), "")


@unittest.skipIf(FOLLOWUPS_ENABLED, "声かけを使う設定のときは対象外")
class FollowupsOff(unittest.TestCase):
    """声かけを止めている間は、関数にも出さず、リマインダーからも作らない（2026-12-21 に持ち主の判断で停止）。"""

    def test_no_followup_tools_or_params(self):
        names = {t["function"]["name"] for t in TOOL_DEFS}
        self.assertFalse(names & FOLLOWUP_TOOL_NAMES)
        for t in TOOL_DEFS:
            self.assertNotIn("follow_up", t["function"]["parameters"]["properties"], t["function"]["name"])

    def test_reminder_makes_no_followup(self):
        store = new_store("followups_off.db")
        runner = ToolRunner("", store)
        ctx = ToolContext(guild_id=1, channel_id=1, user_id=7, user_name="たけし")
        due = store.now().replace(second=0, microsecond=0) + timedelta(days=2)
        a = {"when": f"{due:%Y-%m-%dT%H:%M}", "date_basis": f"{due:%Y/%m/%d}({'月火水木金土日'[due.weekday()]}) {due:%H:%M}",
             "text": "レポートを出す", "follow_up": True}
        out = asyncio.run(runner._t_create_reminder(a, ctx))
        self.assertTrue(out["ok"])
        self.assertEqual(store.list_followups(1), [])


class TaskCross(unittest.TestCase):
    """タスク（報告チャンネルの見回り）でも、クロスを記録・変更できる。変えたものは必ず投稿に載り、リマインドは入れない。"""

    def setUp(self):
        self.store = new_store(f"task_cross-{self._testMethodName}.db")
        self.runner = ToolRunner("", self.store)

        async def no_data(code):  # 銘柄データはネットに取りに行かない
            raise RuntimeError("offline")

        self.runner.market.stock = no_data
        self.ctx = ToolContext(guild_id=1, channel_id=1, user_id=7, user_name="たけし", in_task=True)

    def call(self, name, **a):
        return json.loads(asyncio.run(self.runner.run(name, json.dumps(a), self.ctx)))

    def test_records_and_closes_without_reminders(self):
        out = self.call("add_cross", code="4755", record_date="2027-12-31", short_type="一般", shares=100)
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out["reminders"], [])
        cid = out["cross"]["id"]
        out = self.call("update_cross", id=cid, status="closed")
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out["reminders"], [])
        self.assertEqual(self.store.get_cross(1, cid)["status"], "closed")
        self.assertEqual(len(self.ctx.cross_changes), 2)
        self.assertEqual(self.ctx.cross_changes[0].line, "✅ 4755 100株・一般")
        self.assertIn("→ 現渡し済み", self.ctx.cross_changes[1].line)

    def test_same_cross_again_changes_nothing_and_notes_nothing(self):
        self.call("add_cross", code="4755", record_date="2027-12-31", short_type="一般")
        out = self.call("add_cross", code="4755", record_date="2027-12-31")
        self.assertTrue(out.get("already_recorded"), out)
        self.assertEqual(len(self.ctx.cross_changes), 1)

    def test_only_changes_missing_from_the_post_are_added(self):
        change = CrossChange("たけし", "4755", "楽天グループ", "✅ 楽天グループ(4755) 100株・一般")
        post = "〈たけし〉\n- ✅ 楽天グループ(4755) 100株・一般"
        self.assertEqual(add_missing_changes(post, [change]), post)  # 本文にあれば、同じ内容を2回書かない
        self.assertEqual(add_missing_changes("", [change]), post)  # 「なし」と答えても、記録を黙って変えない
        other = CrossChange("はなこ", "4755", "楽天グループ", "✅ 楽天グループ(4755) 200株・制度")
        self.assertEqual(add_missing_changes(post, [change, other]), post + "\n\n〈はなこ〉\n- ✅ 楽天グループ(4755) 200株・制度")
        self.assertEqual(add_missing_changes("本文", []), "本文")

    def test_only_successful_writes_count_as_recorded(self):
        self.ctx.in_task = False
        self.call("forget", id=99999)  # 消す記憶がない
        self.call("list_crosses")
        self.assertFalse(self.ctx.recorded)
        self.call("remember", content="短く書く")
        self.assertTrue(self.ctx.recorded)
