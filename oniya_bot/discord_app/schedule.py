"""定期処理: リマインダー・タスク・予定の通知、適時開示の取り込み、夜の記憶の整理、残高の表示。"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta

import discord
from discord.ext import tasks
from openai import OpenAIError

from oniya_bot.config import (
    APP_LOG_DAYS,
    BALANCE_STATUS_MIN,
    LOG_RETENTION_DAYS,
    MEMORY_TIDY_HOUR,
    QUIET_HOURS,
    TDNET_POLL_MIN,
    USAGE_DAYS,
)
from oniya_bot.dashboard import applog
from oniya_bot.discord_app import mentions
from oniya_bot.discord_app.mentions import TASK_MENTIONS
from oniya_bot.discord_app.text import balance_status, describe_api_error
from oniya_bot.stocks.market import ALERT_TAGS
from oniya_bot.storage.models import Rule
from oniya_bot.tools.context import ToolContext
from oniya_bot.tools.crosses import add_missing_changes
from oniya_bot.tools.definitions import FOLLOWUPS_ENABLED

log = logging.getLogger("oniya-bot")

LATE_NOTICE_SEC = 300  # これより遅れて送るリマインダーには「遅れて送った」と書く
MEMORY_TIDY_LOOKBACK_SEC = 26 * 3600
TDNET_HOURS = (7, 24)  # 取り込む時間帯（時）。開示はほとんどこの時間に出る
ALERT_MAX_AGE_SEC = 3 * 3600  # これより古い開示は、新しく取り込んでも知らせない（初回の取り込みで大量に送らないため）
# 頻度ごとの1日の上限（サーバー全体, 1人あたり）。頻度はサーバーごとに持つ（決めていなければ normal）
FOLLOWUP_LIMITS = {"off": (0, 0), "low": (2, 1), "normal": (5, 1), "high": (10, 2)}
FOLLOWUP_EXPIRE_SEC = 2 * 86400  # bot が止まっていたなどで、これより遅れた声かけは送らない


class Schedule:
    """OniyaBot のうち、時刻が来たら動く部分。"""

    # ---- 定期処理 ----
    @tasks.loop(seconds=30)
    async def scheduler(self) -> None:
        now_ts = int(time.time())
        applog.handler.flush_to(self.store)  # ためておいたログを DB に書く（ダッシュボード用）
        # リマインダー・定期投稿
        for row in self.store.due_reminders(now_ts):
            if row["mode"] == "task":
                # 先に次の時刻へ進めてから、別に動かす（実行に数十秒かかっても、他のリマインダーを遅らせない）
                self.store.finish_reminder(row)
                job = asyncio.create_task(self.run_task(dict(row), now_ts))
                self.running_tasks.add(job)
                job.add_done_callback(self.running_tasks.discard)
                continue
            prefix = f"<@{row['user_id']}> " if row["mention_user"] else ""
            late = "（bot が止まっていたため遅れて送っています）\n" if now_ts - row["due_at"] > LATE_NOTICE_SEC else ""
            label = "定期投稿" if row["rule"] else "リマインダー"
            try:
                await self.send_to(row["channel_id"], f"{prefix}⏰ {label}: {row['text']}\n{late}".strip())
                self.store.record_run(row["id"], "投稿した")
            except discord.DiscordException as e:
                log.exception("リマインダー %s を送れませんでした", row["id"])
                self.store.record_run(row["id"], f"失敗: 送信できなかった（{e}）")
            self.store.finish_reminder(row)
        # 予定の事前通知
        for ev in self.store.events_to_notify(now_ts):
            mins = max(0, (ev["start_at"] - now_ts) // 60)
            when = "まもなく" if mins == 0 else f"{mins}分後"
            place = f"（場所: {ev['location']}）" if ev["location"] else ""
            try:
                await self.send_to(
                    ev["channel_id"], f"📅 予定「{ev['title']}」が{when}（{self.store.fmt(ev['start_at'])}）に始まります{place}"
                )
            except discord.DiscordException:
                log.exception("予定 %s の通知を送れませんでした", ev["id"])
            self.store.mark_event_notified(ev["id"])
        # 気にかけていたことの声かけ
        for row in self.store.due_followups(now_ts) if FOLLOWUPS_ENABLED else ():
            await self.send_followup(row, now_ts)
        # 夜に1回、覚えていることを整理する
        now = self.store.now()
        if now.hour == MEMORY_TIDY_HOUR and self.memory_tidy_day != now.date():
            self.memory_tidy_day = now.date()
            job = asyncio.create_task(self.tidy_memories(now_ts))
            self.running_tasks.add(job)
            job.add_done_callback(self.running_tasks.discard)
        # 時間切れになった会話を終える
        for channel_id, state in list(self.channels.items()):
            if state.session_start is not None and not state.is_active() and not state.lock.locked():
                async with state.lock:
                    await self.end_conversation(state, channel_id)

    async def run_task(self, row: dict, now_ts: int) -> None:
        """schedule_task で登録した予定を、関数を使って実行し、結果を投稿する。"""
        gid, uid = row["guild_id"], row["user_id"]
        people = self.store.get_people(gid, [uid])
        owner = people[0]["name"] if people else "頼んだ人"
        ctx = ToolContext(
            guild_id=gid, channel_id=row["channel_id"], user_id=uid, user_name=owner,
            participants={owner: uid}, in_task=True,
        )
        repeat = Rule.from_json(row["rule"]).describe() if row["rule"] else "なし（1回だけ）"
        prefix = f"<@{uid}> " if row["mention_user"] else ""
        log.info("タスク %s を実行します: %s", row["id"], row["text"][:100])
        result = "投稿した"
        try:
            text = await self.deepseek.run_task(
                ctx, instruction=row["text"], owner=owner, registered_at=row["created_at"], repeat=repeat,
            )
        except OpenAIError as e:
            log.exception("タスク %s の実行に失敗しました", row["id"])
            text = f"頼まれていた予定（{row['text'][:50]}）を実行できませんでした。{describe_api_error(e)}"
            text = add_missing_changes(text, ctx.cross_changes)  # 失敗する前に変えた記録も知らせる
            result = f"失敗: DeepSeek のエラー（{e.__class__.__name__}）"
        except Exception as e:  # 想定外のエラーはログと実行の記録に残す（チャンネルには投稿しない）
            log.exception("タスク %s の実行中に想定外のエラーが起きました", row["id"])
            self.store.record_run(row["id"], f"失敗: {e.__class__.__name__}: {e}", now_ts)
            return
        if text is None:
            log.info("タスク %s は投稿することがありませんでした", row["id"])
            self.store.record_run(row["id"], "投稿なし（指示どおり、知らせることがなかった）", now_ts)
            return
        late = "\n（bot が止まっていたため遅れて実行しています）" if now_ts - row["due_at"] > LATE_NOTICE_SEC else ""
        try:
            await self.send_to(row["channel_id"], prefix + mentions.quote(text) + late, allowed=TASK_MENTIONS)
        except discord.DiscordException as e:
            log.exception("タスク %s の結果を送れませんでした", row["id"])
            result = f"失敗: 結果を送信できなかった（{e}）"
        self.store.record_run(row["id"], result, now_ts)

    async def tidy_memories(self, now_ts: int) -> None:
        """前の日から記憶が増えたサーバー・DM だけ、覚えていることの重複と食い違いを片づける。"""
        for gid in [*(g.id for g in self.guilds), *self.store.dm_spaces()]:
            facts = self.store.list_memories(gid, "fact", 1000)
            if not any(m["created_at"] > now_ts - MEMORY_TIDY_LOOKBACK_SEC for m in facts):
                continue
            try:
                done = await self.deepseek.tidy_memories(gid)
            except Exception:  # 整理できなくても記憶はそのまま残るので、ログだけ残す
                log.exception("記憶の整理に失敗しました guild=%s", gid)
                continue
            log.info("記憶の整理 guild=%s 件数=%d 変えた=%d", gid, len(facts), len(done))

    def _quiet_until(self, now: datetime) -> datetime | None:
        """今が声をかけない時間帯なら、その終わりの日時を返す。"""
        start, end = QUIET_HOURS
        h = now.hour
        quiet = start <= h < end if start <= end else (h >= start or h < end)
        if not quiet:
            return None
        until = now.replace(hour=end, minute=0, second=0, microsecond=0)
        return until if until > now else until + timedelta(days=1)

    async def send_followup(self, row, now_ts: int) -> None:  # row は followups の1行
        fid, gid, uid = row["id"], row["guild_id"], row["user_id"]
        level = self.store.get_followup_level(gid)
        if level == "off" or not self.store.wants_followups(gid, uid):
            self.store.finish_followup(fid, "skipped")
            return
        if now_ts - row["check_at"] > FOLLOWUP_EXPIRE_SEC:
            self.store.finish_followup(fid, "expired")
            return
        now = self.store.now()
        quiet_end = self._quiet_until(now)
        if quiet_end is not None:
            self.store.postpone_followup(fid, int(quiet_end.timestamp()))
            return
        if self.store.is_muted(gid):  # /mute で黙っている間は、声かけも後に回す
            self.store.postpone_followup(fid, now_ts + 3600)
            return
        # 1日の上限に達していたら、翌日の朝に回す
        day_start = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        guild_cap, person_cap = FOLLOWUP_LIMITS.get(level, FOLLOWUP_LIMITS["normal"])
        if (self.store.sent_followups_since(gid, day_start) >= guild_cap
                or self.store.sent_followups_since(gid, day_start, uid) >= person_cap):
            tomorrow = now.replace(hour=QUIET_HOURS[1], minute=0, second=0, microsecond=0) + timedelta(days=1)
            self.store.postpone_followup(fid, int(tomorrow.timestamp()))
            return
        state = self.state(row["channel_id"], gid)
        if state.lock.locked():
            return  # そのチャンネルで返事を作っている最中なら、次の回に回す
        ctx = ToolContext(
            guild_id=gid, channel_id=row["channel_id"], user_id=uid, user_name=row["user_name"],
            participants={row["user_name"]: uid},
        )
        try:
            text = await self.deepseek.checkin(
                ctx, name=row["user_name"], topic=row["topic"], context=row["context"],
                registered_at=row["created_at"],
                since_lines=self.store.messages_by(row["channel_id"], uid, row["created_at"]),
            )
        except OpenAIError:
            log.exception("声かけ %s の文章を作れませんでした", fid)
            self.store.postpone_followup(fid, now_ts + 1800)
            return
        if text is None:
            self.store.finish_followup(fid, "skipped")
            log.info("声かけ %s（%s）は不要と判断しました", fid, row["topic"])
            return
        try:
            await self.send_to(row["channel_id"], f"<@{uid}> {text}")
        except discord.DiscordException:
            log.exception("声かけ %s を送れませんでした", fid)
            self.store.finish_followup(fid, "skipped")
            return
        self.store.finish_followup(fid, "sent")
        state.extend(now_ts)  # 返信しなくても答えられるよう、そのチャンネルを会話中にする
        log.info("声かけ %s を送りました: %s", fid, row["topic"])

    @tasks.loop(minutes=max(1, TDNET_POLL_MIN))
    async def tdnet_poller(self) -> None:
        """TDnet の今日の適時開示を取り込み、監視銘柄・保有中の優待の銘柄の重要な開示を知らせる。"""
        now = self.store.now()
        first = self.store.latest_disclosure_time() is None
        if not first and not (TDNET_HOURS[0] <= now.hour < TDNET_HOURS[1]):
            return
        days = [now.date()] + ([now.date() - timedelta(days=1)] if first or now.hour < TDNET_HOURS[0] + 1 else [])
        market = self.deepseek.tools.market
        fetched = []
        for day in days:
            try:
                fetched += await market.fetch_tdnet_day(day)
            except Exception:
                log.exception("TDnet の取り込みに失敗しました day=%s", day)
        new = self.store.add_disclosures(fetched)
        if new:
            log.info("適時開示を %d 件取り込みました", len(new))
        await self.alert_disclosures([d for d in new if time.time() - d.published_at < ALERT_MAX_AGE_SEC])

    async def alert_disclosures(self, items: list) -> None:
        # (guild_id, user_id) ごとにまとめて、サーバーの知らせの送り先に送る
        per_user: dict[tuple[int, int], list[str]] = {}
        for d in items:
            tags = [t for t in d.tags if t in ALERT_TAGS]
            if not tags:
                continue
            for guild_id, user_id, why in self.store.interested_users(d.code):
                line = f"- {d.code} {d.company}【{'・'.join(tags)}】{d.title}（{why}）\n  <{d.url}>"
                per_user.setdefault((guild_id, user_id), []).append(line)
        for (guild_id, user_id), lines in per_user.items():
            channel = self.store.home_channel(guild_id)
            if channel is None:
                log.warning("知らせの送り先がないため、開示の知らせを送れません guild=%s", guild_id)
                continue
            try:
                await self.send_to(channel, f"<@{user_id}> 📰 気にしている銘柄に適時開示が出ました\n" + "\n".join(lines))
            except discord.DiscordException:
                log.exception("開示の知らせを送れませんでした")

    @tasks.loop(hours=24)
    async def pruner(self) -> None:
        removed = self.store.prune_messages(int(time.time()) - LOG_RETENTION_DAYS * 86400)
        if removed:
            log.info("古い発言の記録を %d 件削除しました", removed)
        self.store.prune_logs(time.time() - APP_LOG_DAYS * 86400)
        self.store.prune_usage(int(time.time()) - USAGE_DAYS * 86400)

    @tasks.loop(minutes=max(1, BALANCE_STATUS_MIN))
    async def balance_status_loop(self) -> None:
        """bot のステータス（プロフィールの「アクティビティ」）に DeepSeek の残高を出す。変わったときだけ更新する。"""
        text = balance_status(await self.deepseek.balance())
        if text and text != self.status_text:
            await self.change_presence(activity=discord.CustomActivity(name=text))
            self.status_text = text
            log.info("ステータスを更新しました: %s", text)

    @balance_status_loop.error
    async def balance_status_error(self, error: BaseException) -> None:
        log.warning("ステータスを更新できませんでした: %s", error)

    @scheduler.before_loop
    async def before_scheduler(self) -> None:
        await self.wait_until_ready()
        if BALANCE_STATUS_MIN > 0 and not self.balance_status_loop.is_running():
            self.balance_status_loop.start()
        if not self.pruner.is_running():
            self.pruner.start()
        if TDNET_POLL_MIN > 0 and not self.tdnet_poller.is_running():
            self.tdnet_poller.start()

    @scheduler.error
    async def scheduler_error(self, error: BaseException) -> None:
        log.exception("定期処理でエラーが起きました", exc_info=error)
        self.scheduler.restart()
