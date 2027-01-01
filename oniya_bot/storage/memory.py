"""保存: 覚えていることと、会話の要約。"""

from __future__ import annotations

import sqlite3
import time


class MemoryStore:
    """Store（store.py） に組み込む部分。"""

    # ---- 記憶 ----
    def add_memory(
        self, guild_id: int, kind: str, content: str, user_id: int | None, *, created_at: int | None = None
    ) -> int:
        cur = self.db.execute(
            "INSERT INTO memories (guild_id, kind, content, user_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (guild_id, kind, content, user_id, created_at if created_at is not None else int(time.time())),
        )
        self.db.commit()
        return int(cur.lastrowid or 0)

    def list_memories(self, guild_id: int, kind: str, limit: int) -> list[sqlite3.Row]:
        rows = self.db.execute(
            "SELECT * FROM memories WHERE guild_id = ? AND kind = ? ORDER BY created_at DESC, id DESC LIMIT ?",
            (guild_id, kind, limit),
        ).fetchall()
        return list(reversed(rows))  # 古い順に並べる

    def get_memory(self, guild_id: int, memory_id: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM memories WHERE id = ? AND guild_id = ?", (memory_id, guild_id)
        ).fetchone()

    def delete_memory(self, guild_id: int, memory_id: int) -> bool:
        cur = self.db.execute("DELETE FROM memories WHERE id = ? AND guild_id = ?", (memory_id, guild_id))
        self.db.commit()
        return cur.rowcount > 0
