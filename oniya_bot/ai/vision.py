"""画像を文字にする（Gemini と DeepSeek の OpenAI 互換 API を使う）。

画像は一度だけ文章に書き起こして保存し、以降は普通の発言の一部として DeepSeek に渡す（画像のまま会話に入れると、
返事や関数を呼ぶたびに送り直すことになり重い）。書き起こしは無料枠の Gemini で行い、Gemini で読めなかったとき
（回数制限・混雑・障害）だけ DeepSeek（deepseek-flash は画像を読める。2026-09 から）で読む。
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, OpenAIError

from oniya_bot.ai.api import EmptyResponse, complete

log = logging.getLogger("oniya-bot.vision")

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif", "image/heic", "image/heif"}
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGES = 4  # 1つの発言で読み取る画像の数
# 既定のモデル。Flash 本体は混雑で 503 が続くことがあるため、書き起こしには十分な Flash-Lite を使う
DEFAULT_MODELS = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")
REQUEST_TIMEOUT = 30.0  # 1つのモデルを待つ秒数。待っている間はチャンネルの返事も止まるため短めにする
DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_TIMEOUT = 60.0  # DeepSeek は Gemini で読めなかったときの最後の手段なので、長めに待つ
# このエラーなら次のモデルで読み直す（混雑・回数制限・モデルの廃止・サーバーの不調）
RETRY_STATUS = {404, 429, 500, 502, 503, 504}
# 書き起こしの最大トークン数。注文一覧のスクショ（6件など）は2000では足りず、途中で切れていた（2026-12-16）
MAX_OUTPUT_TOKENS = 8192
# 上限で止まったら、続きを頼んで何回まで分けて受け取るか（1回ごとに画像も送り直すので、回数制限を1回分使う）
MAX_PARTS = 4
CONTINUE_PROMPT = "続きを、途切れたところの直後から書いてください。すでに書いた部分は繰り返さず、前置きも書かないでください。"
# 分けて受け取っても最後まで書き起こせなかったときに、末尾に書き足す（読む側が「写っていない」と取り違えないように）
TRUNCATED_NOTE = "（書き起こしはここで途切れた。この先は読み取れていない）"


@dataclass
class Transcript:
    """画像の書き起こし。complete が False なら、出力の上限で途中で切れている。"""

    text: str
    complete: bool = True


PROMPT = (
    "Discord に投稿された画像です。後で文章だけを読む別の AI が使えるよう、日本語で書き起こしてください。\n"
    "- 画像の中の文字は、数字・日付・金額・銘柄名・銘柄コードを含めて、読める限りそのまま書き写す\n"
    "- 株主優待の券・案内・通知なら、会社名、優待の中身、枚数や金額、有効期限を必ず書く\n"
    "- 証券会社の画面なら、銘柄、売買の種類、株数、価格、日付を書く\n"
    "- 文字がない画像は、何が写っているかを1〜2文で書く\n"
    "- 推測は書かない。読めない部分は「（読めない）」とする\n"
    "前置きや結びの言葉は書かず、書き起こしだけを出力してください。"
)


@dataclass
class Reader:
    """書き起こしに使う1つのモデル。"""

    provider: str  # "gemini" / "deepseek"（使用量の記録と、エラーのときに同じ会社のモデルを飛ばすのに使う）
    client: Any
    model: str
    extra: dict[str, Any] = field(default_factory=dict)  # 呼び出しに足す引数


class Vision:
    def __init__(
        self, api_key: str | None, models: list[str] | None = None,
        on_usage: Callable[[str, str, int, int], None] | None = None,
        *, deepseek_key: str | None = None, deepseek_model: str = "deepseek-flash",
    ) -> None:
        """Gemini の models を先頭から順に試し、どれでも読めなければ DeepSeek で読む。
        api_key（Gemini）がなければ DeepSeek だけで読む。on_usage(会社, モデル, 入力, 出力) は使用量の記録用。"""
        self.on_usage = on_usage
        self.readers: list[Reader] = []
        if api_key:
            gemini = AsyncOpenAI(api_key=api_key, base_url=GEMINI_BASE_URL, timeout=REQUEST_TIMEOUT, max_retries=0)
            self.readers += [Reader("gemini", gemini, m) for m in models or DEFAULT_MODELS]
        if deepseek_key:
            deepseek = AsyncOpenAI(api_key=deepseek_key, base_url=DEEPSEEK_BASE_URL, timeout=DEEPSEEK_TIMEOUT, max_retries=0)
            self.readers.append(Reader("deepseek", deepseek, deepseek_model, {"extra_body": {"thinking": {"type": "disabled"}}}))

    @property
    def model(self) -> str:
        return " → ".join(r.model for r in self.readers)

    @property
    def enabled(self) -> bool:
        return bool(self.readers)

    async def describe(self, images: list[tuple[str, str]]) -> Transcript | None:
        """(URL, MIME タイプ) の画像を読み取って書き起こす。読めなければ None。

        出力の上限で止まったら、続きを頼んで小分けに受け取り、つなげる（MAX_PARTS 回まで）。
        それでも終わらなければ、途中までに TRUNCATED_NOTE を付けて、complete=False で返す。"""
        if not self.readers or not images:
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
        return await self.transcribe(parts)

    async def transcribe(self, parts: list[dict]) -> Transcript | None:
        """読み取りの指示と画像（parts）を、モデルを順に試して書き起こす。
        混雑・回数制限などは次のモデルで読み直し、読み直しても変わらないエラーなら同じ会社の残りのモデルを飛ばす。"""
        skip: set[str] = set()
        for n, reader in enumerate(self.readers):
            if reader.provider in skip:
                continue
            try:
                got = await self._transcribe_with(reader, parts)
            except (APITimeoutError, APIConnectionError, EmptyResponse) as e:
                log.warning("画像の読み取りに失敗しました model=%s: %s", reader.model, type(e).__name__)
                continue
            except APIStatusError as e:
                log.warning("画像の読み取りに失敗しました model=%s status=%s: %s", reader.model, e.status_code, _error_message(e))
                if e.status_code not in RETRY_STATUS:
                    skip.add(reader.provider)
                continue
            except OpenAIError:
                log.exception("画像の読み取りに失敗しました model=%s", reader.model)
                skip.add(reader.provider)
                continue
            if n and reader.provider != self.readers[0].provider:
                log.info("%s で読めなかったので、%s で読みました", self.readers[0].provider, reader.model)
            return got
        log.error("どのモデルでも画像を読み取れませんでした: %s", self.model)
        return None

    async def _transcribe_with(self, reader: Reader, parts: list[dict]) -> Transcript | None:
        """1つのモデルで書き起こす。出力の上限で止まったら、続きを頼んで MAX_PARTS 回まで分けて受け取り、つなげる。
        1回目の呼び出しの失敗はそのまま投げる（呼ぶ側が次のモデルで読み直す）。"""
        messages: list[dict] = [{"role": "user", "content": parts}]
        text = ""
        for n in range(1, MAX_PARTS + 1):
            try:
                res = await complete(
                    reader.client, waits=(),  # 中身がなければ、待たずに次のモデルで読む
                    model=reader.model, messages=messages, max_tokens=MAX_OUTPUT_TOKENS, **reader.extra,
                )
            except OpenAIError:
                if not text:
                    raise
                log.warning("書き起こしの続きを受け取れませんでした model=%s parts=%d chars=%d", reader.model, n - 1, len(text))
                return Transcript(text.rstrip() + "\n" + TRUNCATED_NOTE, complete=False)
            if self.on_usage and res.usage:
                try:
                    self.on_usage(reader.provider, reader.model, res.usage.prompt_tokens or 0, res.usage.completion_tokens or 0)
                except Exception:
                    log.exception("使用量を記録できませんでした")
            text = join_parts(text, res.choices[0].message.content or "")
            if res.choices[0].finish_reason != "length":
                log.info("画像を読み取りました model=%s images=%d parts=%d chars=%d", reader.model, len(parts) - 1, n, len(text))
                return Transcript(text.strip()) if text.strip() else None
            log.info("書き起こしが出力の上限で止まったので、続きを頼みます model=%s part=%d chars=%d", reader.model, n, len(text))
            messages = [
                {"role": "user", "content": parts},
                {"role": "assistant", "content": text},
                {"role": "user", "content": CONTINUE_PROMPT},
            ]
        log.warning("%d回に分けても書き起こしが終わりませんでした model=%s chars=%d", MAX_PARTS, reader.model, len(text))
        return Transcript(text.rstrip() + "\n" + TRUNCATED_NOTE, complete=False)


def join_parts(done: str, piece: str) -> str:
    """分けて受け取った書き起こしをつなぐ。続きの頭で、前の末尾を繰り返していたら、その分を除く。"""
    for k in range(min(len(done), len(piece), 300), 5, -1):  # 6字以上の重なりだけを繰り返しとみなす
        if done.endswith(piece[:k]):
            return done + piece[k:]
    return done + piece


def _error_message(e: APIStatusError) -> str:
    """Gemini のエラー本文から message だけを取り出す（本文は配列のこともある）。"""
    body = e.body
    if isinstance(body, list) and body:
        body = body[0]
    if isinstance(body, dict):
        err = body.get("error", body)
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])[:200]
    return str(e)[:200]
