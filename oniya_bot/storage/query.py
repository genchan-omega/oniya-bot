"""読み取り専用の SQL。自分のサーバーの記録だけを見せる。"""

from __future__ import annotations

import sqlite3
import time
from typing import Any


class QueryStore:
    """Store（store.py） に組み込む部分。"""

    # ---- 読み取り専用の SQL（DeepSeek の query_db から使う） ----
    # どのサーバーでも同じ内容の表は、そのまま読ませる
    QUERY_GLOBAL_TABLES = ("stocks", "rights_history", "disclosures")
    # サーバーごとの表は、そのサーバーの行だけを見せるビューを同じ名前で作って読ませる
    QUERY_GUILD_TABLES = {
        "benefits": "SELECT id, user_name, code, company, content, quantity, expires_on, status, note, created_at"
                    " FROM main.benefits WHERE guild_id = {gid}",
        "crosses": "SELECT id, user_name, code, company, shares, broker, short_type, record_date, last_cum_date, ex_date,"
                   " status, closed_on, note, created_at FROM main.crosses WHERE guild_id = {gid}",
        "watchlist": "SELECT p.name AS user_name, w.code, w.note, w.created_at FROM main.watchlist w"
                     " LEFT JOIN main.people p ON p.guild_id = w.guild_id AND p.user_id = w.user_id WHERE w.guild_id = {gid}",
        "reminders": "SELECT id, text, due_at, rule, mode, active FROM main.reminders WHERE guild_id = {gid}",
        "events": "SELECT * FROM main.events WHERE guild_id = {gid}",
    }

    def query_readonly(self, guild_id: int, sql: str, *, max_rows: int = 50, max_cell: int = 300) -> dict[str, Any]:
        """SELECT 文を読み取り専用の接続で実行する。読める表は QUERY_GLOBAL_TABLES と QUERY_GUILD_TABLES だけ。"""
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        try:
            for name, body in self.QUERY_GUILD_TABLES.items():
                conn.execute(f"CREATE TEMP VIEW {name} AS {body.format(gid=int(guild_id))}")
            views = set(self.QUERY_GUILD_TABLES)
            allowed_tables = set(self.QUERY_GLOBAL_TABLES)
            # ビューの中で読む表（ビュー経由のときは source にビュー名が入る）
            view_sources = {"benefits", "crosses", "watchlist", "people", "reminders", "events"}

            def authorize(action: int, arg1: Any, arg2: Any, dbname: Any, source: Any) -> int:
                if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE):
                    return sqlite3.SQLITE_OK
                if action == sqlite3.SQLITE_READ:
                    if dbname == "temp" or arg1 in allowed_tables:
                        return sqlite3.SQLITE_OK
                    if source in views and arg1 in view_sources:
                        return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY

            conn.set_authorizer(authorize)
            deadline = time.monotonic() + 3.0
            conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
            cur = conn.execute(sql)
            cols = [c[0] for c in cur.description or []]
            rows = cur.fetchmany(max_rows + 1)
        except sqlite3.DatabaseError as e:
            raise ValueError(f"SQL を実行できません: {e}") from e
        finally:
            conn.close()
        clip = lambda v: v[:max_cell] + "…" if isinstance(v, str) and len(v) > max_cell else v
        return {
            "columns": cols,
            "rows": [[clip(v) for v in r] for r in rows[:max_rows]],
            "truncated": len(rows) > max_rows,
        }
