"""SQLite に保存するデータ（リマインダー・定期投稿・予定・記憶・返信スタイル）を扱う。

時刻はすべて UNIX 時間（秒, UTC）で保存し、表示や入力のときだけ日本時間などに変換する。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from oniya_bot.storage.benefits import BenefitStore
from oniya_bot.storage.crosses import CrossStore
from oniya_bot.storage.followups import FollowupStore
from oniya_bot.storage.logs import LogStore
from oniya_bot.storage.memory import MemoryStore
from oniya_bot.storage.messages import MessageStore
from oniya_bot.storage.models import WEEKDAYS_JA
from oniya_bot.storage.people import PeopleStore
from oniya_bot.storage.query import QueryStore
from oniya_bot.storage.reminders import ReminderStore
from oniya_bot.storage.schema import SCHEMA
from oniya_bot.storage.settings import SettingStore
from oniya_bot.storage.stocks import StockStore

log = logging.getLogger("oniya-bot.store")


class Store(
    ReminderStore,
    MemoryStore,
    MessageStore,
    SettingStore,
    BenefitStore,
    CrossStore,
    StockStore,
    PeopleStore,
    FollowupStore,
    LogStore,
    QueryStore,
):
    """1つの SQLite ファイル。機能ごとの読み書きは、このフォルダのそれぞれのファイルに分けてある。"""

    def __init__(self, path: Path, tz: ZoneInfo) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._migrate()
        self.sync_record_names()
        self.db.commit()
        self.tz = tz

    def _migrate(self) -> None:
        """前の版で作ったデータベースに、後から追加した列を足す。"""
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(guild_settings)")}
        if "followup_level" not in cols:
            self.db.execute("ALTER TABLE guild_settings ADD COLUMN followup_level TEXT")
        if "muted" not in cols:
            self.db.execute("ALTER TABLE guild_settings ADD COLUMN muted INTEGER NOT NULL DEFAULT 0")
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(channel_settings)")}
        for col in ("benefit_reports", "home"):
            if col not in cols:
                self.db.execute(f"ALTER TABLE channel_settings ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        if "forgotten_upto" not in cols:
            self.db.execute("ALTER TABLE channel_settings ADD COLUMN forgotten_upto INTEGER")
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(reminders)")}
        if "mode" not in cols:
            self.db.execute("ALTER TABLE reminders ADD COLUMN mode TEXT NOT NULL DEFAULT 'post'")
        if "depth" not in cols:
            self.db.execute("ALTER TABLE reminders ADD COLUMN depth INTEGER NOT NULL DEFAULT 0")
        for col, kind in (("last_run_at", "INTEGER"), ("last_result", "TEXT"), ("cancelled_at", "INTEGER")):
            if col not in cols:
                self.db.execute(f"ALTER TABLE reminders ADD COLUMN {col} {kind}")
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(crosses)")}
        for col in ("closed_on", "asked_on"):
            if col not in cols:
                self.db.execute(f"ALTER TABLE crosses ADD COLUMN {col} TEXT")
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 1:
            self._split_dms()
            self.db.execute("PRAGMA user_version = 1")

    def _split_dms(self) -> None:
        """全ての DM で共通だった記録（guild_id = 0）を、DM ごとの番号（space_id）に分ける。最初の起動で1回だけ行う。

        誰のものか分からない記録は 0 のまま残す。0 を読む場所はもうないので、どの DM にも出ない。"""
        # 誰の DM がどのチャンネルか（DM の相手は1人なので、1人につき1つ）
        dms = {r["user_id"]: r["channel_id"] for r in self.db.execute(
            "SELECT author_id AS user_id, channel_id FROM messages WHERE guild_id = 0 AND is_bot = 0"
            " UNION SELECT user_id, channel_id FROM reminders WHERE guild_id = 0 AND channel_id != 0"
            " UNION SELECT user_id, channel_id FROM events WHERE guild_id = 0 AND channel_id != 0"
        )}
        # 1. どの DM で登録したかが残っているもの
        for table in ("messages", "reminders", "events", "followups", "channel_settings"):
            self.db.execute(f"UPDATE {table} SET guild_id = -channel_id WHERE guild_id = 0")
        for table in ("benefits", "crosses"):
            self.db.execute(f"UPDATE {table} SET guild_id = -source_channel_id WHERE guild_id = 0 AND source_channel_id IS NOT NULL")
        # 2. 誰のものかが残っているもの
        owned = ("memories", "people", "benefits", "crosses", "watchlist")
        for user_id, channel_id in dms.items():
            for table in owned:
                self.db.execute(f"UPDATE {table} SET guild_id = ? WHERE guild_id = 0 AND user_id = ?", (-channel_id, user_id))
        # 3. 会話の要約と DM の設定には持ち主が残っていない。DM を使った人が1人だけと分かるときだけ、その人に移す
        others = any(self.db.execute(f"SELECT 1 FROM {t} WHERE guild_id = 0 AND user_id IS NOT NULL LIMIT 1").fetchone() for t in owned)
        if len(set(dms.values())) == 1 and not others:
            space = -next(iter(dms.values()))
            for table in ("memories", "guild_settings"):
                self.db.execute(f"UPDATE {table} SET guild_id = ? WHERE guild_id = 0", (space,))
        left = {t: n for t in (*owned, "guild_settings")
                if (n := self.db.execute(f"SELECT COUNT(*) FROM {t} WHERE guild_id = 0").fetchone()[0])}
        if dms or left:
            log.info("DM の記録を相手ごとに分けました: DM %d 件、持ち主が分からず残したもの %s", len(set(dms.values())), left or "なし")

    def dm_spaces(self) -> list[int]:
        """覚えていることがある DM の番号（space_id）の一覧。"""
        return [r[0] for r in self.db.execute("SELECT DISTINCT guild_id FROM memories WHERE guild_id < 0 AND kind = 'fact'")]

    # ---- 時刻の変換 ----
    def parse_local(self, text: str) -> int:
        """'2026-11-25T09:00' のような日時（タイムゾーンなしなら設定のタイムゾーン）を UNIX 時間にする。"""
        dt = datetime.fromisoformat(text.strip().replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=self.tz)
        return int(dt.timestamp())

    def fmt(self, ts: int | None) -> str | None:
        if ts is None:
            return None
        dt = datetime.fromtimestamp(ts, self.tz)
        return f"{dt:%Y-%m-%d}({WEEKDAYS_JA[dt.weekday()]}) {dt:%H:%M}"

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def counts(self) -> dict[str, int]:
        """保存されている件数を返す（起動時のログ用。ボリュームにデータが残っているかの確認に使う）。"""
        q = lambda sql: self.db.execute(sql).fetchone()[0]
        return {
            "発言": q("SELECT COUNT(*) FROM messages"),
            "記憶": q("SELECT COUNT(*) FROM memories WHERE kind = 'fact'"),
            "要約": q("SELECT COUNT(*) FROM memories WHERE kind = 'summary'"),
            "リマインダー": q("SELECT COUNT(*) FROM reminders"),
            "予定": q("SELECT COUNT(*) FROM events"),
            "人物ノート": q("SELECT COUNT(*) FROM people WHERE note IS NOT NULL"),
            "気にかけること": q("SELECT COUNT(*) FROM followups WHERE status = 'pending'"),
            "優待": q("SELECT COUNT(*) FROM benefits WHERE status = 'active'"),
            "クロス": q("SELECT COUNT(*) FROM crosses WHERE status IN ('planned', 'open')"),
            "監視銘柄": q("SELECT COUNT(*) FROM watchlist"),
            "銘柄データ": q("SELECT COUNT(*) FROM stocks"),
            "読んだ画像": q("SELECT COUNT(*) FROM image_texts"),
            "適時開示": q("SELECT COUNT(*) FROM disclosures"),
        }
