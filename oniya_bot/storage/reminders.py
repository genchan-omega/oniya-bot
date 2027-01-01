"""保存: リマインダー・定期投稿・タスクと、予定。"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime
from typing import Any

from oniya_bot.storage.models import Rule


class ReminderStore:
    """Store（store.py） に組み込む部分。"""

    # ---- リマインダー・定期投稿 ----
    def add_reminder(
        self, *, guild_id: int, channel_id: int, user_id: int, text: str, due_at: int,
        rule: Rule | None = None, mention_user: bool = True, mode: str = "post", depth: int = 0,
    ) -> int:
        cur = self.db.execute(
            "INSERT INTO reminders (guild_id, channel_id, user_id, mention_user, text, due_at, rule, created_at,"
            " mode, depth) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, channel_id, user_id, int(mention_user), text, due_at, rule.to_json() if rule else None,
             int(time.time()), mode, depth),
        )
        self.db.commit()
        return int(cur.lastrowid or 0)

    def list_reminders(self, guild_id: int, finished_days: int = 0) -> list[dict[str, Any]]:
        """有効なリマインダー・定期投稿・タスク。finished_days > 0 なら、その日数以内に実行済み・取り消し・登録したものも含める。"""
        if finished_days > 0:
            since = int(time.time()) - finished_days * 86400
            rows = self.db.execute(
                "SELECT * FROM reminders WHERE guild_id = ? AND (active = 1 OR last_run_at >= ? OR cancelled_at >= ?"
                " OR created_at >= ?) ORDER BY COALESCE(last_run_at, due_at)",
                (guild_id, since, since, since),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM reminders WHERE guild_id = ? AND active = 1 ORDER BY due_at", (guild_id,)
            ).fetchall()
        return [self._reminder_view(r) for r in rows]

    def upcoming_reminders(self, guild_id: int) -> list[sqlite3.Row]:
        """登録されていて、これから送るリマインダー・定期投稿・タスク（次の時刻が早い順）。"""
        return self.db.execute(
            "SELECT * FROM reminders WHERE guild_id = ? AND active = 1 ORDER BY due_at, id", (guild_id,)
        ).fetchall()

    def record_run(self, reminder_id: int, result: str, at: int | None = None) -> None:
        """リマインダー・タスクを実行した記録を残す（「あれ動いた？」に答えるため）。"""
        self.db.execute(
            "UPDATE reminders SET last_run_at = ?, last_result = ? WHERE id = ?",
            (at or int(time.time()), result[:200], reminder_id),
        )
        self.db.commit()

    def _reminder_view(self, r: sqlite3.Row) -> dict[str, Any]:
        rule = Rule.from_json(r["rule"]) if r["rule"] else None
        keys = r.keys()
        cancelled = "cancelled_at" in keys and r["cancelled_at"]
        state = "有効" if r["active"] else ("取り消し済み" if cancelled else "実行済み")
        view = {
            "id": r["id"],
            "kind": "タスク（その時刻に考えて動く）" if r["mode"] == "task" else "投稿",
            "state": state,
            "text": r["text"],
            "registered": self.fmt(r["created_at"]),
            "next": self.fmt(r["due_at"]) if r["active"] else None,
            "repeat": rule.describe() if rule else "なし（1回だけ）",
            "channel_id": r["channel_id"],
            "mention_user_id": r["user_id"] if r["mention_user"] else None,
        }
        if "last_run_at" in keys and r["last_run_at"]:
            view["last_run"] = self.fmt(r["last_run_at"])
            view["last_result"] = r["last_result"]
        if cancelled:
            view["cancelled"] = self.fmt(r["cancelled_at"])
        return view

    def get_reminder(self, guild_id: int, reminder_id: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM reminders WHERE id = ? AND guild_id = ? AND active = 1", (reminder_id, guild_id)
        ).fetchone()

    def update_reminder(self, guild_id: int, reminder_id: int, **fields: Any) -> bool:
        """有効なリマインダー・定期投稿・タスクの列を書き換える（text, due_at, rule, mention_user, channel_id）。"""
        allowed = {"text", "due_at", "rule", "mention_user", "channel_id"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if not fields:
            return False
        sets = ", ".join(f"{k} = ?" for k in fields)
        cur = self.db.execute(
            f"UPDATE reminders SET {sets} WHERE id = ? AND guild_id = ? AND active = 1",
            (*fields.values(), reminder_id, guild_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def cancel_reminder(self, guild_id: int, reminder_id: int) -> bool:
        cur = self.db.execute(
            "UPDATE reminders SET active = 0, cancelled_at = ? WHERE id = ? AND guild_id = ? AND active = 1",
            (int(time.time()), reminder_id, guild_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def due_reminders(self, now_ts: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM reminders WHERE active = 1 AND due_at <= ? ORDER BY due_at", (now_ts,)
        ).fetchall()

    def finish_reminder(self, row: sqlite3.Row) -> None:
        """送信後の処理。繰り返しなら次の時刻へ進め、1回だけなら無効にする。"""
        if row["rule"]:
            rule = Rule.from_json(row["rule"])
            nxt = rule.next_after(max(self.now(), datetime.fromtimestamp(row["due_at"], self.tz)))
            self.db.execute("UPDATE reminders SET due_at = ? WHERE id = ?", (int(nxt.timestamp()), row["id"]))
        else:
            self.db.execute("UPDATE reminders SET active = 0 WHERE id = ?", (row["id"],))
        self.db.commit()

    # ---- 予定 ----
    def add_event(
        self, *, guild_id: int, channel_id: int, user_id: int, title: str, start_at: int,
        end_at: int | None, location: str | None, notes: str | None, notify_before_min: int | None,
    ) -> int:
        cur = self.db.execute(
            "INSERT INTO events (guild_id, channel_id, user_id, title, start_at, end_at, location, notes,"
            " notify_before_min, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, channel_id, user_id, title, start_at, end_at, location, notes, notify_before_min, int(time.time())),
        )
        self.db.commit()
        return int(cur.lastrowid or 0)

    def list_events(self, guild_id: int, start: int, end: int) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM events WHERE guild_id = ? AND start_at >= ? AND start_at < ? ORDER BY start_at",
            (guild_id, start, end),
        ).fetchall()
        return [
            {
                "id": r["id"], "title": r["title"], "start": self.fmt(r["start_at"]), "end": self.fmt(r["end_at"]),
                "location": r["location"], "notes": r["notes"],
                "notify_before_min": r["notify_before_min"],
            }
            for r in rows
        ]

    def delete_event(self, guild_id: int, event_id: int) -> bool:
        cur = self.db.execute("DELETE FROM events WHERE id = ? AND guild_id = ?", (event_id, guild_id))
        self.db.commit()
        return cur.rowcount > 0

    def events_to_notify(self, now_ts: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM events WHERE notified = 0 AND notify_before_min IS NOT NULL"
            " AND start_at - notify_before_min * 60 <= ? AND start_at > ? - 3600",
            (now_ts, now_ts),
        ).fetchall()

    def mark_event_notified(self, event_id: int) -> None:
        self.db.execute("UPDATE events SET notified = 1 WHERE id = ?", (event_id,))
        self.db.commit()
