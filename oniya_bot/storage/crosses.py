"""保存: 優待クロス。"""

from __future__ import annotations

import sqlite3
import time
from typing import Any


class CrossStore:
    """Store（store.py） に組み込む部分。"""

    # ---- 優待クロス ----
    def add_cross(
        self, *, guild_id: int, user_id: int, user_name: str, code: str, record_date: str, last_cum_date: str,
        ex_date: str, company: str | None = None, shares: int | None = None, broker: str | None = None,
        short_type: str | None = None, status: str = "open", note: str | None = None,
        source_channel_id: int | None = None,
    ) -> int:
        now = int(time.time())
        cur = self.db.execute(
            "INSERT INTO crosses (guild_id, user_id, user_name, code, company, shares, broker, short_type, record_date,"
            " last_cum_date, ex_date, status, note, source_channel_id, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (guild_id, user_id, user_name, code, company, shares, broker, short_type, record_date, last_cum_date,
             ex_date, status, note, source_channel_id, now, now),
        )
        self.db.commit()
        return int(cur.lastrowid)

    def get_cross(self, guild_id: int, cross_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM crosses WHERE id = ? AND guild_id = ?", (cross_id, guild_id)).fetchone()

    CROSS_FIELDS = ("code", "company", "shares", "broker", "short_type", "record_date", "last_cum_date", "ex_date",
                    "status", "note", "reminder_ids", "closed_on", "asked_on")

    def update_cross(self, guild_id: int, cross_id: int, **fields: Any) -> bool:
        fields = {k: v for k, v in fields.items() if k in self.CROSS_FIELDS}
        if not fields:
            return False
        sets = ", ".join(f"{k} = ?" for k in fields)
        cur = self.db.execute(
            f"UPDATE crosses SET {sets}, updated_at = ? WHERE id = ? AND guild_id = ?",
            (*fields.values(), int(time.time()), cross_id, guild_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def list_crosses(
        self, guild_id: int, *, user_id: int | None = None, statuses: tuple[str, ...] | None = ("planned", "open"),
        code: str | None = None, record_from: str | None = None, record_to: str | None = None, limit: int = 100,
    ) -> list[sqlite3.Row]:
        sql = "SELECT * FROM crosses WHERE guild_id = ?"
        args: list[Any] = [guild_id]
        if user_id is not None:
            sql += " AND user_id = ?"
            args.append(user_id)
        if statuses:
            sql += f" AND status IN ({','.join('?' * len(statuses))})"
            args.extend(statuses)
        if code:
            sql += " AND code = ?"
            args.append(code)
        if record_from:
            sql += " AND record_date >= ?"
            args.append(record_from)
        if record_to:
            sql += " AND record_date <= ?"
            args.append(record_to)
        sql += " ORDER BY record_date, code, id LIMIT ?"
        args.append(limit)
        return self.db.execute(sql, args).fetchall()
