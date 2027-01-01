"""保存: 人の表示名と、人物ノート。"""

from __future__ import annotations

import sqlite3
import time


class PeopleStore:
    """Store（store.py） に組み込む部分。"""

    # ---- 人物ノート ----
    def sync_record_names(self) -> None:
        """記録（クロス・優待・気にかけること）の表示名を、人の表示名（people）に揃える（起動のたびに行う）。
        記録は ID で持っているので、表示名は写し。名前が変わった人や、別の名前で読んで記録した人の写しを直す。"""
        for table in ("crosses", "benefits", "followups"):
            self.db.execute(
                f"UPDATE {table} SET user_name = (SELECT p.name FROM people p WHERE p.guild_id = {table}.guild_id"
                f" AND p.user_id = {table}.user_id) WHERE EXISTS (SELECT 1 FROM people p WHERE p.guild_id = {table}.guild_id"
                f" AND p.user_id = {table}.user_id AND p.name != {table}.user_name)"
            )
        self.db.commit()

    def touch_person(self, guild_id: int, user_id: int, name: str) -> None:
        """表示名を記録する（ノートがまだなければ空のノートを作る）。

        記録（クロス・優待・気にかけること）は ID で持ち、表示名は見せるための写しなので、名前が変わったら写しも直す。"""
        row = self.db.execute("SELECT name FROM people WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)).fetchone()
        if row and row["name"] == name:
            return
        for table in ("crosses", "benefits", "followups"):
            self.db.execute(f"UPDATE {table} SET user_name = ? WHERE guild_id = ? AND user_id = ? AND user_name != ?",
                            (name, guild_id, user_id, name))
        self.db.execute(
            "INSERT INTO people (guild_id, user_id, name, updated_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(guild_id, user_id) DO UPDATE SET name = excluded.name",
            (guild_id, user_id, name, int(time.time())),
        )
        self.db.commit()

    def get_people(self, guild_id: int, user_ids: list[int]) -> list[sqlite3.Row]:
        if not user_ids:
            return []
        marks = ",".join("?" * len(user_ids))
        return self.db.execute(
            f"SELECT * FROM people WHERE guild_id = ? AND user_id IN ({marks}) ORDER BY user_id",
            (guild_id, *user_ids),
        ).fetchall()

    def list_people(self, guild_id: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM people WHERE guild_id = ? AND note IS NOT NULL ORDER BY name", (guild_id,)
        ).fetchall()

    def find_person(self, guild_id: int, name: str) -> sqlite3.Row | None:
        """表示名から人を探す。完全一致を優先し、なければ部分一致が1人だけのときに返す。"""
        name = name.strip().lstrip("@")
        rows = self.db.execute("SELECT * FROM people WHERE guild_id = ?", (guild_id,)).fetchall()
        exact = [r for r in rows if r["name"].lower() == name.lower()]
        if exact:
            return exact[0]
        partial = [r for r in rows if name and (name.lower() in r["name"].lower() or r["name"].lower() in name.lower())]
        return partial[0] if len(partial) == 1 else None

    def set_note(self, guild_id: int, user_id: int, name: str, note: str | None) -> None:
        self.db.execute(
            "INSERT INTO people (guild_id, user_id, name, note, updated_at) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(guild_id, user_id) DO UPDATE SET name = excluded.name, note = excluded.note,"
            " updated_at = excluded.updated_at",
            (guild_id, user_id, name, note, int(time.time())),
        )
        self.db.commit()
