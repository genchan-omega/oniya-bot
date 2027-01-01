"""DeepSeek API を使って返事をする Discord bot。

- bot が読めるチャンネルの発言を SQLite に記録し、返事を作るときはチャンネルの直近の会話を丸ごと渡す
- bot へのメンション（または bot のメッセージへの返信）で会話を始める
- 会話中は、メンションがなくても返事が必要かどうかを判断して返事をする
- 一定時間 bot が返事をしないか、会話が終わったと判断したら会話を終え、内容を要約して記憶する
- Web 検索、過去の発言の検索、リマインダー、定期投稿、予定の管理、長期の記憶、返信スタイルの保存を関数呼び出しで行う
- 会話に出た予定や宣言を「気にかけること」として登録し、その時刻に bot から本人に「どうだった？」と声をかける
- 1人1枚の人物ノートを会話が終わるたびに書き直し、会話に出ている人の分だけ DeepSeek に渡す
- 人格は profiles/<PROFILE>/、共通の決まりは prompts/ のファイルに書く
- 設定値は .env から読み込む（.env.example を参照）
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv
from openai import APIStatusError, OpenAIError

import mentions
from api import EmptyResponse
from llm import BURST_GAP, DeepSeek, LLMConfig, Plan, history_window
from prompts import load_profile
from store import WEEKDAYS_JA, LoggedMessage, Rule, Store, space_id
from market import ALERT_TAGS, normalize_code
from tools import (
    FOLLOWUPS_ENABLED, ToolContext, add_missing_changes, find_cross, same_broker, schedule_benefit_reminders,
)
from vision import IMAGE_TYPES, Vision
import applog
import signals
import updater
import web

load_dotenv()

log = logging.getLogger("oniya-bot")
# 「報告する場」の投稿で、クロスのリマインドを頼んでいるか（頼まれていなければ入れない）

DISCORD_MESSAGE_LIMIT = 2000
LATE_NOTICE_SEC = 300  # これより遅れて送るリマインダーには「遅れて送った」と書く
# 夜に1回、覚えていることの重複と食い違いを片づける時刻（時）。前の日から記憶が増えていないサーバーは何もしない
MEMORY_TIDY_HOUR = int(os.getenv("MEMORY_TIDY_HOUR", "4")) % 24
MEMORY_TIDY_LOOKBACK_SEC = 26 * 3600
REPLY_STORE_CHARS = 300  # 返信先の本文として記録する最大文字数


def _require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        sys.exit(f"環境変数 {name} が設定されていません。.env に値を入れてください（書き方は .env.example を参照）。")
    return value


def _bool_env(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


# 返事を作るときに渡す会話の履歴。キャッシュが効くよう、履歴の始まりを固定したまま新しい発言を後ろに足していき、
# CONTEXT_MAX 件を超えたら新しい CONTEXT_KEEP 件まで一度に減らす。
CONTEXT_MAX = int(os.getenv("CONTEXT_MAX", "60"))
CONTEXT_KEEP = int(os.getenv("CONTEXT_KEEP", "30"))
CONVERSATION_TIMEOUT = int(os.getenv("CONVERSATION_TIMEOUT", "600"))  # 秒
# メンションなしの発言は、続けて書かれるのを少し待ってから判定する（最後の発言にだけ返事をするため）
JUDGE_DELAY = float(os.getenv("JUDGE_DELAY", "1.5"))
BURST_RETRIES = 2  # 返事を作っている間に同じ人の続きが来たとき、作り直す回数の上限
# どの発言に返事をするか。auto: 名前で呼ばれた発言や会話中の発言も判定する（既定） / mention: メンション・bot への返信だけ
REPLY_MODE = os.getenv("REPLY_MODE", "auto").strip().lower()
if REPLY_MODE not in {"mention", "auto"}:
    raise SystemExit(f"REPLY_MODE は mention か auto にしてください（今の値: {REPLY_MODE}）")
# bot のステータスに DeepSeek の残高を出す間隔（分）。0 で出さない。残高はサーバーの誰からも見える
BALANCE_STATUS_MIN = int(os.getenv("BALANCE_STATUS_MIN", "1"))
TDNET_POLL_MIN = int(os.getenv("TDNET_POLL_MIN", "10"))  # TDnet の適時開示を取り込む間隔（分）。0 で取り込まない
TDNET_HOURS = (7, 24)  # 取り込む時間帯（時）。開示はほとんどこの時間に出る
ALERT_MAX_AGE_SEC = 3 * 3600  # これより古い開示は、新しく取り込んでも知らせない（初回の取り込みで大量に送らないため）
LOG_RETENTION_DAYS = int(os.getenv("LOG_RETENTION_DAYS", "180"))  # 発言の記録を残す日数
TZ = ZoneInfo(os.getenv("TZ_NAME", "Asia/Tokyo"))
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
# /update を使える人の Discord のユーザー ID（カンマ区切り）。アプリの持ち主は書かなくても使える
RESTART_NOTE = DATA_DIR / "restart.json"  # /update で再起動する前に書き残すメモ
IMAGE_CONCURRENCY = 3  # チャンネルを読むときに、同時に読む画像の数
IMAGE_MAX_FAILURES = 6  # 画像の読み取りがこの回数続けて失敗したら、残りは読まない（Gemini の回数制限など）
APP_LOG_DAYS = int(os.getenv("APP_LOG_DAYS", "14"))  # ダッシュボード用に DB に残す bot のログの日数
USAGE_DAYS = int(os.getenv("USAGE_DAYS", "400"))  # API の使用量の記録を残す日数
ADMIN_USER_IDS = {int(x) for x in os.getenv("ADMIN_USER_IDS", "").replace(" ", "").split(",") if x.isdigit()}
PROFILE = os.getenv("PROFILE", "oniya")


def _hours_env(name: str, default: str) -> tuple[int, int]:
    start, end = (int(x) for x in os.getenv(name, default).split("-"))
    return start % 24, end % 24


# 会話の返事・コマンドの返事では、本文に「@everyone」や <@…> が入っても誰にも通知しない。2026-12-21 に、
# @everyone の使い方を説明しただけの返事で全員に通知が飛んだため（メンションはリマインドの本文で必要なときだけ）
NO_MENTIONS = discord.AllowedMentions.none()
# タスクの結果は、頼んだ人へのメンション（mention_user）だけ通知する。全員・ロールへは通知しない
TASK_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True)

# 「気にかけること」の声かけ。夜中（QUIET_HOURS の間）は送らず、終わりの時刻まで遅らせる
QUIET_HOURS = _hours_env("QUIET_HOURS", "0-8")
# 頻度ごとの1日の上限（サーバー全体, 1人あたり）。頻度はサーバーごとに /checkin で変えられる
FOLLOWUP_LIMITS = {"off": (0, 0), "low": (2, 1), "normal": (5, 1), "high": (10, 2)}
FOLLOWUP_LEVEL_NAMES = {"off": "オフ", "low": "控えめ", "normal": "普通", "high": "多め"}
FOLLOWUP_EXPIRE_SEC = 2 * 86400  # bot が止まっていたなどで、これより遅れた声かけは送らない


def load_llm_config() -> LLMConfig:
    return LLMConfig(
        model=os.getenv("DEEPSEEK_MODEL", "deepseek-flash"),
        max_tokens=int(os.getenv("MAX_TOKENS", "16384")),
        max_continuations=int(os.getenv("MAX_CONTINUATIONS", "3")),
        reply_max_chars=int(os.getenv("REPLY_MAX_CHARS", "1800")),
        thinking={"true": "on", "1": "on", "yes": "on", "false": "off", "0": "off", "no": "off"}.get(
            os.getenv("THINKING", "auto").strip().lower(), os.getenv("THINKING", "auto").strip().lower()),
        web_search=_bool_env("WEB_SEARCH", True),
    )


def space_of(where: discord.Message | discord.Interaction) -> int:
    """発言・コマンドの場所の、記録を分ける番号（サーバーごと、DM は相手ごと）。"""
    if isinstance(where, discord.Interaction):
        return space_id(where.guild_id, where.channel_id or where.user.id)
    return space_id(where.guild.id if where.guild else None, where.channel.id)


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


intents = discord.Intents.default()
intents.message_content = True  # Developer Portal で Message Content Intent をオンにする必要がある


def image_list(message: discord.Message) -> list[tuple[str, str]]:
    """発言に付いた画像の (URL, MIME タイプ)。"""
    return [
        (a.url, (a.content_type or "").split(";")[0]) for a in message.attachments
        if (a.content_type or "").split(";")[0] in IMAGE_TYPES
    ]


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


class OniyaBot(discord.Client):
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
        self.web: web.Dashboard | None = None
        self.status_text: str | None = None  # 今出しているステータス（DeepSeek の残高）
        self.update_lock = asyncio.Lock()  # /update を同時に2つ動かさない
        self.restart_requested = False  # /update で更新したら、終了後に起動し直す

    async def is_admin(self, user: discord.abc.User) -> bool:
        """/quiet・/resume 以外のスラッシュコマンドを使える人: ADMIN_USER_IDS に書いた人と、Discord のアプリの持ち主（チームならそのメンバー）。"""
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
        if web.enabled():
            self.web = web.Dashboard(self)
            await self.web.start()

    async def close(self) -> None:
        if self.web is not None:
            await self.web.stop()
        applog.handler.flush_to(self.store)
        await self.deepseek.tools.close()
        await super().close()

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

    async def read_images(self, message: discord.Message) -> str | None:
        """添付画像を読み取り、書き起こしを発言の記録に書き足す。読み取れなければ None。"""
        if message.id in self.image_text:
            return self.image_text[message.id]
        images = image_list(message)
        if not images:
            return None
        text = self.store.image_texts([message.id]).get(message.id)  # 前に読んだもの（チャンネルの分析などで）
        if text is None:
            if not self.vision.enabled:
                return None
            transcript = await self.vision.describe(images)
            text = transcript.text if transcript else None
            if transcript:
                self.store.save_image_text(message.id, message.channel.id, transcript.text)
        self.image_text[message.id] = text
        if len(self.image_text) > 500:
            self.image_text.pop(next(iter(self.image_text)))
        if text:
            self.store.append_message_content(message.id, "[画像の内容]\n" + text)
        return text

    async def read_image_batch(self, items: dict[int, list[tuple[str, str]]], channel_id: int) -> dict[int, str]:
        """まだ読んでいない画像をまとめて読む（同時に IMAGE_CONCURRENCY 件まで）。続けて失敗したら（回数制限など）止める。"""
        out: dict[int, str] = {}
        sem = asyncio.Semaphore(IMAGE_CONCURRENCY)
        failures = 0

        async def one(mid: int, images: list[tuple[str, str]]) -> None:
            nonlocal failures
            async with sem:
                if failures >= IMAGE_MAX_FAILURES:
                    return
                transcript = await self.vision.describe(images)
            if transcript:
                failures = 0
                self.store.save_image_text(mid, channel_id, transcript.text)
                out[mid] = transcript.text
            else:
                failures += 1

        await asyncio.gather(*(one(mid, imgs) for mid, imgs in items.items()))
        log.info("画像をまとめて読みました channel=%s 対象=%d 読めた=%d", channel_id, len(items), len(out))
        return out

    async def ingest_benefit_report(self, message: discord.Message) -> None:
        """「報告する場」の投稿から、取得した優待とクロスの出来事（建てた・予定・現渡し）を読み取って記録する。

        優待は期限前にリマインドする。クロスのリマインド（権利付最終日・権利落ち日）は、投稿の本文で頼まれたときだけ入れる。
        """
        if not message.guild or self.store.benefits_from_message(message.id):
            return
        text = message_text(message)
        images = await self.read_images(message)
        if images:
            text += "\n[画像の内容]\n" + images
        posted_at = self.store.fmt(int(message.created_at.timestamp())) or ""
        author = message.author.display_name
        got = await asyncio.gather(
            self.deepseek.extract_benefits(text, author=author, posted_at=posted_at),
            self.deepseek.extract_cross_events(text, author=author, posted_at=posted_at),
            return_exceptions=True,  # 片方が読めなくても、読めた方は記録する
        )
        failed = [e for e in got if isinstance(e, BaseException)]
        for e in failed:
            log.error("報告の読み取りに失敗しました message=%s", message.id, exc_info=e)
        items, events = ([] if isinstance(r, BaseException) else r for r in got)
        for item in items:
            try:
                code = normalize_code(item["code"]) if item.get("code") else None
            except ValueError:
                code = None
            expires = item.get("expires_on")
            try:
                expires = datetime.fromisoformat(str(expires)[:10]).date().isoformat() if expires else None
            except ValueError:
                expires = None
            bid = self.store.add_benefit(
                guild_id=message.guild.id, user_id=message.author.id, user_name=author,
                company=str(item["company"]), content=str(item["content"]), code=code,
                quantity=item.get("quantity"), expires_on=expires, note=item.get("note"),
                source_channel_id=message.channel.id, source_message_id=message.id,
            )
            whens = schedule_benefit_reminders(self.store, message.guild.id, bid, fallback_channel=None)
            log.info("優待を登録しました id=%s %s %s 期限=%s リマインダー=%s", bid, item["company"], item["content"], expires, whens)
        recorded = await self.apply_cross_events(message, events, remind=signals.asks_remind(message_text(message)))
        # 記録したこと（✅）・読み取れなかったこと（⚠️）を投稿者に知らせる（権限がなければ何もしない）
        for mark in ["✅"] * bool(items or recorded) + ["⚠️"] * bool(failed):
            try:
                await message.add_reaction(mark)
            except discord.DiscordException:
                pass

    async def apply_cross_events(self, message: discord.Message, events: list[dict], *, remind: bool = False) -> int:
        """読み取ったクロスの出来事を、add_cross / update_cross で記録する。記録した件数を返す。
        remind が False なら、権利付最終日・権利落ち日のリマインドは入れない（頼まれていないリマインドを入れないため）。"""
        assert message.guild is not None
        gid, uid, name = message.guild.id, message.author.id, message.author.display_name
        ctx = ToolContext(guild_id=gid, channel_id=self.store.home_channel(gid) or message.channel.id,
                          user_id=uid, user_name=name, participants={name: uid})
        tools = self.deepseek.tools
        done = 0
        for e in events:
            try:
                code = normalize_code(str(e.get("code") or self.store.find_code(str(e.get("company") or "")) or ""))
            except ValueError:
                log.info("クロスの報告を読み取りましたが、銘柄コードが分かりません: %s", e)
                continue
            if e["action"] == "half":
                log.info("片建ての報告（記録はしない）: %s %s %s", name, code, e.get("note"))
                continue
            day = str(e.get("date") or "")[:10] or message.created_at.date().isoformat()
            if e["action"] == "closed":
                current = [r for r in self.store.list_crosses(gid, user_id=uid, code=code) if same_broker(r["broker"], e.get("broker"))]
                if current:
                    # 建てたものを予定より先に見て、権利落ち日が現渡しの日に近い権利の分を選ぶ
                    near = min(current, key=lambda r: (r["status"] != "open", abs((
                        datetime.fromisoformat(r["ex_date"]).date() - datetime.fromisoformat(day).date()).days)))
                    group = [r for r in current if (r["status"], r["ex_date"]) == (near["status"], near["ex_date"])]
                    shares = int(e["shares"]) if str(e.get("shares") or "").isdigit() else None
                    try:
                        target = find_cross(group, e.get("broker"), shares)
                    except ValueError as err:  # 違う方を閉じるより、残しておく（権利付最終日の夜と権利落ち日に「報告がまだ」と知らせる）
                        log.warning("現渡しの報告がどのクロスか決められず、記録を変えていません: %s %s %s", name, code, err)
                        continue
                    change = {"id": target["id"], "status": "closed", "on_date": day, **({"shares": shares} if shares else {})}
                    result = await tools.run("update_cross", json.dumps(change), ctx)
                    log.info("現渡しの報告を記録しました: %s %s -> %s", name, code, result[:200])
                    done += '"ok": true' in result
                    continue
            args = {k: v for k, v in {
                "code": code, "status": e["action"], "on_date": day, "shares": e.get("shares"),
                "broker": e.get("broker") or None, "month": e.get("month"),
                "short_type": e.get("short_type") if e.get("short_type") in {"一般", "制度"} else None,
                "note": (e.get("note") or "") + "（報告する場の投稿から記録）",
            }.items() if v}
            args["remind"] = remind
            result = await tools.run("add_cross", json.dumps(args, ensure_ascii=False), ctx)
            log.info("クロスを記録しました: %s %s %s -> %s", name, code, e["action"], result[:200])
            done += '"ok": true' in result
        return done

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
        if self.store.muted_until(state.guild_id):
            log.info("返事を作っている間に /quiet されたため、送りません channel=%s", channel.id)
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

    async def send_to(self, channel_id: int, text: str, *, allowed: discord.AllowedMentions | None = None) -> None:
        """チャンネルに投稿する。allowed を省くと、bot の既定（@everyone・ロール・人を許す）で送る。"""
        channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        for chunk in split_message(text):
            if allowed is None:
                await channel.send(chunk)  # type: ignore[union-attr]
            else:
                await channel.send(chunk, allowed_mentions=allowed)  # type: ignore[union-attr]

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
        muted = self.store.muted_until(gid)
        if muted:  # /quiet で黙っている間は、声かけも後に回す
            self.store.postpone_followup(fid, muted + 60)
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


def create_bot(deepseek: DeepSeek, store: Store, vision: Vision) -> OniyaBot:
    bot = OniyaBot(deepseek, store, vision)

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
        if store.muted_until(space_of(message)):
            return  # /quiet で黙っている間は、メンションされても返事をしない

        addressed = bot.is_addressed(message)
        if REPLY_MODE == "mention" and not addressed:
            return  # メンション・bot への返信以外には返事をしない（REPLY_MODE=auto で下の判定が動く）
        dm = message.guild is None  # DM の相手は bot だけなので、誰かの名前が書かれていても bot への発言
        if not addressed and not dm and bot.aimed_at_others(message):
            return  # 他の人へのメンション・他の人への返信には、積極的に話すチャンネルでも口を挟まない
        state = bot.state(message.channel.id, space_of(message))
        proactive = store.is_proactive(message.channel.id)
        # メンションも返信もない発言は、次のどれかのときだけ判定する。それ以外は返事をしない
        #   - 積極的に話すチャンネル（/channel proactive:True）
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

    # ---- スラッシュコマンド ----
    # /quiet と /resume は誰でも使える（うるさいときに止めるため）。それ以外は bot の持ち主（ADMIN_USER_IDS）だけ。
    # 返事の一言は人格の口調で書かせる（bot.say）。一覧などのデータはそのまま付ける。
    def command_ctx(interaction: discord.Interaction) -> ToolContext:
        name = getattr(interaction.user, "display_name", interaction.user.name)
        return ToolContext(guild_id=space_of(interaction), channel_id=interaction.channel_id or 0,
                           user_id=interaction.user.id, user_name=name, participants={name: interaction.user.id})

    async def say(interaction: discord.Interaction, what: str, *, keep: tuple[str, ...] = ()) -> str:
        return mentions.quote(await bot.deepseek.say(command_ctx(interaction), what, keep=keep))

    def here(interaction: discord.Interaction) -> str:
        return "このサーバー" if interaction.guild_id else "この DM"

    async def owner_only(interaction: discord.Interaction) -> bool:
        """持ち主でなければ、本人にだけ見える返事で断って False を返す。"""
        if await bot.is_admin(interaction.user):
            return True
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(
            await say(interaction, "このコマンドは bot の持ち主しか使えない。黙らせたいときは /quiet なら誰でも使える。",
                      keep=("/quiet",)),
            ephemeral=True,
        )
        return False

    async def send_chunks(interaction: discord.Interaction, text: str, *, ephemeral: bool = True) -> None:
        for chunk in split_message(mentions.quote(text)):
            await interaction.followup.send(chunk, ephemeral=ephemeral, allowed_mentions=NO_MENTIONS)

    @bot.tree.command(name="quiet", description="bot をしばらく黙らせる（誰でも使える）")
    @app_commands.describe(minutes="黙る時間（分）。既定は30分")
    async def quiet_command(interaction: discord.Interaction, minutes: app_commands.Range[int, 1, 1440] = 30) -> None:
        gid = space_of(interaction)
        await interaction.response.defer()  # 返事はみんなに見える形で送る
        until = int(time.time()) + minutes * 60
        store.set_muted_until(gid, until)
        for state in bot.channels.values():  # 会話中の扱いも終える（再開したときに、前の流れへ急に返事をしないように）
            if state.guild_id == gid:
                state.active_until = 0
        clock = f"{datetime.fromtimestamp(until, store.tz):%H:%M}"
        log.info("/quiet by %s: %d分（%s まで）", interaction.user, minutes, clock)
        who = getattr(interaction.user, "display_name", interaction.user.name)
        await interaction.followup.send(await say(
            interaction,
            f"{who} に言われたので、{clock} まで黙る（{here(interaction)}での返事をやめる。頼まれていたリマインダー・タスクの投稿は送る）。"
            "早く戻すなら /resume。",
            keep=(clock, "/resume"),
        ), allowed_mentions=NO_MENTIONS)

    @bot.tree.command(name="resume", description="/quiet で黙らせた bot をすぐに戻す（誰でも使える）")
    async def resume_command(interaction: discord.Interaction) -> None:
        gid = space_of(interaction)
        await interaction.response.defer()
        was = store.muted_until(gid)
        store.set_muted_until(gid, None)
        log.info("/resume by %s", interaction.user)
        await interaction.followup.send(await say(
            interaction, "黙るのをやめて、また普通に話す。" if was else "今は黙っていない（いつもどおり話している）。",
        ), allowed_mentions=NO_MENTIONS)

    @bot.tree.command(name="reminders", description="登録されているリマインダー・定期投稿・タスクの一覧（誰でも使える）")
    async def reminders_command(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        rows = store.upcoming_reminders(space_of(interaction))
        if not rows:
            await interaction.followup.send(await say(interaction, "登録されているリマインドは今はない。"), ephemeral=True, allowed_mentions=NO_MENTIONS)
            return
        lines = [
            await say(interaction, f"登録されているリマインドを、近い順に見せる（{len(rows)}件）。", keep=(f"{len(rows)}件",)),
            "",
            *format_reminder_list(rows, store),
            "",
            "変えたい・取り消したいものは「#番号 を消して」「#番号 を9時にして」と言ってくれ。",
        ]
        await send_chunks(interaction, "\n".join(lines))

    @bot.tree.command(name="reset", description="このチャンネルでの会話を終える（持ち主のみ）")
    async def reset_command(interaction: discord.Interaction) -> None:
        if not await owner_only(interaction):
            return
        await interaction.response.defer()
        state = bot.channels.get(interaction.channel_id or 0)
        if state:
            async with state.lock:
                await bot.end_conversation(state, interaction.channel_id or 0)
        await interaction.followup.send(await say(interaction, "このチャンネルでの会話をいったん終えた。"), allowed_mentions=NO_MENTIONS)

    @bot.tree.command(name="memory", description="このサーバーで bot が覚えていることを表示する（持ち主のみ）")
    async def memory_command(interaction: discord.Interaction) -> None:
        if not await owner_only(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        gid = space_of(interaction)
        facts = store.list_memories(gid, "fact", 100)
        summaries = store.list_memories(gid, "summary", 10)
        style = store.get_style(gid)
        lines = [await say(interaction, f"{here(interaction)}で覚えていることを見せる。"), ""]
        lines += ["**覚えていること**"] + ([f"[{m['id']}] {m['content']}" for m in facts] or ["（なし）"])
        lines += ["", "**最近の会話の要約**"] + (
            [f"[{m['id']}] {store.fmt(m['created_at'])}: {m['content']}" for m in summaries] or ["（なし）"]
        )
        lines += ["", f"**{here(interaction)}での追加の指定**", style or "（なし）"]
        mine = store.get_people(gid, [interaction.user.id])
        lines += ["", "**あなたの人物ノート**", (mine[0]["note"] if mine and mine[0]["note"] else None) or "（なし）"]
        lines += ["", "消したい項目は「[id] を忘れて」「俺のノート消して」と言ってくれ。"]
        await send_chunks(interaction, "\n".join(lines))

    @bot.tree.command(name="channel", description="このチャンネルでの bot の役割を表示・変更する（持ち主のみ）")
    @app_commands.describe(
        proactive="積極的に話す: 邪魔にならない限り、ほぼ全ての発言に返事をする",
        benefit_reports="優待の報告: 投稿から取得した優待を読み取って登録し、有効期限の前にリマインドする",
        home="知らせの送り先: 優待の期限・適時開示などの知らせを送るチャンネル（サーバーに1つ）",
    )
    async def channel_command(
        interaction: discord.Interaction, proactive: bool | None = None,
        benefit_reports: bool | None = None, home: bool | None = None,
    ) -> None:
        if not await owner_only(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        cid = interaction.channel_id or 0
        gid = space_of(interaction)
        changes = {k: v for k, v in (("proactive", proactive), ("benefit_reports", benefit_reports), ("home", home)) if v is not None}
        names = {"proactive": "積極的に話す", "benefit_reports": "優待の報告を読み取る", "home": "知らせの送り先"}
        for flag, on in changes.items():
            store.set_channel_flag(gid, cid, flag, on)
        flags = store.channel_flags(cid)
        mark = lambda on: "オン" if on else "オフ"
        home_cid = store.home_channel(gid)
        if changes:
            what = "このチャンネルの設定を変えた: " + "、".join(f"{names[k]}を{mark(v)}" for k, v in changes.items())
        else:
            what = "このチャンネルでの役割を見せる。"
        lines = [
            await say(interaction, what),
            "",
            "**このチャンネルでの bot の役割**",
            f"- 積極的に話す: {mark(flags['proactive'])}",
            f"- 優待の報告を読み取る: {mark(flags['benefit_reports'])}",
            f"- 知らせの送り先: {mark(flags['home'])}",
            "",
            f"サーバーの知らせの送り先: {f'<#{home_cid}>' if home_cid else '未設定（優待の期限・適時開示の知らせを送れない）'}",
            f"画像の読み取り: {'オン' if bot.vision.enabled else 'オフ'}",
        ]
        if not bot.can_speak(interaction.channel):  # type: ignore[arg-type]
            lines.append("※ このチャンネルには発言する権限がないから、ここでは返事をしない。")
        await send_chunks(interaction, "\n".join(lines))

    @bot.tree.command(name="checkin", description="bot から声をかける「気にかけること」の一覧と頻度（持ち主のみ）")
    @app_commands.describe(level="声をかける頻度")
    @app_commands.choices(level=[app_commands.Choice(name=v, value=k) for k, v in FOLLOWUP_LEVEL_NAMES.items()])
    async def checkin_command(interaction: discord.Interaction, level: app_commands.Choice[str] | None = None) -> None:
        if not await owner_only(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        gid = space_of(interaction)
        if level is not None:
            store.set_followup_level(gid, level.value)
        cur = store.get_followup_level(gid)
        guild_cap, person_cap = FOLLOWUP_LIMITS[cur]
        items = store.list_followups(gid)
        what = f"声かけの頻度を「{level.name}」にした。" if level is not None else "声かけの頻度と、気にかけていることを見せる。"
        lines = [
            await say(interaction, what, keep=(level.name,) if level is not None else ()),
            "",
            f"**声かけの頻度**: {FOLLOWUP_LEVEL_NAMES[cur]}（1日にサーバー全体で{guild_cap}回、1人{person_cap}回まで。"
            f"{QUIET_HOURS[0]}〜{QUIET_HOURS[1]}時は送らない）",
            "", "**気にかけていること**",
        ] + ([f"[{f['id']}] {f['when']} {f['who']}: {f['topic']}" for f in items] or ["（なし）"])
        lines += ["", "声をかけてほしくない人は「そういうのいらない」と言ってくれればいい。"]
        await send_chunks(interaction, "\n".join(lines))

    if not FOLLOWUPS_ENABLED:  # 声かけを止めている間は /checkin も出さない（起動時の同期で Discord からも消える）
        bot.tree.remove_command("checkin")

    @bot.tree.command(name="update", description="GitHub の最新のコードに更新して、bot を再起動する（持ち主のみ）")
    @app_commands.describe(restart="最新のときも再起動する")
    async def update_command(interaction: discord.Interaction, restart: bool = False) -> None:
        if not await owner_only(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        if bot.update_lock.locked():
            await interaction.followup.send(await say(interaction, "いま更新している最中なので、終わるまで待ってほしい。"), ephemeral=True, allowed_mentions=NO_MENTIONS)
            return
        async with bot.update_lock:
            result = await updater.update()
            restarting = result.ok and (result.changed or restart)
            what = result.message + ("。これから再起動して、戻ったらここで知らせる。" if restarting else "。")
            lines = [await say(interaction, what), ""]
            if result.changed:
                lines.append(f"`{result.old}` → `{result.new}`")
                lines += [f"- {c}" for c in result.commits[:15]]
                if len(result.commits) > 15:
                    lines.append(f"…ほか {len(result.commits) - 15} 件")
            if result.output:
                lines.append(f"```\n{result.output}\n```")
            log.info("/update by %s: %s %s→%s", interaction.user, result.message, result.old, result.new)
            await send_chunks(interaction, "\n".join(lines).strip())
            if restarting:
                # 戻ってきたら本人にだけ知らせるため、interaction のトークン（15分有効）を残す
                updater.save_restart_note(RESTART_NOTE, application_id=interaction.application_id,
                                          token=interaction.token, old=result.old, new=result.new or result.old)
                bot.restart_requested = True
                await bot.close()

    return bot


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger().addHandler(applog.handler)  # ダッシュボードで見るために DB にも残す
    token = _require_env("DISCORD_TOKEN")
    api_key = _require_env("DEEPSEEK_API_KEY")
    store = Store(DATA_DIR / "oniya.db", TZ)
    log.info("データの保存先: %s", (DATA_DIR / "oniya.db").resolve())
    # 再デプロイ後もこの件数が0に戻らなければ、ボリュームにデータが残っている
    log.info("保存されている件数: %s", ", ".join(f"{k} {v}" for k, v in store.counts().items()))
    deepseek = DeepSeek(api_key, store, load_llm_config(), load_profile(PROFILE))
    models = [m.strip() for m in os.getenv("GEMINI_MODELS", "").split(",") if m.strip()]
    vision = Vision(
        os.getenv("GEMINI_API_KEY") or None, models or None,
        on_usage=lambda provider, model, i, o: store.add_usage(provider, "vision", model, i, 0, o),
        deepseek_key=api_key, deepseek_model=deepseek.cfg.model,  # Gemini で読めなかったときだけ使う
    )
    log.info("画像の読み取り: %s", f"オン（{vision.model}）" if vision.enabled else "オフ")
    bot = create_bot(deepseek, store, vision)
    bot.run(token, log_handler=None)
    if bot.restart_requested:
        if updater.under_systemd():
            # systemd（Restart=always）が新しいコードで起動し直す
            log.info("/update のため終了します。systemd が起動し直します")
            return
        # systemd の外（手元で uv run しているなど）では、自分自身を起動し直す
        log.info("/update のため起動し直します")
        store.db.close()
        os.execv(sys.executable, [sys.executable, *sys.argv])


if __name__ == "__main__":
    main()
