"""画像を文字にする（Gemini の OpenAI 互換 API を使う）。

DeepSeek の API は画像を受け取れないため、画像だけ Gemini で読み取って文章にし、
以降は普通の発言の一部として DeepSeek に渡す。GEMINI_API_KEY がなければ何もしない。
"""

from __future__ import annotations

import base64
import logging

import aiohttp
from openai import AsyncOpenAI, OpenAIError

log = logging.getLogger("oniya-bot.vision")

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif", "image/heic", "image/heif"}
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGES = 4  # 1つの発言で読み取る画像の数

PROMPT = (
    "Discord に投稿された画像です。後で文章だけを読む別の AI が使えるよう、日本語で書き起こしてください。\n"
    "- 画像の中の文字は、数字・日付・金額・銘柄名・銘柄コードを含めて、読める限りそのまま書き写す\n"
    "- 株主優待の券・案内・通知なら、会社名、優待の中身、枚数や金額、有効期限を必ず書く\n"
    "- 証券会社の画面なら、銘柄、売買の種類、株数、価格、日付を書く\n"
    "- 文字がない画像は、何が写っているかを1〜2文で書く\n"
    "- 推測は書かない。読めない部分は「（読めない）」とする\n"
    "前置きや結びの言葉は書かず、書き起こしだけを出力してください。"
)


class Vision:
    def __init__(self, api_key: str | None, model: str) -> None:
        self.model = model
        self.client = AsyncOpenAI(api_key=api_key, base_url=GEMINI_BASE_URL) if api_key else None

    @property
    def enabled(self) -> bool:
        return self.client is not None

    async def describe(self, images: list[tuple[str, str]]) -> str | None:
        """(URL, MIME タイプ) の画像を読み取って書き起こす。読めなければ None。"""
        if not self.client or not images:
            return None
        parts: list[dict] = [{"type": "text", "text": PROMPT}]
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
            for url, mime in images[:MAX_IMAGES]:
                try:
                    async with s.get(url) as r:
                        r.raise_for_status()
                        body = await r.read()
                except aiohttp.ClientError as e:
                    log.warning("画像を取得できませんでした: %s", e)
                    continue
                if len(body) > MAX_IMAGE_BYTES:
                    continue
                data = base64.b64encode(body).decode()
                parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}})
        if len(parts) == 1:
            return None
        try:
            res = await self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": parts}],
                max_tokens=2000,
            )
        except OpenAIError:
            log.exception("画像の読み取りに失敗しました")
            return None
        text = (res.choices[0].message.content or "").strip()
        log.info("画像を読み取りました images=%d chars=%d", len(parts) - 1, len(text))
        return text or None
