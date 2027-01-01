"""ダッシュボードの「データ」のページ: クロス、リマインダー、優待、監視銘柄、チャンネルの役割。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from aiohttp import web

from oniya_bot.dashboard.ui import card, empty, esc, table
from oniya_bot.storage.models import WEEKDAYS_JA, space_id


class Records:
    """Dashboard（server.py） に組み込む部分。"""

    # ---- データ ----
    async def data_page(self, request: web.Request) -> web.Response:
        db = self.store.db
        names = {g.id: g.name for g in self.bot.guilds}

        def chan(cid: int) -> str:
            who = db.execute("SELECT name FROM people WHERE guild_id = ? ORDER BY updated_at DESC", (space_id(None, cid),)).fetchone()
            if who:  # DM は相手の名前で出す
                return f"DM（{who['name']}）"
            ch = self.bot.get_channel(cid)
            return f"#{ch.name}" if ch is not None and hasattr(ch, "name") else str(cid)

        crosses = db.execute("SELECT * FROM crosses WHERE status IN ('planned','open') ORDER BY last_cum_date, code, user_name").fetchall()
        benefits = db.execute("SELECT * FROM benefits WHERE status = 'active' ORDER BY expires_on IS NULL, expires_on LIMIT 200").fetchall()
        reminders = db.execute("SELECT * FROM reminders WHERE active = 1 ORDER BY due_at LIMIT 200").fetchall()
        watch = db.execute("SELECT w.*, p.name FROM watchlist w LEFT JOIN people p ON p.guild_id = w.guild_id AND p.user_id = w.user_id ORDER BY w.code").fetchall()
        chans = db.execute("SELECT * FROM channel_settings WHERE proactive OR benefit_reports OR home").fetchall()
        today = self.store.now().date()

        def days_left(d: str | None) -> str:
            if not d:
                return "期限なし"
            left = (datetime.fromisoformat(d).date() - today).days
            return f"{esc(d)} <span class=muted>（あと{left}日）</span>" if left >= 0 else f"{esc(d)} <span class=muted>（期限切れ）</span>"

        sections = [
            ("crosses", "優待クロス", "database", cross_board(crosses, today)),
            ("reminders", "リマインダー・定期投稿・タスク", "clock", reminder_board(reminders, today, tz=self.store.tz, chan=chan)),
            ("benefits", "取得した優待（未使用）", "wallet", table(
                ["人", "会社", "内容", "数量", "有効期限", "メモ"],
                [[esc(r["user_name"]), f"{esc(r['code'] or '')} {esc(r['company'])}", esc(r["content"]), esc(r["quantity"] or ""),
                  days_left(r["expires_on"]), esc(r["note"] or "")] for r in benefits], raw=True)),
            ("watch", "監視銘柄", "search", table(["人", "銘柄", "メモ"], [[r["name"] or r["user_id"], r["code"], r["note"]] for r in watch])),
            ("channels", "チャンネルの役割", "terminal", table(
                ["サーバー", "チャンネル", "積極的に話す", "優待の報告", "知らせの送り先"],
                [[names.get(r["guild_id"], "DM" if r["guild_id"] < 0 else r["guild_id"]), chan(r["channel_id"]), "○" if r["proactive"] else "",
                  "○" if r["benefit_reports"] else "", "○" if r["home"] else ""] for r in chans])),
        ]
        counts = {"crosses": len(crosses), "benefits": len(benefits), "reminders": len(reminders), "watch": len(watch), "channels": len(chans)}
        nav = "".join(f'<a class="chip{"" if counts[key] else " dim"}" href="#{key}">{esc(title)} <b>{counts[key]}</b></a>'
                      for key, title, _, _ in sections)
        body = f'<div class="bar-row anchor-nav">{nav}</div>' + "".join(
            f'<div id="{key}" style="scroll-margin-top:130px">{card(title, content, icon_name=ic)}</div>' for key, title, ic, content in sections
        )
        return await self.page(request, "データ", "bot が覚えている優待・クロス・予定など", body)


# ---- データページの部品（表だと横に長く、同じ銘柄が何行も並んで見にくいため、まとめて出す） ----
def _day(d: date) -> str:
    return f"{d.month}/{d.day}({WEEKDAYS_JA[d.weekday()]})"


def _until(d: date, today: date) -> str:
    left = (d - today).days
    return "今日" if left == 0 else "明日" if left == 1 else f"あと{left}日" if left > 0 else f"{-left}日前"


def cross_board(rows: list[Any], today: date) -> str:
    """クロスを人ごとにまとめ、その人の銘柄を権利付最終日の順に並べる。メモは開いたときだけ出す。"""
    if not rows:
        return empty("なし")
    by_person: dict[str, list[Any]] = {}
    for r in rows:
        by_person.setdefault(r["user_name"], []).append(r)
    planned = sum(r["status"] == "planned" for r in rows)
    out = [f'<p class="xsum">{len(by_person)}人 · {len(rows)}件 · {len({r["code"] for r in rows})}銘柄'
           + (f' · <span class="badge planned">予定 {planned}</span>' if planned else "") + "</p>"]
    # 持っている銘柄が多い人から。同じ数なら名前の順
    for name, held in sorted(by_person.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        held = sorted(held, key=lambda r: (r["last_cum_date"], r["code"]))
        lines = "".join(_cross_line(r, today) for r in held)
        notes = [r for r in held if r["note"]]
        memo = (f"<details class=xmemo><summary>メモ {len(notes)}</summary><ul>"
                + "".join(f"<li><b>{esc(r['code'])} {esc(r['company'] or '')}</b> {esc(r['note'])}</li>" for r in notes)
                + "</ul></details>") if notes else ""
        out.append(f'<div class="xstock"><div class="xname"><b class="xwho">{esc(name)}</b>'
                   f'<span class="muted">{len(held)}銘柄</span></div><div class="xlines">{lines}</div>{memo}</div>')
    return "".join(out)


def _cross_line(r: Any, today: date) -> str:
    d = date.fromisoformat(r["last_cum_date"])
    left = (d - today).days
    tone = " soon" if 0 <= left <= 3 else " past" if left < 0 else ""
    extra = " · ".join(esc(x) for x in (r["broker"], r["short_type"]) if x and x != "不明")
    status = ' <span class="badge planned">予定</span>' if r["status"] == "planned" else ""
    return (f'<div class="xline"><span class="xco"><b>{esc(r["code"])}</b> {esc(r["company"] or "")}{status}</span>'
            f'<span class="xsh"><b>{r["shares"] or "?"}株</b>{f" <small>{extra}</small>" if extra else ""}</span>'
            f'<span class="xdate{tone}">{_day(d)} <small>{_until(d, today)}</small></span></div>')


def reminder_board(rows: list[Any], today: date, *, tz: Any, chan: Any) -> str:
    """予定を次の時刻の順に、種類・チャンネル・内容の頭だけで並べる。長い内容は開いたときだけ全文を出す。"""
    if not rows:
        return empty("なし")
    items = []
    for r in rows:
        at = datetime.fromtimestamp(r["due_at"], tz)
        kind, cls = ("タスク", "task") if r["mode"] == "task" else ("定期投稿", "") if r["rule"] else ("リマインダー", "")
        text = r["text"]
        body = (f"<details class=xmemo><summary>{esc(text[:90])}…</summary><p>{esc(text)}</p></details>"
                if len(text) > 90 else f"<p>{esc(text)}</p>")
        items.append(f'<li><div class="when"><b>{_day(at.date())} {at:%H:%M}</b><small>{_until(at.date(), today)}</small></div>'
                     f'<div class="what"><span class="badge {cls}">{kind}</span> <span class="muted">{esc(chan(r["channel_id"]))}</span>'
                     f"{body}</div></li>")
    return f'<ul class="upnext xrem">{"".join(items)}</ul>'
