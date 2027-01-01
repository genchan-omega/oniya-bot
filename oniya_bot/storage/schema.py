"""SQLite の表の定義。"""

from __future__ import annotations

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
    -- followup_level・muted は後から追加した列（Store.__init__ の _migrate を参照）
);

-- チャンネルごとの設定。proactive が 1 のチャンネルでは、邪魔にならない限りほぼ全ての発言に返事をする
CREATE TABLE IF NOT EXISTS channel_settings (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    proactive INTEGER NOT NULL DEFAULT 0,
    benefit_reports INTEGER NOT NULL DEFAULT 0,  -- 1: 取得した優待の報告を読み取って登録するチャンネル
    home INTEGER NOT NULL DEFAULT 0              -- 1: 発言できないチャンネルの件で、bot が知らせを送るチャンネル
    -- forgotten_upto は後から追加した列: /reset で忘れた最後の発言の ID（これより前の発言は記録しない）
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
