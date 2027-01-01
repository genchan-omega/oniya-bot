"""Discord から届く出来事の受け口。発言が届いたら、記録し、返事をするかを決める。"""

from __future__ import annotations

import asyncio
import logging

import discord
from openai import OpenAIError

from oniya_bot import updater
from oniya_bot.config import JUDGE_DELAY, REPLY_MODE, RESTART_NOTE
from oniya_bot.discord_app.client import OniyaBot
from oniya_bot.discord_app.text import message_text, space_of

log = logging.getLogger("oniya-bot")


def register_events(bot: OniyaBot) -> None:
    """Discord から届く出来事（起動・発言・編集・削除）の受け口を bot に付ける。"""
    store, deepseek = bot.store, bot.deepseek

    @bot.event
    async def on_ready() -> None:
        log.info(
            "ログインしました: %s (id=%s) model=%s profile=%s",
            bot.user, bot.user.id if bot.user else "?", deepseek.cfg.model, deepseek.name,
        )
        # /update で再起動したなら、/update を打ったチャンネルで戻ってきたことを知らせる
        note = updater.pop_restart_note(RESTART_NOTE)
        if note:
            await bot.announce_back(note)

    @bot.event
    async def on_message(message: discord.Message) -> None:
        if bot.user is None:
            return
        # 自分や他の bot の発言も含めて、全て記録する
        if message.type in (discord.MessageType.default, discord.MessageType.reply, discord.MessageType.chat_input_command):
            store.log_message(bot.to_logged(message))
            if not message.author.bot:
                store.touch_person(space_of(message), message.author.id, message.author.display_name)
        if message.author.bot or not message_text(message):
            return
        if message.guild and store.is_benefit_report_channel(message.channel.id):
            # 優待の報告は、返事とは別に読み取って登録する（発言できないチャンネルでもよい）
            job = asyncio.create_task(bot.ingest_benefit_report(message))
            bot.running_tasks.add(job)
            job.add_done_callback(bot.running_tasks.discard)
        if not bot.can_speak(message.channel):
            return  # 発言できないチャンネルでは、名前を呼ばれても判定しない（判定の料金がむだになるため）
        if store.is_muted(space_of(message)):
            return  # /mute で黙っている間は、メンションされても返事をしない

        addressed = bot.is_addressed(message)
        if REPLY_MODE == "mention" and not addressed:
            return  # メンション・bot への返信以外には返事をしない（REPLY_MODE=auto で下の判定が動く）
        dm = message.guild is None  # DM の相手は bot だけなので、誰かの名前が書かれていても bot への発言
        if not addressed and not dm and bot.aimed_at_others(message):
            return  # 他の人へのメンション・他の人への返信には、積極的に話すチャンネルでも口を挟まない
        state = bot.state(message.channel.id, space_of(message))
        proactive = store.is_proactive(message.channel.id)
        # メンションも返信もない発言は、次のどれかのときだけ判定する。それ以外は返事をしない
        #   - 積極的に話すチャンネル（channel_settings の proactive）
        #   - 会話中（bot の最後の返事から CONVERSATION_TIMEOUT 秒以内）
        #   - bot の名前が書かれている
        # DM の会話の始まりは、メンションがなくても判定せずに返事をする（続けて書かれる発言は、下と同じように待ってまとめる）
        opening = dm and not state.is_active()
        if not addressed and not (opening or proactive or state.is_active() or bot.calls_name(message)):
            return

        # 名前で呼ばれた発言は待たずに判定する。それ以外は、続けて書かれる発言をまとめるため少し待つ
        named = not addressed and bot.calls_name(message)
        if not addressed and not named:
            await asyncio.sleep(JUDGE_DELAY)
        async with state.lock:
            if message.id in state.answered:
                state.answered.discard(message.id)
                log.info("前の発言とまとめて返事をしたため、この発言には返事をしません message=%s", message.id)
                return
            if store.is_muted(state.guild_id):
                return  # 順番を待っている間に /mute された
            if message.id <= store.forgotten_upto(message.channel.id):
                return  # 順番を待っている間に /reset された
            await bot.backfill(message.channel, message.channel.id)
            if not addressed and not named and bot.newer_human_message(message.channel.id, message.id):
                return  # 後から来た発言の方で、まとめて判定する
            await bot.read_images(message)  # 画像は書き起こして、判定・返事の前に発言の記録へ書き足す
            ref = message.reference.resolved if message.reference else None
            if isinstance(ref, discord.Message):
                await bot.read_images(ref)  # 画像への返信で「これ何？」と聞かれた場合
            if addressed or opening:
                await bot.respond(message, state)
                return
            try:
                reply, end, plan = await bot.deepseek.should_reply(
                    bot.conversation(state, message.channel.id, message.id), proactive=proactive
                )
            except OpenAIError:
                log.exception("返事の要否の判定に失敗しました")
                return
            log.info("判定 channel=%s reply=%s end=%s think=%s 市況=%s", message.channel.id, reply, end, plan.think, plan.market)
            if reply:
                await bot.respond(message, state, plan=plan)
            elif end:
                await bot.end_conversation(state, message.channel.id)

    @bot.event
    async def on_raw_message_edit(payload: discord.RawMessageUpdateEvent) -> None:
        # payload.message は編集後の発言
        if "content" in payload.data:
            store.edit_message(payload.message_id, message_text(payload.message))

    @bot.event
    async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent) -> None:
        store.delete_message(payload.message_id)
