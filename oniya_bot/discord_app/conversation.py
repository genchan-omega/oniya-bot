"""会話: 発言の記録、返事をする相手かの見分け、返事を作って送るまで、会話の終わりの要約。"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

import discord
from openai import OpenAIError

from oniya_bot.ai.planning import Plan
from oniya_bot.ai.transcript import BURST_GAP, history_window
from oniya_bot.config import CONTEXT_KEEP, CONTEXT_MAX, CONVERSATION_TIMEOUT
from oniya_bot.discord_app import mentions
from oniya_bot.discord_app.mentions import NO_MENTIONS
from oniya_bot.discord_app.text import describe_api_error, message_text, space_of, split_message
from oniya_bot.storage.models import LoggedMessage
from oniya_bot.tools.context import ToolContext

log = logging.getLogger("oniya-bot")

REPLY_STORE_CHARS = 300  # 返信先の本文として記録する最大文字数
BURST_RETRIES = 2  # 返事を作っている間に同じ人の続きが来たとき、作り直す回数の上限


@dataclass
class ChannelState:
    guild_id: int
    active_until: float = 0.0
    session_start: int | None = None  # 今の会話が始まった時刻（UNIX 時間）。会話中でなければ None
    history_from: int | None = None  # DeepSeek に渡す履歴の最初の発言の ID
    thinking: bool = False  # 今の会話で thinking を使ったか。使ったら、会話が終わるまでオンのままにする（generate()）
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # 前の発言への返事にまとめて答えた発言の ID（その発言の順番が来ても、もう一度は返事をしない）
    answered: set[int] = field(default_factory=set)

    def is_active(self) -> bool:
        return time.monotonic() < self.active_until

    def extend(self, started_at: int) -> None:
        if self.session_start is None:
            self.session_start = started_at
        self.active_until = time.monotonic() + CONVERSATION_TIMEOUT


class Conversation:
    """OniyaBot のうち、会話の部分。"""

    # ---- 発言の記録 ----
    def to_logged(self, message: discord.Message) -> LoggedMessage:
        reply_author = reply_content = None
        ref = message.reference.resolved if message.reference else None
        if isinstance(ref, discord.Message):
            reply_author = ref.author.display_name
            reply_content = message_text(ref)[:REPLY_STORE_CHARS]
        elif message.reference is not None and message.type == discord.MessageType.reply:
            reply_author, reply_content = "不明", "（削除されたか、読み込めない発言）"
        return LoggedMessage(
            id=message.id,
            guild_id=space_of(message),
            channel_id=message.channel.id,
            author_id=message.author.id,
            author_name=message.author.display_name,
            is_bot=message.author.bot,
            is_self=self.user is not None and message.author.id == self.user.id,
            content=message_text(message),
            reply_author=reply_author,
            reply_content=reply_content,
            created_at=int(message.created_at.timestamp()),
        )

    async def backfill(self, channel: discord.abc.Messageable, channel_id: int) -> None:
        """起動中に流れた発言を取りこぼさないよう、チャンネルごとに最初の1回だけ直近の発言を読み込む。"""
        if channel_id in self.backfilled:
            return
        self.backfilled.add(channel_id)
        try:
            items = [self.to_logged(m) async for m in channel.history(limit=CONTEXT_MAX)]
        except discord.DiscordException:
            log.exception("過去の発言を読み込めませんでした channel=%s", channel_id)
            return
        added = self.store.log_messages(items)
        log.info("過去の発言を読み込みました channel=%s added=%d", channel_id, added)

    def conversation(self, state: ChannelState, channel_id: int, upto_id: int | None = None) -> list[LoggedMessage]:
        """DeepSeek に渡す履歴（最後が返事をする発言）を返す。履歴の始まりは state に覚えておく。"""
        msgs = self.store.recent_messages(channel_id, CONTEXT_MAX + 10)
        if upto_id is not None:  # 返事をする発言より後の発言は含めない
            msgs = [m for m in msgs if m.id <= upto_id]
        window, state.history_from = history_window(msgs, state.history_from, CONTEXT_MAX, CONTEXT_KEEP)
        return window

    # ---- 会話 ----
    def is_addressed(self, message: discord.Message) -> bool:
        """メンションされたか、bot のメッセージへの返信か。"""
        assert self.user is not None
        if self.user in message.mentions:
            return True
        ref = message.reference.resolved if message.reference else None
        return isinstance(ref, discord.Message) and ref.author.id == self.user.id

    def aimed_at_others(self, message: discord.Message) -> bool:
        """bot 以外の人へのメンションか、bot 以外の人の発言への返信か（他の人に向けた発言）。"""
        assert self.user is not None
        others = {self.user.id, message.author.id}
        if any(u.id not in others for u in message.mentions):
            return True
        ref = message.reference.resolved if message.reference else None
        return isinstance(ref, discord.Message) and ref.author.id not in others

    def calls_name(self, message: discord.Message) -> bool:
        """メンションはないが、bot の名前（人格の名前や Discord 上の表示名）が書かれているか。"""
        assert self.user is not None
        names = {self.deepseek.name, self.user.name, self.user.display_name}
        me = message.guild.me if message.guild else None
        if me is not None:
            names.add(me.display_name)
        text = message_text(message).casefold()
        return any(n and n.casefold() in text for n in names)

    def newer_human_message(self, channel_id: int, message_id: int) -> bool:
        """この発言より後に、人の発言が来ているか。"""
        return any(m.id > message_id and not m.is_bot for m in self.store.recent_messages(channel_id, 10))

    async def generate(
        self, state: ChannelState, conversation: list[LoggedMessage], ctx: ToolContext, plan: Plan | None = None,
    ) -> str:
        try:
            plan = plan or await self.deepseek.plan(conversation)
            # thinking のオンとオフではキャッシュが別になり、切り替えるたびに会話の履歴を割引なしで送り直すことになる。
            # 考える分の出力より高くつくので、一度オンにした会話はオンのまま続ける
            if state.thinking and not plan.think:
                plan.think, plan.why = True, "会話の途中なのでオンのまま"
            text = await self.deepseek.answer(conversation, ctx, plan=plan)
            state.thinking = plan.think  # 前の答えへの指摘などで、answer() がオンにすることもある
        except OpenAIError as e:
            log.exception("DeepSeek API の呼び出しに失敗しました")
            return describe_api_error(e)
        state.extend(conversation[-1].created_at if conversation else int(time.time()))
        return text

    def burst_after(self, channel_id: int, message_id: int, author_id: int) -> list[int]:
        """この発言の後に、同じ人が続けて書いた発言の ID（間に他の人・bot の発言が入ったら、そこまで）。"""
        newer = [m for m in self.store.recent_messages(channel_id, 20) if m.id > message_id]
        out, last_at = [], None
        for m in newer:
            if m.is_bot or m.author_id != author_id or (last_at is not None and m.created_at - last_at > BURST_GAP):
                break
            out.append(m.id)
            last_at = m.created_at
        return out

    async def respond(self, message: discord.Message, state: ChannelState, plan: Plan | None = None) -> None:
        channel = message.channel
        target = message.id
        for attempt in range(BURST_RETRIES + 1):
            # 返事を作り始める前に、同じ人が続けて書いた発言があれば、まとめて答える（会話の最後をそこまで伸ばす）
            more = self.burst_after(channel.id, target, message.author.id)
            if more:
                if len(state.answered) > 200:  # 順番が来なかった発言の ID が溜まり続けないように
                    state.answered.clear()
                state.answered.update(more)
                target = more[-1]
            conversation = self.conversation(state, channel.id, target)
            ctx = ToolContext(
                guild_id=state.guild_id, channel_id=channel.id,
                user_id=message.author.id, user_name=message.author.display_name,
                participants={m.author_name: m.author_id for m in conversation if not m.is_bot},
            )
            async with channel.typing():
                text = await self.generate(state, conversation, ctx, plan)
            # 作っている間に同じ人の続きが来たら、送らずに作り直して1つの返事にする。
            # ただし、予定の登録や記録をした返事は作り直さない（同じ登録を2回しないため）
            late = self.burst_after(channel.id, target, message.author.id)
            if not late or ctx.recorded or ctx.scheduled or attempt == BURST_RETRIES:
                break
            log.info("返事を作っている間に同じ人の続きが来たため、まとめて作り直します channel=%s 件数=%d", channel.id, len(late))
        if self.store.is_muted(state.guild_id):
            log.info("返事を作っている間に /mute されたため、送りません channel=%s", channel.id)
            return
        chunks = split_message(mentions.quote(text))  # @everyone は `…` で囲み、メンションの見た目にもしない
        # 返事をする発言がチャンネルの最新なら、どれへの返事か明らかなので返信を付けずに送る。
        # 考えている間に別の発言が来ていたら、どれへの返事か分かるように返信で送る。
        # 送った発言は on_message で記録される
        if getattr(channel, "last_message_id", None) == target:
            await channel.send(chunks[0], allowed_mentions=NO_MENTIONS)
        else:
            await channel.get_partial_message(target).reply(chunks[0], mention_author=False, allowed_mentions=NO_MENTIONS)
        for chunk in chunks[1:]:
            if self.store.is_muted(state.guild_id):  # 長い返事を分けて送っている途中でも止める
                return
            await channel.send(chunk, allowed_mentions=NO_MENTIONS)

    async def end_conversation(self, state: ChannelState, channel_id: int) -> None:
        """会話を終え、内容を要約して記憶に残す。"""
        start, state.session_start = state.session_start, None
        state.active_until = 0.0
        state.thinking = False
        if start is None:
            return
        session = self.store.recent_messages(channel_id, 80, since=start)
        if not any(m.is_self for m in session):
            return
        try:
            summary = await self.deepseek.summarize(session)
        except OpenAIError:
            log.exception("会話の要約に失敗しました")
            return
        if summary:
            self.store.add_memory(state.guild_id, "summary", summary, None)
        log.info("会話を終了しました channel=%s summary=%s", channel_id, summary)
        await self.update_notes(state.guild_id, session)

    async def forget_conversation(self, state: ChannelState, channel_id: int, upto_id: int) -> None:
        """チャンネルのこれまでの会話を忘れ、最初から始める。要約も残さない。長期の記憶には触らない。"""
        async with state.lock:  # 作っている途中の返事があれば、終わるのを待つ
            self.store.forget_channel(state.guild_id, channel_id, upto_id)
            state.active_until, state.session_start, state.history_from, state.thinking = 0.0, None, None, False
            state.answered.clear()

    async def update_notes(self, guild_id: int, session: list[LoggedMessage]) -> None:
        """会話に参加した人（bot を除く）の人物ノートを書き直す。"""
        names = {m.author_id: m.author_name for m in session if not m.is_bot}
        rows = {r["user_id"]: r["note"] for r in self.store.get_people(guild_id, list(names))}
        people = {uid: (name, rows.get(uid)) for uid, name in names.items()}
        try:
            updated = await self.deepseek.update_notes(session, people)
        except OpenAIError:
            log.exception("人物ノートの更新に失敗しました")
            return
        for uid, note in updated.items():
            self.store.set_note(guild_id, uid, names[uid], note)
        if updated:
            log.info("人物ノートを更新しました: %s", ", ".join(names[u] for u in updated))
