"""SQLite に保存するデータ（リマインダー・定期投稿・予定・記憶・返信スタイル）を扱う。

時刻はすべて UNIX 時間（秒, UTC）で保存し、表示や入力のときだけ日本時間などに変換する。
"""

from __future__ import annotations

import calendar
import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

log = logging.getLogger("oniya-bot.store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,          -- 登録した人
    mention_user INTEGER NOT NULL,     -- 1: 登録した人にメンションする / 0: しない
    text TEXT NOT NULL,
    due_at INTEGER NOT NULL,           -- 次に送る時刻
    rule TEXT,                         -- 繰り返しの規則（JSON）。NULL なら1回だけ
    active INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
    -- mode, depth は後から追加した列（Store._migrate を参照）
    --   mode: 'post' = 登録した文章をそのまま投稿する / 'task' = その時刻に DeepSeek が関数を使って動く
    --   depth: 0 = 会話で登録した / 1 = タスクの実行中に登録した（そこからはさらに登録できない）
    --   last_run_at, last_result: 最後に実行した時刻と結果（「投稿した」「投稿なし」「失敗: …」）
    --   cancelled_at: 取り消した時刻（実行済みで無効になったものと区別する）
);
CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders (active, due_at);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    start_at INTEGER NOT NULL,
    end_at INTEGER,
    location TEXT,
    notes TEXT,
    notify_before_min INTEGER,         -- 開始の何分前に知らせるか。NULL なら知らせない
    notified INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_start ON events (guild_id, start_at);

CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                -- 'fact': 覚えておく事柄 / 'summary': 過去の会話の要約
    content TEXT NOT NULL,
    user_id INTEGER,                   -- 記録のきっかけになった人
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memories_guild ON memories (guild_id, kind, created_at);

CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER PRIMARY KEY,
    reply_style TEXT
    -- followup_level・muted_until は後から追加した列（Store.__init__ の _migrate を参照）
);

-- チャンネルごとの設定。proactive が 1 のチャンネルでは、邪魔にならない限りほぼ全ての発言に返事をする
CREATE TABLE IF NOT EXISTS channel_settings (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    proactive INTEGER NOT NULL DEFAULT 0,
    benefit_reports INTEGER NOT NULL DEFAULT 0,  -- 1: 取得した優待の報告を読み取って登録するチャンネル
    home INTEGER NOT NULL DEFAULT 0              -- 1: 発言できないチャンネルの件で、bot が知らせを送るチャンネル
);

-- 人物ノート。サーバーのメンバー1人につき1枚。会話が終わるたびに書き直す（追記ではない）
CREATE TABLE IF NOT EXISTS people (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,          -- ノートの対象の人
    name TEXT NOT NULL,                -- 最後に見た表示名
    note TEXT,
    no_followups INTEGER NOT NULL DEFAULT 0,  -- 1: この人には「気にかけること」の声かけをしない
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

-- 気にかけること。決まった時刻に、bot から本人に「どうだった？」と声をかける
CREATE TABLE IF NOT EXISTS followups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,       -- 声をかけるチャンネル（その話が出たチャンネル）
    user_id INTEGER NOT NULL,          -- 声をかける相手
    user_name TEXT NOT NULL,
    topic TEXT NOT NULL,               -- 何について聞くか（例: 金曜の面接）
    context TEXT,                      -- きっかけになった発言など
    check_at INTEGER NOT NULL,         -- 声をかける時刻
    source TEXT,                       -- 'chat' / 'reminder:<id>' / 'event:<id>'
    status TEXT NOT NULL DEFAULT 'pending',  -- pending / sent / skipped / cancelled / expired
    created_by INTEGER,
    created_at INTEGER NOT NULL,
    sent_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_followups_due ON followups (status, check_at);

-- bot が読めるチャンネルの発言の記録。返事を作るときに直近の会話として渡し、古い話は検索に使う
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,            -- Discord のメッセージ ID
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    author_name TEXT NOT NULL,
    is_bot INTEGER NOT NULL,           -- 1: bot の発言（このbot自身を含む）
    is_self INTEGER NOT NULL,          -- 1: このbot自身の発言
    content TEXT NOT NULL,
    reply_author TEXT,                 -- 返信先の発言者
    reply_content TEXT,                -- 返信先の本文（先頭だけ）
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_channel ON messages (channel_id, created_at);
CREATE INDEX IF NOT EXISTS idx_messages_guild ON messages (guild_id, created_at);

-- 取得した優待（「報告する場」の投稿や会話から登録する）。期限の前にリマインドする
CREATE TABLE IF NOT EXISTS benefits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    user_name TEXT NOT NULL,
    code TEXT,                         -- 銘柄コード（分かる場合）
    company TEXT NOT NULL,             -- 会社名
    content TEXT NOT NULL,             -- 優待の中身（例: 食事券 500円×4枚）
    quantity TEXT,                     -- 枚数・金額など
    expires_on TEXT,                   -- 有効期限（YYYY-MM-DD）。期限がない・不明なら NULL
    status TEXT NOT NULL DEFAULT 'active',  -- active / used / cancelled
    note TEXT,
    source_channel_id INTEGER,
    source_message_id INTEGER,
    reminder_ids TEXT,                 -- 期限前のリマインダーの ID（JSON の配列）
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_benefits_guild ON benefits (guild_id, status, expires_on);

-- 優待クロス（優待のための現物買い＋信用売り）。誰がどの銘柄をいつの権利で何株クロスしているか
CREATE TABLE IF NOT EXISTS crosses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    user_name TEXT NOT NULL,
    code TEXT NOT NULL,                -- 銘柄コード
    company TEXT,                      -- 会社名（分かれば）
    shares INTEGER,                    -- 株数
    broker TEXT,                       -- 証券会社（例: SBI, 楽天, 松井, auカブコム）
    short_type TEXT,                   -- 売りの種類: 一般 / 制度 / 不明
    record_date TEXT NOT NULL,         -- 権利確定日（YYYY-MM-DD）
    last_cum_date TEXT NOT NULL,       -- 権利付最終日（東証の営業日から計算）
    ex_date TEXT NOT NULL,             -- 権利落ち日（現渡しの目安）
    status TEXT NOT NULL DEFAULT 'open',  -- planned: 予定 / open: 建てた / closed: 現渡し済み / cancelled: やめた・誤り
    note TEXT,                         -- 取得単価、手数料、逆日歩の実績など
    source_channel_id INTEGER,
    reminder_ids TEXT,                 -- 権利付最終日・権利落ち日のリマインダーの ID（JSON の配列）
    closed_on TEXT,                    -- 現渡しした日（YYYY-MM-DD）
    asked_on TEXT,                     -- 現渡しの報告がまだだと、最後に知らせた日（YYYY-MM-DD）
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_crosses_guild ON crosses (guild_id, status, record_date);

-- 監視している銘柄。適時開示が出たら知らせる
CREATE TABLE IF NOT EXISTS watchlist (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    code TEXT NOT NULL,
    note TEXT,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (guild_id, user_id, code)
);

-- invest-jp.net の銘柄ページを分解したもの（data は JSON）。stocks・rights_history はそこから作る検索用の表
CREATE TABLE IF NOT EXISTS stock_pages (
    code TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    fetched_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS stocks (
    code TEXT PRIMARY KEY,
    name TEXT,
    credit_type TEXT,                  -- 貸借 / 信用 / 非制度
    market TEXT,
    industry TEXT,
    lot_size INTEGER,
    settlement_date TEXT,
    benefit_rights_date TEXT,          -- 例: 2月末日 / 8月末日
    benefit_desc TEXT,
    fetched_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rights_history (
    code TEXT NOT NULL,
    last_cum_date TEXT NOT NULL,       -- 権利付最終日
    fee REAL,                          -- 逆日歩（1株1日あたり円）
    max_fee REAL,                      -- 最高料率（1株1日あたり円）
    days INTEGER,                      -- 逆日歩の日数
    close_price REAL,
    gap REAL,                          -- 権利落ちの値幅
    dividend REAL,
    restriction TEXT,
    PRIMARY KEY (code, last_cum_date)
);

-- 添付画像の書き起こし（Gemini で読んだ結果）。発言 ID ごと。同じ画像を2回読まないように残す
CREATE TABLE IF NOT EXISTS image_texts (
    message_id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

-- API の使用量（1回の呼び出しごと）。ダッシュボードで日ごとの量を見るのに使う
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at INTEGER NOT NULL,
    provider TEXT NOT NULL,            -- deepseek / gemini
    kind TEXT NOT NULL,                -- reply（返事）/ judge（判定）/ summary / notes / checkin / benefits / task / analyze / vision など
    model TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_usage_at ON usage (at);

-- bot のログ（INFO 以上）。ダッシュボードで見る。APP_LOG_DAYS 日で消す
CREATE TABLE IF NOT EXISTS app_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    level TEXT NOT NULL,
    logger TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_app_logs_at ON app_logs (at);

-- TDnet の適時開示
CREATE TABLE IF NOT EXISTS disclosures (
    id TEXT PRIMARY KEY,               -- PDF のファイル名
    code TEXT NOT NULL,
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    published_at INTEGER NOT NULL,
    exchange TEXT,
    tags TEXT NOT NULL,                -- 「優待」「分割・併合」などを , でつないだもの
    notified INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_disclosures_time ON disclosures (published_at);
CREATE INDEX IF NOT EXISTS idx_disclosures_code ON disclosures (code, published_at);
"""


@dataclass
class LoggedMessage:
    id: int
    guild_id: int
    channel_id: int
    author_id: int
    author_name: str
    is_bot: bool
    is_self: bool
    content: str
    reply_author: str | None
    reply_content: str | None
    created_at: int

WEEKDAYS_JA = "月火水木金土日"


def space_id(guild_id: int | None, channel_id: int) -> int:
    """記録を分ける単位の番号（各表の guild_id に入れる）。サーバーならその ID、DM ならチャンネル ID を負にしたもの。

    DM は相手ごとにチャンネルが違うので、DM 1つずつが別のサーバーのように分かれる。サーバーの ID は正なので重ならない。
    番号を決めるのはここだけにする（以前は全ての DM が 0 で、他の人の記憶やリマインダーが見えていた）。"""
    return guild_id or -channel_id


@dataclass
class Rule:
    """繰り返しの規則。freq は daily / weekly / monthly。"""

    freq: str
    hour: int
    minute: int
    weekdays: list[int] | None = None  # 0=月曜 ... 6=日曜（weekly のとき）
    day_of_month: int | None = None  # 1〜31（monthly のとき。月末を超える日はその月の末日）

    def to_json(self) -> str:
        return json.dumps(self.__dict__, ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str) -> Rule:
        return cls(**json.loads(text))

    def validate(self) -> None:
        if self.freq not in {"daily", "weekly", "monthly"}:
            raise ValueError("freq は daily / weekly / monthly のどれかにしてください")
        if not (0 <= self.hour <= 23 and 0 <= self.minute <= 59):
            raise ValueError("時刻が正しくありません")
        if self.freq == "weekly":
            if not self.weekdays or any(not 0 <= d <= 6 for d in self.weekdays):
                raise ValueError("weekly では weekdays（0=月曜〜6=日曜）を1つ以上指定してください")
        if self.freq == "monthly" and not (self.day_of_month and 1 <= self.day_of_month <= 31):
            raise ValueError("monthly では day_of_month（1〜31）を指定してください")

    def describe(self) -> str:
        t = f"{self.hour:02d}:{self.minute:02d}"
        if self.freq == "daily":
            return f"毎日 {t}"
        if self.freq == "weekly":
            return "毎週" + "・".join(WEEKDAYS_JA[d] for d in sorted(self.weekdays or [])) + f"曜 {t}"
        return f"毎月{self.day_of_month}日 {t}"

    def next_after(self, after: datetime) -> datetime:
        """after（タイムゾーン付き）より後で、規則に合う最初の日時を返す。"""
        tz = after.tzinfo

        def at(d: date) -> datetime:
            return datetime(d.year, d.month, d.day, self.hour, self.minute, tzinfo=tz)

        start = after.date()
        if self.freq == "daily":
            cand = at(start)
            return cand if cand > after else at(start + timedelta(days=1))
        if self.freq == "weekly":
            days = set(self.weekdays or [])
            for i in range(8):
                d = start + timedelta(days=i)
                if d.weekday() in days and at(d) > after:
                    return at(d)
            raise ValueError("次の日時を計算できませんでした")
        y, m = start.year, start.month
        for _ in range(14):
            last = calendar.monthrange(y, m)[1]
            cand = at(date(y, m, min(self.day_of_month or 1, last)))
            if cand > after:
                return cand
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        raise ValueError("次の日時を計算できませんでした")


class Store:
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
        if "muted_until" not in cols:
            self.db.execute("ALTER TABLE guild_settings ADD COLUMN muted_until INTEGER")
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(channel_settings)")}
        for col in ("benefit_reports", "home"):
            if col not in cols:
                self.db.execute(f"ALTER TABLE channel_settings ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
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

    # ---- リマインダー・定期投稿 ----
    def add_reminder(
        self, *, guild_id: int, channel_id: int, user_id: int, text: str, due_at: int,
        rule: Rule | None = None, mention_user: bool = True, mode: str = "post", depth: int = 0,
    ) -> int:
        cur = self.db.execute(
            "INSERT INTO reminders (guild_id, channel_id, user_id, mention_user, text, due_at, rule, created_at,"
            " mode, depth) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, channel_id, user_id, int(mention_user), text, due_at, rule.to_json() if rule else None,
             int(time.time()), mode, depth),
        )
        self.db.commit()
        return int(cur.lastrowid or 0)

    def list_reminders(self, guild_id: int, finished_days: int = 0) -> list[dict[str, Any]]:
        """有効なリマインダー・定期投稿・タスク。finished_days > 0 なら、その日数以内に実行済み・取り消し・登録したものも含める。"""
        if finished_days > 0:
            since = int(time.time()) - finished_days * 86400
            rows = self.db.execute(
                "SELECT * FROM reminders WHERE guild_id = ? AND (active = 1 OR last_run_at >= ? OR cancelled_at >= ?"
                " OR created_at >= ?) ORDER BY COALESCE(last_run_at, due_at)",
                (guild_id, since, since, since),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM reminders WHERE guild_id = ? AND active = 1 ORDER BY due_at", (guild_id,)
            ).fetchall()
        return [self._reminder_view(r) for r in rows]

    def upcoming_reminders(self, guild_id: int) -> list[sqlite3.Row]:
        """登録されていて、これから送るリマインダー・定期投稿・タスク（次の時刻が早い順）。"""
        return self.db.execute(
            "SELECT * FROM reminders WHERE guild_id = ? AND active = 1 ORDER BY due_at, id", (guild_id,)
        ).fetchall()

    def record_run(self, reminder_id: int, result: str, at: int | None = None) -> None:
        """リマインダー・タスクを実行した記録を残す（「あれ動いた？」に答えるため）。"""
        self.db.execute(
            "UPDATE reminders SET last_run_at = ?, last_result = ? WHERE id = ?",
            (at or int(time.time()), result[:200], reminder_id),
        )
        self.db.commit()

    def _reminder_view(self, r: sqlite3.Row) -> dict[str, Any]:
        rule = Rule.from_json(r["rule"]) if r["rule"] else None
        keys = r.keys()
        cancelled = "cancelled_at" in keys and r["cancelled_at"]
        state = "有効" if r["active"] else ("取り消し済み" if cancelled else "実行済み")
        view = {
            "id": r["id"],
            "kind": "タスク（その時刻に考えて動く）" if r["mode"] == "task" else "投稿",
            "state": state,
            "text": r["text"],
            "registered": self.fmt(r["created_at"]),
            "next": self.fmt(r["due_at"]) if r["active"] else None,
            "repeat": rule.describe() if rule else "なし（1回だけ）",
            "channel_id": r["channel_id"],
            "mention_user_id": r["user_id"] if r["mention_user"] else None,
        }
        if "last_run_at" in keys and r["last_run_at"]:
            view["last_run"] = self.fmt(r["last_run_at"])
            view["last_result"] = r["last_result"]
        if cancelled:
            view["cancelled"] = self.fmt(r["cancelled_at"])
        return view

    def get_reminder(self, guild_id: int, reminder_id: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM reminders WHERE id = ? AND guild_id = ? AND active = 1", (reminder_id, guild_id)
        ).fetchone()

    def update_reminder(self, guild_id: int, reminder_id: int, **fields: Any) -> bool:
        """有効なリマインダー・定期投稿・タスクの列を書き換える（text, due_at, rule, mention_user, channel_id）。"""
        allowed = {"text", "due_at", "rule", "mention_user", "channel_id"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if not fields:
            return False
        sets = ", ".join(f"{k} = ?" for k in fields)
        cur = self.db.execute(
            f"UPDATE reminders SET {sets} WHERE id = ? AND guild_id = ? AND active = 1",
            (*fields.values(), reminder_id, guild_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def cancel_reminder(self, guild_id: int, reminder_id: int) -> bool:
        cur = self.db.execute(
            "UPDATE reminders SET active = 0, cancelled_at = ? WHERE id = ? AND guild_id = ? AND active = 1",
            (int(time.time()), reminder_id, guild_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def due_reminders(self, now_ts: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM reminders WHERE active = 1 AND due_at <= ? ORDER BY due_at", (now_ts,)
        ).fetchall()

    def finish_reminder(self, row: sqlite3.Row) -> None:
        """送信後の処理。繰り返しなら次の時刻へ進め、1回だけなら無効にする。"""
        if row["rule"]:
            rule = Rule.from_json(row["rule"])
            nxt = rule.next_after(max(self.now(), datetime.fromtimestamp(row["due_at"], self.tz)))
            self.db.execute("UPDATE reminders SET due_at = ? WHERE id = ?", (int(nxt.timestamp()), row["id"]))
        else:
            self.db.execute("UPDATE reminders SET active = 0 WHERE id = ?", (row["id"],))
        self.db.commit()

    # ---- 予定 ----
    def add_event(
        self, *, guild_id: int, channel_id: int, user_id: int, title: str, start_at: int,
        end_at: int | None, location: str | None, notes: str | None, notify_before_min: int | None,
    ) -> int:
        cur = self.db.execute(
            "INSERT INTO events (guild_id, channel_id, user_id, title, start_at, end_at, location, notes,"
            " notify_before_min, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, channel_id, user_id, title, start_at, end_at, location, notes, notify_before_min, int(time.time())),
        )
        self.db.commit()
        return int(cur.lastrowid or 0)

    def list_events(self, guild_id: int, start: int, end: int) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM events WHERE guild_id = ? AND start_at >= ? AND start_at < ? ORDER BY start_at",
            (guild_id, start, end),
        ).fetchall()
        return [
            {
                "id": r["id"], "title": r["title"], "start": self.fmt(r["start_at"]), "end": self.fmt(r["end_at"]),
                "location": r["location"], "notes": r["notes"],
                "notify_before_min": r["notify_before_min"],
            }
            for r in rows
        ]

    def delete_event(self, guild_id: int, event_id: int) -> bool:
        cur = self.db.execute("DELETE FROM events WHERE id = ? AND guild_id = ?", (event_id, guild_id))
        self.db.commit()
        return cur.rowcount > 0

    def events_to_notify(self, now_ts: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM events WHERE notified = 0 AND notify_before_min IS NOT NULL"
            " AND start_at - notify_before_min * 60 <= ? AND start_at > ? - 3600",
            (now_ts, now_ts),
        ).fetchall()

    def mark_event_notified(self, event_id: int) -> None:
        self.db.execute("UPDATE events SET notified = 1 WHERE id = ?", (event_id,))
        self.db.commit()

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

    # ---- 発言の記録 ----
    def log_message(self, m: LoggedMessage) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO messages (id, guild_id, channel_id, author_id, author_name, is_bot, is_self,"
            " content, reply_author, reply_content, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (m.id, m.guild_id, m.channel_id, m.author_id, m.author_name, int(m.is_bot), int(m.is_self),
             m.content, m.reply_author, m.reply_content, m.created_at),
        )
        self.db.commit()

    def log_messages(self, items: list[LoggedMessage]) -> int:
        """まとめて記録する。既にある発言は上書きしない。追加した件数を返す。"""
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

    # ---- 発言への追記（画像の読み取り結果など） ----
    def append_message_content(self, message_id: int, extra: str) -> None:
        self.db.execute("UPDATE messages SET content = content || ? WHERE id = ?", ("\n" + extra, message_id))
        self.db.commit()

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

    # ---- 気にかけることの頻度 ----
    def get_followup_level(self, guild_id: int) -> str:
        row = self.db.execute("SELECT followup_level FROM guild_settings WHERE guild_id = ?", (guild_id,)).fetchone()
        return (row["followup_level"] if row else None) or "normal"

    def set_followup_level(self, guild_id: int, level: str) -> None:
        self.db.execute(
            "INSERT INTO guild_settings (guild_id, followup_level) VALUES (?, ?)"
            " ON CONFLICT(guild_id) DO UPDATE SET followup_level = excluded.followup_level",
            (guild_id, level),
        )
        self.db.commit()

    def muted_until(self, guild_id: int) -> int | None:
        """/quiet で黙っている間なら、その終わりの UNIX 時間。黙っていなければ None。"""
        row = self.db.execute("SELECT muted_until FROM guild_settings WHERE guild_id = ?", (guild_id,)).fetchone()
        until = row["muted_until"] if row else None
        return until if until and until > time.time() else None

    def set_muted_until(self, guild_id: int, until: int | None) -> None:
        self.db.execute(
            "INSERT INTO guild_settings (guild_id, muted_until) VALUES (?, ?)"
            " ON CONFLICT(guild_id) DO UPDATE SET muted_until = excluded.muted_until",
            (guild_id, until),
        )
        self.db.commit()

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

    def set_no_followups(self, guild_id: int, user_id: int, name: str, value: bool) -> int:
        """声かけを受けない設定にする。受けない設定にした場合は、その人の残っている声かけを取り消し、件数を返す。"""
        self.touch_person(guild_id, user_id, name)
        self.db.execute(
            "UPDATE people SET no_followups = ? WHERE guild_id = ? AND user_id = ?", (int(value), guild_id, user_id)
        )
        cancelled = 0
        if value:
            cancelled = self.db.execute(
                "UPDATE followups SET status = 'cancelled' WHERE guild_id = ? AND user_id = ? AND status = 'pending'",
                (guild_id, user_id),
            ).rowcount
        self.db.commit()
        return cancelled

    def wants_followups(self, guild_id: int, user_id: int) -> bool:
        row = self.db.execute(
            "SELECT no_followups FROM people WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        ).fetchone()
        return not (row and row["no_followups"])

    # ---- 気にかけること ----
    def add_followup(
        self, *, guild_id: int, channel_id: int, user_id: int, user_name: str, topic: str, check_at: int,
        context: str | None = None, source: str = "chat", created_by: int | None = None,
    ) -> int:
        cur = self.db.execute(
            "INSERT INTO followups (guild_id, channel_id, user_id, user_name, topic, context, check_at, source,"
            " created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, channel_id, user_id, user_name, topic, context, check_at, source, created_by, int(time.time())),
        )
        self.db.commit()
        return int(cur.lastrowid or 0)

    def list_followups(self, guild_id: int) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM followups WHERE guild_id = ? AND status = 'pending' ORDER BY check_at", (guild_id,)
        ).fetchall()
        return [
            {"id": r["id"], "who": r["user_name"], "topic": r["topic"], "when": self.fmt(r["check_at"])}
            for r in rows
        ]

    def cancel_followup(self, guild_id: int, followup_id: int) -> bool:
        cur = self.db.execute(
            "UPDATE followups SET status = 'cancelled' WHERE id = ? AND guild_id = ? AND status = 'pending'",
            (followup_id, guild_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    def cancel_followups_from(self, source: str) -> None:
        """リマインダーや予定を取り消したときに、そこから作った声かけも取り消す。"""
        self.db.execute("UPDATE followups SET status = 'cancelled' WHERE source = ? AND status = 'pending'", (source,))
        self.db.commit()

    def due_followups(self, now_ts: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM followups WHERE status = 'pending' AND check_at <= ? ORDER BY check_at", (now_ts,)
        ).fetchall()

    def sent_followups_since(self, guild_id: int, since: int, user_id: int | None = None) -> int:
        sql = "SELECT COUNT(*) FROM followups WHERE guild_id = ? AND status = 'sent' AND sent_at >= ?"
        params: list[Any] = [guild_id, since]
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        return int(self.db.execute(sql, params).fetchone()[0])

    def postpone_followup(self, followup_id: int, check_at: int) -> None:
        self.db.execute("UPDATE followups SET check_at = ? WHERE id = ?", (check_at, followup_id))
        self.db.commit()

    def finish_followup(self, followup_id: int, status: str) -> None:
        self.db.execute(
            "UPDATE followups SET status = ?, sent_at = ? WHERE id = ?", (status, int(time.time()), followup_id)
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
