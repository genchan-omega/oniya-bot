"""保存: チャンネルの発言と、画像の書き起こし。"""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from oniya_bot.storage.models import LoggedMessage


class MessageStore:
    """Store（store.py） に組み込む部分。"""

    # ---- 発言の記録 ----
    def log_message(self, m: LoggedMessage) -> None:
        if m.id <= self.forgotten_upto(m.channel_id):  # /reset で忘れた発言
            return
        self.db.execute(
            "INSERT OR REPLACE INTO messages (id, guild_id, channel_id, author_id, author_name, is_bot, is_self,"
            " content, reply_author, reply_content, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (m.id, m.guild_id, m.channel_id, m.author_id, m.author_name, int(m.is_bot), int(m.is_self),
             m.content, m.reply_author, m.reply_content, m.created_at),
        )
        self.db.commit()

    def log_messages(self, items: list[LoggedMessage]) -> int:
        """まとめて記録する。既にある発言は上書きしない。追加した件数を返す。"""
        upto = {c: self.forgotten_upto(c) for c in {m.channel_id for m in items}}
        items = [m for m in items if m.id > upto[m.channel_id]]  # /reset で忘れた発言は、読み直しても記録しない
        before = self.db.total_changes
        self.db.executemany(
            "INSERT OR IGNORE INTO messages (id, guild_id, channel_id, author_id, author_name, is_bot, is_self,"
            " content, reply_author, reply_content, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(m.id, m.guild_id, m.channel_id, m.author_id, m.author_name, int(m.is_bot), int(m.is_self),
              m.content, m.reply_author, m.reply_content, m.created_at) for m in items],
        )
        self.db.commit()
        return self.db.total_changes - before

    def message_contents(self, ids: list[int]) -> dict[int, str]:
        """記録している発言の本文（画像の書き起こしを書き足したもの）を ID で引く。"""
        out: dict[int, str] = {}
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            rows = self.db.execute(
                f"SELECT id, content FROM messages WHERE id IN ({','.join('?' * len(part))})", part
            ).fetchall()
            out.update({r["id"]: r["content"] for r in rows})
        return out

    def channel_stats(self, guild_id: int) -> dict[int, tuple[int, int]]:
        """チャンネルごとの、記録している発言の数と最後の発言の時刻。"""
        rows = self.db.execute(
            "SELECT channel_id, COUNT(*) AS n, MAX(created_at) AS last FROM messages WHERE guild_id = ? GROUP BY channel_id",
            (guild_id,),
        ).fetchall()
        return {r["channel_id"]: (r["n"], r["last"]) for r in rows}

    def edit_message(self, message_id: int, content: str) -> None:
        self.db.execute("UPDATE messages SET content = ? WHERE id = ?", (content, message_id))
        self.db.commit()

    def delete_message(self, message_id: int) -> None:
        self.db.execute("DELETE FROM messages WHERE id = ?", (message_id,))
        self.db.commit()

    @staticmethod
    def _row_to_message(r: sqlite3.Row) -> LoggedMessage:
        return LoggedMessage(
            id=r["id"], guild_id=r["guild_id"], channel_id=r["channel_id"], author_id=r["author_id"],
            author_name=r["author_name"], is_bot=bool(r["is_bot"]), is_self=bool(r["is_self"]),
            content=r["content"], reply_author=r["reply_author"], reply_content=r["reply_content"],
            created_at=r["created_at"],
        )

    def recent_messages(self, channel_id: int, limit: int, since: int | None = None) -> list[LoggedMessage]:
        """チャンネルの直近の発言を古い順に返す。since を指定するとその時刻以降だけにする。"""
        rows = self.db.execute(
            "SELECT * FROM messages WHERE channel_id = ? AND created_at >= ? ORDER BY created_at DESC, id DESC LIMIT ?",
            (channel_id, since or 0, limit),
        ).fetchall()
        return [self._row_to_message(r) for r in reversed(rows)]

    def search_messages(
        self, guild_id: int, keywords: list[str], *, since: int | None = None, limit: int = 20
    ) -> list[LoggedMessage]:
        """サーバー内の発言を、全てのキーワードを含むものに絞って新しい順に返す。"""
        words = [w for w in keywords if w][:5]
        if not words:
            return []
        cond = " AND ".join("content LIKE ? ESCAPE '\\'" for _ in words)
        params: list[Any] = [guild_id, since or 0]
        params += ["%" + w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for w in words]
        rows = self.db.execute(
            f"SELECT * FROM messages WHERE guild_id = ? AND created_at >= ? AND {cond}"
            " ORDER BY created_at DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        return [self._row_to_message(r) for r in rows]

    def prune_messages(self, older_than: int) -> int:
        cur = self.db.execute("DELETE FROM messages WHERE created_at < ?", (older_than,))
        self.db.commit()
        return cur.rowcount

    # ---- チャンネルの会話を忘れる（/reset） ----
    def forget_channel(self, guild_id: int, channel_id: int, upto_id: int) -> None:
        """チャンネルの発言の記録を消す。覚えていること・要約・人物ノートなどの長期の記憶には触らない。

        発言は Discord から読み直せてしまうので、どこまで忘れたかを残し、それより前の発言はもう記録しない（forgotten_upto）。"""
        last = self.db.execute("SELECT MAX(id) FROM messages WHERE channel_id = ?", (channel_id,)).fetchone()[0]
        with self.db:  # 途中で失敗したら、全部を元に戻す
            self.db.execute("DELETE FROM messages WHERE channel_id = ?", (channel_id,))
            self.db.execute(
                "INSERT INTO channel_settings (channel_id, guild_id, forgotten_upto) VALUES (?, ?, ?)"
                " ON CONFLICT(channel_id) DO UPDATE SET forgotten_upto = excluded.forgotten_upto",
                (channel_id, guild_id, max(upto_id, last or 0)),
            )

    def forgotten_upto(self, channel_id: int) -> int:
        """/reset で忘れた最後の発言の ID（Discord の ID は時刻の順に大きくなる）。忘れていなければ 0。"""
        row = self.db.execute("SELECT forgotten_upto FROM channel_settings WHERE channel_id = ?", (channel_id,)).fetchone()
        return (row["forgotten_upto"] if row else None) or 0

    # ---- 発言への追記（画像の読み取り結果など） ----
    def append_message_content(self, message_id: int, extra: str) -> None:
        self.db.execute("UPDATE messages SET content = content || ? WHERE id = ?", ("\n" + extra, message_id))
        self.db.commit()

    # ---- 画像の書き起こし ----
    def image_texts(self, ids: list[int]) -> dict[int, str]:
        out: dict[int, str] = {}
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            rows = self.db.execute(
                f"SELECT message_id, text FROM image_texts WHERE message_id IN ({','.join('?' * len(part))})", part
            ).fetchall()
            out.update({r["message_id"]: r["text"] for r in rows})
        return out

    def save_image_text(self, message_id: int, channel_id: int, text: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO image_texts (message_id, channel_id, text, created_at) VALUES (?,?,?,?)",
            (message_id, channel_id, text, int(time.time())),
        )
        self.db.commit()

    def messages_by(self, channel_id: int, user_id: int, since: int, limit: int = 20) -> list[LoggedMessage]:
        """チャンネルでのある人の発言を、since 以降に限って古い順に返す。"""
        rows = self.db.execute(
            "SELECT * FROM messages WHERE channel_id = ? AND author_id = ? AND created_at >= ?"
            " ORDER BY created_at DESC LIMIT ?",
            (channel_id, user_id, since, limit),
        ).fetchall()
        return [self._row_to_message(r) for r in reversed(rows)]
