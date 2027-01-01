"""Discord につながる bot の本体。会話・報告の記録・定期処理は、それぞれのファイルに分けてある。"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date

import aiohttp
import discord
from discord import app_commands

from oniya_bot.ai.llm import DeepSeek
from oniya_bot.ai.vision import Vision
from oniya_bot.config import ADMIN_USER_IDS
from oniya_bot.dashboard import applog
from oniya_bot.dashboard.server import Dashboard, enabled as dashboard_enabled
from oniya_bot.discord_app.channels import DiscordChannels
from oniya_bot.discord_app.conversation import ChannelState, Conversation
from oniya_bot.discord_app.reports import Reports
from oniya_bot.discord_app.schedule import Schedule
from oniya_bot.discord_app.text import split_message
from oniya_bot.storage.store import Store

log = logging.getLogger("oniya-bot")

intents = discord.Intents.default()
intents.message_content = True  # Developer Portal で Message Content Intent をオンにする必要がある


class OniyaBot(Conversation, Reports, Schedule, discord.Client):
    def __init__(self, deepseek: DeepSeek, store: Store, vision: Vision) -> None:
        # 既定（リマインダー・定期投稿など、頼まれて送る投稿）は @everyone・ロール・人へのメンションを許す。
        # 会話の返事とコマンドの返事は NO_MENTIONS、タスクの結果は TASK_MENTIONS で送る
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions(everyone=True, roles=True))
        self.tree = app_commands.CommandTree(self)
        self.deepseek = deepseek
        self.store = store
        self.vision = vision
        self.image_text: dict[int, str | None] = {}  # 読み取った画像の書き起こし（発言 ID ごと。同じ画像を2回読まない）
        self.channels: dict[int, ChannelState] = {}
        self.backfilled: set[int] = set()  # 起動後に過去の発言を読み込んだチャンネル
        self.running_tasks: set[asyncio.Task] = set()  # 実行中のタスク（schedule_task で登録した予定）
        self.memory_tidy_day: date | None = None  # 記憶の整理をした日（1日1回にする）
        self.started_at = time.time()
        self.deepseek.tools.channels = DiscordChannels(self)
        self.web: Dashboard | None = None
        self.status_text: str | None = None  # 今出しているステータス（DeepSeek の残高）
        self.update_lock = asyncio.Lock()  # /update を同時に2つ動かさない
        self.restart_requested = False  # /update で更新したら、終了後に起動し直す

    async def is_admin(self, user: discord.abc.User) -> bool:
        """/mute・/unmute・/reminders 以外のスラッシュコマンドを使える人: ADMIN_USER_IDS に書いた人と、Discord のアプリの持ち主（チームならそのメンバー）。"""
        if user.id in ADMIN_USER_IDS:
            return True
        app = await self.application_info()
        if app.team:
            return any(m.id == user.id for m in app.team.members)
        return app.owner.id == user.id

    def state(self, channel_id: int, guild_id: int) -> ChannelState:
        return self.channels.setdefault(channel_id, ChannelState(guild_id=guild_id))

    async def setup_hook(self) -> None:
        # スラッシュコマンドを Discord に登録する（全サーバーへの反映には最大1時間ほどかかることがある）
        synced = await self.tree.sync()
        # Discord のアプリに反映されないときは、ここに出たコマンド名と見比べる（アプリは Ctrl+R / Cmd+R で再読み込み）
        log.info("スラッシュコマンドを登録しました: %s", ", ".join("/" + c.name for c in synced))
        self.scheduler.start()
        if dashboard_enabled():
            self.web = Dashboard(self)
            await self.web.start()

    async def close(self) -> None:
        if self.web is not None:
            await self.web.stop()
        applog.handler.flush_to(self.store)
        await self.deepseek.tools.close()
        await super().close()

    async def announce_back(self, note: dict) -> None:
        """/update を打った本人にだけ見える返事（ephemeral）で、戻ってきたことを知らせる。

        /update の interaction のトークン（15分有効）で、Discord の followup の Webhook に送る。
        """
        took = max(0, int(time.time()) - int(note.get("at", 0)))
        if note.get("old") and note.get("new") and note["old"] != note["new"]:
            text = f"戻ったぞ。`{note['old']}` → `{note['new']}` で動いてる（再起動に{took}秒）"
        else:
            text = f"再起動して戻ったぞ（{took}秒）"
        app_id, token = note.get("application_id"), note.get("token")
        if not (app_id and token):
            return
        url = f"https://discord.com/api/v10/webhooks/{int(app_id)}/{token}"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
                async with s.post(url, json={"content": text, "flags": 64}) as r:  # 64 = 本人にだけ見える
                    if r.status >= 300:
                        log.warning("再起動の知らせを送れませんでした: HTTP %s", r.status)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            log.exception("再起動の知らせを送れませんでした")

    def can_speak(self, channel: discord.abc.Messageable) -> bool:
        """そのチャンネルに bot が発言できるか（権限のないチャンネルでは返事の判定もしない）。"""
        guild = getattr(channel, "guild", None)
        if guild is None:
            return True
        perms = channel.permissions_for(guild.me)  # type: ignore[union-attr]
        return perms.send_messages and perms.view_channel

    async def send_to(self, channel_id: int, text: str, *, allowed: discord.AllowedMentions | None = None) -> None:
        """チャンネルに投稿する。allowed を省くと、bot の既定（@everyone・ロール・人を許す）で送る。"""
        channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        for chunk in split_message(text):
            if allowed is None:
                await channel.send(chunk)  # type: ignore[union-attr]
            else:
                await channel.send(chunk, allowed_mentions=allowed)  # type: ignore[union-attr]
