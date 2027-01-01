"""保存: サーバー・チャンネルごとの設定（返信スタイル、チャンネルの役割、声かけの頻度、/mute）。"""

from __future__ import annotations


class SettingStore:
    """Store（store.py） に組み込む部分。"""

    # ---- 返信スタイル ----
    def get_style(self, guild_id: int) -> str | None:
        row = self.db.execute("SELECT reply_style FROM guild_settings WHERE guild_id = ?", (guild_id,)).fetchone()
        return row["reply_style"] if row else None

    def set_style(self, guild_id: int, style: str | None) -> None:
        self.db.execute(
            "INSERT INTO guild_settings (guild_id, reply_style) VALUES (?, ?)"
            " ON CONFLICT(guild_id) DO UPDATE SET reply_style = excluded.reply_style",
            (guild_id, style),
        )
        self.db.commit()

    # ---- チャンネルの役割（積極的に話す・優待の報告・知らせの送り先） ----
    CHANNEL_FLAGS = ("proactive", "benefit_reports", "home")

    def channel_flags(self, channel_id: int) -> dict[str, bool]:
        row = self.db.execute("SELECT * FROM channel_settings WHERE channel_id = ?", (channel_id,)).fetchone()
        return {f: bool(row and row[f]) for f in self.CHANNEL_FLAGS}

    def is_proactive(self, channel_id: int) -> bool:
        return self.channel_flags(channel_id)["proactive"]

    def is_benefit_report_channel(self, channel_id: int) -> bool:
        return self.channel_flags(channel_id)["benefit_reports"]

    def set_channel_flag(self, guild_id: int, channel_id: int, flag: str, on: bool) -> None:
        """役割を変える。変えるコマンド（/channel）は 2027-01-01 になくしたので、変えるときはここを直接呼ぶ。"""
        if flag not in self.CHANNEL_FLAGS:
            raise ValueError(flag)
        if flag == "home" and on:  # 知らせの送り先はサーバーに1つだけ
            self.db.execute("UPDATE channel_settings SET home = 0 WHERE guild_id = ?", (guild_id,))
        self.db.execute(
            f"INSERT INTO channel_settings (channel_id, guild_id, {flag}) VALUES (?, ?, ?)"
            f" ON CONFLICT(channel_id) DO UPDATE SET {flag} = excluded.{flag}",
            (channel_id, guild_id, int(on)),
        )
        self.db.commit()

    def home_channel(self, guild_id: int) -> int | None:
        """bot が知らせを送るチャンネル。設定がなければ、積極的に話すチャンネルのどれか。DM ならその DM。"""
        if guild_id < 0:
            return -guild_id
        row = self.db.execute(
            "SELECT channel_id FROM channel_settings WHERE guild_id = ? AND (home = 1 OR proactive = 1)"
            " ORDER BY home DESC, channel_id LIMIT 1",
            (guild_id,),
        ).fetchone()
        return row["channel_id"] if row else None

    # ---- 気にかけることの頻度 ----
    def get_followup_level(self, guild_id: int) -> str:
        row = self.db.execute("SELECT followup_level FROM guild_settings WHERE guild_id = ?", (guild_id,)).fetchone()
        return (row["followup_level"] if row else None) or "normal"

    def is_muted(self, guild_id: int) -> bool:
        """/mute で黙っているか。時間では戻らず、/unmute されるまで続く。"""
        row = self.db.execute("SELECT muted FROM guild_settings WHERE guild_id = ?", (guild_id,)).fetchone()
        return bool(row and row["muted"])

    def set_muted(self, guild_id: int, muted: bool) -> None:
        self.db.execute(
            "INSERT INTO guild_settings (guild_id, muted) VALUES (?, ?)"
            " ON CONFLICT(guild_id) DO UPDATE SET muted = excluded.muted",
            (guild_id, int(muted)),
        )
        self.db.commit()
