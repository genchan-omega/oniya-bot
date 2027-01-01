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
import logging
import os
import subprocess
import time
from typing import TYPE_CHECKING, Any

import jwt
from aiohttp import web

from oniya_bot.dashboard.edit import RemoteEdit
from oniya_bot.dashboard.pages import Pages
from oniya_bot.dashboard.records import Records
from oniya_bot.dashboard.ui import layout
from oniya_bot.paths import ROOT

if TYPE_CHECKING:
    from oniya_bot.discord_app.client import OniyaBot

log = logging.getLogger("oniya-bot.web")


class Settings:
    """ダッシュボードの設定。.env の値は、import の時点ではなく使うときに読む。"""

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


def _git_commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                              text=True, timeout=5).stdout.strip() or "?"
    except (OSError, subprocess.SubprocessError):
        return "?"


class Dashboard(Pages, Records, RemoteEdit):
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
