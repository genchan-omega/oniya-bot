"""関数: リマインダー・定期投稿・タスク、予定、気にかけること（声かけ）。"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any

from oniya_bot.discord_app import mentions
from oniya_bot.storage.models import Rule
from oniya_bot.tools import when as when_check
from oniya_bot.tools.context import ToolContext
from oniya_bot.tools.definitions import FOLLOWUPS_ENABLED

log = logging.getLogger("oniya-bot.tools")

FOLLOWUP_AFTER_REMINDER_MIN = 180  # リマインダーを送ってから「ちゃんとやったか」を聞くまでの分数
FOLLOWUP_AFTER_EVENT_MIN = 120  # 終了時刻のない予定で、開始から「どうだった」を聞くまでの分数


class ReminderTools:
    """ToolRunner（runner.py） に組み込む部分。"""

    # ---- リマインダー・定期投稿 ----
    def _checked_time(self, a: dict[str, Any], key: str) -> int:
        """a[key] の日時を、date_basis（日時の根拠になった言葉）から暦で計算した日付と突き合わせて返す。"""
        due = self.store.parse_local(a[key])
        now = self.store.now()
        if due <= now.timestamp():
            raise ValueError(f"過去の日時は指定できません（今は {when_check.describe(now, now)}）")
        problem = when_check.check(str(a.get("date_basis") or ""), datetime.fromtimestamp(due, self.store.tz), now)
        if problem:
            log.warning("日時の確認で差し戻しました: %s %s → %s", a.get("date_basis"), a[key], problem)
            raise ValueError(f"{problem}（今は {when_check.describe(now, now)}）")
        return due

    def _same_time_repeats(self, ctx: ToolContext, rule: Rule) -> list[dict[str, Any]]:
        """このチャンネルで、同じ時刻に繰り返す有効な予定（二重に登録すると同じ投稿が2回届く）。"""
        rows = self.store.db.execute(
            "SELECT * FROM reminders WHERE guild_id = ? AND channel_id = ? AND active = 1 AND rule IS NOT NULL",
            (ctx.guild_id, ctx.channel_id),
        ).fetchall()
        same = []
        for r in rows:
            other = Rule.from_json(r["rule"])
            if (other.hour, other.minute) == (rule.hour, rule.minute):
                same.append({"id": r["id"], "repeat": other.describe(), "text": r["text"][:80]})
        return same

    def _check_duplicate(self, a: dict[str, Any], ctx: ToolContext, rule: Rule) -> None:
        same = self._same_time_repeats(ctx, rule)
        if same and not a.get("allow_duplicate"):
            raise ValueError(
                f"このチャンネルには同じ時刻（{rule.hour:02d}:{rule.minute:02d}）に繰り返す予定がすでにあります: "
                + json.dumps(same, ensure_ascii=False)
                + "。置き換えるなら update_reminder でその予定を直す。別の内容で両方残すなら allow_duplicate: true を付ける"
            )

    def _when_text(self, due: int) -> str:
        now = self.store.now()
        return when_check.describe(datetime.fromtimestamp(due, self.store.tz), now)

    async def _t_create_reminder(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        due = self._checked_time(a, "when")
        rid = self.store.add_reminder(
            guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=ctx.user_id, text=mentions.unquote(a["text"]),
            due_at=due, mention_user=bool(a.get("mention_user", True)), depth=int(ctx.in_task),
        )
        out: dict[str, Any] = {"ok": True, "id": rid, "when": self._when_text(due)}
        ctx.scheduled.append(f"リマインダー {self.store.fmt(due)}（#{rid}）")
        if FOLLOWUPS_ENABLED and a.get("follow_up", True):
            self.store.add_followup(
                guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=ctx.user_id, user_name=ctx.user_name,
                topic=a["text"], check_at=due + FOLLOWUP_AFTER_REMINDER_MIN * 60,
                context=f"{self.store.fmt(due)} にリマインドした内容", source=f"reminder:{rid}", created_by=ctx.user_id,
            )
        return out

    async def _t_create_recurring_post(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        hour, minute = (int(x) for x in str(a["time"]).split(":"))
        rule = Rule(
            freq=a["freq"], hour=hour, minute=minute,
            weekdays=a.get("weekdays") if a["freq"] == "weekly" else None,
            day_of_month=a.get("day_of_month") if a["freq"] == "monthly" else None,
        )
        rule.validate()
        self._check_duplicate(a, ctx, rule)
        first = rule.next_after(self.store.now())
        rid = self.store.add_reminder(
            guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=ctx.user_id, text=mentions.unquote(a["text"]),
            due_at=int(first.timestamp()), rule=rule, mention_user=bool(a.get("mention_user", False)),
        )
        ctx.scheduled.append(f"定期投稿 {rule.describe()}、初回 {self.store.fmt(int(first.timestamp()))}（#{rid}）")
        return {"ok": True, "id": rid, "repeat": rule.describe(), "first": self.store.fmt(int(first.timestamp()))}

    async def _t_schedule_task(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        instruction = str(a.get("instruction") or "").strip()
        if not instruction:
            raise ValueError("指示が空です")
        mention = bool(a.get("mention_user", True))
        if a.get("freq"):
            if not a.get("time"):
                raise ValueError("繰り返す場合は time を指定してください")
            hour, minute = (int(x) for x in str(a["time"]).split(":"))
            rule = Rule(
                freq=a["freq"], hour=hour, minute=minute,
                weekdays=a.get("weekdays") if a["freq"] == "weekly" else None,
                day_of_month=a.get("day_of_month") if a["freq"] == "monthly" else None,
            )
            rule.validate()
            self._check_duplicate(a, ctx, rule)
            due = int(rule.next_after(self.store.now()).timestamp())
        elif a.get("when"):
            rule = None
            due = self._checked_time(a, "when")
        else:
            raise ValueError("when（1回だけ）か freq と time（繰り返し）を指定してください")
        rid = self.store.add_reminder(
            guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=ctx.user_id, text=instruction,
            due_at=due, rule=rule, mention_user=mention, mode="task",
        )
        ctx.scheduled.append(
            f"タスク {self.store.fmt(due)} に実行" + (f"、{rule.describe()}" if rule else "") + f"（#{rid}）"
        )
        return {
            "ok": True, "id": rid, "first": self._when_text(due),
            "repeat": rule.describe() if rule else "なし（1回だけ）",
        }

    async def _t_list_reminders(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        days = max(0, min(int(a.get("finished_days") or 0), 60))
        return self.store.list_reminders(ctx.guild_id, days)

    async def _t_update_reminder(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        rid = int(a["id"])
        row = self.store.get_reminder(ctx.guild_id, rid)
        if row is None:
            raise ValueError("その id の有効な予定はありません。list_reminders で確かめる")
        fields: dict[str, Any] = {}
        if a.get("text") is not None:
            text = mentions.unquote(str(a["text"]).strip())
            if not text:
                raise ValueError("text が空です")
            fields["text"] = text
        if a.get("mention_user") is not None:
            fields["mention_user"] = int(bool(a["mention_user"]))
        if a.get("channel"):
            fields["channel_id"] = int((await self._resolve_channel(a["channel"], ctx))["id"])
        if a.get("freq") or a.get("time"):
            old = Rule.from_json(row["rule"]) if row["rule"] else None
            freq = a.get("freq") or (old.freq if old else None)
            clock = a.get("time") or (f"{old.hour:02d}:{old.minute:02d}" if old else None)
            if not freq or not clock:
                raise ValueError("繰り返しにするなら freq と time の両方を渡す")
            hour, minute = (int(x) for x in str(clock).split(":"))
            rule = Rule(
                freq=freq, hour=hour, minute=minute,
                weekdays=(a.get("weekdays") or (old.weekdays if old else None)) if freq == "weekly" else None,
                day_of_month=(a.get("day_of_month") or (old.day_of_month if old else None)) if freq == "monthly" else None,
            )
            rule.validate()
            same = [s for s in self._same_time_repeats(ctx, rule) if s["id"] != rid]
            if same and not a.get("allow_duplicate"):
                raise ValueError("同じチャンネルの同じ時刻に繰り返す予定がほかにあります: " + json.dumps(same, ensure_ascii=False))
            fields["rule"] = rule.to_json()
            fields["due_at"] = int(rule.next_after(self.store.now()).timestamp())
        elif a.get("when"):
            fields["rule"] = None
            fields["due_at"] = self._checked_time(a, "when")
        if not fields:
            raise ValueError("変える項目がありません")
        self.store.update_reminder(ctx.guild_id, rid, **fields)
        new = self.store.get_reminder(ctx.guild_id, rid)
        assert new is not None
        view = self.store._reminder_view(new)
        ctx.scheduled.append(f"予定 #{rid} を変更（{', '.join(sorted(fields))}）、次は {view['next']}")
        return {"ok": True, "changed": sorted(fields), "reminder": view}

    async def _t_cancel_reminder(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        ok = self.store.cancel_reminder(ctx.guild_id, int(a["id"]))
        if ok:
            self.store.cancel_followups_from(f"reminder:{int(a['id'])}")
        return {"ok": ok}

    # ---- 予定 ----
    async def _t_add_event(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        start = self._checked_time(a, "start")
        end = self.store.parse_local(a["end"]) if a.get("end") else None
        if end is not None and end < start:
            raise ValueError("終了日時が開始日時より前です")
        notify = a.get("notify_before_min")
        eid = self.store.add_event(
            guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=ctx.user_id, title=a["title"],
            start_at=start, end_at=end, location=a.get("location"), notes=a.get("notes"),
            notify_before_min=int(notify) if notify is not None else None,
        )
        if FOLLOWUPS_ENABLED and a.get("follow_up", True):
            self.store.add_followup(
                guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=ctx.user_id, user_name=ctx.user_name,
                topic=a["title"], check_at=end if end else start + FOLLOWUP_AFTER_EVENT_MIN * 60,
                context=f"{self.store.fmt(start)} からの予定" + (f"（場所: {a['location']}）" if a.get("location") else ""),
                source=f"event:{eid}", created_by=ctx.user_id,
            )
        ctx.scheduled.append(f"予定「{a['title']}」{self.store.fmt(start)}（#{eid}）")
        return {"ok": True, "id": eid, "start": self._when_text(start)}

    async def _t_list_events(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        start = self.store.parse_local(a["from"])
        end = self.store.parse_local(a["to"])
        if end <= start:
            end = start + int(timedelta(days=1).total_seconds())
        return self.store.list_events(ctx.guild_id, start, end)

    async def _t_delete_event(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        ok = self.store.delete_event(ctx.guild_id, int(a["id"]))
        if ok:
            self.store.cancel_followups_from(f"event:{int(a['id'])}")
        return {"ok": ok}

    # ---- 気にかけること ----
    async def _t_add_followup(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        when = self.store.parse_local(a["when"])
        if when <= self.store.now().timestamp():
            raise ValueError("過去の日時は指定できません")
        uid, name = self._resolve(a.get("about"), ctx)
        if not self.store.wants_followups(ctx.guild_id, uid):
            return {"ok": False, "reason": f"{name} は声かけを受けない設定にしています"}
        fid = self.store.add_followup(
            guild_id=ctx.guild_id, channel_id=ctx.channel_id, user_id=uid, user_name=name,
            topic=str(a["topic"]), check_at=when, context=a.get("context"), created_by=ctx.user_id,
        )
        return {"ok": True, "id": fid, "who": name, "when": self.store.fmt(when)}

    async def _t_list_followups(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return self.store.list_followups(ctx.guild_id)

    async def _t_cancel_followup(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return {"ok": self.store.cancel_followup(ctx.guild_id, int(a["id"]))}

    async def _t_set_followups_for_me(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        enabled = bool(a.get("enabled"))
        cancelled = self.store.set_no_followups(ctx.guild_id, ctx.user_id, ctx.user_name, not enabled)
        return {"ok": True, "enabled": enabled, "cancelled": cancelled}
