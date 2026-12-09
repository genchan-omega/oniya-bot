"""テストの共通の準備。main.py などを読み込む前に、データの置き場所を一時フォルダに向ける。"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo

TMP = Path(tempfile.mkdtemp(prefix="oniya-test-"))
os.environ["DATA_DIR"] = str(TMP)  # 本物の data/ を触らないように、他のモジュールより先に決める

from store import LoggedMessage, Store  # noqa: E402

TZ = ZoneInfo("Asia/Tokyo")
_next_id = [1000]


def new_store(name: str = "test.db") -> Store:
    return Store(TMP / name, TZ)


def msg(text: str, *, bot: bool = False, author: int = 1, at: int = 0, name: str = "たけし") -> LoggedMessage:
    """会話の1発言。bot=True なら bot 自身の発言。"""
    _next_id[0] += 1
    return LoggedMessage(_next_id[0], 1, 1, 999 if bot else author, "おにや" if bot else name, bot, bot, text, None, None, at)
