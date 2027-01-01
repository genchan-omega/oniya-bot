"""関数: チャンネルを読む・分析する、過去の発言を探す。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from oniya_bot.storage.models import LoggedMessage
from oniya_bot.tools.context import ToolContext

READ_CHANNEL_MAX = 300  # read_channel で一度に読む最大の発言数
# 他のチャンネルの1発言として渡す最大文字数（画像の書き起こしを含む）。以前は read_channel で700字に切っていて、
# 注文一覧のスクショの書き起こしが途中で「…」になり、写っている注文を「写っていない」と答えた（2026-12-16）
MESSAGE_MAX_CHARS = 4000
READ_CHANNEL_TEXT_BUDGET = 14000  # read_channel で返す発言の合計の目安（RESULT_MAX_CHARS に収まるように）
READ_CHANNEL_MIN_CHARS = 700  # 発言が多くても、1発言にこれだけは渡す
CLIPPED_NOTE = "…（長いのでここから先を省いた。keyword や limit で絞って読み直せば全部読める）"
ANALYZE_DEFAULT_MESSAGES = 3000  # analyze_channel で読む発言数の既定（新しい方から）
ANALYZE_MAX_MESSAGES = 10000
READ_IMAGE_BUDGET = 60  # read_channel の1回で新しく読む画像付きの発言の数
ANALYZE_IMAGE_BUDGET = 150  # analyze_channel の1回で新しく読む画像付きの発言の数（読んだ画像は保存され、次からは読み直さない）


def fit_chars(lengths: list[int], budget: int, floor: int, ceiling: int) -> int:
    """発言ごとの文字数の上限を決める。短い発言は全部渡し、長い発言だけを切って、合計が budget に収まるようにする
    （ただし floor より短くはしない）。発言が少なければ ceiling まで渡す。"""
    cap = ceiling
    while cap > floor and sum(min(n, cap) for n in lengths) > budget:
        cap = max(floor, int(cap * 0.8))
    return cap


class ChannelTools:
    """ToolRunner（runner.py） に組み込む部分。"""

    # ---- 過去の発言 ----
    async def _t_search_messages(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        days = max(1, int(a.get("days") or 90))
        since = int(self.store.now().timestamp()) - days * 86400
        found = self.store.search_messages(ctx.guild_id, [str(k) for k in a.get("keywords") or []], since=since, limit=60)
        if self.channels is not None:
            # 話している本人が読めないチャンネルの発言は見せない
            readable = {c["id"] for c in await self.channels.readable_channels(ctx.guild_id, ctx.user_id)}
            found = [m for m in found if m.channel_id in readable or m.channel_id == ctx.channel_id]
        found = found[:20]
        return [
            {"when": self.store.fmt(m.created_at), "author": m.author_name, "channel_id": m.channel_id,
             "content": m.content[:500]}
            for m in found
        ]

    # ---- チャンネル ----
    async def _resolve_channel(self, ref: Any, ctx: ToolContext) -> dict[str, Any]:
        """チャンネルの指定（名前・#名前・<#ID>・ID・省略）を、本人も読めるチャンネルにする。"""
        if self.channels is None:
            raise ValueError("この環境ではチャンネルを読めません")
        chans = await self.channels.readable_channels(ctx.guild_id, ctx.user_id)
        text = str(ref or "").strip()
        if not text or text in {"this", "ここ", "このチャンネル", "今のチャンネル"}:
            cid = ctx.channel_id
        else:
            m = re.fullmatch(r"<#(\d+)>|(\d{15,})", text)
            cid = int(m.group(1) or m.group(2)) if m else None
        if cid is not None:
            found = next((c for c in chans if c["id"] == cid), None)
            if found:
                return found
            raise ValueError("そのチャンネルは、bot か話している本人が読めません")
        name = text.lstrip("#").lower()
        exact = [c for c in chans if c["name"].lower() == name]
        partial = exact or [c for c in chans if name in c["name"].lower()]
        if len(partial) == 1:
            return partial[0]
        names = "、".join(c["name"] for c in (partial or chans)[:30])
        raise ValueError(("候補が複数あります: " if partial else "そのチャンネルは見つかりません。読めるチャンネル: ") + names)

    async def _t_list_channels(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        if self.channels is None:
            raise ValueError("この環境ではチャンネルを読めません")
        stats = self.store.channel_stats(ctx.guild_id)
        out = []
        for c in await self.channels.readable_channels(ctx.guild_id, ctx.user_id):
            n, last = stats.get(c["id"], (0, None))
            out.append({**c, "記録している発言": n, "最後の発言": self.store.fmt(last) if last else None,
                        "今のチャンネル": c["id"] == ctx.channel_id or None})
        return [{k: v for k, v in c.items() if v is not None} for c in out]

    async def _history(
        self, channel: dict[str, Any], days: Any, limit: int, image_budget: int, ctx: ToolContext,
    ) -> tuple[list[LoggedMessage], dict[str, int]]:
        assert self.channels is not None
        after = int(self.store.now().timestamp()) - int(days) * 86400 if days else None
        msgs, images = await self.channels.history(channel["id"], after=after, limit=limit, image_budget=image_budget)
        # 記録している発言の本文のほうが長ければ（画像の書き起こしを書き足したものなど）、そちらを使う
        stored = self.store.message_contents([m.id for m in msgs])
        for m in msgs:
            if m.id in stored and len(stored[m.id]) > len(m.content):
                m.content = stored[m.id]
            if not m.is_bot:
                # 読んだチャンネルに出てくる人も「誰について」で名前から分かるようにする（add_cross の about など）
                ctx.participants.setdefault(m.author_name, m.author_id)
                if m.author_id != ctx.user_id:
                    ctx.read_authors.add(m.author_name)
        return [m for m in msgs if m.content.strip()], images

    @staticmethod
    def _image_note(images: dict[str, int]) -> dict[str, Any]:
        if not images.get("画像付きの発言"):
            return {}
        out: dict[str, Any] = {"画像": images}
        if images.get("未読"):
            out["画像についての注意"] = (
                f"まだ読んでいない画像付きの発言が {images['未読']} 件ある（古い方から残っている）。"
                "画像の中身が答えに関わるなら、同じ引数でもう一度呼ぶと続きを読める。"
                + ("" if images.get("今回読んだ") else "今回1件も読めなかった場合は、画像の読み取りが止まっている（回数制限など）。")
            )
        return out

    @staticmethod
    def _flat(m: LoggedMessage) -> str:
        return " / ".join(line for line in m.content.splitlines() if line.strip())

    def _line(self, m: LoggedMessage, max_chars: int = MESSAGE_MAX_CHARS) -> str:
        text = self._flat(m)
        if len(text) > max_chars:
            text = text[:max_chars] + CLIPPED_NOTE  # 省いたことを書く（書き起こしが途中までしかない、と取り違えないように）
        who = f"{m.author_name}（bot）" if m.is_bot else m.author_name
        return f"[{datetime.fromtimestamp(m.created_at, self.store.tz):%Y-%m-%d %H:%M}] {who}: {text}"

    async def _t_read_channel(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        channel = await self._resolve_channel(a.get("channel"), ctx)
        limit = max(1, min(int(a.get("limit") or 100), READ_CHANNEL_MAX))
        keyword = str(a.get("keyword") or "").strip()
        budget = READ_IMAGE_BUDGET if a.get("read_images", True) else 0
        msgs, images = await self._history(channel, a.get("days"), READ_CHANNEL_MAX if keyword else limit, budget, ctx)
        if keyword:
            msgs = [m for m in msgs if keyword.lower() in m.content.lower()][-limit:]
        cap = fit_chars([len(self._flat(m)) for m in msgs], READ_CHANNEL_TEXT_BUDGET, READ_CHANNEL_MIN_CHARS, MESSAGE_MAX_CHARS)
        return {"channel": channel["name"], "件数": len(msgs), "発言": [self._line(m, cap) for m in msgs],
                **self._image_note(images)}

    async def _t_find_message_link(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        words = [str(k).lower() for k in a.get("keywords") or [] if str(k).strip()][:5]
        if not words:
            raise ValueError("keywords を1つ以上指定する")
        days = max(1, int(a.get("days") or 90))
        if a.get("channel"):
            channel = await self._resolve_channel(a.get("channel"), ctx)
            msgs, _ = await self._history(channel, days, READ_CHANNEL_MAX, 0, ctx)
            msgs = [m for m in reversed(msgs) if all(w in m.content.lower() for w in words)]
        else:
            since = int(self.store.now().timestamp()) - days * 86400
            msgs = self.store.search_messages(ctx.guild_id, words, since=since, limit=60)
            if self.channels is not None:
                readable = {c["id"] for c in await self.channels.readable_channels(ctx.guild_id, ctx.user_id)}
                msgs = [m for m in msgs if m.channel_id in readable or m.channel_id == ctx.channel_id]
        author = str(a.get("author") or "").strip().lower()
        if author:
            msgs = [m for m in msgs if author in m.author_name.lower()]
        return [
            {"when": self.store.fmt(m.created_at), "author": m.author_name,
             "content": " / ".join(x for x in m.content.splitlines() if x.strip())[:200],
             "link": f"https://discord.com/channels/{ctx.guild_id if ctx.guild_id > 0 else '@me'}/{m.channel_id}/{m.id}"}
            for m in msgs[:10]
        ]

    async def _t_analyze_channel(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        if self.llm is None:
            raise ValueError("この環境では使えません")
        channel = await self._resolve_channel(a.get("channel"), ctx)
        limit = max(1, min(int(a.get("max_messages") or ANALYZE_DEFAULT_MESSAGES), ANALYZE_MAX_MESSAGES))
        budget = ANALYZE_IMAGE_BUDGET if a.get("read_images", True) else 0
        msgs, images = await self._history(channel, a.get("days"), limit, budget, ctx)
        if not msgs:
            return {"channel": channel["name"], "読んだ発言": 0, "抜き出した内容": "（発言がありません）"}
        lines = [self._line(m) for m in msgs]
        result = await self.llm.analyze_lines(lines, str(a["instruction"]), channel_name=channel["name"])
        out = {
            "channel": channel["name"],
            "読んだ期間": f"{self.store.fmt(msgs[0].created_at)} 〜 {self.store.fmt(msgs[-1].created_at)}",
            "読んだ発言": len(msgs),
            **result,
            **self._image_note(images),
        }
        if len(msgs) >= limit:
            out["注意"] = f"発言が多いため、新しい方から {limit} 件だけを読みました。それより前は読んでいません"
        return out
