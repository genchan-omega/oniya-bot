"""返事の前に決めること: thinking を使うか、直近の市況を添えるか。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from oniya_bot.ai import signals

THINK_MIN_CHARS = 60  # これより長い発言は thinking をオンにする
PLAN_SKIP_MAX_CHARS = 20  # これ以下の短い雑談は、事前の判定をせずに thinking オフで返す
PLAN_CONTEXT_MESSAGES = 8  # 事前の判定に渡す、直近の発言の数


@dataclass
class Plan:
    """返事の前に決めること: thinking を使うか、直近の市況・銘柄の値を添えるか。"""

    think: bool
    market: bool = False
    codes: list[str] = field(default_factory=list)
    why: str = ""

    @classmethod
    def parse(cls, data: dict[str, Any], why: str = "") -> "Plan":
        codes = [str(c).strip().upper() for c in data.get("codes") or [] if str(c).strip()][:3]
        return cls(bool(data.get("think")), bool(data.get("market")) or bool(codes), codes, str(data.get("why") or why)[:60])


def quick_plan(text: str) -> Plan | None:
    """判定を呼ぶまでもない発言（短い雑談）なら、その場で決める。判定が要るなら None。"""
    body = text.split("[画像の内容]")[0].strip()
    if "[画像の内容]" in text or len(body) > PLAN_SKIP_MAX_CHARS:
        return None
    if signals.THINK.search(body) or signals.MARKET.search(body) or signals.STOCK_CODE.search(body):
        return None
    return Plan(False, why="短い雑談")


def needs_thinking(text: str) -> tuple[bool, str]:
    """発言の中身から、thinking を使うべきかを決める（短い雑談はオフにして速く返す）。(使うか, 理由)。"""
    body = text.split("[画像の内容]")[0].strip()
    if "[画像の内容]" in text:
        return True, "画像つき"
    if len(body) >= THINK_MIN_CHARS:
        return True, f"長い発言（{len(body)}字）"
    m = signals.THINK.search(body)
    if m:
        return True, f"「{m.group(0)}」"
    if signals.STOCK_CODE.search(body):
        return True, "銘柄コードらしい数字"
    return False, "短い雑談"
