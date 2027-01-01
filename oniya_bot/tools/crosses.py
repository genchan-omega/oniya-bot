"""関数: 優待クロスの記録と、権利付最終日・現渡しのリマインド、報告忘れの知らせ。"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import date, datetime, timedelta
from typing import Any

from oniya_bot.stocks.calendar import month_end, rights_schedule
from oniya_bot.stocks.market import normalize_code
from oniya_bot.storage.store import Store
from oniya_bot.tools.context import CrossChange, ToolContext

CROSS_REMIND_HOUR = 8  # 権利付最終日・権利落ち日のリマインドの時刻（寄り付き前）
CROSS_OVERDUE_DAYS = 60  # 権利落ち日をこの日数以内に過ぎたクロスを open で記録したら、次の朝に一度だけ現渡しを確かめる
CROSS_ASK_FROM_HOUR = 16  # 権利付最終日に「現渡しの報告がまだ」と知らせ始める時刻（現渡しを出せるのは16:00を過ぎてから）


def _rights_months(rights_text: str) -> list[int]:
    """「2月末日 / 8月末日」のような優待権利日から、権利月の一覧。"""
    return sorted({int(m) for m in re.findall(r"(\d{1,2})月", rights_text) if 1 <= int(m) <= 12})


def _pick_record_date(months: list[int], base: date, *, past: bool, year: int | None = None) -> date:
    """権利月の候補から権利確定日（月末）を選ぶ。

    past=False（建てた・予定）: base 以後で、権利付最終日が base 以降の最初の権利日
    past=True（現渡し済み）: 権利落ち日が base 以前の、直近の権利日
    year を指定したら、その年の最初の候補月を使う。
    """
    if year:
        return month_end(year, months[0])
    candidates = [month_end(y, m) for y in (base.year - 1, base.year, base.year + 1) for m in months]
    if past:
        done = [d for d in candidates if date.fromisoformat(str(rights_schedule(d)["権利落ち日"])) <= base]
        return max(done) if done else min(candidates)
    upcoming = [d for d in candidates if date.fromisoformat(str(rights_schedule(d)["権利付最終日"])) >= base]
    return min(upcoming) if upcoming else max(candidates)


CROSS_STATUS_NAMES = {"planned": "予定", "open": "建てた", "closed": "現渡し済み", "cancelled": "取りやめ"}
CROSS_ORDER = {"planned": 0, "open": 1, "closed": 2}
BROKER_ALIASES = {"gmoクリック": "gmo", "auカブコム": "カブコム", "三菱ufjeスマート": "カブコム", "smbc日興": "日興"}


def broker_key(name: Any) -> str:
    """証券会社の名前の揺れ（「SBI」「SBI証券」）をそろえる。書かれていなければ空。"""
    key = re.sub(r"\s|証券|株式会社", "", unicodedata.normalize("NFKC", str(name or "")).lower())
    return BROKER_ALIASES.get(key, key)


def same_broker(a: Any, b: Any) -> bool:
    """同じ証券会社とみなせるか。どちらかが分からなければ、違うとは言えないので True。"""
    x, y = broker_key(a), broker_key(b)
    return not x or not y or x == y


def find_cross(rows: list[Any], broker: Any, shares: int | None, *, strict: bool = True) -> Any | None:
    """rows（同じ人・銘柄・権利日のクロス）から、言われた証券会社・株数に当たる1件を選ぶ。なければ None。
    証券会社が分からず、どれのことか決められないときは ValueError（strict=False なら先頭を返す）。"""
    exact = [r for r in rows if broker_key(broker) and broker_key(r["broker"]) == broker_key(broker)]
    pool = exact or [r for r in rows if same_broker(r["broker"], broker)]
    hit = [r for r in pool if shares and r["shares"] == shares]
    if strict and len(hit) != 1 and len({broker_key(r["broker"]) for r in pool}) > 1:
        raise ValueError("同じ銘柄を複数の証券会社で建てている（" + "、".join(f"id {r['id']}: {r['broker'] or '不明'} {r['shares'] or '?'}株" for r in pool)
                         + "）。どれのことか本人に確かめ、broker を指定する")
    return next(iter(hit or pool), None)


def overdue_line(store: Store, guild_id: int) -> str:
    """現渡しの報告がないクロスを、1行で知らせる文。なければ空。
    知らせるのは権利付最終日の夜と翌営業日（権利落ち日）の2回だけ（持ち主の決定、2027-01-01）。
    その後も open のままなのは、通年で持つなど、わざとのことがある。同じ日に2回は知らせない。"""
    now = store.now()
    today = now.date().isoformat()
    people: dict[str, list[str]] = {}
    for r in store.list_crosses(guild_id, statuses=("open",)):
        evening = today == r["last_cum_date"] and now.hour >= CROSS_ASK_FROM_HOUR
        if not (evening or today == r["ex_date"]) or r["asked_on"] == today:
            continue
        name = f"{r['company']}({r['code']})" if r["company"] else r["code"]
        people.setdefault(r["user_name"], []).append(name + (f" {r['shares']}株" if r["shares"] else ""))
        store.update_cross(guild_id, r["id"], asked_on=today)
    if not people:
        return ""
    return "⚠️ 現渡しの報告がまだ: " + " / ".join(f"〈{user}〉{'、'.join(names)}" for user, names in people.items())


def add_missing_changes(text: str, changes: list[CrossChange]) -> str:
    """記録・変更したクロスのうち、投稿の本文に出ていないものだけを書き足す。

    読み間違いを人が見つけられるよう、記録を黙って変えない。以前は本文にあっても「記録を変えたもの」の一覧を必ず付けていて、
    同じ内容が2回並び、会話で「出力するな」と言われても止まらなかった（2026-12-23）。"""
    missing: dict[str, dict[str, str]] = {}
    for c in changes:
        if c.user in text and (c.code in text or (c.company and c.company in text)):
            continue
        missing.setdefault(c.user, {})[c.code] = f"- {c.line}"  # 同じ銘柄を続けて変えたら、最後の状態だけ
    blocks = [f"〈{user}〉\n" + "\n".join(lines.values()) for user, lines in missing.items()]
    return "\n\n".join(filter(None, [text, *blocks]))


def _cross_label(r: Any) -> str:
    shares = f" {r['shares']}株" if r["shares"] else ""
    broker = f"（{r['broker']}）" if r["broker"] else ""
    return f"{r['code']} {r['company'] or ''}{shares}{broker}".replace("  ", " ")


def schedule_cross_reminders(store: Store, guild_id: int, cross_id: int, *, fallback_channel: int | None) -> list[str]:
    """クロスのリマインダーを作る。予定なら権利付最終日の朝、予定・建てたものは権利落ち日の朝（現渡し）。"""
    r = store.get_cross(guild_id, cross_id)
    if r is None or r["status"] not in ("planned", "open"):
        return []
    channel = store.home_channel(guild_id) or fallback_channel
    if channel is None:
        return []
    plan: list[tuple[str, str]] = []
    if r["status"] == "planned":
        plan.append((r["last_cum_date"], f"【クロス】今日は {_cross_label(r)} の権利付最終日です（権利確定日 {r['record_date']}）。"
                     "建てたら「建てた」と教えてくれれば記録を更新します。"))
    plan.append((r["ex_date"], f"【クロス】今日は {_cross_label(r)} の権利落ち日です。現渡しを忘れずに。"
                 "済んだら「現渡しした」と教えてくれれば記録を更新します。"))
    now = store.now().timestamp()
    today = store.now().date()
    ex = date.fromisoformat(r["ex_date"])
    if r["status"] == "open" and ex < today and (today - ex).days <= CROSS_OVERDUE_DAYS:
        # 権利落ち日を過ぎても現渡しの報告がない（昔の投稿から記録した場合など）: 次の朝に一度だけ確かめる
        nxt = today + timedelta(days=1) if store.now().hour >= CROSS_REMIND_HOUR else today
        plan = [(nxt.isoformat(), f"【クロス】{_cross_label(r)} は権利落ち日（{r['ex_date']}）を過ぎていますが、現渡しの記録がありません。"
                 "現渡しが済んでいたら「現渡しした」と教えてください。まだなら返済期限と貸株料に注意。")]
    ids, whens = [], []
    for day_text, text in plan:
        day = date.fromisoformat(day_text)
        due = int(datetime(day.year, day.month, day.day, CROSS_REMIND_HOUR, tzinfo=store.tz).timestamp())
        if due <= now:
            continue
        ids.append(store.add_reminder(guild_id=guild_id, channel_id=channel, user_id=r["user_id"],
                                      text=text, due_at=due, mention_user=True))
        whens.append(store.fmt(due))
    store.update_cross(guild_id, cross_id, reminder_ids=json.dumps(ids) if ids else None)
    return whens


def cancel_cross_reminders(store: Store, guild_id: int, cross_id: int) -> None:
    r = store.get_cross(guild_id, cross_id)
    if r is None or not r["reminder_ids"]:
        return
    for rid in json.loads(r["reminder_ids"]):
        store.cancel_reminder(guild_id, int(rid))
    store.update_cross(guild_id, cross_id, reminder_ids=None)


class CrossTools:
    """ToolRunner（runner.py） に組み込む部分。"""

    # ---- 優待クロス ----
    def _note_cross(self, ctx: ToolContext, cid: int, extra: str = "") -> None:
        """記録・変更したクロスを ctx.cross_changes に残す（タスクの投稿に書き漏れていないかを確かめるため）。"""
        r = self.store.get_cross(ctx.guild_id, cid)
        if r is None:
            return
        name = f"{r['company']}({r['code']})" if r["company"] else r["code"]
        shares = f" {r['shares']}株" if r["shares"] else ""
        body = f"{name}{shares}・{r['short_type'] or '不明'}"
        line = f"✅ {body}" if r["status"] == "open" else f"{body} → {CROSS_STATUS_NAMES.get(r['status'], r['status'])}{extra}"
        ctx.cross_changes.append(CrossChange(r["user_name"], r["code"], r["company"] or "", line))

    def _cross_view(self, r: Any) -> dict[str, Any]:
        keys = ("id", "user_name", "code", "company", "shares", "broker", "short_type", "record_date",
                "last_cum_date", "ex_date", "status", "closed_on", "note")
        out = {k: r[k] for k in keys if r[k] is not None}
        if r["status"] in ("planned", "open"):
            out["days_to_last_cum"] = (date.fromisoformat(r["last_cum_date"]) - self.store.now().date()).days
        return out

    async def _t_add_cross(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        uid, name = self._resolve_owner(a.get("about"), ctx)
        code = normalize_code(a["code"])
        today = self.store.now().date()
        company, warning = None, None
        data: dict[str, Any] = {}
        try:
            data = await self.market.stock(code)
            company = data.get("name")
        except Exception as e:  # 銘柄データが取れなくても、言われた内容だけで記録する
            warning = f"invest-jp.net から銘柄データを取れませんでした: {e}"
        status = a.get("status") or "open"
        base = date.fromisoformat(str(a["on_date"])[:10]) if a.get("on_date") else today
        if a.get("record_date"):
            record = date.fromisoformat(str(a["record_date"])[:10])
        else:
            months = [int(a["month"])] if a.get("month") else _rights_months(data.get("benefit_rights_date") or "")
            if not months:
                raise ValueError("権利月が分かりません。month を指定するか、本人に聞く")
            record = _pick_record_date(months, base, past=status == "closed", year=int(a["year"]) if a.get("year") else None)
        sched = rights_schedule(record)
        shares = int(a["shares"]) if a.get("shares") else None
        # タスクの中では、リマインドを入れない（人が見ていないところで頼まれていないリマインドを増やさない）
        remind = a.get("remind", True) is not False and not ctx.in_task
        # 同じ人・銘柄・権利日・証券会社のクロスがあれば、新しく作らず、言われた内容で更新する
        # （会話の履歴にある同じ話を何度も登録しないように）
        rows = [r for r in self.store.list_crosses(ctx.guild_id, user_id=uid, code=code, statuses=None)
                if r["record_date"] == record.isoformat()]
        done = find_cross([r for r in rows if r["status"] == "closed"], a.get("broker"), shares, strict=False)
        same = find_cross([r for r in rows if r["status"] in ("planned", "open")], a.get("broker"), shares)
        if same is not None:
            fields = {k: v for k, v in {"shares": shares, "broker": a.get("broker"), "short_type": a.get("short_type"),
                                         "note": a.get("note")}.items() if v}
            if done is not None and status != "closed":
                fields.pop("shares", None)  # 一部を現渡しした後に、建てたときの投稿を読み直しても、残りの株数を戻さない
            # 前に進むだけ（予定 → 建てた → 現渡し済み）。古い投稿を読み直して戻さない。戻すのは update_cross
            if CROSS_ORDER[status] > CROSS_ORDER[same["status"]] and a.get("status"):
                fields["status"] = status
            return {**self._change_cross(ctx, same, fields, remind=remind, on_date=a.get("on_date")), "already_recorded": True}
        # 終わった記録があるのに、同じクロスをもう一度作らない（現渡しの後に建てたときの投稿を読み直すと、クロス中として復活していた）
        reading = ctx.in_task or bool(ctx.read_authors)  # 過去の投稿を読んで記録しているか
        if done is None and reading:
            done = find_cross([r for r in rows if r["status"] == "cancelled"], a.get("broker"), shares, strict=False)
        if done is not None:
            return {"ok": True, "already_recorded": True, "updated": [], "cross": self._cross_view(done), "reminders": [],
                    "note": f"{CROSS_STATUS_NAMES[done['status']]}として記録済みなので、何も変えていない。"
                            "本人がもう一度建てた・まだ現渡ししていないと言っているときだけ、update_cross で status を open に戻す"}
        cid = self.store.add_cross(
            guild_id=ctx.guild_id, user_id=uid, user_name=name, code=code, company=company,
            shares=shares, broker=a.get("broker"), short_type=a.get("short_type"), record_date=record.isoformat(),
            last_cum_date=str(sched["権利付最終日"]), ex_date=str(sched["権利落ち日"]), status=status,
            note=a.get("note"), source_channel_id=ctx.channel_id,
        )
        if status == "closed":
            self.store.update_cross(ctx.guild_id, cid, closed_on=base.isoformat())
        self._note_cross(ctx, cid)
        reminders = (schedule_cross_reminders(self.store, ctx.guild_id, cid, fallback_channel=ctx.channel_id)
                     if remind else [])
        out = {"ok": True, "cross": self._cross_view(self.store.get_cross(ctx.guild_id, cid)), "reminders": reminders}
        if warning:
            out["note"] = warning
        return out

    async def _t_list_crosses(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        about = a.get("about")
        uid = None if str(about or "").lower() in {"all", "全員"} else self._resolve(about, ctx)[0]
        status = a.get("status") or "current"
        statuses = {"current": ("planned", "open"), "all": None}.get(status, (status,))
        record_from = record_to = None
        if a.get("month"):
            today = self.store.now().date()
            month = int(a["month"])
            year = int(a.get("year") or (today.year if month >= today.month else today.year + 1))
            record_from, record_to = date(year, month, 1).isoformat(), month_end(year, month).isoformat()
        code = normalize_code(a["code"]) if a.get("code") else None
        rows = self.store.list_crosses(ctx.guild_id, user_id=uid, statuses=statuses, code=code,
                                       record_from=record_from, record_to=record_to)
        return [self._cross_view(r) for r in rows]

    async def _t_update_cross(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        cid = int(a["id"])
        row = self.store.get_cross(ctx.guild_id, cid)
        if row is None:
            raise ValueError(f"id {cid} のクロスはありません")
        fields: dict[str, Any] = {k: a[k] for k in ("status", "broker", "short_type", "note") if k in a}
        if a.get("shares"):
            fields["shares"] = int(a["shares"])
        if a.get("record_date"):
            sched = rights_schedule(date.fromisoformat(str(a["record_date"])[:10]))
            fields.update(record_date=sched["権利確定日"], last_cum_date=sched["権利付最終日"], ex_date=sched["権利落ち日"])
        remind = a.get("remind", True) is not False and not ctx.in_task
        return self._change_cross(ctx, row, fields, remind=remind, on_date=a.get("on_date"))

    def _change_cross(self, ctx: ToolContext, row: Any, fields: dict[str, Any], *, remind: bool, on_date: Any) -> dict[str, Any]:
        """記録したクロスを書き換える。一部の株数だけの現渡しなら、現渡し済みの分を別の記録に分ける。"""
        gid, cid = ctx.guild_id, row["id"]
        fields = {k: v for k, v in fields.items() if v != row[k]}  # 同じ内容なら、変えたことにしない
        closing = fields.get("status") == "closed"
        day = str(on_date)[:10] if on_date else self.store.now().date().isoformat()
        part = fields.get("shares") if closing else None
        if part and row["shares"] and part < row["shares"]:
            return self._close_part(ctx, row, part, date.fromisoformat(day).isoformat())
        if closing:
            fields["closed_on"] = date.fromisoformat(day).isoformat()
        elif "status" in fields:
            fields["closed_on"] = None
        self.store.update_cross(gid, cid, **fields)
        if fields:
            self._note_cross(ctx, cid)
        reminders: list[str] = []
        if "status" in fields or "record_date" in fields:
            cancel_cross_reminders(self.store, gid, cid)
            if remind:
                reminders = schedule_cross_reminders(self.store, gid, cid, fallback_channel=ctx.channel_id)
        return {"ok": True, "updated": sorted(fields), "cross": self._cross_view(self.store.get_cross(gid, cid)), "reminders": reminders}

    def _close_part(self, ctx: ToolContext, row: Any, part: int, day: str) -> dict[str, Any]:
        """row のうち part 株だけを現渡し済みにする。残りは元の記録に残す。"""
        gid, cid = ctx.guild_id, row["id"]
        if ctx.in_task or ctx.read_authors:
            # 過去の投稿を読んでいるときは、報告されたときに記録した分をもう一度引かない
            for r in self.store.list_crosses(gid, user_id=row["user_id"], code=row["code"], statuses=("closed",)):
                if (r["record_date"], r["closed_on"], r["shares"]) == (row["record_date"], day, part) and same_broker(r["broker"], row["broker"]):
                    return {"ok": True, "already_recorded": True, "updated": [], "cross": self._cross_view(r), "reminders": [],
                            "note": "この現渡しは記録済みなので、何も変えていない"}
        rest = row["shares"] - part
        closed = self.store.add_cross(
            guild_id=gid, status="closed", shares=part, source_channel_id=ctx.channel_id,
            **{k: row[k] for k in ("user_id", "user_name", "code", "company", "broker", "short_type", "record_date",
                                   "last_cum_date", "ex_date", "note")},
        )
        self.store.update_cross(gid, closed, closed_on=day)
        self.store.update_cross(gid, cid, shares=rest)
        self._note_cross(ctx, closed, f"（残り{rest}株）")
        reminders: list[str] = []
        if row["reminder_ids"]:  # リマインドの文に株数が入っているので、残りの株数で入れ直す
            cancel_cross_reminders(self.store, gid, cid)
            reminders = schedule_cross_reminders(self.store, gid, cid, fallback_channel=ctx.channel_id)
        return {"ok": True, "updated": ["shares", "status"], "cross": self._cross_view(self.store.get_cross(gid, closed)),
                "remaining": self._cross_view(self.store.get_cross(gid, cid)), "reminders": reminders}
