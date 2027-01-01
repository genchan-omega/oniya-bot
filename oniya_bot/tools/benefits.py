"""関数: 取得した優待の記録と、期限前のリマインド。"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

from oniya_bot.stocks.market import normalize_code
from oniya_bot.storage.store import Store
from oniya_bot.tools.context import ToolContext

BENEFIT_REMIND_DAYS = (14, 3)  # 優待の有効期限の何日前にリマインドするか
BENEFIT_REMIND_HOUR = 9


def _date_or_none(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return date.fromisoformat(text[:10]).isoformat()


def benefit_reminder_text(r: Any, days_before: int) -> str:
    qty = f"（{r['quantity']}）" if r["quantity"] else ""
    return (
        f"【優待の期限】{r['company']}の{r['content']}{qty}は、有効期限が {r['expires_on']} です（あと{days_before}日）。"
        "使い終わっていたら「使った」と教えてくれれば、記録を更新します。"
    )


def schedule_benefit_reminders(store: Store, guild_id: int, benefit_id: int, *, fallback_channel: int | None) -> list[str]:
    """有効期限の前のリマインダーを作る。送り先はサーバーの知らせの送り先（なければ fallback_channel）。"""
    r = store.get_benefit(guild_id, benefit_id)
    if r is None or r["status"] != "active" or not r["expires_on"]:
        return []
    channel = store.home_channel(guild_id) or fallback_channel
    if channel is None:
        return []
    expires = date.fromisoformat(r["expires_on"])
    now = store.now()
    ids, whens = [], []
    for days in BENEFIT_REMIND_DAYS:
        day = expires - timedelta(days=days)
        due = int(datetime(day.year, day.month, day.day, BENEFIT_REMIND_HOUR, tzinfo=store.tz).timestamp())
        if due <= now.timestamp():
            continue
        rid = store.add_reminder(guild_id=guild_id, channel_id=channel, user_id=r["user_id"],
                                 text=benefit_reminder_text(r, days), due_at=due, mention_user=True)
        ids.append(rid)
        whens.append(store.fmt(due))
    store.update_benefit(guild_id, benefit_id, reminder_ids=json.dumps(ids) if ids else None)
    return whens


def cancel_benefit_reminders(store: Store, guild_id: int, benefit_id: int) -> None:
    r = store.get_benefit(guild_id, benefit_id)
    if r is None or not r["reminder_ids"]:
        return
    for rid in json.loads(r["reminder_ids"]):
        store.cancel_reminder(guild_id, int(rid))
    store.update_benefit(guild_id, benefit_id, reminder_ids=None)


class BenefitTools:
    """ToolRunner（runner.py） に組み込む部分。"""

    # ---- 取得した優待 ----
    def _benefit_view(self, r: Any) -> dict[str, Any]:
        out = {k: r[k] for k in ("id", "user_name", "code", "company", "content", "quantity", "expires_on", "status", "note") if r[k]}
        if r["expires_on"] and r["status"] == "active":
            left = (date.fromisoformat(r["expires_on"]) - self.store.now().date()).days
            out["days_left"] = left
        return out

    async def _t_add_benefit(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        uid, name = self._resolve_owner(a.get("about"), ctx)
        code = normalize_code(a["code"]) if a.get("code") else None
        expires = _date_or_none(a.get("expires_on"))
        bid = self.store.add_benefit(
            guild_id=ctx.guild_id, user_id=uid, user_name=name, company=str(a["company"]), content=str(a["content"]),
            code=code, quantity=a.get("quantity"), expires_on=expires, note=a.get("note"),
            source_channel_id=ctx.channel_id,
        )
        reminders = schedule_benefit_reminders(self.store, ctx.guild_id, bid, fallback_channel=ctx.channel_id)
        return {"ok": True, "id": bid, "who": name, "expires_on": expires, "reminders": reminders}

    async def _t_list_benefits(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        about = a.get("about")
        uid = None if str(about or "").lower() in {"all", "全員"} else self._resolve(about, ctx)[0]
        status = a.get("status") or "active"
        before = None
        if a.get("within_days"):
            before = (self.store.now().date() + timedelta(days=int(a["within_days"]))).isoformat()
        rows = self.store.list_benefits(ctx.guild_id, user_id=uid, status=None if status == "all" else status,
                                        expires_before=before)
        return [self._benefit_view(r) for r in rows]

    async def _t_update_benefit(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        bid = int(a["id"])
        row = self.store.get_benefit(ctx.guild_id, bid)
        if row is None:
            raise ValueError(f"id {bid} の優待はありません")
        fields: dict[str, Any] = {k: a[k] for k in ("status", "company", "content", "quantity", "note") if k in a}
        if "code" in a:
            fields["code"] = normalize_code(a["code"]) if a["code"] else None
        if "expires_on" in a:
            fields["expires_on"] = _date_or_none(a["expires_on"])
        self.store.update_benefit(ctx.guild_id, bid, **fields)
        reminders: list[str] = []
        if "status" in fields or "expires_on" in fields:
            cancel_benefit_reminders(self.store, ctx.guild_id, bid)
            reminders = schedule_benefit_reminders(self.store, ctx.guild_id, bid, fallback_channel=ctx.channel_id)
        return {"ok": True, "benefit": self._benefit_view(self.store.get_benefit(ctx.guild_id, bid)), "reminders": reminders}
