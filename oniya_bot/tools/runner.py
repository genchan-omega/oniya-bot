"""DeepSeek が呼んだ関数（ツール）を実行する。

DeepSeek は「どの関数をどの引数で呼ぶか」を返すだけで、実際の処理はこのフォルダの bot 側で行う。関数の一覧と説明は definitions.py。
Web 検索・URL 読み取りは、DeepSeek の Search API / Fetch API を bot から呼ぶ。
（DeepSeek のサーバー側 Web 検索は、自作の関数と同時に使うと thinking モードが必須になるため使わない）
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

import aiohttp

from oniya_bot.stocks.market import MarketData
from oniya_bot.stocks.quotes import Quotes
from oniya_bot.storage.store import Store
from oniya_bot.tools.benefits import BenefitTools
from oniya_bot.tools.channels import ChannelTools
from oniya_bot.tools.context import ChannelSource, ToolContext
from oniya_bot.tools.crosses import CrossTools
from oniya_bot.tools.definitions import RECORD_TOOLS, TASK_MAX_REGISTRATIONS, TASK_REGISTER_TOOLS, TASK_TOOL_NAMES
from oniya_bot.tools.memory import MemoryTools
from oniya_bot.tools.reminders import ReminderTools
from oniya_bot.tools.skills import SkillTools
from oniya_bot.tools.stocks import StockTools
from oniya_bot.tools.web import WebTools

if TYPE_CHECKING:
    from oniya_bot.ai.llm import DeepSeek

log = logging.getLogger("oniya-bot.tools")

RESULT_MAX_CHARS = 16000  # 関数の結果としてモデルに渡す最大文字数（会話の長さが破綻しないように）


class ToolRunner(
    WebTools,
    ReminderTools,
    MemoryTools,
    ChannelTools,
    SkillTools,
    BenefitTools,
    CrossTools,
    StockTools,
):
    """関数を名前で呼び出す（run）。_t_<関数名> が1つの関数で、機能ごとのファイルに分けてある。"""

    def __init__(self, api_key: str, store: Store) -> None:
        self.api_key = api_key
        self.store = store
        self.market = MarketData(store, store.tz)
        self.quotes = Quotes(store.tz)
        self.channels: ChannelSource | None = None  # discord_app/client.py が設定する（Discord のチャンネルを読む口）
        self.llm: DeepSeek | None = None  # ai/llm.py が設定する（analyze_channel で発言を読ませる）
        self._session: aiohttp.ClientSession | None = None

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=aiohttp.ClientTimeout(total=60),
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        await self.market.close()

    async def run(self, name: str, arguments: str, ctx: ToolContext) -> str:
        """関数を実行し、結果を JSON 文字列で返す。失敗しても例外は投げず、エラー内容を返す。"""
        try:
            args = json.loads(arguments or "{}")
            handler = getattr(self, f"_t_{name}", None)
            if handler is None:
                raise ValueError(f"不明な関数です: {name}")
            if ctx.in_task:
                if name not in TASK_TOOL_NAMES:
                    raise ValueError(f"予定の実行中は {name} を使えません")
                if name in TASK_REGISTER_TOOLS:
                    if ctx.registered >= TASK_MAX_REGISTRATIONS:
                        raise ValueError(f"1回の実行で登録できるのは {TASK_MAX_REGISTRATIONS} 件までです")
                    ctx.registered += 1
            result = await handler(args, ctx)
            if name in RECORD_TOOLS and not (isinstance(result, dict) and result.get("ok") is False):
                ctx.recorded = True
        except Exception as e:  # モデルに失敗を伝えて、言い直しや説明をさせる
            log.warning("ツール %s の実行に失敗しました: %s", name, e)
            result = {"error": str(e)}
        log.info("tool %s(%s) -> %s", name, arguments, str(result)[:200])
        text = json.dumps(result, ensure_ascii=False)
        if len(text) > RESULT_MAX_CHARS:  # 長すぎる結果は切る（条件を絞って呼び直すよう伝える）
            text = text[:RESULT_MAX_CHARS] + "\n…（結果が長すぎるため省略。条件を絞って呼び直す）"
        return text

    # ---- 人 ----
    def _resolve(self, about: Any, ctx: ToolContext) -> tuple[int, str]:
        """「誰について」の表示名を (ID, 表示名) にする。省略されたら発言した本人。"""
        name = str(about or "").strip().lstrip("@")
        if not name or name == ctx.user_name:
            return ctx.user_id, ctx.user_name
        for n, uid in ctx.participants.items():
            if n.lower() == name.lower():
                return uid, n
        partial = [(n, uid) for n, uid in ctx.participants.items() if name.lower() in n.lower()]
        if len(partial) == 1:
            return partial[0][1], partial[0][0]
        row = self.store.find_person(ctx.guild_id, name)
        if row:
            return row["user_id"], row["name"]
        known = "、".join(ctx.participants) or "なし"
        raise ValueError(f"「{name}」が誰か分かりません。会話に出てくる人: {known}")

    def _resolve_owner(self, about: Any, ctx: ToolContext) -> tuple[int, str]:
        """記録する持ち主（優待・クロス・監視リスト）を決める。
        他のチャンネルを読んだ後は、about の省略を許さない（読んだ人の分が話している本人の記録になるのを防ぐ）。"""
        if not str(about or "").strip() and ctx.read_authors:
            others = "、".join(sorted(ctx.read_authors)[:10])
            raise ValueError(
                f"about を省略すると、話している {ctx.user_name} の記録になる。読んだチャンネルの人（{others}）の分なら "
                f"about にその人の表示名を入れて呼び直す。{ctx.user_name} 本人の分なら about: {ctx.user_name} と書く"
            )
        return self._resolve(about, ctx)
