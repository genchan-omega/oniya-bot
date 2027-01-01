"""保存: 監視銘柄、銘柄のデータ、適時開示。"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any


class StockStore:
    """Store（store.py） に組み込む部分。"""

    # ---- 監視銘柄 ----
    def watch(self, guild_id: int, user_id: int, code: str, note: str | None) -> None:
        self.db.execute(
            "INSERT INTO watchlist (guild_id, user_id, code, note, created_at) VALUES (?,?,?,?,?)"
            " ON CONFLICT(guild_id, user_id, code) DO UPDATE SET note = excluded.note",
            (guild_id, user_id, code, note, int(time.time())),
        )
        self.db.commit()

    def unwatch(self, guild_id: int, user_id: int, code: str) -> bool:
        cur = self.db.execute(
            "DELETE FROM watchlist WHERE guild_id = ? AND user_id = ? AND code = ?", (guild_id, user_id, code)
        )
        self.db.commit()
        return cur.rowcount > 0

    def list_watchlist(self, guild_id: int, user_id: int | None = None) -> list[sqlite3.Row]:
        if user_id is None:
            return self.db.execute("SELECT * FROM watchlist WHERE guild_id = ? ORDER BY code", (guild_id,)).fetchall()
        return self.db.execute(
            "SELECT * FROM watchlist WHERE guild_id = ? AND user_id = ? ORDER BY code", (guild_id, user_id)
        ).fetchall()

    def interested_users(self, code: str) -> list[tuple[int, int, str]]:
        """その銘柄を監視している人、クロスしている（予定の）人、その銘柄の優待を使わずに持っている人。(guild_id, user_id, 理由) の一覧。"""
        rows = self.db.execute(
            "SELECT guild_id, user_id, '監視中' AS why FROM watchlist WHERE code = ?"
            " UNION SELECT guild_id, user_id, 'クロス中' FROM crosses WHERE code = ? AND status IN ('planned', 'open')"
            " UNION SELECT guild_id, user_id, '優待を保有中' FROM benefits WHERE code = ? AND status = 'active'",
            (code, code, code),
        ).fetchall()
        seen: dict[tuple[int, int], str] = {}
        for r in rows:
            seen.setdefault((r["guild_id"], r["user_id"]), r["why"])
        return [(g, u, why) for (g, u), why in seen.items()]

    # ---- invest-jp.net の銘柄ページ ----
    def get_stock_page(self, code: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT data, fetched_at FROM stock_pages WHERE code = ?", (code,)).fetchone()
        return {"data": json.loads(row["data"]), "fetched_at": row["fetched_at"]} if row else None

    def save_stock_page(self, code: str, data: dict[str, Any]) -> None:
        now = int(time.time())
        self.db.execute(
            "INSERT INTO stock_pages (code, data, fetched_at) VALUES (?,?,?)"
            " ON CONFLICT(code) DO UPDATE SET data = excluded.data, fetched_at = excluded.fetched_at",
            (code, json.dumps(data, ensure_ascii=False), now),
        )
        self.db.execute(
            "INSERT OR REPLACE INTO stocks (code, name, credit_type, market, industry, lot_size, settlement_date,"
            " benefit_rights_date, benefit_desc, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (code, data.get("name"), data.get("credit_type"), data.get("market"), data.get("industry"),
             data.get("lot_size"), data.get("settlement_date"), data.get("benefit_rights_date"),
             data.get("benefit_desc"), now),
        )
        for f in data.get("fees") or []:
            self.db.execute(
                "INSERT OR REPLACE INTO rights_history (code, last_cum_date, fee, max_fee, days, close_price, gap,"
                " dividend, restriction) VALUES (?,?,?,?,?,?,?,?,?)",
                (code, f.get("date"), f.get("fee"), f.get("max_fee"), f.get("days"), f.get("close_price"),
                 f.get("gap"), f.get("dividend"), f.get("restriction") or None),
            )
        self.db.commit()

    # ---- 適時開示 ----
    def add_disclosures(self, items: list[Any]) -> list[Any]:
        """まだ保存していない開示だけを保存し、それを返す。"""
        new = []
        for d in items:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO disclosures (id, code, company, title, url, published_at, exchange, tags)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (d.id, d.code, d.company, d.title, d.url, d.published_at, d.exchange, ",".join(d.tags)),
            )
            if cur.rowcount:
                new.append(d)
        self.db.commit()
        return new

    def list_disclosures(
        self, *, since: int, code: str | None = None, tag: str | None = None,
        keyword: str | None = None, limit: int = 30,
    ) -> list[sqlite3.Row]:
        sql = "SELECT * FROM disclosures WHERE published_at >= ?"
        args: list[Any] = [since]
        if code:
            sql += " AND code = ?"
            args.append(code)
        if tag:
            sql += " AND (',' || tags || ',') LIKE ?"
            args.append(f"%,{tag},%")
        if keyword:
            sql += " AND (title LIKE ? OR company LIKE ?)"
            args += [f"%{keyword}%", f"%{keyword}%"]
        sql += " ORDER BY published_at DESC LIMIT ?"
        args.append(limit)
        return self.db.execute(sql, args).fetchall()

    def get_disclosure(self, disclosure_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM disclosures WHERE id = ?", (disclosure_id,)).fetchone()

    def latest_disclosure_time(self) -> int | None:
        row = self.db.execute("SELECT MAX(published_at) AS t FROM disclosures").fetchone()
        return row["t"] if row else None

    # ---- 会社名から銘柄コード ----
    def find_code(self, company: str) -> str | None:
        """取り込んだ銘柄データ・適時開示から、会社名で銘柄コードを探す。1つに決まらなければ None（推測しない）。"""
        key = re.sub(r"(ホールディングス|ＨＤ|HD|グループ|株式会社|\(株\)|（株）|\s)", "", company or "")
        if len(key) < 2:
            return None
        rows = self.db.execute(
            "SELECT DISTINCT code FROM (SELECT code, name AS n FROM stocks UNION SELECT code, company AS n FROM disclosures)"
            " WHERE n LIKE ? LIMIT 3", (f"%{key}%",),
        ).fetchall()
        codes = {r["code"] for r in rows}
        return codes.pop() if len(codes) == 1 else None
