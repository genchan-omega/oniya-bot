"""ダッシュボードのページ: ホーム、概要、使用量、ログ、スキル、プロンプト、ツール。"""

from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from aiohttp import web

from oniya_bot.ai import skills
from oniya_bot.ai.prompts import PROFILES_DIR, PROMPTS_DIR
from oniya_bot.dashboard import applog
from oniya_bot.dashboard.ui import card, empty, esc, fmt_int, icon, kpi, markdown, table
from oniya_bot.paths import ROOT
from oniya_bot.tools.definitions import TASK_TOOL_NAMES, TOOL_DEFS

KIND_NAMES = {
    "reply": "返事", "judge": "判定", "plan": "事前判定", "summary": "要約", "notes": "人物ノート", "checkin": "声かけ", "command": "コマンドの返事",
    "benefits": "優待の読み取り", "task": "タスク", "analyze": "チャンネル分析", "vision": "画像の読み取り",
    "memory_tidy": "記憶の整理", "other": "その他",
}
KIND_COLORS = {
    "reply": "#7c5cff", "judge": "#22c3ee", "plan": "#38bdf8", "summary": "#f59e0b", "notes": "#10b981", "checkin": "#ec4899", "command": "#a3a3a3",
    "benefits": "#84cc16", "task": "#f97316", "analyze": "#a855f7", "vision": "#ff5c8a", "memory_tidy": "#64748b", "other": "#94a3b8",
}
TOOL_GROUPS = [
    ("会話・記憶", {"remember", "forget", "note_code_fix", "set_reply_style", "update_person_note", "search_messages"}),
    ("リマインダー・予定・声かけ", {"create_reminder", "create_recurring_post", "schedule_task", "list_reminders",
                              "cancel_reminder", "update_reminder", "add_event", "list_events", "delete_event", "add_followup",
                              "list_followups", "cancel_followup", "set_followups_for_me"}),
    ("チャンネル・スキル", {"list_channels", "read_channel", "find_message_link", "analyze_channel", "read_skill", "save_skill", "delete_skill"}),
    ("優待・クロス", {"add_benefit", "list_benefits", "update_benefit", "add_cross", "list_crosses", "update_cross"}),
    ("株のデータ", {"get_stock_quote", "get_market_overview", "get_stock_info", "get_gyakuhibu_history", "estimate_gyakuhibu", "get_rights_calendar",
                "list_disclosures", "read_disclosure", "watch_stock", "unwatch_stock", "list_watchlist", "query_db"}),
    ("Web", {"web_search", "read_url"}),
]


def _prices(text: str) -> tuple[float, float, float] | None:
    try:
        miss, hit, out = (float(x) for x in text.split(","))
        return miss, hit, out
    except ValueError:
        return None


class Pages:
    """Dashboard（server.py） に組み込む部分。"""

    # ---- ホーム ----
    async def home(self, request: web.Request) -> web.Response:
        applog.handler.flush_to(self.store)
        bot, db = self.bot, self.store.db
        await self.owner_avatar()
        now = self.store.now()
        greet = "おはよう" if 4 <= now.hour < 11 else "こんにちは" if now.hour < 18 else "こんばんは"
        who = f"、{self.owner_name}" if self.owner_name else ""
        up = int(time.time() - bot.started_at)
        uptime = f"{up // 86400}日{up % 86400 // 3600}時間" if up >= 86400 else f"{up // 3600}時間{up % 3600 // 60}分"
        online = bot.user is not None and bot.latency == bot.latency
        today = now.strftime("%Y-%m-%d")
        usage_today = [r for r in self.store.usage_by_day(2) if r["day"] == today]
        calls = sum(r["calls"] for r in usage_today)
        tokens = sum((r["input"] or 0) + (r["output"] or 0) for r in usage_today)
        errors = db.execute("SELECT COUNT(*) FROM app_logs WHERE level IN ('ERROR','CRITICAL') AND at >= ?",
                            (time.time() - 86400,)).fetchone()[0]
        crosses = db.execute("SELECT * FROM crosses WHERE status IN ('planned','open') ORDER BY last_cum_date").fetchall()
        soon = (now.date() + timedelta(days=30)).isoformat()
        benefits_soon = db.execute("SELECT COUNT(*) FROM benefits WHERE status = 'active' AND expires_on IS NOT NULL AND expires_on <= ?",
                                   (soon,)).fetchone()[0]
        reminders = db.execute("SELECT text, due_at, mode FROM reminders WHERE active = 1 ORDER BY due_at LIMIT 5").fetchall()
        hero = f"""<section class=hero><h2>{greet}{esc(who)}</h2>
<p>{esc(bot.deepseek.name)} bot は {'動いています' if online else '止まっています'}（起動して {esc(uptime)}）。</p>
<div class=pills><span class=pill><span class="dot {'ok' if online else 'ng'}"></span>{'オンライン' if online else 'オフライン'}</span>
<span class=pill>{icon("bolt", 13)} 今日 {fmt_int(calls)} 回</span><span class=pill>コード {esc(self.commit)}</span></div></section>"""
        kpis = "".join([
            kpi("今日のトークン", fmt_int(tokens), sub=f"{fmt_int(calls)} 回の呼び出し", icon_name="bolt"),
            kpi("クロス中・予定", fmt_int(len(crosses)), icon_name="swap"),
            kpi("30日以内に期限の優待", fmt_int(benefits_soon), icon_name="gift"),
            kpi("24時間のエラー", fmt_int(errors), icon_name="alert", tone="err" if errors else ""),
        ])
        # 次にあること: リマインダーと、クロスの権利付最終日・権利落ち日を時刻順に
        events: list[tuple[str, str]] = []
        for r in reminders:
            label = "タスク" if r["mode"] == "task" else "リマインダー"
            events.append((self.store.fmt(r["due_at"]) or "", f"<span class=badge>{label}</span> {esc(r['text'][:80])}"))
        for c in crosses:
            name = f"{esc(c['user_name'])} の <b>{esc(c['code'])}</b> {esc(c['company'] or '')}"
            if c["last_cum_date"] >= now.date().isoformat():
                events.append((c["last_cum_date"], f"<span class='badge planned'>権利付最終日</span> {name}"))
            if c["status"] == "open" and c["ex_date"] >= now.date().isoformat():
                events.append((c["ex_date"], f"<span class='badge open'>現渡し</span> {name}"))
        events.sort(key=lambda e: e[0])
        upnext = ("<ul class=upnext>" + "".join(f"<li><span class=when>{esc(w[:16])}</span><span class=what>{t}</span></li>"
                                                 for w, t in events[:6]) + "</ul>") if events else empty("予定はありません")
        n_skills = len(skills.load_all())
        tiles = [
            ("/overview", "gauge", "概要", "状態、残高、警告、次の予定をまとめて見る", f"エラー <strong>{fmt_int(errors)}</strong> 件（24時間）"),
            ("/usage", "chart", "使用量", "DeepSeek と Gemini の呼び出しとトークン数", f"今日 <strong>{fmt_int(tokens)}</strong> トークン"),
            ("/logs", "terminal", "ログ", "bot の動きとエラーを新しい順に", "絞り込み・検索できる"),
            ("/data", "database", "データ", "クロス・優待・リマインダー・監視銘柄", f"クロス <strong>{len(crosses)}</strong> 件"),
            ("/skills", "sparkles", "スキル", "決まった作業の手順書と基礎知識", f"<strong>{n_skills}</strong> 個"),
            ("/prompts", "file", "プロンプト", "人格と共通の指示のファイル", "Markdown で表示"),
            ("/tools", "wrench", "ツール", "bot が使える関数の一覧と説明", f"<strong>{len(TOOL_DEFS)}</strong> 個"),
        ]
        tile_html = "".join(
            f'<a class=tile href="{href}"><span class=ti>{icon(ic, 19)}</span><b>{esc(title)}</b><p>{esc(desc)}</p><span class=stat>{stat}</span></a>'
            for href, ic, title, desc, stat in tiles
        )
        body = f"""{hero}<div class=kpis>{kpis}</div>
<div class=home-cols><div><div class=section-title>メニュー</div><div class=tiles>{tile_html}</div></div>
<div><div class=section-title>次にあること</div>{card("", upnext)}</div></div>"""
        return await self.page(request, "ホーム", f"{bot.deepseek.name} bot console", body)

    # ---- 概要 ----
    async def deepseek_balance(self) -> Any:
        return await self.bot.deepseek.balance()

    async def overview(self, request: web.Request) -> web.Response:
        applog.handler.flush_to(self.store)
        bot = self.bot
        up = int(time.time() - bot.started_at)
        uptime = f"{up // 86400}日 {up % 86400 // 3600}時間" if up >= 86400 else f"{up // 3600}時間 {up % 3600 // 60}分"
        bal = await self.deepseek_balance()
        balance = " / ".join(f"{b.get('total_balance')} {b.get('currency')}" for b in (bal or {}).get("balance_infos", [])) or "—"
        today = self.store.now().strftime("%Y-%m-%d")
        rows = [r for r in self.store.usage_by_day(2) if r["day"] == today]
        calls = sum(r["calls"] for r in rows)
        tokens = sum((r["input"] or 0) + (r["output"] or 0) for r in rows)
        day_ago = time.time() - 86400
        problems = self.store.list_logs(levels=("WARNING", "ERROR", "CRITICAL"), limit=6)
        errors_24h = self.store.db.execute(
            "SELECT COUNT(*) FROM app_logs WHERE level IN ('ERROR','CRITICAL') AND at >= ?", (day_ago,)
        ).fetchone()[0]
        kpis = "".join([
            kpi("起動してから", esc(uptime), sub=f"コード {esc(self.commit)}", icon_name="clock"),
            kpi("今日の呼び出し", fmt_int(calls), sub=f"{fmt_int(tokens)} トークン", icon_name="bolt"),
            kpi("DeepSeek の残高", esc(balance), icon_name="wallet"),
            kpi("24時間のエラー", fmt_int(errors_24h), icon_name="alert", tone="err" if errors_24h else ""),
        ])
        status = [
            ("ログイン", str(bot.user) if bot.user else "未接続"),
            ("モデル", f"{bot.deepseek.cfg.model}（thinking {dict(auto='自動', on='オン', off='オフ').get(bot.deepseek.cfg.thinking, bot.deepseek.cfg.thinking)}）"),
            ("人格", bot.deepseek.name),
            ("画像の読み取り", bot.vision.model if bot.vision.enabled else "オフ"),
            ("サーバー", ", ".join(g.name for g in bot.guilds) or "なし"),
            ("起動した日時", self.store.fmt(int(bot.started_at))),
        ]
        status_html = "<table class=kv>" + "".join(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in status) + "</table>"
        reminders = self.store.db.execute(
            "SELECT text, due_at, rule, mode FROM reminders WHERE active = 1 ORDER BY due_at LIMIT 6"
        ).fetchall()
        rem_rows = [[f"<span class=nowrap>{esc(self.store.fmt(r['due_at']))}</span>",
                     f"<span class='badge {'task' if r['mode'] == 'task' else ''}'>{'タスク' if r['mode'] == 'task' else '定期' if r['rule'] else '1回'}</span>",
                     esc(r["text"][:90])] for r in reminders]
        counts = self.store.counts()
        count_html = "<div class=kpis style='margin:0'>" + "".join(
            f"<div class=kpi style='padding:10px 14px'><div class=kpi-t><span>{esc(k)}</span><b>{fmt_int(v)}</b></div></div>"
            for k, v in counts.items()
        ) + "</div>"
        body = f"""<div class=kpis>{kpis}</div>
<div class="grid g2">{card("状態", status_html, icon_name="home")}
{card("次のリマインダー・タスク", table(["日時", "種類", "内容"], rem_rows, raw=True) if rem_rows else empty("なし"), icon_name="clock", extra='<a class=more href="/data#reminders">すべて →</a>')}</div>
{card("最近の警告・エラー", self.log_table(problems, compact=True) if problems else empty("なし"), icon_name="alert", extra='<a class=more href="/logs?level=WARNING">ログ →</a>')}
{card("保存されている件数", count_html, icon_name="database")}"""
        sub = f"{bot.user or '未接続'} の様子"
        return await self.page(request, "概要", sub, body)

    # ---- 使用量 ----
    async def usage(self, request: web.Request) -> web.Response:
        try:
            days = max(1, min(int(request.query.get("days", "30") or 30), 400))
        except ValueError:
            days = 30
        rows = self.store.usage_by_day(days)
        by_day: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        by_kind: dict[tuple[str, str], dict[str, int]] = defaultdict(lambda: defaultdict(int))
        day_kind: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for r in rows:
            d, k = by_day[r["day"]], by_kind[(r["provider"], r["kind"])]
            for key in ("calls", "input", "cache_hit", "output"):
                d[key] += r[key] or 0
                k[key] += r[key] or 0
            day_kind[r["day"]][r["kind"]] += (r["input"] or 0) + (r["output"] or 0)
        prices = _prices(self.cfg.prices)

        def cost(v: dict[str, int]) -> str:
            if not prices:
                return ""
            miss, hit, out = prices
            c = ((v["input"] - v["cache_hit"]) * miss + v["cache_hit"] * hit + v["output"] * out) / 1_000_000
            return f"{c:,.3f} {self.cfg.price_currency}"

        total = defaultdict(int)
        for v in by_day.values():
            for key, val in v.items():
                total[key] += val
        cache_rate = (total["cache_hit"] / total["input"] * 100) if total["input"] else 0
        kpis = "".join([
            kpi(f"{days}日間の呼び出し", fmt_int(total["calls"]), icon_name="bolt"),
            kpi("入力トークン", fmt_int(total["input"]), sub=f"キャッシュ {cache_rate:.0f}%", icon_name="chart"),
            kpi("出力トークン", fmt_int(total["output"]), icon_name="chart"),
            kpi("金額の目安", esc(cost(total)) if prices else "—", sub="" if prices else "DEEPSEEK_PRICES を設定すると表示", icon_name="wallet"),
        ])
        kinds = sorted({k for (_, k) in by_kind}, key=lambda k: -sum(v[k] for v in day_kind.values()))
        peak = max((sum(v.values()) for v in day_kind.values()), default=0) or 1
        cols = []
        for day in sorted(day_kind):
            parts = "".join(
                f'<i style="height:{day_kind[day][k] / peak * 100:.2f}%;background:{KIND_COLORS.get(k, "#94a3b8")}"></i>'
                for k in kinds if day_kind[day][k]
            )
            tip = f"{day}: " + " / ".join(f"{KIND_NAMES.get(k, k)} {fmt_int(day_kind[day][k])}" for k in kinds if day_kind[day][k])
            cols.append(f'<div class=col title="{esc(tip)}">{parts}<span>{esc(day[5:])}</span></div>')
        legend = "".join(f'<span><i style="background:{KIND_COLORS.get(k, "#94a3b8")}"></i>{esc(KIND_NAMES.get(k, k))}</span>' for k in kinds)
        chart = (f'<div class="chart{" dense" if len(cols) > 16 else ""}">{"".join(cols)}</div><div class=legend>{legend}</div>'
                 if cols else empty("まだ記録がありません"))
        all_tokens = sum(v["input"] + v["output"] for v in by_kind.values()) or 1
        kind_rows = []
        for (p, k), v in sorted(by_kind.items(), key=lambda x: -(x[1]["input"] + x[1]["output"])):
            share = (v["input"] + v["output"]) / all_tokens * 100
            bar = f'<div class=share style="width:90px"><i style="width:{share:.1f}%;background:{KIND_COLORS.get(k, "#94a3b8")}"></i></div>'
            row = [f'<span class=nowrap><i style="display:inline-block;width:9px;height:9px;border-radius:3px;background:{KIND_COLORS.get(k, "#94a3b8")};margin-right:6px"></i>{esc(KIND_NAMES.get(k, k))}</span>',
                   esc(p), fmt_int(v["calls"]), fmt_int(v["input"]),
                   f"{(v['cache_hit'] / v['input'] * 100) if v['input'] else 0:.0f}%", fmt_int(v["output"]),
                   f"<span class=nowrap>{bar}</span>"]
            if prices:
                row.append(esc(cost(v)))
            kind_rows.append(row)
        head = ["種類", "API", "呼び出し", "入力", "キャッシュ", "出力", "割合"] + (["金額の目安"] if prices else [])
        day_rows = [[esc(day), fmt_int(v["calls"]), fmt_int(v["input"]), fmt_int(v["cache_hit"]), fmt_int(v["output"])]
                    + ([esc(cost(v))] if prices else []) for day, v in sorted(by_day.items(), reverse=True)]
        picker = "".join(f'<a class="chip{" on" if n == days else ""}" href="/usage?days={n}">{n}日</a>' for n in (7, 30, 90, 365))
        body = f"""<div class=bar-row>{picker}</div><div class=kpis>{kpis}</div>
{card("日ごとのトークン数", chart, icon_name="chart")}
{card(f"種類ごと（{days}日間）", table(head, kind_rows, num_cols={2, 3, 4, 5}, raw=True), icon_name="bolt")}
{card("日ごと", f"<details><summary class=muted>表を開く（{len(day_rows)}日分）</summary>{table(['日付', '呼び出し', '入力', 'うちキャッシュ', '出力'] + (['金額の目安'] if prices else []), day_rows, num_cols={1, 2, 3, 4, 5}, raw=True)}</details>", icon_name="clock")}"""
        return await self.page(request, "使用量", "DeepSeek と Gemini の呼び出しとトークン数", body)

    # ---- ログ ----
    def log_table(self, rows: list[Any], *, compact: bool = False) -> str:
        out = []
        for r in rows:
            when = datetime.fromtimestamp(r["at"], self.store.tz)
            first, _, rest = r["message"].partition("\n")
            detail = (f"<details><summary>{esc(first)}</summary><pre>{esc(rest)}</pre></details>"
                      if rest and not compact else esc(first))
            out.append(
                f"<tr><td class=nowrap>{when:%m/%d %H:%M:%S}</td>"
                f"<td><span class='badge {esc(r['level'].lower())}'>{esc(r['level'])}</span></td>"
                + ("" if compact else f"<td class='muted nowrap'>{esc(r['logger'])}</td>")
                + f"<td class=msg>{detail}</td></tr>"
            )
        return f"<div class=tw><table class=logs><tbody>{''.join(out)}</tbody></table></div>"

    async def logs(self, request: web.Request) -> web.Response:
        applog.handler.flush_to(self.store)
        level = request.query.get("level", "")
        q = request.query.get("q", "").strip()
        before = request.query.get("before")
        levels = {"WARNING": ("WARNING", "ERROR", "CRITICAL"), "ERROR": ("ERROR", "CRITICAL")}.get(level)
        rows = self.store.list_logs(levels=levels, query=q or None, before_id=int(before) if before and before.isdigit() else None)
        chips = "".join(
            f'<a class="chip{" on" if lv == level else ""}" href="/logs?{urlencode({"level": lv, "q": q})}">{label}</a>'
            for lv, label in [("", "すべて"), ("WARNING", "警告以上"), ("ERROR", "エラーのみ")]
        )
        older = (f'<p style="margin:12px 0 0"><a href="/logs?{urlencode({"level": level, "q": q, "before": rows[-1]["id"]})}">さらに古いログ →</a></p>'
                 if len(rows) >= 200 else "")
        form = (f'<form class=search method=get>{icon("search", 15)}<input type=hidden name=level value="{esc(level)}">'
                f'<input name=q value="{esc(q)}" placeholder="ログを検索"></form>')
        body = f"""<div class=bar-row>{chips}{form}</div>
{card("", (self.log_table(rows) if rows else empty("該当するログはありません")) + older)}
<p class=muted>INFO 以上のログを {esc(self.cfg.log_days)} 日分残しています（最大30秒遅れて表示されます）。</p>"""
        return await self.page(request, "ログ", "bot のログ（新しい順）", body)

    # ---- スキル・プロンプト ----
    async def skills_page(self, request: web.Request) -> web.Response:
        items = skills.load_all()
        sel = request.query.get("name") or (items[0].name if items else "")
        side = "".join(
            f'<a href="/skills?name={quote(s.name)}" class="{"on" if s.name == sel else ""}">{esc(s.name)}{" ✎" if s.user_made else ""}<small>{esc(s.description)}</small></a>'
            for s in items
        )
        cur = next((s for s in items if s.name == sel), None)
        if cur:
            where = "会話で作ったスキル" if cur.user_made else str(cur.path.relative_to(ROOT))
            meta = (f"<div class=meta><span class=badge>{esc(where)}</span></div>"
                    f"<p>{esc(cur.description)}</p>" + (f"<p class=muted>使う場面: {esc(cur.when)}</p>" if cur.when else ""))
            main = card(cur.name, meta + "<hr style='border:0;border-top:1px solid var(--line);margin:14px 0'>" + markdown(cur.body), icon_name="sparkles")
        else:
            main = card("", empty("スキルはありません"))
        body = f"<div class=split>{card('', f'<div class=list>{side}</div>', cls='flush')}{main}</div>"
        return await self.page(request, "スキル", "決まった作業の手順書（skills/*.md と、会話で作ったもの ✎）", body)

    def prompt_files(self) -> list[tuple[str, list[Path]]]:
        prof = PROFILES_DIR / self.bot.deepseek.profile.key
        return [
            ("共通の指示", sorted(PROMPTS_DIR.glob("*.md"))),
            ("人格", [p for p in sorted(prof.glob("*")) if p.is_file()]),
            ("返事の例", sorted((prof / "examples").glob("*.md"))),  # examples/few-shot/（配信の書き起こし）は出さない
        ]

    async def prompts_page(self, request: web.Request) -> web.Response:
        groups = self.prompt_files()
        rels = [str(p.relative_to(ROOT)) for _, files in groups for p in files]
        sel = request.query.get("file") or (rels[0] if rels else "")
        side = ""
        for label, files in groups:
            if not files:
                continue
            side += f"<div class=group>{esc(label)}</div>"
            for p in files:
                r = str(p.relative_to(ROOT))
                side += f'<a href="/prompts?file={quote(r)}" class="{"on" if r == sel else ""}">{esc(p.name)}<small>{esc(str(p.parent.relative_to(ROOT)))}</small></a>'
        if sel in rels:
            text = (ROOT / sel).read_text(encoding="utf-8")
            content = markdown(text) if sel.endswith(".md") else f"<pre>{esc(text)}</pre>"
            main = card(sel, content, icon_name="file")
        else:
            main = card("", empty("ファイルがありません"))
        body = f"<div class=split>{card('', f'<div class=list>{side}</div>')}{main}</div>"
        return await self.page(request, "プロンプト", "bot に渡している指示のファイル", body)

    # ---- ツール ----
    async def tools_page(self, request: web.Request) -> web.Response:
        defs = {t["function"]["name"]: t["function"] for t in TOOL_DEFS}
        grouped: list[tuple[str, list[str]]] = []
        seen: set[str] = set()
        for label, names in TOOL_GROUPS:
            members = [n for n in defs if n in names]
            seen.update(members)
            grouped.append((label, members))
        rest = [n for n in defs if n not in seen]
        if rest:
            grouped.append(("その他", rest))
        sections = ""
        for label, names in grouped:
            if not names:
                continue
            cards = ""
            for n in names:
                f = defs[n]
                params = f["parameters"]["properties"]
                req = set(f["parameters"].get("required", []))
                plist = "".join(
                    f"<li><code>{esc(k)}</code>{'<span class=req> 必須</span>' if k in req else ''} "
                    f"<span class=muted>{esc(v.get('description') or v.get('type', ''))}</span></li>"
                    for k, v in params.items()
                )
                tag = '<span class="badge task">タスクでも使える</span>' if n in TASK_TOOL_NAMES else ""
                cards += (f"<div class='tool' data-tool><h3><code>{esc(n)}</code>{tag}</h3><p>{esc(f['description'])}</p>"
                          + (f"<ul class=params>{plist}</ul>" if plist else "") + "</div>")
            sections += f"<div class=sect><b>{esc(label)}</b>{len(names)}</div><div class=tools>{cards}</div>"
        search = (f'<label class=search>{icon("search", 15)}<input data-filter="[data-tool]" placeholder="ツールを探す"></label>')
        body = f"<div class=bar-row>{search}<span class=muted>DeepSeek に渡しているツール {len(defs)} 個</span></div>{sections}"
        return await self.page(request, "ツール", "bot が使える関数の一覧と説明", body)
