"""DeepSeek API の呼び出し（回答の生成、返事の要否の判定、会話の要約）。

プロンプトの文章は prompts/ と profiles/ のファイルにあり、ここではそれを組み立てて渡す。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import aiohttp
from openai import AsyncOpenAI, OpenAIError

from oniya_bot.ai import signals, skills
from oniya_bot.ai.api import complete
from oniya_bot.ai.background import BackgroundJobs
from oniya_bot.ai.planning import PLAN_CONTEXT_MESSAGES, Plan, needs_thinking, quick_plan
from oniya_bot.ai.prompts import PROMPTS_DIR, Profile, load
from oniya_bot.ai.signals import asks_rule, asks_schedule, claims_done, promises_later
from oniya_bot.ai.transcript import (
    CORRECTION_NOTE,
    NEWS_NOTE,
    TOOL_MARKUP,
    asks_news,
    build_conversation,
    clip_reply,
    corrects_answer,
    filter_sources,
    strip_tool_markup,
    tool_results_note,
    trailing_burst,
)
from oniya_bot.storage.models import LoggedMessage
from oniya_bot.storage.store import Store
from oniya_bot.tools import when as when_check
from oniya_bot.tools.context import ToolContext
from oniya_bot.tools.crosses import add_missing_changes, overdue_line
from oniya_bot.tools.definitions import TASK_TOOL_NAMES, TOOL_DEFS
from oniya_bot.tools.runner import ToolRunner

log = logging.getLogger("oniya-bot.llm")

API_BASE = "https://api.deepseek.com"
API_BETA_BASE = "https://api.deepseek.com/beta"  # 途中で止まった回答の続きを生成する機能（Chat Prefix Completion）用
BALANCE_CACHE_SEC = 55  # DeepSeek の残高を取り直す間隔（秒）。ステータスを1分ごとに更新するので、それより少し短くする


@dataclass
class LLMConfig:
    model: str = "deepseek-flash"
    max_tokens: int = 16384
    max_continuations: int = 3
    max_tool_rounds: int = 8
    reply_max_chars: int = 1800  # 返事の最大文字数。超えた分は打ち切る（0 なら打ち切らない）
    # 考えてから答えるモード: "auto"（発言の中身で切り替える）/ "on" / "off"。返事の要否の判定と要約では常にオフ
    thinking: str = "auto"
    web_search: bool = True
    fact_limit: int = 100  # システムの指示に入れる記憶の最大件数
    summary_limit: int = 10  # システムの指示に入れる過去の会話の要約の最大件数


FINAL_ANSWER_NOTE = (
    "関数を呼べる回数の上限に達しました。ここまでに得た情報だけで、質問に答えてください。"
    "調べきれなかった部分は、何が残っているかを一言書き、「続きを調べて」と言われたら続ける、と添えてください。"
    "関数がないとは書かないでください。関数呼び出しの記法は書かないでください。"
)
BRIEF_TIMEOUT = 8  # 直近の市況の取得を待つ秒数
SAY_TIMEOUT = 8  # スラッシュコマンドの返事の一言を待つ秒数
BRIEF_NOTE = (
    "（以下は bot が自動で取った今の値。返事の材料で、毎回言うものではない。"
    "聞かれたことに関わる値だけを使い、関係ない値動きを「ちなみに」で付け足さない。"
    "前の返事で言った値は、聞かれない限り繰り返さない）"
)
PROMISE_NOTE = (
    "確認: 相手があとで・その時刻に何かをするよう頼んでいるか、今の下書きがあとで何かをする（報告する・送る・まとめる・リマインドする）・"
    "これからやり方を変えると約束している・登録したと書いているように見えますが、この返事の中で予定の登録"
    "（schedule_task / create_reminder / create_recurring_post / add_event）も、やり方の保存（set_reply_style / save_skill / remember）も"
    "していません。このままでは、頼まれた時刻に何も起きません。\n"
    "- 頼まれている・約束したなら、今その関数を呼んで登録し、登録した日時を書いた返事に書き直す。\n"
    "- すでにある予定のやり方・中身・時刻・メンションを変える話なら、list_reminders で確かめ、update_reminder で直す。\n"
    "- 予定ではなく、これからの返事の書き方・作業のやり方を変えると引き受けたなら、set_reply_style・save_skill・remember で保存する"
    "（保存しないと次の会話では忘れる）。その指示が登録済みの予定（タスク・定期投稿・リマインダー）にも関わるなら、"
    "list_reminders で探して update_reminder で直す（メンションをやめる、短くする、など）。\n"
    "- 保存しても守れないこと（「あなたには変えられないこと」）なら note_code_fix で記録し、コードの修正がいると正直に書く。\n"
    "- 登録しない・できないなら、あとでやるとは書かずに書き直す。\n"
    "- 依頼でも約束でもない（ただの質問への答え、list_reminders で確かめた既存の予定の説明、など）なら、下書きをそのまま出力する。"
)
TASK_CLAIM_NOTE = (
    "確認: この予定はリマインダーの登録などを求めているか、今の下書きが登録・記録をしたと書いているように見えますが、"
    "この実行ではどの登録・記録も成功していません。このまま終わると、当日に何も起きません。\n"
    "- 「実行する予定」で頼まれている登録・記録なら、今その関数（create_reminder / add_cross / update_cross）を呼ぶ。\n"
    "- その後、「出力するもの」に従って書き直す。登録したことは書かない。登録できなければ、できなかったと書く。\n"
    "- 頼まれていない登録なら、登録はせず、登録したという部分を消す。\n"
    "- 同じ内容がすでに登録されている、登録する条件に当てはまらないなど、登録しないのが正しいなら、下書きをそのまま出力する。"
)


class DeepSeek(BackgroundJobs):
    def __init__(self, api_key: str, store: Store, cfg: LLMConfig, profile: Profile) -> None:
        self.client = AsyncOpenAI(api_key=api_key, base_url=API_BASE)
        self.beta = AsyncOpenAI(api_key=api_key, base_url=API_BETA_BASE)
        self.store = store
        self.cfg = cfg
        self.profile = profile
        self.tools = ToolRunner(api_key, store)
        self.tools.llm = self
        self._balance: tuple[float, dict[str, Any] | None] = (0.0, None)

    @property
    def name(self) -> str:
        return self.profile.name

    async def balance(self) -> dict[str, Any] | None:
        """DeepSeek の残高（/user/balance の結果）。5分間は前に取った値を使う。取れなければ None。"""
        fetched, value = self._balance
        if time.monotonic() - fetched < BALANCE_CACHE_SEC and fetched:
            return value
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
                async with s.get(f"{API_BASE}/user/balance", headers={"Authorization": f"Bearer {self.client.api_key}"}) as r:
                    value = await r.json() if r.status == 200 else None
        except Exception as e:  # 残高が取れなくても返事は止めない
            log.warning("DeepSeek の残高を取得できませんでした: %s", e)
            value = None
        self._balance = (time.monotonic(), value)
        return value

    # ---- プロンプトの組み立て ----
    def system_prompt(self, ctx: ToolContext) -> str:
        """変わらない部分のシステムの指示（1. 人格と口調、2. 道具の使い方）を返す。

        DeepSeek のキャッシュは、前回と同じ書き出しの部分に効き、変わった箇所より後ろには効かない。
        そのため変わらないものから順に送る。DeepSeek は関数の一覧（API の tools）を1つ目のシステムの指示の
        直後に置くため、1つ目のシステムの指示には変わらないものだけを入れる。送る順番は次のとおり。
          1. 人格と口調、共通の決まり、道具の使い方（1つ目のシステムの指示）: ファイルを書き換えない限り変わらない
          2. 関数の一覧（API の tools）: 変わらない
          3. サーバーの返信スタイル、共有メモリ、会話に出ている人の人物ノート（2つ目のシステムの指示、server_prompt()）:
             設定・記憶の追加・会話の終わりで変わる。人物ノートは会話に新しい人が加わったときにも変わる
          4. 会話の履歴（ユーザーのメッセージ）: 後ろに伸びる。上限を超えたら一度に減らす（history_window()）
          5. 現在の日時と返事をする発言（ユーザーのメッセージの最後）: 毎回変わる
        """
        values = {"name": self.name, "model": self.cfg.model,
                  "max_chars": str(self.cfg.reply_max_chars) if self.cfg.reply_max_chars > 0 else "2000"}

        # 1. 人格と口調
        parts = [load(PROMPTS_DIR / "RULES.md", **values)]
        soul = self.profile.soul(**values)
        if soul:
            parts.append("# 人格（口調・言い回しは「回答の書き方」よりこちらを優先する）\n\n" + soul)
        examples = self.profile.examples(**values)
        if examples:
            parts.append(
                f"# {self.name}の返事の例\n"
                f"「相手」の発言に対する{self.name}の返事の例。言い回しをそのまま繰り返さず、口調・長さ・返し方の参考にする。"
                "例の中の事実（数値や出来事）は、実際の質問への答えに使わない。\n\n" + examples
            )

        # 2. 道具の使い方とスキルの一覧
        parts.append(load(PROMPTS_DIR / "TOOLS.md", **values))
        parts.append(load(PROMPTS_DIR / "LIMITS.md", **values))
        skill_list = skills.prompt_section()
        if skill_list:
            parts.append(skill_list)
        return "\n\n".join(parts)

    def memory_day(self, m: Any) -> str:
        return f"{datetime.fromtimestamp(m['created_at'], self.store.tz):%Y-%m-%d %H:%M}"

    def server_prompt(self, ctx: ToolContext) -> str | None:
        """3. このサーバーの情報と決まり。何もなければ None。
        決まりは、要約やノートに埋もれず守られるよう、いちばん後ろ（会話のすぐ前）に置く。"""
        parts = []
        # 人物ノートは、会話に出ている人の分だけ渡す。ID の順に並べ、会話中に並びが変わらないようにする
        ids = sorted({*ctx.participants.values(), ctx.user_id})
        notes = [r for r in self.store.get_people(ctx.guild_id, ids) if r["note"]]
        if notes:
            parts.append(
                "# 人物ノート（この会話に出ている人について知っていること。〈 〉は表示名）\n"
                + "\n\n".join(f"## 〈{r['name']}〉\n{r['note']}" for r in notes)
            )
        summaries = self.store.list_memories(ctx.guild_id, "summary", self.cfg.summary_limit)
        if summaries:
            parts.append(
                "# 過去の会話の要約（古い順）\n"
                + "\n".join(f"- {self.store.fmt(m['created_at'])}: {m['content']}" for m in summaries)
            )
        style = self.store.get_style(ctx.guild_id)
        facts = self.store.list_memories(ctx.guild_id, "fact", self.cfg.fact_limit)
        if style or facts:
            rules = "# 必ず守る決まり・覚えていること\n\nこのサーバーで頼まれたこと。人格・スキルの書式・予定の指示と食い違うときも、ここに従う。\n"
            if style:
                rules += f"\n## 追加の指定\n{style}\n"
            if facts:
                rules += ("\n## 覚えていること（[id] 保存した日時 内容。食い違うときは、保存した日時の新しい方に従う）\n"
                          + "\n".join(f"[{m['id']}] {self.memory_day(m)} {m['content']}" for m in facts))
            parts.append(rules)
        return "\n\n".join(parts) or None

    def _tool_defs(self, names: set[str] | None = None) -> list[dict[str, Any]]:
        """渡す関数の一覧。names を指定すると、その関数だけにする。"""
        defs = TOOL_DEFS
        if not self.cfg.web_search:
            defs = [t for t in defs if t["function"]["name"] not in {"web_search", "read_url"}]
        if names is not None:
            defs = [t for t in defs if t["function"]["name"] in names]
        return defs

    def _record(self, kind: str, res: Any) -> None:
        """使用量を DB に残す（ダッシュボード用）。失敗しても返事は止めない。"""
        usage = getattr(res, "usage", None)
        if usage is None:
            return
        try:
            self.store.add_usage(
                "deepseek", kind, getattr(res, "model", self.cfg.model), usage.prompt_tokens or 0,
                getattr(usage, "prompt_cache_hit_tokens", 0) or 0, usage.completion_tokens or 0,
            )
        except Exception:
            log.exception("使用量を記録できませんでした")

    def _use_thinking(self, think: bool | None) -> bool:
        """THINKING が on / off ならそれに従い、auto なら呼び出し側の判断（なければオン）に従う。"""
        if self.cfg.thinking == "on":
            return True
        if self.cfg.thinking == "off":
            return False
        return True if think is None else think

    async def _create(
        self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None, beta: bool = False,
        kind: str = "reply", think: bool | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {}
        if tools:
            kwargs["tools"] = tools
        res = await complete(
            self.beta if beta else self.client,
            model=self.cfg.model,
            messages=messages,
            max_tokens=self.cfg.max_tokens,
            extra_body={"thinking": {"type": "enabled" if self._use_thinking(think) else "disabled"}},
            **kwargs,
        )
        choice = res.choices[0]
        usage = res.usage
        self._record(kind, res)
        log.info(
            "DeepSeek model=%s finish=%s input=%s (cache_hit=%s) output=%s tool_calls=%d",
            res.model, choice.finish_reason,
            usage.prompt_tokens if usage else "?", getattr(usage, "prompt_cache_hit_tokens", "?"),
            usage.completion_tokens if usage else "?", len(choice.message.tool_calls or []),
        )
        return choice

    # ---- 回答 ----
    async def plan(self, conversation: list[LoggedMessage]) -> Plan:
        """返事の前に、thinking を使うか・直近の市況を添えるかを決める（短い雑談は判定を呼ばずに決める）。"""
        if not conversation:
            return Plan(False, why="会話なし")
        quick = quick_plan(conversation[-1].content)
        if quick is not None:
            return quick
        try:
            res = await complete(
                self.client,
                model=self.cfg.model,
                messages=[
                    {"role": "system", "content": load(PROMPTS_DIR / "PLAN.md", name=self.name)},
                    {"role": "user", "content": build_conversation(conversation[-PLAN_CONTEXT_MESSAGES:], self.store, self.name)},
                ],
                max_tokens=120,
                response_format={"type": "json_object"},
                extra_body={"thinking": {"type": "disabled"}},
            )
            self._record("plan", res)
            return Plan.parse(json.loads(res.choices[0].message.content or "{}"))
        except Exception as e:  # 判定に失敗しても返事は止めない（語の手がかりで決める）
            log.warning("事前の判定に失敗しました: %s", e)
            think, why = needs_thinking(conversation[-1].content)
            return Plan(think, market=bool(signals.MARKET.search(conversation[-1].content)), why=why)

    async def market_brief(self, plan: Plan) -> str:
        """直近の市況と話題の銘柄の今の値。取れなければ空。"""
        if not plan.market:
            return ""
        try:
            return await asyncio.wait_for(self.tools.quotes.brief(plan.codes), BRIEF_TIMEOUT)
        except Exception as e:
            log.warning("直近の市況を取得できませんでした: %s", e)
            return ""

    async def answer(self, conversation: list[LoggedMessage], ctx: ToolContext, *, plan: Plan | None = None) -> str:
        """会話の最後の発言への返事を生成する。関数の呼び出しを処理し、出力上限で止まった場合は続きを生成する。

        plan（thinking を使うか、直近の市況を添えるか）が渡されなければ、ここで決める。
        """
        if plan is None:
            plan = await self.plan(conversation)
        correcting = corrects_answer(conversation)
        if correcting and not plan.think:
            plan.think, plan.why = True, "前の答えへの指摘"
        new_rule = any(asks_rule(m.content) for m in trailing_burst(conversation))
        if new_rule and not plan.think:
            plan.think, plan.why = True, "これからの決まり"  # 保存するか、変えられないことかを見分けさせる
        log.info("thinking=%s 市況=%s 銘柄=%s（%s）", "オン" if self._use_thinking(plan.think) else "オフ",
                 plan.market, ",".join(plan.codes) or "-", plan.why)
        messages: list[dict[str, Any]] = [{"role": "system", "content": self.system_prompt(ctx)}]
        server = self.server_prompt(ctx)
        if server:
            messages.append({"role": "system", "content": server})
        content = build_conversation(conversation, self.store, self.name)
        if correcting:
            content += "\n\n" + CORRECTION_NOTE
        if asks_news(conversation):
            content += "\n\n" + NEWS_NOTE
        if new_rule:
            content += "\n\n" + load(PROMPTS_DIR / "NEW_RULE.md")
        brief = await self.market_brief(plan)
        if brief:  # 毎回変わる内容なので、キャッシュが効くよう最後に置く
            content += "\n\n" + BRIEF_NOTE + "\n" + brief
        messages.append({"role": "user", "content": content})
        base_len = len(messages)
        tools = self._tool_defs()
        text = await self._complete(messages, ctx, tools, think=plan.think)
        asked = bool(conversation) and (asks_schedule(conversation[-1].content) or asks_rule(conversation[-1].content))
        if not ctx.in_task and not ctx.scheduled and not ctx.recorded and (asked or promises_later(text)):
            # 頼まれた予定を登録していない・口で約束しただけ（その時刻に何も起きない）の返事は、登録させるか書き直させる
            log.warning("予定の依頼・約束なのに登録していないため、確かめ直させます（依頼=%s）: %s", asked, text[:100])
            # 確かめ直しは、関数を確実に呼ばせるため thinking を使う。thinking なしで関数を呼んだ履歴をそのまま渡すと
            # thinking モードでは使えない（前の考えの内容を返す決まりがある）ので、関数の結果は文章にまとめて渡す
            retry = [*messages[:base_len], *tool_results_note(messages[base_len:]),
                     {"role": "system", "content": f"{PROMISE_NOTE}\n\n# 下書き\n{text}"}]
            text = await self._complete(retry, ctx, tools, think=True)
            if not ctx.scheduled and not ctx.recorded and promises_later(text):
                log.warning("確かめ直させても予定を登録しませんでした: %s", text[:100])
        for note in ctx.scheduled:  # 登録できた予定はログで確かめる（チャンネルには書かない）
            log.info("予定を登録しました: %s", note)
        text, fixed = when_check.fix_weekdays(text, self.store.now().date())
        if fixed:
            log.warning("返事の中の曜日を直しました: %s", "、".join(fixed))
        return text

    async def _complete(
        self, messages: list[dict[str, Any]], ctx: ToolContext, tools: list[dict[str, Any]], *, kind: str = "reply",
        think: bool | None = None,
    ) -> str:
        """関数の呼び出しを繰り返して回答を作る。出力上限で止まった場合は続きを生成する。

        messages の最後はユーザーのメッセージ（会話や、実行する予定の内容）にする。
        """
        base = list(messages)
        tool_log: list[str] = []  # 続きの生成で使う、関数の実行結果の記録
        choice = None
        for _ in range(self.cfg.max_tool_rounds):
            choice = await self._create(messages, tools=tools, kind=kind, think=think)
            calls = choice.message.tool_calls or []
            if not calls:
                break
            messages.append(choice.message.model_dump(exclude_none=True))
            for call in calls:
                result = await self.tools.run(call.function.name, call.function.arguments, ctx)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
                tool_log.append(f"## {call.function.name}({call.function.arguments})\n{result}")
        else:
            # 関数の呼び出しが上限回数まで続いた場合は、ここまでの結果で答えさせる。関数の一覧は会話より前に置かれるので、
            # 外すとそこから後ろのキャッシュが全部外れ、6万トークンを割引なしで送り直すことになる。まず一覧を残したまま頼む
            # （tool_choice="none" も、DeepSeek が一覧を外すので同じ）
            log.warning("関数の呼び出しが %d 回続いたため、ここまでの結果で答えさせます", self.cfg.max_tool_rounds)
            final = [*messages, {"role": "system", "content": FINAL_ANSWER_NOTE}]
            choice = await self._create(final, tools=tools, kind=kind, think=think)
            if choice.message.tool_calls:
                log.warning("それでも関数を呼ぼうとしたため、関数なしで答えさせます")
                choice = await self._create(final, tools=None, kind=kind, think=think)

        text = choice.message.content or ""
        if TOOL_MARKUP.search(text):
            # モデルが関数呼び出しを文字として書いてしまった場合は、関数なしでもう一度答えさせる
            log.warning("回答に関数呼び出しの記法が含まれていたため、答え直させます")
            retry = await self._create([*messages, {"role": "system", "content": FINAL_ANSWER_NOTE}], tools=None, kind=kind, think=think)
            text = strip_tool_markup(retry.message.content or "")
            choice = retry
            if not text:
                text = "調べきれませんでした。質問を具体的にしてもう一度送ってください。"
        finish = choice.finish_reason
        # 続きの生成（prefix）は関数呼び出しを含む履歴と一緒に使えないため、実行結果を文章にして渡す
        cont_base = base + (
            [{"role": "system", "content": "# この回答のために実行した関数の結果\n" + "\n\n".join(tool_log)}] if tool_log else []
        )
        for _ in range(self.cfg.max_continuations):
            if finish != "length":
                break
            if self.cfg.reply_max_chars > 0 and len(text) >= self.cfg.reply_max_chars:
                break  # どうせ打ち切るので、続きは生成しない（トークンのむだ）
            try:
                cont = await self._create(
                    [*cont_base, {"role": "assistant", "content": text, "prefix": True}], tools=None, beta=True, kind=kind, think=think
                )
            except OpenAIError as e:  # ここまでの答えは捨てずに送る
                log.warning("続きの生成に失敗しました: %s", e)
                break
            text += cont.message.content or ""
            finish = cont.finish_reason
        if finish == "length" and not (self.cfg.reply_max_chars > 0 and len(text) >= self.cfg.reply_max_chars):
            text += "\n\n（出力できる文字数の上限に達したため、ここで終わっています）"
        text, removed = filter_sources(text, "\n".join(tool_log) + "\n" + messages[len(base) - 1]["content"])
        if removed:
            log.warning("検索結果にない参考リンクを %d 件取り除きました", removed)
        clipped = clip_reply(text.strip(), self.cfg.reply_max_chars)
        if clipped != text.strip():
            log.info("返事が長すぎるため打ち切りました: %d字 → %d字", len(text.strip()), len(clipped))
        return clipped or "(空の応答)"

    async def should_reply(self, conversation: list[LoggedMessage], *, proactive: bool = False) -> tuple[bool, bool, Plan]:
        """メンションされていない最後の発言に返事をすべきかを判定する。(reply, end, plan) を返す。

        plan は、返事に thinking を使うか・直近の市況を添えるか（PLAN.md と同じ決め方を、判定と一緒に行う）。

        proactive が True のチャンネルでは、邪魔になる場合以外は返事をする判定（JUDGE_PROACTIVE.md）を使う。
        """
        res = await complete(
            self.client,
            model=self.cfg.model,
            messages=[
                {"role": "system", "content": load(PROMPTS_DIR / ("JUDGE_PROACTIVE.md" if proactive else "JUDGE.md"), name=self.name)},
                {"role": "user", "content": build_conversation(conversation, self.store, self.name)},
            ],
            max_tokens=150,
            response_format={"type": "json_object"},
            extra_body={"thinking": {"type": "disabled"}},
        )
        self._record("judge", res)
        try:
            data = json.loads(res.choices[0].message.content or "{}")
        except json.JSONDecodeError:
            log.warning("判定の出力を読めませんでした: %r", res.choices[0].message.content)
            return False, False, Plan(False)
        return bool(data.get("reply")), bool(data.get("end")), Plan.parse(data, why="判定")

    async def _plain(
        self, system: list[str], user: str, *, max_tokens: int, json_mode: bool = False, kind: str = "other",
        think: bool = False,
    ) -> str:
        """関数を使わない、短い生成（think=True のときだけ thinking を使う）。system は先頭から順にシステムの指示として送る。"""
        kwargs: dict[str, Any] = {"response_format": {"type": "json_object"}} if json_mode else {}
        res = await complete(
            self.client,
            model=self.cfg.model,
            messages=[*({"role": "system", "content": t} for t in system), {"role": "user", "content": user}],
            max_tokens=max_tokens,
            extra_body={"thinking": {"type": "enabled" if think else "disabled"}},
            **kwargs,
        )
        self._record(kind, res)
        usage = res.usage
        log.info(
            "DeepSeek (plain) kind=%s input=%s (cache_hit=%s) output=%s", kind,
            usage.prompt_tokens if usage else "?", getattr(usage, "prompt_cache_hit_tokens", "?"),
            usage.completion_tokens if usage else "?",
        )
        return (res.choices[0].message.content or "").strip()

    # ---- スラッシュコマンドの返事 ----
    async def say(self, ctx: ToolContext, what: str, *, keep: tuple[str, ...] = ()) -> str:
        """スラッシュコマンドの返事の一言を、人格の口調で書く。keep の語（時刻など）が抜けたら、失敗したら what をそのまま返す。"""
        system = [self.system_prompt(ctx), load(PROMPTS_DIR / "COMMAND.md", name=self.name)]
        try:
            text = strip_tool_markup(await asyncio.wait_for(
                self._plain(system, f"# 伝えること\n{what}", max_tokens=200, kind="command"), SAY_TIMEOUT,
            ))
        except Exception as e:  # 返事の言い回しだけなので、失敗しても元の文で返す
            log.warning("スラッシュコマンドの返事を作れませんでした: %s", e)
            return what
        if not text or any(k not in text for k in keep):
            return what
        return text

    # ---- 予定のタスク ----
    async def run_task(self, ctx: ToolContext, *, instruction: str, owner: str, registered_at: int, repeat: str) -> str | None:
        """登録しておいたタスクを、その時刻に関数を使って実行し、投稿する文章を返す。投稿しない場合は None。"""
        messages: list[dict[str, Any]] = [{"role": "system", "content": self.system_prompt(ctx)}]
        server = self.server_prompt(ctx)
        if server:
            messages.append({"role": "system", "content": server})
        messages.append({"role": "system", "content": load(PROMPTS_DIR / "TASK.md", name=self.name)})
        now = self.store.now()
        # 予定を登録した後に覚えたこと（「ブリーフィングは短く」など）は、予定の指示より新しいので、すぐ前に並べて優先させる
        newer = [m for m in self.store.list_memories(ctx.guild_id, "fact", self.cfg.fact_limit) if m["created_at"] > registered_at]
        later = ""
        if newer:
            later = (
                "# 予定を登録した後に決まったこと（必ず守る。下の「実行する予定」やスキルの書式と食い違うところは、こちらに従う）\n"
                + "\n".join(f"- [{m['id']}] {self.memory_day(m)} {m['content']}" for m in newer) + "\n\n"
            )
        messages.append({
            "role": "user",
            "content": (
                f"{later}# 実行する予定\n{instruction}\n\n"
                f"- 頼んだ人: 〈{owner}〉\n- 登録した日時: {self.store.fmt(registered_at)}\n- 繰り返し: {repeat}\n\n"
                f"# 現在の日時\n{now:%Y-%m-%d %H:%M}（{self.store.tz}）\n\n"
                # 会話の決まり（登録したら伝える など）に引きずられて作業の報告を投稿しやすいので、最後にもう一度示す
                "（最後の出力は「出力するもの」の1〜5のどれかに従う。リマインダーの登録だけの予定なら「なし」。"
                "クロスの確認がうまくいったら、新しく記録・変更した銘柄の一覧だけで、1文字目は〈。やったこと・やらなかったことの説明は書かない）"
            ),
        })
        base_len = len(messages)
        tools = self._tool_defs(TASK_TOOL_NAMES)
        text = (await self._complete(messages, ctx, tools, kind="task")).strip()
        # 登録を頼まれたのに試しもしなかった（試して失敗したなら、投稿でそう伝えている）
        tried = any(c["function"]["name"] == "create_reminder" for m in messages[base_len:] for c in m.get("tool_calls") or [])
        forgot = bool(signals.TASK_REGISTERS.search(instruction)) and not tried
        if (claims_done(text) or forgot) and not ctx.scheduled and not ctx.recorded:
            # 登録の報告は投稿しないので、登録し忘れても人は気づけない。登録させるか、事実どおりに書き直させる
            log.warning("タスクが登録していないため、確かめ直させます（%s）: %s", "登録し忘れ" if forgot else "登録したと書いた", text[:100])
            retry = [*messages[:base_len], *tool_results_note(messages[base_len:]),
                     {"role": "system", "content": f"{TASK_CLAIM_NOTE}\n\n# 下書き\n{text}"}]
            text = (await self._complete(retry, ctx, tools, kind="task", think=True)).strip()
            if claims_done(text) and not ctx.scheduled and not ctx.recorded:
                log.warning("確かめ直させても登録しませんでした: %s", text[:100])
        # メンションは bot が付けるので、モデルが書いた「<@名前>」のような偽のメンションは取り除く
        text = re.sub(r"<@!?[^\d>][^>]*>\s*", "", text).strip()
        text, fixed = when_check.fix_weekdays(text, self.store.now().date())
        if fixed:
            log.warning("タスクの結果の中の曜日を直しました: %s", "、".join(fixed))
        if text.strip("「」。 \n") in {"", "なし", "(空の応答)"}:  # 「なし。」のような書き方も、投稿しないとみなす
            text = ""
        # 記録・変更したクロスを書き漏らしていたら書き足す（記録を黙って変えない）
        text = add_missing_changes(text, ctx.cross_changes)
        if signals.CHECKS_CROSSES.search(instruction):  # 報告し忘れると、ずっとクロス中のまま残るため
            text = "\n\n".join(filter(None, [text, overdue_line(self.store, ctx.guild_id)]))
        return text or None
