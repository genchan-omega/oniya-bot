"""bot の様子を見るダッシュボード（読み取り専用の Web ページ）と、手元から記録を直す入口（/edit）。

bot と同じプロセスで動き、DASHBOARD_HOST:DASHBOARD_PORT（既定 127.0.0.1:8787）で待ち受ける。
外からは Cloudflare Tunnel（cloudflared）経由で開き、Cloudflare Access でログインした人だけが見られるようにする。

認証: Cloudflare Access が付ける Cf-Access-Jwt-Assertion（JWT）を、チームの公開鍵で検証する。
CF_ACCESS_TEAM_DOMAIN と CF_ACCESS_AUD を設定していなければ全て拒否する（手元で試すときだけ DASHBOARD_INSECURE=true）。
これで、Access の設定を間違えて公開してしまっても、中身は見えない。

/edit だけは記録を変えられるので、専用のサービストークン（DASHBOARD_EDIT_CLIENT_ID）で来たときしか受け付けない。
ブラウザのログインや、読み取り用のトークンでは変えられない。未設定なら誰も変えられない。
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import subprocess
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

import aiohttp
import jwt
from aiohttp import web

import applog
import skills
from store import WEEKDAYS_JA, space_id
from webui import card, empty, icon, kpi, layout, markdown, table
from prompts import PROFILES_DIR, PROMPTS_DIR
from tools import TASK_TOOL_NAMES, TOOL_DEFS, ToolContext

if TYPE_CHECKING:
    from main import OniyaBot

log = logging.getLogger("oniya-bot.web")



class Settings:
    """ダッシュボードの設定。.env は main.py が import の後で読み込むので、使うときに読む（import の時点では読まない）。"""

    def __init__(self) -> None:
        self.port = os.getenv("DASHBOARD_PORT", "").strip()
        self.host = os.getenv("DASHBOARD_HOST", "127.0.0.1")
        self.team_domain = os.getenv("CF_ACCESS_TEAM_DOMAIN", "").strip().removeprefix("https://").rstrip("/")
        self.aud = os.getenv("CF_ACCESS_AUD", "").strip()
        self.edit_client_id = os.getenv("DASHBOARD_EDIT_CLIENT_ID", "").strip()  # /edit を使えるサービストークン（秘密ではない方）
        self.insecure = os.getenv("DASHBOARD_INSECURE", "").strip().lower() in {"1", "true", "yes", "on"}
        # DeepSeek の料金（100万トークンあたり。入力(キャッシュなし),入力(キャッシュあり),出力）。設定すれば金額の目安を出す
        self.prices = os.getenv("DEEPSEEK_PRICES", "").strip()
        self.price_currency = os.getenv("DEEPSEEK_PRICE_CURRENCY", "USD")
        self.log_days = os.getenv("APP_LOG_DAYS", "14")


def enabled() -> bool:
    return bool(os.getenv("DASHBOARD_PORT", "").strip())


ROOT = Path(__file__).resolve().parent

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


def _git_commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                              text=True, timeout=5).stdout.strip() or "?"
    except (OSError, subprocess.SubprocessError):
        return "?"


def _prices(text: str) -> tuple[float, float, float] | None:
    try:
        miss, hit, out = (float(x) for x in text.split(","))
        return miss, hit, out
    except ValueError:
        return None


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def fmt_int(n: Any) -> str:
    return f"{int(n or 0):,}"


# 手元から直せるもの（クロスとリマインダーだけ）。中身は会話で bot が使う関数と同じなので、日付の確認や権利日の計算も同じように効く
EDIT_TOOLS = ("list_crosses", "add_cross", "update_cross", "list_reminders", "create_reminder", "update_reminder", "cancel_reminder")
_JSON_TYPES = {"string": str, "integer": int, "boolean": bool, "array": list}


def check_edit(tool: Any, args: Any) -> dict[str, Any]:
    """/edit で頼まれた関数と引数を、関数の定義と突き合わせる。書き間違いを黙って通さない。問題があれば ValueError。"""
    if tool not in EDIT_TOOLS:
        raise ValueError(f"使えるのは {'、'.join(EDIT_TOOLS)} だけ")
    if not isinstance(args, dict):
        raise ValueError("args は {} の形で渡す")
    spec = next(t["function"]["parameters"] for t in TOOL_DEFS if t["function"]["name"] == tool)
    missing = [k for k in spec["required"] if k not in args]
    if missing:
        raise ValueError(f"{tool} に {'、'.join(missing)} がない")
    for key, value in args.items():
        prop = spec["properties"].get(key)
        if prop is None:
            raise ValueError(f"{tool} に {key} という項目はない（使えるのは {'、'.join(spec['properties'])}）")
        if type(value) is not _JSON_TYPES[prop["type"]]:  # True を整数として通さないよう、isinstance は使わない
            raise ValueError(f"{key} は {prop['type']} で渡す")
        if "enum" in prop and value not in prop["enum"]:
            raise ValueError(f"{key} は {'、'.join(prop['enum'])} のどれか")
    return dict(args)


class Dashboard:
    def __init__(self, bot: OniyaBot) -> None:
        self.bot = bot
        self.store = bot.store
        self.cfg = cfg = Settings()
        self.commit = _git_commit()
        self.runner: web.AppRunner | None = None
        self.jwks = jwt.PyJWKClient(f"https://{cfg.team_domain}/cdn-cgi/access/certs", lifespan=3600) if cfg.team_domain else None
        self.avatar: str | None = None  # 右上に出す、bot の持ち主の Discord のアイコン
        self.owner_name: str | None = None
        self.avatar_checked = 0.0
        app = web.Application(middlewares=[self.auth])
        app.add_routes([
            web.get("/", self.home),
            web.get("/overview", self.overview),
            web.get("/usage", self.usage),
            web.get("/logs", self.logs),
            web.get("/skills", self.skills_page),
            web.get("/prompts", self.prompts_page),
            web.get("/tools", self.tools_page),
            web.get("/data", self.data_page),
            web.post("/edit", self.edit),
        ])
        self.app = app

    async def start(self) -> None:
        cfg = self.cfg
        if not (cfg.team_domain and cfg.aud) and not cfg.insecure:
            log.warning("ダッシュボード: CF_ACCESS_TEAM_DOMAIN と CF_ACCESS_AUD が未設定のため、全てのアクセスを拒否します")
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, cfg.host, int(cfg.port)).start()
        log.info("ダッシュボード: http://%s:%s で待ち受けています", cfg.host, cfg.port)

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()

    # ---- 認証 ----
    @web.middleware
    async def auth(self, request: web.Request, handler: Any) -> web.StreamResponse:
        cfg = self.cfg
        if cfg.insecure:
            request["email"] = "（認証なし）"
            return await handler(request)
        if not (self.jwks and cfg.aud):
            return web.Response(status=503, text="ダッシュボードの認証（Cloudflare Access）が設定されていません")
        token = request.headers.get("Cf-Access-Jwt-Assertion") or request.cookies.get("CF_Authorization")
        if not token:
            return web.Response(status=401, text="Cloudflare Access を通してアクセスしてください")
        try:
            key = await asyncio.to_thread(self.jwks.get_signing_key_from_jwt, token)
            claims = jwt.decode(token, key.key, algorithms=["RS256"], audience=cfg.aud,
                                issuer=f"https://{cfg.team_domain}")
        except Exception as e:  # 期限切れ・署名違い・鍵を取れないなど
            log.warning("ダッシュボード: 認証に失敗しました: %s", type(e).__name__)
            return web.Response(status=403, text="認証に失敗しました")
        request["email"] = claims.get("email") or claims.get("sub") or "?"
        # サービストークンで来たときだけ、その Client ID が common_name に入り、sub は空になる
        request["service_token"] = claims.get("common_name") if not claims.get("sub") else None
        return await handler(request)

    # ---- 手元からの変更 ----
    async def edit(self, request: web.Request) -> web.Response:
        """クロス・リマインダーを1つ直す。本文は {"tool": 関数名, "args": 引数, "as": 誰の分か（省略すると持ち主）}。"""
        allowed = self.cfg.edit_client_id
        if not allowed or request.get("service_token") != allowed:
            log.warning("手元からの変更を断りました（専用の鍵ではない）")
            return web.Response(status=403, text="この鍵では記録を変えられない（DASHBOARD_EDIT_CLIENT_ID が未設定か、違う鍵）")
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("本文は {} の形で渡す")
            tool = body.get("tool")
            args = check_edit(tool, body.get("args") or {})
            ctx = await self.edit_context(body.get("as"))
            before = self.fill_edit(tool, args, ctx, named=bool(body.get("as")))
        except ValueError as e:  # JSON の書き間違いも含む
            return web.Response(status=400, text=str(e))
        if not tool.startswith("list_"):  # 間違えたときに戻せるよう、変える前の内容も残す
            log.info("手元からの変更: %s %s 変更前=%s", tool, json.dumps(args, ensure_ascii=False), json.dumps(before, ensure_ascii=False))
        text = await self.bot.deepseek.tools.run(tool, json.dumps(args, ensure_ascii=False), ctx)
        if text.startswith('{"error"'):
            return web.Response(status=400, text=json.loads(text)["error"])
        if before is not None:
            text = f'{{"before": {json.dumps(before, ensure_ascii=False)}, "result": {text}}}'
        return web.Response(text=text, content_type="application/json")

    async def edit_context(self, name: Any) -> ToolContext:
        """誰の分として、どのサーバーの記録を直すか。DM の記録は対象にしない。"""
        guilds = self.bot.guilds
        if len(guilds) != 1:
            raise ValueError(f"bot の入っているサーバーが {len(guilds)} 個なので、どこの記録か決められない")
        gid = guilds[0].id
        channel = self.store.home_channel(gid)
        if channel is None:
            raise ValueError("知らせの送り先のチャンネルが決まっていない（Discord の /channel で決める）")
        if name:
            person = self.store.find_person(gid, str(name))
            if person is None:
                raise ValueError(f"「{name}」という人は記録にない")
            uid, who = person["user_id"], person["name"]
        else:
            app = await self.bot.application_info()
            owner = app.team.owner if app.team and app.team.owner else app.owner
            uid, who = owner.id, owner.display_name
        return ToolContext(guild_id=gid, channel_id=channel, user_id=uid, user_name=who, participants={who: uid})

    def fill_edit(self, tool: str, args: dict[str, Any], ctx: ToolContext, *, named: bool) -> dict[str, Any] | None:
        """省略された項目を、頼まれていない通知が増えない方に決める。変える相手がある関数なら、今の内容を返す。"""
        before = None
        if tool in {"update_reminder", "cancel_reminder"}:
            before = self.store.get_reminder(ctx.guild_id, args["id"])
        elif tool == "update_cross":
            before = self.store.get_cross(ctx.guild_id, args["id"])
        if "id" in args and before is None:
            raise ValueError(f"id {args['id']} の有効な記録はない")
        if tool == "update_cross":
            args.setdefault("remind", bool(before["reminder_ids"]))  # もともと入っていたときだけ入れ直す
        elif tool == "add_cross":
            args.setdefault("remind", False)
            if not args.get("about") and not named:
                raise ValueError("誰のクロスか（about）がない")
        elif tool == "create_reminder":
            args.setdefault("mention_user", named)
        elif tool == "list_crosses":
            args.setdefault("about", ctx.user_name if named else "all")
        return dict(before) if before is not None else None

    # ---- 共通の枠 ----
    async def owner_avatar(self) -> str | None:
        """bot の持ち主（チームならチームの持ち主）の Discord のアイコン。1時間ごとに確かめ直す。"""
        if time.time() - self.avatar_checked < 3600:
            return self.avatar
        self.avatar_checked = time.time()
        try:
            app = await self.bot.application_info()
            owner = app.team.owner if app.team and app.team.owner else app.owner
            self.avatar = owner.display_avatar.url if owner else None
            self.owner_name = (getattr(owner, "global_name", None) or getattr(owner, "name", None)) if owner else None
        except Exception:
            log.debug("持ち主のアイコンを取れませんでした", exc_info=True)
        return self.avatar

    def bot_avatar(self) -> str | None:
        """左上に出す bot 自身の Discord のアイコン（未接続ならロゴのマーク）。"""
        user = self.bot.user
        avatar = getattr(user, "display_avatar", None)
        return avatar.url if avatar is not None else None

    async def page(self, request: web.Request, title: str, subtitle: str, body: str) -> web.Response:
        bot = self.bot
        online = bot.user is not None and bot.latency == bot.latency
        status = f"Discord {bot.latency * 1000:.0f} ms" if online else "Discord 未接続"
        doc = layout(
            title=title, subtitle=subtitle, path=request.path, body=body, bot_name=bot.deepseek.name,
            email=str(request.get("email") or ""), avatar=await self.owner_avatar(), online=online, status_text=status,
            brand_img=self.bot_avatar(),
        )
        return web.Response(text=doc, content_type="text/html")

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

    # ---- データ ----
    async def data_page(self, request: web.Request) -> web.Response:
        db = self.store.db
        names = {g.id: g.name for g in self.bot.guilds}

        def chan(cid: int) -> str:
            who = db.execute("SELECT name FROM people WHERE guild_id = ? ORDER BY updated_at DESC", (space_id(None, cid),)).fetchone()
            if who:  # DM は相手の名前で出す
                return f"DM（{who['name']}）"
            ch = self.bot.get_channel(cid)
            return f"#{ch.name}" if ch is not None and hasattr(ch, "name") else str(cid)

        crosses = db.execute("SELECT * FROM crosses WHERE status IN ('planned','open') ORDER BY last_cum_date, code, user_name").fetchall()
        benefits = db.execute("SELECT * FROM benefits WHERE status = 'active' ORDER BY expires_on IS NULL, expires_on LIMIT 200").fetchall()
        reminders = db.execute("SELECT * FROM reminders WHERE active = 1 ORDER BY due_at LIMIT 200").fetchall()
        watch = db.execute("SELECT w.*, p.name FROM watchlist w LEFT JOIN people p ON p.guild_id = w.guild_id AND p.user_id = w.user_id ORDER BY w.code").fetchall()
        chans = db.execute("SELECT * FROM channel_settings").fetchall()
        today = self.store.now().date()

        def days_left(d: str | None) -> str:
            if not d:
                return "期限なし"
            left = (datetime.fromisoformat(d).date() - today).days
            return f"{esc(d)} <span class=muted>（あと{left}日）</span>" if left >= 0 else f"{esc(d)} <span class=muted>（期限切れ）</span>"

        sections = [
            ("crosses", "優待クロス", "database", cross_board(crosses, today)),
            ("reminders", "リマインダー・定期投稿・タスク", "clock", reminder_board(reminders, today, tz=self.store.tz, chan=chan)),
            ("benefits", "取得した優待（未使用）", "wallet", table(
                ["人", "会社", "内容", "数量", "有効期限", "メモ"],
                [[esc(r["user_name"]), f"{esc(r['code'] or '')} {esc(r['company'])}", esc(r["content"]), esc(r["quantity"] or ""),
                  days_left(r["expires_on"]), esc(r["note"] or "")] for r in benefits], raw=True)),
            ("watch", "監視銘柄", "search", table(["人", "銘柄", "メモ"], [[r["name"] or r["user_id"], r["code"], r["note"]] for r in watch])),
            ("channels", "チャンネルの役割", "terminal", table(
                ["サーバー", "チャンネル", "積極的に話す", "優待の報告", "知らせの送り先"],
                [[names.get(r["guild_id"], "DM" if r["guild_id"] < 0 else r["guild_id"]), chan(r["channel_id"]), "○" if r["proactive"] else "",
                  "○" if r["benefit_reports"] else "", "○" if r["home"] else ""] for r in chans])),
        ]
        counts = {"crosses": len(crosses), "benefits": len(benefits), "reminders": len(reminders), "watch": len(watch), "channels": len(chans)}
        nav = "".join(f'<a class="chip{"" if counts[key] else " dim"}" href="#{key}">{esc(title)} <b>{counts[key]}</b></a>'
                      for key, title, _, _ in sections)
        body = f'<div class="bar-row anchor-nav">{nav}</div>' + "".join(
            f'<div id="{key}" style="scroll-margin-top:130px">{card(title, content, icon_name=ic)}</div>' for key, title, ic, content in sections
        )
        return await self.page(request, "データ", "bot が覚えている優待・クロス・予定など", body)


# ---- データページの部品（表だと横に長く、同じ銘柄が何行も並んで見にくいため、まとめて出す） ----
def _day(d: date) -> str:
    return f"{d.month}/{d.day}({WEEKDAYS_JA[d.weekday()]})"


def _until(d: date, today: date) -> str:
    left = (d - today).days
    return "今日" if left == 0 else "明日" if left == 1 else f"あと{left}日" if left > 0 else f"{-left}日前"


def cross_board(rows: list[Any], today: date) -> str:
    """クロスを人ごとにまとめ、その人の銘柄を権利付最終日の順に並べる。メモは開いたときだけ出す。"""
    if not rows:
        return empty("なし")
    by_person: dict[str, list[Any]] = {}
    for r in rows:
        by_person.setdefault(r["user_name"], []).append(r)
    planned = sum(r["status"] == "planned" for r in rows)
    out = [f'<p class="xsum">{len(by_person)}人 · {len(rows)}件 · {len({r["code"] for r in rows})}銘柄'
           + (f' · <span class="badge planned">予定 {planned}</span>' if planned else "") + "</p>"]
    # 持っている銘柄が多い人から。同じ数なら名前の順
    for name, held in sorted(by_person.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        held = sorted(held, key=lambda r: (r["last_cum_date"], r["code"]))
        lines = "".join(_cross_line(r, today) for r in held)
        notes = [r for r in held if r["note"]]
        memo = (f"<details class=xmemo><summary>メモ {len(notes)}</summary><ul>"
                + "".join(f"<li><b>{esc(r['code'])} {esc(r['company'] or '')}</b> {esc(r['note'])}</li>" for r in notes)
                + "</ul></details>") if notes else ""
        out.append(f'<div class="xstock"><div class="xname"><b class="xwho">{esc(name)}</b>'
                   f'<span class="muted">{len(held)}銘柄</span></div><div class="xlines">{lines}</div>{memo}</div>')
    return "".join(out)


def _cross_line(r: Any, today: date) -> str:
    d = date.fromisoformat(r["last_cum_date"])
    left = (d - today).days
    tone = " soon" if 0 <= left <= 3 else " past" if left < 0 else ""
    extra = " · ".join(esc(x) for x in (r["broker"], r["short_type"]) if x and x != "不明")
    status = ' <span class="badge planned">予定</span>' if r["status"] == "planned" else ""
    return (f'<div class="xline"><span class="xco"><b>{esc(r["code"])}</b> {esc(r["company"] or "")}{status}</span>'
            f'<span class="xsh"><b>{r["shares"] or "?"}株</b>{f" <small>{extra}</small>" if extra else ""}</span>'
            f'<span class="xdate{tone}">{_day(d)} <small>{_until(d, today)}</small></span></div>')


def reminder_board(rows: list[Any], today: date, *, tz: Any, chan: Any) -> str:
    """予定を次の時刻の順に、種類・チャンネル・内容の頭だけで並べる。長い内容は開いたときだけ全文を出す。"""
    if not rows:
        return empty("なし")
    items = []
    for r in rows:
        at = datetime.fromtimestamp(r["due_at"], tz)
        kind, cls = ("タスク", "task") if r["mode"] == "task" else ("定期投稿", "") if r["rule"] else ("リマインダー", "")
        text = r["text"]
        body = (f"<details class=xmemo><summary>{esc(text[:90])}…</summary><p>{esc(text)}</p></details>"
                if len(text) > 90 else f"<p>{esc(text)}</p>")
        items.append(f'<li><div class="when"><b>{_day(at.date())} {at:%H:%M}</b><small>{_until(at.date(), today)}</small></div>'
                     f'<div class="what"><span class="badge {cls}">{kind}</span> <span class="muted">{esc(chan(r["channel_id"]))}</span>'
                     f"{body}</div></li>")
    return f'<ul class="upnext xrem">{"".join(items)}</ul>'
