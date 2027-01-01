"""保存: 気にかけること（声かけ）。"""

from __future__ import annotations

import sqlite3
import time
from typing import Any


class FollowupStore:
    """Store（store.py） に組み込む部分。"""

    def set_no_followups(self, guild_id: int, user_id: int, name: str, value: bool) -> int:
        """声かけを受けない設定にする。受けない設定にした場合は、その人の残っている声かけを取り消し、件数を返す。"""
        self.touch_person(guild_id, user_id, name)
        self.db.execute(
            "UPDATE people SET no_followups = ? WHERE guild_id = ? AND user_id = ?", (int(value), guild_id, user_id)
        )
        cancelled = 0
        if value:
            cancelled = self.db.execute(
                "UPDATE followups SET status = 'cancelled' WHERE guild_id = ? AND user_id = ? AND status = 'pending'",
                (guild_id, user_id),
            ).rowcount
        self.db.commit()
        return cancelled

    def wants_followups(self, guild_id: int, user_id: int) -> bool:
        row = self.db.execute(
            "SELECT no_followups FROM people WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        ).fetchone()
        return not (row and row["no_followups"])

    # ---- 気にかけること ----
    def add_followup(
        self, *, guild_id: int, channel_id: int, user_id: int, user_name: str, topic: str, check_at: int,
        context: str | None = None, source: str = "chat", created_by: int | None = None,
    ) -> int:
        cur = self.db.execute(
            "INSERT INTO followups (guild_id, channel_id, user_id, user_name, topic, context, check_at, source,"
            " created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, channel_id, user_id, user_name, topic, context, check_at, source, created_by, int(time.time())),
        )
        self.db.commit()
        return int(cur.lastrowid or 0)

    def list_followups(self, guild_id: int) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM followups WHERE guild_id = ? AND status = 'pending' ORDER BY check_at", (guild_id,)
        ).fetchall()
        return [
            {"id": r["id"], "who": r["user_name"], "topic": r["topic"], "when": self.fmt(r["check_at"])}
            for r in rows
        ]

    def cancel_followup(self, guild_id: int, followup_id: int) -> bool:
        cur = self.db.execute(
            "UPDATE followups SET status = 'cancelled' WHERE id = ? AND guild_id = ? AND status = 'pending'",
            (followup_id, guild_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def cancel_followups_from(self, source: str) -> None:
        """リマインダーや予定を取り消したときに、そこから作った声かけも取り消す。"""
        self.db.execute("UPDATE followups SET status = 'cancelled' WHERE source = ? AND status = 'pending'", (source,))
        self.db.commit()

    def due_followups(self, now_ts: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM followups WHERE status = 'pending' AND check_at <= ? ORDER BY check_at", (now_ts,)
        ).fetchall()

    def sent_followups_since(self, guild_id: int, since: int, user_id: int | None = None) -> int:
        sql = "SELECT COUNT(*) FROM followups WHERE guild_id = ? AND status = 'sent' AND sent_at >= ?"
        params: list[Any] = [guild_id, since]
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        return int(self.db.execute(sql, params).fetchone()[0])

    def postpone_followup(self, followup_id: int, check_at: int) -> None:
        self.db.execute("UPDATE followups SET check_at = ? WHERE id = ?", (check_at, followup_id))
        self.db.commit()

    def finish_followup(self, followup_id: int, status: str) -> None:
        self.db.execute(
            "UPDATE followups SET status = ?, sent_at = ? WHERE id = ?", (status, int(time.time()), followup_id)
        )
        self.db.commit()
