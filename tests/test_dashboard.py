"""ダッシュボードのデータページ（クロスを人ごとにまとめる）。"""

import unittest
from datetime import date

from oniya_bot.dashboard.records import cross_board


def cross(name, code, *, day="2026-12-28", status="open", note=""):
    return dict(user_name=name, code=code, company="テスト", shares=100, broker=None, short_type="一般",
                status=status, last_cum_date=day, ex_date="2026-12-29", note=note)


class CrossBoard(unittest.TestCase):
    def test_groups_by_person(self):
        rows = [cross("たけし", "3053"), cross("はなこ", "3053", note="現物100"), cross("たけし", "2489", day="2026-12-22")]
        html = cross_board(rows, date(2026, 12, 20))
        self.assertEqual(html.count('class="xstock"'), 2)  # 人ごとに1つ
        self.assertLess(html.index("たけし"), html.index("はなこ"))  # 銘柄の多い人から
        self.assertEqual(html.count('class="xline"'), 3)  # 銘柄は1行ずつ
        self.assertLess(html.index("2489"), html.index("3053"))  # 権利付最終日の順
        self.assertIn("あと2日", html)
        self.assertEqual(html.count("<details"), 1)  # メモがある人だけ開ける

    def test_empty(self):
        self.assertIn("なし", cross_board([], date(2026, 12, 20)))
