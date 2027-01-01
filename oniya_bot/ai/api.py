"""DeepSeek・Gemini（OpenAI 互換 API）の呼び出しの、共通の確かめ。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from openai import AsyncOpenAI, OpenAIError

log = logging.getLogger("oniya-bot.api")

EMPTY_RETRY_WAITS = (1.0, 3.0)  # 中身のない応答が来たとき、聞き直すまでに待つ秒数（この回数だけ聞き直す）


class EmptyResponse(OpenAIError):
    """API が、エラーにせずに中身のない応答を返した。ほかの API のエラーと同じところで受け止められる。"""


async def complete(client: AsyncOpenAI, *, waits: tuple[float, ...] = EMPTY_RETRY_WAITS, **kwargs: Any) -> Any:
    """chat.completions.create の結果を、答え（choices）が入っていることを確かめて返す。入っていなければ聞き直す。

    12/29 に、DeepSeek が中身のない応答を返し、返事と報告の読み取りが途中で止まったため。
    """
    for n in range(len(waits) + 1):
        res = await client.chat.completions.create(**kwargs)
        choices = getattr(res, "choices", None)
        if choices and getattr(choices[0], "message", None) is not None:
            return res
        log.warning("中身のない応答が返りました model=%s（%d回目）", kwargs.get("model"), n + 1)
        if n < len(waits):
            await asyncio.sleep(waits[n])
    raise EmptyResponse("中身のない応答が続きました")
