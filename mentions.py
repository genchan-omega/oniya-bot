"""全員メンション（@everyone / @here）の扱い。通知を届けるかは、文の中身ではなく「どこから送るか」で決める。

- 会話の返事・コマンドの返事・タスクの結果: 通知しない（main.py の NO_MENTIONS / TASK_MENTIONS）。文字はバッククォートで
  囲み、メンションの見た目（青い表示）にもしない（quote）
- 登録したリマインダー・定期投稿の本文: そのまま送り、通知する。会話の返事から写してバッククォートが付いてきても、
  登録するときに外す（unquote）。付いたままだと、必要なときに通知が飛ばないため
"""

from __future__ import annotations

import re

_ALL = r"@(?:everyone|here)(?![A-Za-z0-9_])"
_CODE = re.compile(r"(```.*?```|``.*?``|`[^`\n]*`)", re.DOTALL)  # すでにコードとして書かれている部分
_PLAIN = re.compile(_ALL)
_QUOTED = re.compile(rf"`+[ \u3000]*({_ALL})[ \u3000]*`+")


def quote(text: str) -> str:
    """コードの外にある @everyone / @here を `…` で囲む。"""
    parts = _CODE.split(text)  # 奇数番目がコードの部分
    return "".join(p if i % 2 else _PLAIN.sub(r"`\g<0>`", p) for i, p in enumerate(parts))


def unquote(text: str) -> str:
    """`@everyone` / `@here` のバッククォートを外す。ほかのコードの部分は変えない。"""
    return _QUOTED.sub(r"\1", text)
