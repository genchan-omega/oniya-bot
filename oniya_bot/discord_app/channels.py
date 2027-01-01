"""関数（oniya_bot/tools/channels.py）から Discord のチャンネルを読む口。"""

from __future__ import annotations

import time
from datetime import datetime
from typing import TYPE_CHECKING

import discord

from oniya_bot.config import TZ
from oniya_bot.discord_app.text import image_list
from oniya_bot.storage.models import LoggedMessage

if TYPE_CHECKING:
    from oniya_bot.discord_app.client import OniyaBot


class DiscordChannels:
    """tools.ChannelSource の実装。bot と、頼んだ本人の両方が読めるチャンネルだけを扱う。"""

    MEMBER_CACHE_SEC = 300

    def __init__(self, bot: "OniyaBot") -> None:
        self.bot = bot
        self.members: dict[tuple[int, int], tuple[float, discord.Member]] = {}

    async def _member(self, guild: discord.Guild, user_id: int) -> discord.Member | None:
        hit = self.members.get((guild.id, user_id))
        if hit and time.monotonic() - hit[0] < self.MEMBER_CACHE_SEC:
            return hit[1]
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.DiscordException:
                return None
        self.members[(guild.id, user_id)] = (time.monotonic(), member)
        return member

    async def _server_names(self, guild: discord.Guild | None, raw: list[discord.Message]) -> dict[int, str]:
        """過去の発言の書き手の、このサーバーでの表示名（ニックネーム）。

        API で取った過去の発言の書き手は、サーバーのニックネームを持たない（Discord 全体の表示名になる）。
        そのままだと、会話では「かずき」と呼ばれている人が「あずき」と出て、名前から誰か分からなくなる（2026-12-16）。
        書き手ごとにメンバーを引き直して、ニックネームに揃える。見えた名前は記録（クロス・優待など）の表示名にも反映する。"""
        if guild is None:
            return {}
        out: dict[int, str] = {}
        for uid in {m.author.id for m in raw if not m.author.bot and not isinstance(m.author, discord.Member)}:
            member = await self._member(guild, uid)
            if member is not None:
                out[uid] = member.display_name
                self.bot.store.touch_person(guild.id, uid, member.display_name)
        return out

    async def readable_channels(self, guild_id: int, user_id: int) -> list[dict]:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return []
        member = await self._member(guild, user_id)
        if member is None:
            return []
        out = []
        for ch in [*guild.text_channels, *guild.threads]:
            mine, theirs = ch.permissions_for(guild.me), ch.permissions_for(member)
            if mine.view_channel and mine.read_message_history and theirs.view_channel and theirs.read_message_history:
                parent = getattr(ch, "parent", None)
                category = getattr(ch, "category", None) or getattr(parent, "category", None)
                out.append({
                    "id": ch.id,
                    "name": f"{parent.name}/{ch.name}" if isinstance(ch, discord.Thread) and parent else ch.name,
                    "category": category.name if category else None,
                    "type": "thread" if isinstance(ch, discord.Thread) else "text",
                })
        return out

    async def history(
        self, channel_id: int, *, after: int | None, limit: int, image_budget: int = 0,
    ) -> tuple[list[LoggedMessage], dict[str, int]]:
        """発言を古い順に返す。画像付きの発言は書き起こしを本文に足す（未読の画像は image_budget 件まで読む）。"""
        channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        after_dt = datetime.fromtimestamp(after, tz=TZ) if after else None
        types = (discord.MessageType.default, discord.MessageType.reply)
        raw = [
            m async for m in channel.history(limit=limit, after=after_dt, oldest_first=False)  # type: ignore[union-attr]
            if m.type in types
        ]
        raw.reverse()
        images = {m.id: image_list(m) for m in raw}
        images = {k: v for k, v in images.items() if v}
        known = self.bot.store.image_texts(list(images))
        todo = [mid for mid in images if mid not in known] if self.bot.vision.enabled else []
        stats = {"画像付きの発言": len(images), "読み取り済み": len(known), "今回読んだ": 0}
        if todo and image_budget > 0:
            got = await self.bot.read_image_batch({mid: images[mid] for mid in todo[-image_budget:]}, channel_id)
            known.update(got)
            stats["今回読んだ"] = len(got)
            stats["読み取り済み"] = len(known)
        stats["未読"] = len(images) - len(known)
        names = await self._server_names(getattr(channel, "guild", None), raw)
        msgs = []
        for m in raw:
            item = self.bot.to_logged(m)
            item.author_name = names.get(m.author.id, item.author_name)
            if m.id in known and "[画像の内容]" not in item.content:
                item.content = (item.content + "\n[画像の内容]\n" + known[m.id]).strip()
            msgs.append(item)
        return msgs, stats
