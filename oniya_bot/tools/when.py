"""予定を登録するときの日付の確認。

DeepSeek は「月曜の夜」を火曜の日付にするなど、日付を数え間違えることがある。そこで予定を登録する関数には、
日時の根拠になった言葉（date_basis。「月曜 23:45」「明日の朝8時」「12/7 23:45」）も渡させ、ここで暦から
計算した日付と、登録しようとしている日時（when）を突き合わせる。食い違えば関数をエラーにして、確かめ直させる。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

WEEKDAYS = "月火水木金土日"
EXPLICIT_DATE = re.compile(r"(?:(\d{4})[/年-](\d{1,2})[/月-](\d{1,2})|(\d{1,2})[/月](\d{1,2}))日?")
WEEKDAY = re.compile(r"(再来週|来週|今週)?の?([月火水木金土日])曜|[（(]([月火水木金土日])[）)]")
RELATIVE_DAYS = [
    (re.compile(r"明後日|あさって"), 2),
    (re.compile(r"明日|あした|明朝|明晩"), 1),
    (re.compile(r"今日|本日|今朝|今夜|今晩|このあと|この後|今から"), 0),
]
DAYS_LATER = re.compile(r"(\d+)\s*日後")
OFFSET = re.compile(r"(\d+)\s*(時間|分)後")
CLOCK = re.compile(r"(\d{1,2})[:：](\d{2})|(\d{1,2})時(?!間)(?:(半)|(\d{1,2})分)?")
NIGHT = re.compile(r"今夜|今晩|深夜|夜中")


def _fmt(d: date) -> str:
    return f"{d:%Y-%m-%d}({WEEKDAYS[d.weekday()]})"


def expected_date(basis: str, now: datetime) -> tuple[date | None, list[str]]:
    """言葉から日付を計算する。(日付, 言葉の中の食い違い)。日付の手がかりがなければ None。"""
    today = now.date()
    problems: list[str] = []
    found: date | None = None
    # 根拠に日付・曜日がいくつか書かれていたら（「今日12/5は土曜なので、次の月曜(12/7)」）、最後のものを使う
    dates = list(EXPLICIT_DATE.finditer(basis))
    m = dates[-1] if dates else None
    if m:
        year = int(m.group(1)) if m.group(1) else today.year
        month, day = (int(m.group(2)), int(m.group(3))) if m.group(1) else (int(m.group(4)), int(m.group(5)))
        try:
            found = date(year, month, day)
        except ValueError:
            return None, [f"「{m.group(0)}」は存在しない日付"]
        if not m.group(1) and found < today - timedelta(days=1):
            found = date(year + 1, found.month, found.day)
    weekdays = list(WEEKDAY.finditer(basis[m.start():] if m else basis))
    if not weekdays and m:  # 「月曜(12/7)」のように曜日が日付の前にある
        weekdays = list(WEEKDAY.finditer(basis[: m.start()]))[-1:]
    w = weekdays[-1] if weekdays else None
    if w:
        target = WEEKDAYS.index(w.group(2) or w.group(3))
        if w.group(1) in {"来週", "再来週"}:
            monday = today - timedelta(days=today.weekday()) + timedelta(days=7 if w.group(1) == "来週" else 14)
            by_weekday = monday + timedelta(days=target)
        else:
            by_weekday = today + timedelta(days=(target - today.weekday()) % 7)
        if found is not None:
            if found.weekday() != target:
                problems.append(f"{found.month}/{found.day} は{WEEKDAYS[found.weekday()]}曜で、「{w.group(0)}」と合わない")
        else:
            found = by_weekday
    if found is None:
        m = DAYS_LATER.search(basis)
        if m:
            found = today + timedelta(days=int(m.group(1)))
    if found is None:
        for pattern, days in RELATIVE_DAYS:
            if pattern.search(basis):
                found = today + timedelta(days=days)
                break
    return found, problems


REFERENCE_AFTER = re.compile(r"^\s*[)）]?\s*(の?あと|の?後|過ぎ|以降|から)")


def _clock(m: re.Match[str], basis: str) -> tuple[int, int]:
    if m.group(1):
        hour, minute = int(m.group(1)), int(m.group(2))
    else:
        hour = int(m.group(3))
        minute = 30 if m.group(4) else int(m.group(5) or 0)
    before = basis[: m.start()]
    if hour < 12 and re.search(r"午後\s*$", before):
        hour += 12
    elif 5 <= hour < 12 and re.search(r"(夜|夕方)\s*$", before):
        hour += 12  # 「夜9時」は21時。「今夜1時」は深夜の1時のまま
    return hour, minute


def expected_clock(basis: str) -> tuple[int, int] | None:
    """登録する時刻。時刻が1つだけなら、その時刻。「23:30の15分後」なら23:45。
    「22:30のあと」のように基準として書いた時刻だけなら、登録の時刻は決められないので None。"""
    clocks = list(CLOCK.finditer(basis))
    if not clocks:
        return None
    offset = OFFSET.search(basis)
    if offset:
        # 「〜の5分後」は、その直前に書かれた時刻からの時間（「米東部8:30＝日本22:30の5分後」なら22:30）
        before = [c for c in clocks if c.end() <= offset.start()] or clocks
        hour, minute = _clock(before[-1], basis)
        delta = int(offset.group(1)) * (60 if offset.group(2) == "時間" else 1)
        total = hour * 60 + minute + delta
        return (total // 60) % 24, total % 60
    if len(clocks) != 1 or REFERENCE_AFTER.match(basis[clocks[0].end():]):
        return None
    return _clock(clocks[0], basis)


def check(basis: str, when: datetime, now: datetime) -> str | None:
    """date_basis と登録する日時が食い違っていれば、その説明を返す。合っていれば None。"""
    basis = basis.strip()
    if not basis:
        return "date_basis が空です。日時の根拠になった言葉（相手の言葉や、自分で決めた理由）を書いて呼び直す"
    day, problems = expected_date(basis, now)
    clock = expected_clock(basis)
    m = OFFSET.search(basis)
    if m and not CLOCK.search(basis) and not EXPLICIT_DATE.search(basis) and not WEEKDAY.search(basis):
        # 「2時間後」「30分後」は今からの時間で確かめる
        delta = timedelta(hours=int(m.group(1))) if m.group(2) == "時間" else timedelta(minutes=int(m.group(1)))
        target = now + delta
        if abs((when - target).total_seconds()) > 15 * 60:
            problems.append(f"「{m.group(0)}」は {_fmt(target.date())} {target:%H:%M} ごろ")
        day = None
    if day is None and clock is not None and not problems:
        # 日付の言葉がなく時刻だけなら、次に来るその時刻
        candidate = now.replace(hour=clock[0] % 24, minute=clock[1], second=0, microsecond=0)
        day = candidate.date() if candidate > now else candidate.date() + timedelta(days=1)
    if day is not None and clock is not None and clock[0] < 5 and NIGHT.search(basis):
        day += timedelta(days=1)  # 「今夜1時」は日付が変わった後
    if day is not None and when.date() != day:
        problems.append(f"「{basis}」からは {_fmt(day)} になるが、when は {_fmt(when.date())}")
    if clock is not None and (when.hour, when.minute) != (clock[0] % 24, clock[1]):
        problems.append(f"「{basis}」の時刻は {clock[0]:02d}:{clock[1]:02d} だが、when は {when:%H:%M}")
    if problems:
        return "日時が食い違っています: " + "。".join(problems) + "。正しい日時を確かめて、when を直して呼び直す"
    return None


def describe(when: datetime, now: datetime) -> str:
    """登録した日時を、曜日と今日からの日数つきで書く（返事で日付を言い間違えないため）。"""
    days = (when.date() - now.date()).days
    rel = {0: "今日", 1: "明日", 2: "明後日"}.get(days, f"{days}日後")
    return f"{_fmt(when.date())} {when:%H:%M}（{rel}）"


REPLY_DATE = re.compile(r"(?:(\d{4})[/年])?(\d{1,2})[/月](\d{1,2})日?\s*[（(]([月火水木金土日])[）)]")


def fix_weekdays(text: str, today: date) -> tuple[str, list[str]]:
    """返事の中の「12/8(月)」のような日付と曜日を暦で確かめ、曜日が違えば直す。(直した文, 直した箇所)。
    日付は関数の結果から写すことが多く、曜日はモデルが自分で数えて間違えやすいので、曜日の方を直す。"""
    fixed: list[str] = []

    def repl(m: re.Match[str]) -> str:
        year = int(m.group(1)) if m.group(1) else today.year
        try:
            d = date(year, int(m.group(2)), int(m.group(3)))
        except ValueError:
            return m.group(0)
        if not m.group(1) and d < today - timedelta(days=180):
            d = date(year + 1, d.month, d.day)  # 年をまたぐ話（12月に「1/8(金)」）
        right = WEEKDAYS[d.weekday()]
        if right == m.group(4):
            return m.group(0)
        fixed.append(f"{m.group(0)} → {right}")
        return m.group(0)[: m.start(4) - m.start()] + right + m.group(0)[m.end(4) - m.start():]

    return REPLY_DATE.sub(repl, text), fixed
