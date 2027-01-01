"""Discord の発言を文字にする処理と、送る文の形を整える処理。"""

from __future__ import annotations

from datetime import datetime

import discord
from openai import APIStatusError

from oniya_bot.ai.api import EmptyResponse
from oniya_bot.ai.vision import IMAGE_TYPES
from oniya_bot.storage.models import WEEKDAYS_JA, Rule, space_id
from oniya_bot.storage.store import Store

DISCORD_MESSAGE_LIMIT = 2000


def space_of(where: discord.Message | discord.Interaction) -> int:
    """発言・コマンドの場所の、記録を分ける番号（サーバーごと、DM は相手ごと）。"""
    if isinstance(where, discord.Interaction):
        return space_id(where.guild_id, where.channel_id or where.user.id)
    return space_id(where.guild.id if where.guild else None, where.channel.id)


def split_message(text: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    """Discord の文字数上限に収まるよう、なるべく改行位置で分割する。"""
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text.strip():
        chunks.append(text)
    return chunks or ["(空の応答)"]


REMINDER_TEXT_CHARS = 80  # 一覧に出す、リマインドの文章の長さ


def format_reminder_list(rows: list, store: Store) -> list[str]:
    """これから送るリマインダーを、日付ごとにまとめた行にする（/reminders 用）。"""
    lines: list[str] = []
    day = None
    for r in rows:
        due = datetime.fromtimestamp(r["due_at"], store.tz)
        label = f"{due:%m/%d}({WEEKDAYS_JA[due.weekday()]})"
        if label != day:
            if day is not None:
                lines.append("")
            lines.append(f"**{label}**")
            day = label
        text = " ".join(str(r["text"]).split())
        if len(text) > REMINDER_TEXT_CHARS:
            text = text[:REMINDER_TEXT_CHARS] + "…"
        tags = []
        if r["rule"]:
            tags.append(Rule.from_json(r["rule"]).describe())
        if r["mode"] == "task":
            tags.append("その時刻に調べて動く")
        extra = f"〔{'、'.join(tags)}〕" if tags else ""
        lines.append(f"- {due:%H:%M} <#{r['channel_id']}> <@{r['user_id']}> {extra}{text}（#{r['id']}）")
    return lines


def balance_status(data: dict | None) -> str | None:
    """DeepSeek の残高（/user/balance の結果）を、bot のステータスの文にする（英語）。取れていなければ None。"""
    infos = (data or {}).get("balance_infos") or []
    if not infos:
        return None
    info = next((b for b in infos if b.get("currency") == "USD"), infos[0])
    try:
        total = float(info.get("total_balance") or 0)
    except (TypeError, ValueError):
        return None
    money = f"${total:.2f}" if info.get("currency") == "USD" else f"{total:.2f} {info.get('currency')}"
    return f"Balance: {money}"


def describe_api_error(e: Exception) -> str:
    if isinstance(e, APIStatusError):
        reasons = {
            401: "API Key が正しくありません。",
            402: "DeepSeek の残高が足りません。",
            429: "リクエストが多すぎます。少し待ってから送ってください。",
        }
        return f"エラーが起きました（{e.status_code}）。{reasons.get(e.status_code, 'しばらくしてからもう一度試してください。')}"
    if isinstance(e, EmptyResponse):
        return "エラーが起きました。DeepSeek から中身のない応答が続きました。少し待ってからもう一度送ってください。"
    return "エラーが起きました。DeepSeek API に接続できませんでした。"


def message_text(message: discord.Message) -> str:
    """記録する本文。メンションは @名前 にし、添付ファイルやスタンプは名前を書き添える。"""
    text = message.clean_content.strip()
    extras = [f"[添付: {a.filename}]" for a in message.attachments]
    extras += [f"[スタンプ: {s.name}]" for s in message.stickers]
    return "\n".join([text, *extras]).strip()


def image_list(message: discord.Message) -> list[tuple[str, str]]:
    """発言に付いた画像の (URL, MIME タイプ)。"""
    return [
        (a.url, (a.content_type or "").split(";")[0]) for a in message.attachments
        if (a.content_type or "").split(";")[0] in IMAGE_TYPES
    ]
