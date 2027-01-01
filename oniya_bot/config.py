"""bot の動きを決める設定値。.env（書き方は .env.example）から読む。"""

from __future__ import annotations

import os
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()
# 夜に1回、覚えていることの重複と食い違いを片づける時刻（時）。前の日から記憶が増えていないサーバーは何もしない
MEMORY_TIDY_HOUR = int(os.getenv("MEMORY_TIDY_HOUR", "4")) % 24
# 返事を作るときに渡す会話の履歴。キャッシュが効くよう、履歴の始まりを固定したまま新しい発言を後ろに足していき、
# CONTEXT_MAX 件を超えたら新しい CONTEXT_KEEP 件まで一度に減らす。
CONTEXT_MAX = int(os.getenv("CONTEXT_MAX", "60"))
CONTEXT_KEEP = int(os.getenv("CONTEXT_KEEP", "30"))
CONVERSATION_TIMEOUT = int(os.getenv("CONVERSATION_TIMEOUT", "600"))  # 秒
# メンションなしの発言は、続けて書かれるのを少し待ってから判定する（最後の発言にだけ返事をするため）
JUDGE_DELAY = float(os.getenv("JUDGE_DELAY", "1.5"))
# どの発言に返事をするか。auto: 名前で呼ばれた発言や会話中の発言も判定する（既定） / mention: メンション・bot への返信だけ
REPLY_MODE = os.getenv("REPLY_MODE", "auto").strip().lower()
if REPLY_MODE not in {"mention", "auto"}:
    raise SystemExit(f"REPLY_MODE は mention か auto にしてください（今の値: {REPLY_MODE}）")
# bot のステータスに DeepSeek の残高を出す間隔（分）。0 で出さない。残高はサーバーの誰からも見える
BALANCE_STATUS_MIN = int(os.getenv("BALANCE_STATUS_MIN", "1"))
TDNET_POLL_MIN = int(os.getenv("TDNET_POLL_MIN", "10"))  # TDnet の適時開示を取り込む間隔（分）。0 で取り込まない
LOG_RETENTION_DAYS = int(os.getenv("LOG_RETENTION_DAYS", "180"))  # 発言の記録を残す日数
TZ = ZoneInfo(os.getenv("TZ_NAME", "Asia/Tokyo"))
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
RESTART_NOTE = DATA_DIR / "restart.json"  # /update で再起動する前に書き残すメモ
APP_LOG_DAYS = int(os.getenv("APP_LOG_DAYS", "14"))  # ダッシュボード用に DB に残す bot のログの日数
USAGE_DAYS = int(os.getenv("USAGE_DAYS", "400"))  # API の使用量の記録を残す日数
# /update を使える人の Discord のユーザー ID（カンマ区切り）。アプリの持ち主は書かなくても使える
ADMIN_USER_IDS = {int(x) for x in os.getenv("ADMIN_USER_IDS", "").replace(" ", "").split(",") if x.isdigit()}
PROFILE = os.getenv("PROFILE", "oniya")


def _hours_env(name: str, default: str) -> tuple[int, int]:
    start, end = (int(x) for x in os.getenv(name, default).split("-"))
    return start % 24, end % 24


# 「気にかけること」の声かけ。夜中（QUIET_HOURS の間）は送らず、終わりの時刻まで遅らせる
QUIET_HOURS = _hours_env("QUIET_HOURS", "0-8")
