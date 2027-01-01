"""保存するデータの形: 発言、繰り返しの規則、記録を分ける番号。"""

from __future__ import annotations

import calendar
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta


@dataclass
class LoggedMessage:
    id: int
    guild_id: int
    channel_id: int
    author_id: int
    author_name: str
    is_bot: bool
    is_self: bool
    content: str
    reply_author: str | None
    reply_content: str | None
    created_at: int


WEEKDAYS_JA = "月火水木金土日"


def space_id(guild_id: int | None, channel_id: int) -> int:
    """記録を分ける単位の番号（各表の guild_id に入れる）。サーバーならその ID、DM ならチャンネル ID を負にしたもの。

    DM は相手ごとにチャンネルが違うので、DM 1つずつが別のサーバーのように分かれる。サーバーの ID は正なので重ならない。
    番号を決めるのはここだけにする（以前は全ての DM が 0 で、他の人の記憶やリマインダーが見えていた）。"""
    return guild_id or -channel_id


@dataclass
class Rule:
    """繰り返しの規則。freq は daily / weekly / monthly。"""

    freq: str
    hour: int
    minute: int
    weekdays: list[int] | None = None  # 0=月曜 ... 6=日曜（weekly のとき）
    day_of_month: int | None = None  # 1〜31（monthly のとき。月末を超える日はその月の末日）

    def to_json(self) -> str:
        return json.dumps(self.__dict__, ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str) -> Rule:
        return cls(**json.loads(text))

    def validate(self) -> None:
        if self.freq not in {"daily", "weekly", "monthly"}:
            raise ValueError("freq は daily / weekly / monthly のどれかにしてください")
        if not (0 <= self.hour <= 23 and 0 <= self.minute <= 59):
            raise ValueError("時刻が正しくありません")
        if self.freq == "weekly":
            if not self.weekdays or any(not 0 <= d <= 6 for d in self.weekdays):
                raise ValueError("weekly では weekdays（0=月曜〜6=日曜）を1つ以上指定してください")
        if self.freq == "monthly" and not (self.day_of_month and 1 <= self.day_of_month <= 31):
            raise ValueError("monthly では day_of_month（1〜31）を指定してください")

    def describe(self) -> str:
        t = f"{self.hour:02d}:{self.minute:02d}"
        if self.freq == "daily":
            return f"毎日 {t}"
        if self.freq == "weekly":
            return "毎週" + "・".join(WEEKDAYS_JA[d] for d in sorted(self.weekdays or [])) + f"曜 {t}"
        return f"毎月{self.day_of_month}日 {t}"

    def next_after(self, after: datetime) -> datetime:
        """after（タイムゾーン付き）より後で、規則に合う最初の日時を返す。"""
        tz = after.tzinfo

        def at(d: date) -> datetime:
            return datetime(d.year, d.month, d.day, self.hour, self.minute, tzinfo=tz)

        start = after.date()
        if self.freq == "daily":
            cand = at(start)
            return cand if cand > after else at(start + timedelta(days=1))
        if self.freq == "weekly":
            days = set(self.weekdays or [])
            for i in range(8):
                d = start + timedelta(days=i)
                if d.weekday() in days and at(d) > after:
                    return at(d)
            raise ValueError("次の日時を計算できませんでした")
        y, m = start.year, start.month
        for _ in range(14):
            last = calendar.monthrange(y, m)[1]
            cand = at(date(y, m, min(self.day_of_month or 1, last)))
            if cand > after:
                return cand
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        raise ValueError("次の日時を計算できませんでした")
