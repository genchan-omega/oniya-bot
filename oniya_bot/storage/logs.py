"""保存: API の使用量と、bot のログ（ダッシュボード用）。"""

from __future__ import annotations

import sqlite3
import time
from typing import Any


class LogStore:
    """Store（store.py） に組み込む部分。"""

    # ---- API の使用量 ----
    def add_usage(self, provider: str, kind: str, model: str | None, input_tokens: int, cache_hit: int, output_tokens: int) -> None:
        self.db.execute(
            "INSERT INTO usage (at, provider, kind, model, input_tokens, cache_hit_tokens, output_tokens) VALUES (?,?,?,?,?,?,?)",
            (int(time.time()), provider, kind, model, input_tokens, cache_hit, output_tokens),
        )
        self.db.commit()

    def usage_by_day(self, days: int) -> list[sqlite3.Row]:
        """日ごと・種類ごとの合計（日付は設定のタイムゾーン）。"""
        since = int(time.time()) - days * 86400
        offset = int(self.now().utcoffset().total_seconds())  # type: ignore[union-attr]
        return self.db.execute(
            "SELECT date(at + ?, 'unixepoch') AS day, provider, kind, COUNT(*) AS calls, SUM(input_tokens) AS input,"
            " SUM(cache_hit_tokens) AS cache_hit, SUM(output_tokens) AS output FROM usage WHERE at >= ?"
            " GROUP BY day, provider, kind ORDER BY day",
            (offset, since),
        ).fetchall()

    def prune_usage(self, older_than: int) -> None:
        self.db.execute("DELETE FROM usage WHERE at < ?", (older_than,))
        self.db.commit()

    # ---- bot のログ ----
    def add_logs(self, records: list[tuple[float, str, str, str]]) -> None:
        if records:
            self.db.executemany("INSERT INTO app_logs (at, level, logger, message) VALUES (?,?,?,?)", records)
            self.db.commit()

    def list_logs(self, *, levels: tuple[str, ...] | None = None, query: str | None = None,
                  before_id: int | None = None, limit: int = 200) -> list[sqlite3.Row]:
        sql = "SELECT * FROM app_logs WHERE 1 = 1"
        args: list[Any] = []
        if levels:
            sql += f" AND level IN ({','.join('?' * len(levels))})"
            args.extend(levels)
        if query:
            sql += " AND (message LIKE ? OR logger LIKE ?)"
            args += [f"%{query}%"] * 2
        if before_id:
            sql += " AND id < ?"
            args.append(before_id)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return self.db.execute(sql, args).fetchall()

    def prune_logs(self, older_than: float) -> None:
        self.db.execute("DELETE FROM app_logs WHERE at < ?", (older_than,))
        self.db.commit()
