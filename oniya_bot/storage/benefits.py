"""保存: 取得した優待。"""

from __future__ import annotations

import sqlite3
import time
from typing import Any


class BenefitStore:
    """Store（store.py） に組み込む部分。"""

    # ---- 取得した優待 ----
    def add_benefit(
        self, *, guild_id: int, user_id: int, user_name: str, company: str, content: str,
        code: str | None = None, quantity: str | None = None, expires_on: str | None = None,
        note: str | None = None, source_channel_id: int | None = None, source_message_id: int | None = None,
    ) -> int:
        now = int(time.time())
        cur = self.db.execute(
            "INSERT INTO benefits (guild_id, user_id, user_name, code, company, content, quantity, expires_on, note,"
            " source_channel_id, source_message_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (guild_id, user_id, user_name, code, company, content, quantity, expires_on, note,
             source_channel_id, source_message_id, now, now),
        )
        self.db.commit()
        return int(cur.lastrowid)

    def get_benefit(self, guild_id: int, benefit_id: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM benefits WHERE id = ? AND guild_id = ?", (benefit_id, guild_id)
        ).fetchone()

    BENEFIT_FIELDS = ("code", "company", "content", "quantity", "expires_on", "status", "note", "reminder_ids")

    def update_benefit(self, guild_id: int, benefit_id: int, **fields: Any) -> bool:
        fields = {k: v for k, v in fields.items() if k in self.BENEFIT_FIELDS}
        if not fields:
            return False
        sets = ", ".join(f"{k} = ?" for k in fields)
        cur = self.db.execute(
            f"UPDATE benefits SET {sets}, updated_at = ? WHERE id = ? AND guild_id = ?",
            (*fields.values(), int(time.time()), benefit_id, guild_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def list_benefits(
        self, guild_id: int, *, user_id: int | None = None, status: str | None = "active",
        expires_before: str | None = None, limit: int = 50,
    ) -> list[sqlite3.Row]:
        sql = "SELECT * FROM benefits WHERE guild_id = ?"
        args: list[Any] = [guild_id]
        if user_id is not None:
            sql += " AND user_id = ?"
            args.append(user_id)
        if status:
            sql += " AND status = ?"
            args.append(status)
        if expires_before:
            sql += " AND expires_on IS NOT NULL AND expires_on <= ?"
            args.append(expires_before)
        sql += " ORDER BY expires_on IS NULL, expires_on, id LIMIT ?"
        args.append(limit)
        return self.db.execute(sql, args).fetchall()

    def benefits_from_message(self, message_id: int) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM benefits WHERE source_message_id = ?", (message_id,)).fetchall()
