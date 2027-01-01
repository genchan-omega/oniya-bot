"""会話の返事以外の仕事: 要約、人物ノート、記憶の整理、チャンネルの分析、報告の読み取り、声かけ。"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from openai import OpenAIError

from oniya_bot.ai.api import complete
from oniya_bot.ai.prompts import PROMPTS_DIR, load
from oniya_bot.ai.transcript import format_transcript, strip_tool_markup
from oniya_bot.storage.models import LoggedMessage
from oniya_bot.tools.context import ToolContext
from oniya_bot.tools.definitions import NOTE_MAX_CHARS
from oniya_bot.tools.memory import fit_note

log = logging.getLogger("oniya-bot.llm")

ANALYZE_CHUNK_CHARS = 30000  # analyze_channel で1回に読ませる記録の文字数
ANALYZE_CONCURRENCY = 4  # analyze_channel で同時に読ませる数
NOTE_TARGET_CHARS = 300  # 人物ノートを縮めるときの目安（NOTES.md と同じ。上限は tools/definitions.py の NOTE_MAX_CHARS）
ANALYZE_REDUCE_OVER = 14000  # 抜き出した結果の合計がこれを超えたら、もう1回まとめさせる


class BackgroundJobs:
    """DeepSeek のうち、会話の返事以外の仕事。"""

    async def summarize(self, conversation: list[LoggedMessage]) -> str | None:
        """会話を要約する。残す価値がなければ None を返す。"""
        res = await complete(
            self.client,
            model=self.cfg.model,
            messages=[
                {"role": "system", "content": load(PROMPTS_DIR / "SUMMARY.md", name=self.name)},
                {"role": "user", "content": format_transcript(conversation, self.store, self.name)},
            ],
            max_tokens=400,
            extra_body={"thinking": {"type": "disabled"}},
        )
        self._record("summary", res)
        text = (res.choices[0].message.content or "").strip()
        return None if not text or text.startswith("なし") else text

    # ---- チャンネルの分析 ----
    async def analyze_lines(self, lines: list[str], instruction: str, *, channel_name: str) -> dict[str, Any]:
        """チャンネルの発言（1行1発言）を区切って読ませ、指示に合う内容を抜き出してまとめる。"""
        chunks: list[list[str]] = [[]]
        size = 0
        for line in lines:
            if size + len(line) > ANALYZE_CHUNK_CHARS and chunks[-1]:
                chunks.append([])
                size = 0
            chunks[-1].append(line)
            size += len(line) + 1
        sem = asyncio.Semaphore(ANALYZE_CONCURRENCY)

        async def read(i: int, chunk: list[str]) -> str:
            system = load(PROMPTS_DIR / "ANALYZE_MAP.md", channel=channel_name, instruction=instruction,
                          part=f"{len(chunks)}個のうち{i + 1}個目")
            async with sem:
                try:
                    out = await self._plain([system], "# 発言の記録（古い順）\n" + "\n".join(chunk),
                                            max_tokens=3000, kind="analyze")
                except OpenAIError as e:
                    log.warning("analyze: 区切り %d を読めませんでした: %s", i + 1, e)
                    return f"（{chunk[0][:18]}〜の区切りは読めませんでした）"
            return "" if out.strip() in {"", "なし"} else out.strip()

        parts = await asyncio.gather(*(read(i, c) for i, c in enumerate(chunks)))
        found = [p for p in parts if p]
        merged = "\n".join(found)
        if len(found) > 1 and len(merged) > ANALYZE_REDUCE_OVER:
            system = load(PROMPTS_DIR / "ANALYZE_REDUCE.md", channel=channel_name, instruction=instruction)
            merged = await self._plain([system], "# 係たちの結果\n\n" + "\n\n".join(found), max_tokens=6000, kind="analyze")
        log.info("analyze: channel=%s lines=%d chunks=%d found=%d chars=%d",
                 channel_name, len(lines), len(chunks), len(found), len(merged))
        return {"区切り": len(chunks), "抜き出した内容": merged or "（指示に合う内容は見つかりませんでした）"}

    # ---- 気にかけること ----
    async def checkin(
        self, ctx: ToolContext, *, name: str, topic: str, context: str | None, registered_at: int,
        since_lines: list[LoggedMessage],
    ) -> str | None:
        """登録しておいた「気にかけること」について、本人にかける一言を作る。声をかけない方がよければ None。"""
        # 1つ目のシステムの指示は返事のときと同じにして、人格の部分にキャッシュを効かせる
        system = [self.system_prompt(ctx)]
        server = self.server_prompt(ctx)
        if server:
            system.append(server)
        system.append(load(PROMPTS_DIR / "CHECKIN.md", name=self.name))
        lines = format_transcript(since_lines, self.store, self.name) if since_lines else "（なし）"
        now = self.store.now()
        user = (
            f"# 声をかける相手\n〈{name}〉\n\n"
            f"# 気にかけていたこと\n{topic}\n"
            + (f"（きっかけ: {context}）\n" if context else "")
            + f"（登録した日時: {self.store.fmt(registered_at)}）\n\n"
            f"# 登録した後の、このチャンネルでの〈{name}〉の発言\n{lines}\n\n"
            f"# 現在の日時\n{now:%Y-%m-%d %H:%M}（{self.store.tz}）"
        )
        text = strip_tool_markup(await self._plain(system, user, max_tokens=300, kind="checkin"))
        return None if not text or text.startswith("なし") else text

    # ---- 記憶の整理（夜に1回） ----
    async def tidy_memories(self, guild_id: int) -> list[str]:
        """覚えていることの重複と食い違いを片づける（食い違いは保存した日の新しい方を正とする）。変えた内容を返す。"""
        facts = self.store.list_memories(guild_id, "fact", 1000)
        if len(facts) < 2:
            return []
        by_id = {int(m["id"]): m for m in facts}
        listing = "\n".join(f"[{m['id']}] {self.memory_day(m)} {m['content']}" for m in facts)
        raw = await self._plain(
            [load(PROMPTS_DIR / "MEMORY_TIDY.md")], f"# 覚えていること（古い順）\n{listing}",
            # 1日1回なので thinking を使う（なしでは、食い違う組の片方しか見つけない・新しい方を消すことがあった）
            max_tokens=8000, json_mode=True, kind="memory_tidy", think=True,
        )
        try:
            plan = json.loads(raw or "{}")
            merges = [(sorted({int(i) for i in g["ids"]}), str(g["content"]).strip()) for g in plan.get("merge") or []]
            deletes = [(int(d["id"]), int(d["by"])) for d in plan.get("delete") or []]
        except (json.JSONDecodeError, TypeError, ValueError, KeyError, AttributeError):
            log.warning("記憶の整理の出力を読めませんでした: %r", (raw or "")[:200])
            return []
        touched = [i for ids, _ in merges for i in ids] + [i for i, _ in deletes]
        order = {i: (int(by_id[i]["created_at"]), i) for i in by_id}  # 新しさ（保存した日時、同じなら id）
        problem = None
        if any(i not in by_id for i in touched + [b for _, b in deletes]):
            problem = "知らない id がある"
        elif len(touched) != len(set(touched)):
            problem = "同じ id を2回使っている"
        elif any(len(ids) < 2 or not text or len(text) > 400 for ids, text in merges):
            problem = "まとめ方がおかしい（1件だけ・空・長すぎる）"
        elif len(touched) - len(merges) > max(3, len(facts) // 2):
            problem = "消す数が多すぎる"
        elif any(b in dict(deletes) or order[b] <= order[i] for i, b in deletes):
            # 置き換える方がまとめに入るのはよい（まとめた記憶に中身が残る）。消える・古いのはだめ
            problem = "新しい方を消そうとしている（置き換える記憶が、消す記憶より新しくない・それ自体も消える）"
        if problem:
            log.warning("記憶の整理を取りやめました（%s）: %r", problem, (raw or "")[:300])
            return []
        done: list[str] = []
        for ids, text in merges:
            newest = max(int(by_id[i]["created_at"]) for i in ids)
            mid = self.store.add_memory(guild_id, "fact", text, None, created_at=newest)
            for i in ids:
                self.store.delete_memory(guild_id, i)
            done.append(f"まとめた {ids} → [{mid}] {text}（元: " + " / ".join(by_id[i]["content"] for i in ids) + "）")
        for i, b in deletes:
            self.store.delete_memory(guild_id, i)
            done.append(f"消した [{i}] {by_id[i]['content']}（[{b}] が新しい）")
        for line in done:
            log.info("記憶の整理: %s", line)
        if done:
            log.info("記憶の整理の理由: %s", " / ".join(str(r) for r in plan.get("reasons") or []))
        return done

    # ---- 人物ノート ----
    async def update_notes(
        self, session: list[LoggedMessage], people: dict[int, tuple[str, str | None]]
    ) -> dict[int, str]:
        """会話を読み、参加した人の人物ノートを書き直す。people は {ID: (表示名, 今のノート)}。

        書き直したノートだけを {ID: ノート} で返す（変える必要がない人は含めない）。
        """
        if not people:
            return {}
        current = "\n\n".join(
            f"## id={uid} 〈{name}〉\n{note or '（まだなし）'}" for uid, (name, note) in people.items()
        )
        user = (
            "# 今の人物ノート\n" + current + "\n\n# 今回の会話（古い順）\n"
            + format_transcript(session, self.store, self.name)
        )
        raw = await self._plain(
            [load(PROMPTS_DIR / "NOTES.md", name=self.name)], user, max_tokens=1500, json_mode=True, kind="notes"
        )
        try:
            data = json.loads(raw or "{}")
        except json.JSONDecodeError:
            log.warning("人物ノートの出力を読めませんでした: %r", raw[:200])
            return {}
        out: dict[int, str] = {}
        for key, note in (data.get("notes") or {}).items():
            try:
                uid = int(key)
            except (TypeError, ValueError):
                continue
            if uid in people and isinstance(note, str) and note.strip() and note.strip() != (people[uid][1] or ""):
                out[uid] = await self._fit_note(note.strip())
        return out

    async def _fit_note(self, note: str) -> str:
        """長すぎる人物ノートを縮める。以前は400字で切っていて、最後の行が「12/16、ペッ」のように途中で終わった。
        まず DeepSeek に縮めさせ、それでも長ければ、行の途中では切らずに古い行から落とす。"""
        if len(note) <= NOTE_MAX_CHARS:
            return note
        log.info("人物ノートが長すぎるので縮めます: %d字", len(note))
        try:
            short = await self._plain(
                [load(PROMPTS_DIR / "NOTES_SHORTEN.md", limit=str(NOTE_TARGET_CHARS))], note, max_tokens=800, kind="notes",
            )
        except Exception as e:
            log.warning("人物ノートを縮められませんでした: %s", e)
            short = ""
        return fit_note(short.strip() if short.strip() else note)

    # ---- 「報告する場」の投稿の読み取り ----
    async def extract_benefits(self, text: str, *, author: str, posted_at: str) -> list[dict[str, Any]]:
        """「報告する場」の投稿から、取得した株主優待を読み取る。優待の報告でなければ空の一覧を返す。"""
        user = f"# 投稿（投稿日時: {posted_at}、投稿者: 〈{author}〉）\n{text}"
        raw = await self._plain(
            [load(PROMPTS_DIR / "BENEFITS.md", name=self.name)], user, max_tokens=1500, json_mode=True, kind="benefits"
        )
        try:
            data = json.loads(raw or "{}")
        except json.JSONDecodeError:
            log.warning("優待の読み取りの出力を読めませんでした: %r", raw)
            return []
        items = data.get("items") if isinstance(data, dict) else None
        return [i for i in items or [] if isinstance(i, dict) and i.get("company") and i.get("content")]

    async def extract_cross_events(self, text: str, *, author: str, posted_at: str) -> list[dict[str, Any]]:
        """「報告する場」の投稿から、クロスを建てた・予定・現渡しなどの出来事を読み取る。"""
        user = f"# 投稿（投稿日時: {posted_at}、投稿者: 〈{author}〉）\n{text}"
        raw = await self._plain(
            [load(PROMPTS_DIR / "CROSS_EVENTS.md", name=self.name)], user, max_tokens=1500, json_mode=True, kind="benefits"
        )
        try:
            data = json.loads(raw or "{}")
        except json.JSONDecodeError:
            log.warning("クロスの読み取りの出力を読めませんでした: %r", raw[:200])
            return []
        events = data.get("events") if isinstance(data, dict) else None
        return [e for e in events or [] if isinstance(e, dict) and e.get("action") in {"open", "planned", "closed", "half"}]
