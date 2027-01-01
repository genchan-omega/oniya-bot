"""関数: 覚えていること、返信スタイル、人物ノート、コードの修正が必要な頼みの記録。"""

from __future__ import annotations

import logging
from typing import Any

from oniya_bot.tools.context import ToolContext
from oniya_bot.tools.definitions import NOTE_MAX_CHARS

log = logging.getLogger("oniya-bot.tools")


def fit_note(note: str, limit: int = NOTE_MAX_CHARS) -> str:
    """人物ノートを limit 字以内にする。行の途中では切らず、1行目（呼ばれ方）と新しい行（後ろの行）を残す。"""
    note = note.strip()
    if len(note) <= limit:
        return note
    lines = [line for line in note.splitlines() if line.strip()]
    head, rest = lines[0], lines[1:]
    if len(head) > limit:
        return head[: limit - 1] + "…"
    kept: list[str] = []
    size = len(head)
    for line in reversed(rest):
        if size + 1 + len(line) > limit:
            break
        kept.insert(0, line)
        size += 1 + len(line)
    return "\n".join([head, *kept])


class MemoryTools:
    """ToolRunner（runner.py） に組み込む部分。"""

    async def _t_update_person_note(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        uid, name = self._resolve(a.get("about"), ctx)
        note = str(a.get("note") or "").strip()
        if len(note) > NOTE_MAX_CHARS:  # 黙って切ると行の途中で終わる（「12/16、ペッ」）ので、書き直させる
            raise ValueError(f"ノートが{len(note)}字あり、長すぎる。古い・細かい行を削って{NOTE_MAX_CHARS}字以内に書き直し、呼び直す")
        self.store.set_note(ctx.guild_id, uid, name, note or None)
        return {"ok": True, "who": name, "cleared": not note}

    # ---- 記憶・返信スタイル ----
    async def _t_remember(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        content = str(a["content"]).strip()
        if not content:
            raise ValueError("内容が空です")
        old = [int(i) for i in a.get("replaces") or []]
        for i in old:  # 先に確かめてから保存する（存在しない id で、内容だけ増えないように）
            row = self.store.get_memory(ctx.guild_id, i)
            if row is None or row["kind"] != "fact":
                raise ValueError(f"id {i} の記憶はありません。システムの指示の「覚えていること」で id を確かめる")
        mid = self.store.add_memory(ctx.guild_id, "fact", content, ctx.user_id)
        for i in old:
            self.store.delete_memory(ctx.guild_id, i)
        return {"ok": True, "id": mid, "replaced": old}

    async def _t_forget(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        return {"ok": self.store.delete_memory(ctx.guild_id, int(a["id"]))}

    async def _t_note_code_fix(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        # ダッシュボードのログ（警告）で「コードの修正が必要な頼み」を探せば、開発する人が拾える
        log.warning("コードの修正が必要な頼み: %s（理由: %s / 頼んだ人: %s）", a["request"], a["reason"], ctx.user_name)
        return {"ok": True, "直ったか": "まだ直っていない。自分では変えられず、コードの修正がいると返事に書く"}

    async def _t_set_reply_style(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        style = str(a.get("style") or "").strip()
        self.store.set_style(ctx.guild_id, style or None)
        return {"ok": True, "style": style or None}
