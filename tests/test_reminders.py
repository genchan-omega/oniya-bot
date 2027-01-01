"""/reminders の一覧: 有効なものだけ、このサーバーのものだけ、近い順、繰り返しの表示。"""

import time
import unittest

from oniya_bot.discord_app.text import balance_status, format_reminder_list
from oniya_bot.storage.models import Rule
from tests.support import new_store


class ReminderList(unittest.TestCase):
    def setUp(self):
        self.store = new_store(f"rem-{time.time_ns()}.db")
        now = int(time.time())
        s = self.store
        self.later = s.add_reminder(guild_id=1, channel_id=100, user_id=7, text="現渡を忘れずに\n大引けまで", due_at=now + 86400)
        self.sooner = s.add_reminder(guild_id=1, channel_id=101, user_id=8, text="朝の市況" * 40, due_at=now + 3600,
                                     mode="task", rule=Rule("weekly", 8, 30, [0, 1, 2, 3, 4]))
        cancelled = s.add_reminder(guild_id=1, channel_id=100, user_id=7, text="取り消したもの", due_at=now + 7200)
        s.cancel_reminder(1, cancelled)
        s.add_reminder(guild_id=2, channel_id=200, user_id=7, text="別のサーバー", due_at=now + 60)

    def test_only_active_in_this_server_sorted(self):
        rows = self.store.upcoming_reminders(1)
        self.assertEqual([r["id"] for r in rows], [self.sooner, self.later])

    def test_format(self):
        text = "\n".join(format_reminder_list(self.store.upcoming_reminders(1), self.store))
        self.assertIn("毎週月・火・水・木・金曜 08:30、その時刻に調べて動く", text)
        self.assertIn("現渡を忘れずに 大引けまで", text)  # 改行は1行にまとめる
        self.assertIn("…", text)  # 長い文章は省く
        self.assertNotIn("取り消したもの", text)
        self.assertNotIn("別のサーバー", text)
        self.assertIn(f"（#{self.later}）", text)


if __name__ == "__main__":
    unittest.main()


class BalanceStatus(unittest.TestCase):
    """bot のステータスに出す DeepSeek の残高の文（残高だけを英語で）。"""

    def test_usd(self):
        data = {"is_available": True, "balance_infos": [{"currency": "USD", "total_balance": "0.08"}]}
        self.assertEqual(balance_status(data), "Balance: $0.08")

    def test_other_currency(self):
        data = {"is_available": False, "balance_infos": [{"currency": "CNY", "total_balance": "12.5"}]}
        self.assertEqual(balance_status(data), "Balance: 12.50 CNY")

    def test_nothing_when_not_fetched(self):
        self.assertIsNone(balance_status(None))
