"""bot の様子を見るダッシュボード（読み取り専用の Web ページ）。

bot と同じプロセスで動き、DASHBOARD_HOST:DASHBOARD_PORT（既定 127.0.0.1:8787）で待ち受ける。
外からは Cloudflare Tunnel（cloudflared）経由で開き、Cloudflare Access でログインした人だけが見られるようにする。

認証: Cloudflare Access が付ける Cf-Access-Jwt-Assertion（JWT）を、チームの公開鍵で検証する。
CF_ACCESS_TEAM_DOMAIN と CF_ACCESS_AUD を設定していなければ全て拒否する（手元で試すときだけ DASHBOARD_INSECURE=true）。
これで、Access の設定を間違えて公開してしまっても、中身は見えない。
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
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

import aiohttp
import jwt
from aiohttp import web

import applog
import skills
from prompts import PROFILES_DIR, PROMPTS_DIR
from tools import TASK_TOOL_NAMES, TOOL_DEFS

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
        self.insecure = os.getenv("DASHBOARD_INSECURE", "").strip().lower() in {"1", "true", "yes", "on"}
        # DeepSeek の料金（100万トークンあたり。入力(キャッシュなし),入力(キャッシュあり),出力）。設定すれば金額の目安を出す
        self.prices = os.getenv("DEEPSEEK_PRICES", "").strip()
        self.price_currency = os.getenv("DEEPSEEK_PRICE_CURRENCY", "USD")
        self.log_days = os.getenv("APP_LOG_DAYS", "14")


def enabled() -> bool:
    return bool(os.getenv("DASHBOARD_PORT", "").strip())


ROOT = Path(__file__).resolve().parent

KIND_NAMES = {
    "reply": "返事", "judge": "判定", "summary": "要約", "notes": "人物ノート", "checkin": "声かけ",
    "benefits": "優待の読み取り", "task": "タスク", "analyze": "チャンネル分析", "vision": "画像の読み取り",
    "other": "その他",
}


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


class Dashboard:
    def __init__(self, bot: OniyaBot) -> None:
        self.bot = bot
        self.store = bot.store
        self.cfg = cfg = Settings()
        self.commit = _git_commit()
        self.runner: web.AppRunner | None = None
        self.jwks = jwt.PyJWKClient(f"https://{cfg.team_domain}/cdn-cgi/access/certs", lifespan=3600) if cfg.team_domain else None
        self.balance: tuple[float, Any] = (0.0, None)
        app = web.Application(middlewares=[self.auth])
        app.add_routes([
            web.get("/", self.overview),
            web.get("/usage", self.usage),
            web.get("/logs", self.logs),
            web.get("/skills", self.skills_page),
            web.get("/prompts", self.prompts_page),
            web.get("/tools", self.tools_page),
            web.get("/data", self.data_page),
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
        return await handler(request)

    # ---- 共通の枠 ----
    def page(self, request: web.Request, title: str, body: str) -> web.Response:
        path = request.path
        nav = "".join(
            f'<a href="{href}"{" class=on" if (path == href or (href != "/" and path.startswith(href))) else ""}>{label}</a>'
            for href, label in [("/", "概要"), ("/usage", "使用量"), ("/logs", "ログ"), ("/data", "データ"),
                                ("/skills", "スキル"), ("/prompts", "プロンプト"), ("/tools", "関数")]
        )
        doc = f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)} · {esc(self.bot.deepseek.name)} bot</title><style>{CSS}</style></head>
<body><header><div class="brand">{esc(self.bot.deepseek.name)} <span>bot</span></div><nav>{nav}</nav>
<div class="who">{esc(request.get("email"))}</div></header>
<main><h1>{esc(title)}</h1>{body}</main></body></html>"""
        return web.Response(text=doc, content_type="text/html")

    # ---- 概要 ----
    async def deepseek_balance(self) -> Any:
        fetched, value = self.balance
        if time.time() - fetched < 300:
            return value
        try:
            key = self.bot.deepseek.client.api_key
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
                async with s.get("https://api.deepseek.com/user/balance", headers={"Authorization": f"Bearer {key}"}) as r:
                    value = await r.json() if r.status == 200 else None
        except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError):
            value = None
        self.balance = (time.time(), value)
        return value

    async def overview(self, request: web.Request) -> web.Response:
        applog.handler.flush_to(self.store)
        bot = self.bot
        up = int(time.time() - bot.started_at)
        uptime = f"{up // 86400}日 {up % 86400 // 3600}時間 {up % 3600 // 60}分"
        latency = f"{bot.latency * 1000:.0f} ms" if bot.latency == bot.latency else "?"
        status = [
            ("ログイン", str(bot.user) if bot.user else "未接続"),
            ("Discord の応答時間", latency),
            ("起動してから", uptime),
            ("コード", self.commit),
            ("モデル", f"{bot.deepseek.cfg.model}（thinking {'オン' if bot.deepseek.cfg.thinking else 'オフ'}）"),
            ("人格", bot.deepseek.name),
            ("画像の読み取り", bot.vision.model if bot.vision.enabled else "オフ"),
            ("サーバー", ", ".join(g.name for g in bot.guilds) or "なし"),
        ]
        bal = await self.deepseek_balance()
        if bal and bal.get("balance_infos"):
            status.append(("DeepSeek の残高", " / ".join(
                f"{b.get('total_balance')} {b.get('currency')}" for b in bal["balance_infos"])))
        today = self.store.now().strftime("%Y-%m-%d")
        rows = [r for r in self.store.usage_by_day(2) if r["day"] == today]
        calls = sum(r["calls"] for r in rows)
        tokens_in = sum(r["input"] or 0 for r in rows)
        tokens_out = sum(r["output"] or 0 for r in rows)
        counts = "".join(f"<div class=stat><b>{fmt_int(v)}</b><span>{esc(k)}</span></div>"
                         for k, v in self.store.counts().items())
        problems = self.store.list_logs(levels=("WARNING", "ERROR", "CRITICAL"), limit=8)
        reminders = self.store.db.execute(
            "SELECT text, due_at, rule, mode FROM reminders WHERE active = 1 ORDER BY due_at LIMIT 8"
        ).fetchall()
        body = f"""
<section class=grid2>
<div class=card><h2>状態</h2><table class=kv>{"".join(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in status)}</table></div>
<div class=card><h2>今日の使用量</h2><div class=stats>
<div class=stat><b>{fmt_int(calls)}</b><span>呼び出し</span></div>
<div class=stat><b>{fmt_int(tokens_in)}</b><span>入力トークン</span></div>
<div class=stat><b>{fmt_int(tokens_out)}</b><span>出力トークン</span></div></div>
<p class=more><a href="/usage">日ごとの使用量 →</a></p></div>
</section>
<section class=card><h2>保存されている件数</h2><div class=stats>{counts}</div></section>
<section class=grid2>
<div class=card><h2>最近の警告・エラー</h2>{self.log_table(problems, compact=True) if problems else "<p class=muted>なし</p>"}
<p class=more><a href="/logs?level=WARNING">ログを見る →</a></p></div>
<div class=card><h2>次のリマインダー・予定</h2><table>{"".join(
            f"<tr><td class=nowrap>{esc(self.store.fmt(r['due_at']))}</td><td>{'🤖 ' if r['mode'] == 'task' else ''}{'🔁 ' if r['rule'] else ''}{esc(r['text'][:120])}</td></tr>"
            for r in reminders) or "<tr><td class=muted>なし</td></tr>"}</table></div>
</section>"""
        return self.page(request, "概要", body)

    # ---- 使用量 ----
    async def usage(self, request: web.Request) -> web.Response:
        days = max(1, min(int(request.query.get("days", "30") or 30), 400))
        rows = self.store.usage_by_day(days)
        by_day: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        by_kind: dict[tuple[str, str], dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for r in rows:
            d, k = by_day[r["day"]], by_kind[(r["provider"], r["kind"])]
            for key in ("calls", "input", "cache_hit", "output"):
                d[key] += r[key] or 0
                k[key] += r[key] or 0
            d[r["provider"]] += (r["input"] or 0) + (r["output"] or 0)
        prices = _prices(self.cfg.prices)

        def cost(v: dict[str, int]) -> str:
            if not prices:
                return ""
            miss, hit, out = prices
            c = ((v["input"] - v["cache_hit"]) * miss + v["cache_hit"] * hit + v["output"] * out) / 1_000_000
            return f"{c:,.3f} {self.cfg.price_currency}"

        peak = max((d["input"] + d["output"] for d in by_day.values()), default=0) or 1
        bars = "".join(
            f'<div class=bar title="{esc(day)}: 入力 {fmt_int(d["input"])} / 出力 {fmt_int(d["output"])}">'
            f'<i style="height:{(d["input"] + d["output"]) / peak * 100:.1f}%"></i><span>{esc(day[5:])}</span></div>'
            for day, d in sorted(by_day.items())
        ) or "<p class=muted>まだ記録がありません</p>"
        cost_head = "<th>金額の目安</th>" if prices else ""
        kind_rows = "".join(
            f"<tr><td>{esc(p)}</td><td>{esc(KIND_NAMES.get(k, k))}</td><td class=num>{fmt_int(v['calls'])}</td>"
            f"<td class=num>{fmt_int(v['input'])}</td><td class=num>{(v['cache_hit'] / v['input'] * 100) if v['input'] else 0:.0f}%</td>"
            f"<td class=num>{fmt_int(v['output'])}</td>{f'<td class=num>{cost(v)}</td>' if prices else ''}</tr>"
            for (p, k), v in sorted(by_kind.items(), key=lambda x: -(x[1]["input"] + x[1]["output"]))
        )
        day_rows = "".join(
            f"<tr><td>{esc(day)}</td><td class=num>{fmt_int(v['calls'])}</td><td class=num>{fmt_int(v['input'])}</td>"
            f"<td class=num>{fmt_int(v['cache_hit'])}</td><td class=num>{fmt_int(v['output'])}</td>"
            f"{f'<td class=num>{cost(v)}</td>' if prices else ''}</tr>"
            for day, v in sorted(by_day.items(), reverse=True)
        )
        picker = " ".join(f'<a href="/usage?days={n}"{" class=on" if n == days else ""}>{n}日</a>' for n in (7, 30, 90, 365))
        note = "" if prices else '<p class=muted>金額の目安を出すには、.env に DEEPSEEK_PRICES=入力(キャッシュなし),入力(キャッシュあり),出力（100万トークンあたり）を書く。</p>'
        body = f"""<p class=tabs>{picker}</p>
<section class=card><h2>日ごとのトークン数（入力＋出力）</h2><div class=chart>{bars}</div></section>
<section class=card><h2>種類ごと（{days}日間）</h2><table><tr><th>API</th><th>種類</th><th>呼び出し</th><th>入力</th><th>キャッシュ</th><th>出力</th>{cost_head}</tr>{kind_rows}</table>{note}</section>
<section class=card><h2>日ごと</h2><table><tr><th>日付</th><th>呼び出し</th><th>入力</th><th>うちキャッシュ</th><th>出力</th>{cost_head}</tr>{day_rows}</table></section>"""
        return self.page(request, "使用量", body)

    # ---- ログ ----
    def log_table(self, rows: list[Any], *, compact: bool = False) -> str:
        out = []
        for r in rows:
            when = datetime.fromtimestamp(r["at"], self.store.tz)
            msg = r["message"]
            first, _, rest = msg.partition("\n")
            detail = f"<details><summary>{esc(first)}</summary><pre>{esc(rest)}</pre></details>" if rest and not compact else esc(first)
            out.append(
                f"<tr class=lv-{esc(r['level'].lower())}><td class=nowrap>{when:%m-%d %H:%M:%S}</td>"
                f"<td><span class=lv>{esc(r['level'])}</span></td>"
                + ("" if compact else f"<td class=muted>{esc(r['logger'])}</td>")
                + f"<td class=msg>{detail}</td></tr>"
            )
        return f"<table class=logs>{''.join(out)}</table>"

    async def logs(self, request: web.Request) -> web.Response:
        applog.handler.flush_to(self.store)
        level = request.query.get("level", "")
        q = request.query.get("q", "").strip()
        before = request.query.get("before")
        levels = {"INFO": None, "WARNING": ("WARNING", "ERROR", "CRITICAL"), "ERROR": ("ERROR", "CRITICAL")}.get(level)
        rows = self.store.list_logs(levels=levels, query=q or None, before_id=int(before) if before and before.isdigit() else None)
        filters = " ".join(
            f'<a href="/logs?{urlencode({"level": lv, "q": q})}"{" class=on" if lv == level else ""}>{label}</a>'
            for lv, label in [("", "すべて"), ("WARNING", "警告以上"), ("ERROR", "エラーのみ")]
        )
        older = (f'<p class=more><a href="/logs?{urlencode({"level": level, "q": q, "before": rows[-1]["id"]})}">さらに古いログ →</a></p>'
                 if len(rows) >= 200 else "")
        body = f"""<form class=tabs method=get>{filters}
<input type=hidden name=level value="{esc(level)}"><input name=q value="{esc(q)}" placeholder="ログを検索"><button>検索</button></form>
<section class=card>{self.log_table(rows) if rows else "<p class=muted>該当するログはありません</p>"}{older}</section>
<p class=muted>INFO 以上のログを {self.cfg.log_days} 日分残しています（最大30秒遅れて表示されます）。</p>"""
        return self.page(request, "ログ", body)

    # ---- スキル・プロンプト・関数 ----
    async def skills_page(self, request: web.Request) -> web.Response:
        items = skills.load_all()
        sel = request.query.get("name") or (items[0].name if items else "")
        side = "".join(f'<a href="/skills?name={quote(s.name)}"{" class=on" if s.name == sel else ""}>{esc(s.name)}</a>' for s in items)
        cur = next((s for s in items if s.name == sel), None)
        main = (f"<h2>{esc(cur.name)}</h2><p>{esc(cur.description)}</p>"
                + (f"<p class=muted>使う場面: {esc(cur.when)}</p>" if cur.when else "")
                + f"<p class=muted>{esc(cur.path.relative_to(ROOT))}</p><pre class=doc>{esc(cur.body)}</pre>") if cur else "<p class=muted>スキルはありません</p>"
        body = f"<div class=split><aside class=card>{side}</aside><section class=card>{main}</section></div>"
        return self.page(request, "スキル", body)

    def prompt_files(self) -> list[Path]:
        files = sorted(PROMPTS_DIR.glob("*.md"))
        prof = PROFILES_DIR / self.bot.deepseek.profile.key
        files += [p for p in sorted(prof.glob("*")) if p.is_file()]
        files += sorted((prof / "examples").glob("*.md"))  # examples/few-shot/（配信の書き起こし）は出さない
        return files

    async def prompts_page(self, request: web.Request) -> web.Response:
        files = self.prompt_files()
        rels = [str(p.relative_to(ROOT)) for p in files]
        sel = request.query.get("file") or (rels[0] if rels else "")
        side = "".join(f'<a href="/prompts?file={quote(r)}"{" class=on" if r == sel else ""}>{esc(r)}</a>' for r in rels)
        main = "<p class=muted>ファイルがありません</p>"
        if sel in rels:
            text = (ROOT / sel).read_text(encoding="utf-8")
            main = f"<h2>{esc(sel)}</h2><pre class=doc>{esc(text)}</pre>"
        body = f"<div class=split><aside class=card>{side}</aside><section class=card>{main}</section></div>"
        return self.page(request, "プロンプト", body)

    async def tools_page(self, request: web.Request) -> web.Response:
        rows = []
        for t in TOOL_DEFS:
            f = t["function"]
            params = f["parameters"]["properties"]
            req = set(f["parameters"].get("required", []))
            plist = "".join(
                f"<li><code>{esc(k)}</code>{'<b>*</b>' if k in req else ''} <span class=muted>{esc(v.get('description', v.get('type', '')))}</span></li>"
                for k, v in params.items()
            )
            rows.append(
                f"<div class=card><h2><code>{esc(f['name'])}</code>"
                + (' <span class=tag>タスクでも使える</span>' if f["name"] in TASK_TOOL_NAMES else "")
                + f"</h2><p>{esc(f['description'])}</p>" + (f"<ul class=params>{plist}</ul>" if plist else "") + "</div>"
            )
        body = f"<p class=muted>DeepSeek に渡している関数 {len(TOOL_DEFS)} 個（* は必須の引数）。</p>{''.join(rows)}"
        return self.page(request, "関数", body)

    # ---- データ ----
    async def data_page(self, request: web.Request) -> web.Response:
        db = self.store.db
        names = {g.id: g.name for g in self.bot.guilds}

        def table(head: list[str], rows: list[list[Any]]) -> str:
            if not rows:
                return "<p class=muted>なし</p>"
            return ("<table><tr>" + "".join(f"<th>{esc(h)}</th>" for h in head) + "</tr>"
                    + "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in rows) + "</table>")

        crosses = db.execute("SELECT * FROM crosses WHERE status IN ('planned','open') ORDER BY record_date, code").fetchall()
        benefits = db.execute("SELECT * FROM benefits WHERE status = 'active' ORDER BY expires_on IS NULL, expires_on LIMIT 200").fetchall()
        reminders = db.execute("SELECT * FROM reminders WHERE active = 1 ORDER BY due_at LIMIT 200").fetchall()
        watch = db.execute("SELECT w.*, p.name FROM watchlist w LEFT JOIN people p ON p.guild_id = w.guild_id AND p.user_id = w.user_id ORDER BY w.code").fetchall()
        chans = db.execute("SELECT * FROM channel_settings").fetchall()

        def chan(cid: int) -> str:
            ch = self.bot.get_channel(cid)
            return f"#{ch.name}" if ch is not None and hasattr(ch, "name") else str(cid)

        body = f"""
<section class=card><h2>優待クロス（予定・建てたもの）</h2>{table(
            ["人", "銘柄", "株数", "証券会社", "売り", "権利付最終日", "権利落ち日", "状態", "メモ"],
            [[r["user_name"], f"{r['code']} {r['company'] or ''}", r["shares"], r["broker"], r["short_type"],
              r["last_cum_date"], r["ex_date"], r["status"], r["note"]] for r in crosses])}</section>
<section class=card><h2>取得した優待（未使用）</h2>{table(
            ["人", "会社", "内容", "数量", "有効期限", "メモ"],
            [[r["user_name"], f"{r['code'] or ''} {r['company']}", r["content"], r["quantity"], r["expires_on"] or "なし", r["note"]] for r in benefits])}</section>
<section class=card><h2>有効なリマインダー・定期投稿・タスク</h2>{table(
            ["次の時刻", "種類", "チャンネル", "内容"],
            [[self.store.fmt(r["due_at"]), ("タスク" if r["mode"] == "task" else "定期投稿" if r["rule"] else "リマインダー"),
              chan(r["channel_id"]), r["text"][:200]] for r in reminders])}</section>
<section class=grid2>
<div class=card><h2>監視銘柄</h2>{table(["人", "銘柄", "メモ"], [[r["name"] or r["user_id"], r["code"], r["note"]] for r in watch])}</div>
<div class=card><h2>チャンネルの役割</h2>{table(["サーバー", "チャンネル", "積極的", "優待の報告", "知らせの送り先"],
            [[names.get(r["guild_id"], r["guild_id"]), chan(r["channel_id"]), "○" if r["proactive"] else "",
              "○" if r["benefit_reports"] else "", "○" if r["home"] else ""] for r in chans])}</div>
</section>"""
        return self.page(request, "データ", body)


CSS = """
:root{--bg:#f6f7f9;--fg:#1c2026;--muted:#6b7280;--card:#fff;--line:#e5e7eb;--accent:#4f46e5;--warn:#b45309;--err:#b91c1c}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--fg:#e6e8eb;--muted:#9aa1ab;--card:#171a21;--line:#2a2f39;--accent:#8b8cf8;--warn:#f59e0b;--err:#f87171}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 system-ui,-apple-system,"Hiragino Sans","Noto Sans JP",sans-serif}
header{display:flex;gap:20px;align-items:center;padding:10px 24px;background:var(--card);border-bottom:1px solid var(--line);position:sticky;top:0;flex-wrap:wrap}
.brand{font-weight:700;font-size:16px}.brand span{color:var(--muted);font-weight:400}
nav{display:flex;gap:4px;flex-wrap:wrap}nav a,.tabs a{padding:4px 10px;border-radius:6px;color:var(--fg);text-decoration:none}
nav a:hover,.tabs a:hover{background:var(--line)}nav a.on,.tabs a.on{background:var(--accent);color:#fff}
.who{margin-left:auto;color:var(--muted);font-size:12px}
main{max-width:1200px;margin:0 auto;padding:16px 24px 48px}h1{font-size:22px;margin:8px 0 16px}h2{font-size:15px;margin:0 0 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:16px;overflow-x:auto}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:16px}.grid2>.card{margin-bottom:0}.grid2{margin-bottom:16px}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:500;font-size:12px}.kv th{width:40%}td.num{text-align:right;font-variant-numeric:tabular-nums}
.nowrap{white-space:nowrap}.muted{color:var(--muted)}.more{margin:10px 0 0}a{color:var(--accent)}
.stats{display:flex;flex-wrap:wrap;gap:10px}.stat{min-width:110px;padding:8px 12px;border:1px solid var(--line);border-radius:8px}
.stat b{display:block;font-size:20px;font-variant-numeric:tabular-nums}.stat span{color:var(--muted);font-size:12px}
.chart{display:flex;align-items:flex-end;gap:3px;height:180px;padding-bottom:18px}
.bar{flex:1;height:100%;display:flex;flex-direction:column;justify-content:flex-end;position:relative;min-width:6px}
.bar i{display:block;background:var(--accent);border-radius:3px 3px 0 0;min-height:1px}
.bar span{position:absolute;bottom:-18px;left:50%;transform:translateX(-50%);font-size:10px;color:var(--muted);white-space:nowrap}
.chart:has(.bar:nth-child(20)) .bar:not(:nth-child(5n+1)) span{display:none}
.logs td{font-size:12.5px}.logs .msg{font-family:ui-monospace,Menlo,monospace;word-break:break-all}
.lv{font-size:11px;padding:1px 6px;border-radius:4px;border:1px solid var(--line)}
.lv-warning .lv{color:var(--warn);border-color:var(--warn)}.lv-error .lv,.lv-critical .lv{color:var(--err);border-color:var(--err)}
details summary{cursor:pointer}pre{white-space:pre-wrap;word-break:break-word;margin:6px 0 0;font:12.5px/1.6 ui-monospace,Menlo,monospace}
pre.doc{background:var(--bg);padding:12px;border-radius:8px;border:1px solid var(--line)}
.split{display:grid;grid-template-columns:260px 1fr;gap:16px}.split aside a{display:block;padding:5px 8px;border-radius:6px;text-decoration:none;color:var(--fg);word-break:break-all}
.split aside a.on{background:var(--accent);color:#fff}@media (max-width:800px){.split{grid-template-columns:1fr}}
.tabs{display:flex;gap:6px;align-items:center;flex-wrap:wrap}.tabs input{padding:5px 8px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg)}
.tabs button{padding:5px 12px;border:0;border-radius:6px;background:var(--accent);color:#fff}
.tag{font-size:11px;font-weight:400;color:var(--muted);border:1px solid var(--line);border-radius:4px;padding:1px 6px;margin-left:6px}
.params{margin:6px 0 0;padding-left:18px}.params li{margin:2px 0}code{font-family:ui-monospace,Menlo,monospace}
"""
