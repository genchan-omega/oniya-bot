"""関数: 株価・市況、銘柄と優待、逆日歩、権利日程、適時開示、監視銘柄、集計（SQL）。"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from oniya_bot.stocks.calendar import month_end_schedule
from oniya_bot.stocks.market import ALERT_TAGS, normalize_code
from oniya_bot.tools.context import ToolContext
from oniya_bot.tools.web import FETCH_MAX_CHARS


def _next_rights_month(rights_text: str, today: date) -> int | None:
    """「2月末日 / 8月末日」のような優待権利日から、次に来る権利月を出す。"""
    months = sorted({int(m) for m in re.findall(r"(\d{1,2})月", rights_text) if 1 <= int(m) <= 12})
    if not months:
        return None
    for m in months:
        if m >= today.month:
            return m
    return months[0]


class StockTools:
    """ToolRunner（runner.py） に組み込む部分。"""

    # ---- 株のデータ ----
    async def _t_get_stock_quote(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        code = str(a.get("code") or "").strip()
        if not code:
            name = str(a.get("name") or "").strip()
            if not name:
                raise ValueError("code か name を指定する")
            found = await self.quotes.search(name)
            if not found:
                raise ValueError(f"「{name}」の銘柄が見つかりません。正式な会社名かコードで呼び直す")
            code = found[0]
            result = await self.quotes.quote(code)
            return {**result, "ほかの候補": found[1:]} if len(found) > 1 else result
        return await self.quotes.quote(code)

    async def _t_get_market_overview(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return {"取得時刻": self.store.now().strftime("%Y-%m-%d %H:%M"), "市況": await self.quotes.overview()}

    async def _t_get_stock_info(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return self.market.stock_summary(await self.market.stock(a["code"]))

    async def _t_get_gyakuhibu_history(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        data = await self.market.stock(a["code"])
        month = int(a["month"]) if a.get("month") else None
        return {"銘柄": f"{data.get('code')} {data.get('name')}", "信用区分": data.get("credit_type"),
                "単位": "逆日歩・最高料率は1株1日あたりの円", "履歴": self.market.rights_history(data, month)}

    async def _t_estimate_gyakuhibu(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        data = await self.market.stock(a["code"])
        today = self.store.now().date()
        month = int(a["month"]) if a.get("month") else _next_rights_month(data.get("benefit_rights_date") or "", today)
        if not month:
            raise ValueError("権利月が分かりません。month を指定する")
        year = int(a["year"]) if a.get("year") else (today.year if month >= today.month else today.year + 1)
        shares = int(a.get("shares") or data.get("lot_size") or 100)
        return self.market.estimate_gyakuhibu(data, shares=shares, year=year, month=month)

    async def _t_get_rights_calendar(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        today = self.store.now().date()
        if a.get("month"):
            year = int(a.get("year") or (today.year if int(a["month"]) >= today.month else today.year + 1))
            return [month_end_schedule(year, int(a["month"]))]
        out = []
        y, m = today.year, today.month
        for _ in range(3):
            out.append(month_end_schedule(y, m))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return out

    async def _t_list_disclosures(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        days = max(1, min(int(a.get("days") or 1), 31))
        since = int(self.store.now().timestamp()) - days * 86400
        code = normalize_code(a["code"]) if a.get("code") else None
        limit = max(1, min(int(a.get("limit") or 30), 100))
        rows = self.store.list_disclosures(since=since, code=code, tag=a.get("tag"), keyword=a.get("keyword"), limit=limit)
        latest = self.store.latest_disclosure_time()
        return {
            "取り込んだ最新の開示": self.store.fmt(latest) if latest else "まだ取り込んでいない",
            "開示": [
                {"id": r["id"], "時刻": self.store.fmt(r["published_at"]), "銘柄": f"{r['code']} {r['company']}",
                 "題名": r["title"], "タグ": r["tags"] or None, "url": r["url"]}
                for r in rows
            ],
        }

    async def _t_read_disclosure(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        row = self.store.get_disclosure(str(a["id"]))
        if row is None:
            raise ValueError("その id の開示はありません。list_disclosures で確認する")
        text = await self.market.read_pdf(row["url"], FETCH_MAX_CHARS)
        return {"銘柄": f"{row['code']} {row['company']}", "題名": row["title"], "url": row["url"], "本文": text}

    async def _t_watch_stock(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        uid, name = self._resolve_owner(a.get("about"), ctx)
        code = normalize_code(a["code"])
        self.store.watch(ctx.guild_id, uid, code, a.get("note"))
        return {"ok": True, "who": name, "code": code, "知らせる開示": sorted(ALERT_TAGS)}

    async def _t_unwatch_stock(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        uid, name = self._resolve(a.get("about"), ctx)
        return {"ok": self.store.unwatch(ctx.guild_id, uid, normalize_code(a["code"])), "who": name}

    async def _t_list_watchlist(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        about = a.get("about")
        uid = None if str(about or "").lower() in {"all", "全員"} else self._resolve(about, ctx)[0]
        rows = self.store.list_watchlist(ctx.guild_id, uid)
        names = {p["user_id"]: p["name"] for p in self.store.get_people(ctx.guild_id, [r["user_id"] for r in rows])}
        return [
            {"who": names.get(r["user_id"], str(r["user_id"])), "code": r["code"], "note": r["note"]}
            for r in rows
        ]

    async def _t_query_db(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return self.store.query_readonly(ctx.guild_id, str(a["sql"]))
