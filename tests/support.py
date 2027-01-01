"""テストの共通の準備。データの置き場所は tests/__init__.py が決める。"""

from __future__ import annotations

from zoneinfo import ZoneInfo

from oniya_bot.storage.models import LoggedMessage
from oniya_bot.storage.store import Store
from tests import TMP

TZ = ZoneInfo("Asia/Tokyo")
_next_id = [1000]


def new_store(name: str = "test.db") -> Store:
    return Store(TMP / name, TZ)


def msg(text: str, *, bot: bool = False, author: int = 1, at: int = 0, name: str = "たけし") -> LoggedMessage:
    """会話の1発言。bot=True なら bot 自身の発言。"""
    _next_id[0] += 1
    return LoggedMessage(_next_id[0], 1, 1, 999 if bot else author, "おにや" if bot else name, bot, bot, text, None, None, at)
