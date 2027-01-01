"""ラズパイで動いている bot のダッシュボードを、手元のターミナルから読む（読み取りだけ）。

ブラウザでログインする代わりに、Cloudflare Access のサービストークンで通る。設定は README の「手元からログを読む」。
bot からは使わない。原因を調べるとき（持ち主に確認を頼まれたとき）に使う。記録を直すのは cli/edit.py（別の鍵）。

使い方（リポジトリの直下で）:
    uv run python -m cli.peek                          # 概要（起動時間・コードの版・残高・最近の警告）
    uv run python -m cli.peek logs                     # ログ（新しい順、200件）
    uv run python -m cli.peek logs -l WARNING          # 警告以上だけ
    uv run python -m cli.peek logs -q タスク -p 3      # 検索して、3ページ分（最大600件）
    uv run python -m cli.peek data                     # クロス・優待・リマインダー
"""

from __future__ import annotations

import argparse
import os
import sys
import urllib.error
import urllib.request
from urllib.parse import urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
from dotenv import load_dotenv

from oniya_bot.paths import ROOT

PAGES = ("overview", "logs", "data", "usage", "skills", "prompts", "tools")
TIMEOUT_SEC = 30


class PeekError(Exception):
    """読めなかった理由。鍵の値は入れない。"""


_BAD_KEY = "鍵（Client ID と Client Secret）が違うか、期限が切れている"
_NO_POLICY = "鍵は正しいが、アプリに、この鍵を許可する Service Auth のポリシーが付いていない"
_NO_LOGIN = "ログイン画面に回された。ポリシーの Action が Allow になっていないか（Service Auth にする）、鍵が正しいかを確かめる"
REFUSED = {301: _NO_LOGIN, 302: _NO_LOGIN, 303: _NO_LOGIN, 307: _NO_LOGIN, 308: _NO_LOGIN, 401: _BAD_KEY, 403: _NO_POLICY}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # ログイン画面や別のサイトへ、鍵を付けたまま進まない
        return None


def fetch(base: str, path: str, client_id: str, secret: str, data: bytes | None = None) -> str:
    """ダッシュボードの1ページの HTML。通れなければ PeekError。data（JSON）を渡すと、それを送る（cli/edit.py が使う）。"""
    url = urljoin(base.rstrip("/") + "/", path.lstrip("/"))
    want, got = urlsplit(base), urlsplit(url)
    if (want.scheme, want.netloc) != (got.scheme, got.netloc):
        raise PeekError("DASHBOARD_URL と違う場所は読まない")
    if got.scheme != "https" and got.hostname not in {"127.0.0.1", "localhost"}:
        raise PeekError("DASHBOARD_URL は https:// で始める（鍵を暗号化せずに送らないため）")
    request = urllib.request.Request(url, headers={
        "CF-Access-Client-Id": client_id, "CF-Access-Client-Secret": secret, "User-Agent": "oniya-bot-peek",
        **({"Content-Type": "application/json"} if data is not None else {}),
    }, data=data)
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=TIMEOUT_SEC) as response:
            return response.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        if e.code in {400, 401, 403} and e.headers.get_content_type() == "text/plain":  # Cloudflare の断りは HTML、bot の断りは文字だけ
            said = e.read(2000).decode("utf-8", "replace").strip()
            if e.code == 400:
                raise PeekError(f"bot が受け付けなかった: {said}") from None
            raise PeekError(f"Cloudflare は通れたが、bot が断った（HTTP {e.code}）: {said}。dashboard/server.py の認証とラズパイの設定を確かめる") from None
        if e.code == 404:
            raise PeekError("bot にこのページがない（HTTP 404）。新しいコードを /update で反映しているか確かめる") from None
        if e.code in REFUSED:
            raise PeekError(f"Cloudflare Access を通れない（HTTP {e.code}）。{REFUSED[e.code]}") from None
        raise PeekError(f"ダッシュボードがエラーを返した（HTTP {e.code}）。502・530 なら、bot かトンネルが止まっている") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise PeekError(f"つながらない: {getattr(e, 'reason', e)}") from None


def to_text(html: str) -> tuple[str, str | None]:
    """ページの本文を読みやすい文字にし、「さらに古いログ」の場所（なければ None）と一緒に返す。表は1行を1行にする。"""
    main = BeautifulSoup(html, "lxml").select_one("main.content")
    if main is None:
        raise PeekError("ダッシュボードのページではないものが返ってきた")
    older = next((a["href"] for a in main.select("a[href*='before=']")), None)
    for extra in main.select("svg, form, .chip"):
        extra.decompose()
    for row in main.select("tr"):
        cells = [c.get_text("\n" if c.pre else " ", strip=True) for c in row.find_all(["td", "th"])]
        row.replace_with(" | ".join(cells) + "\n")
    lines = [line.strip() for line in main.get_text("\n").splitlines()]
    return "\n".join(line for line in lines if line), older


def load_keys(id_key: str, secret_key: str) -> tuple[str, str, str]:
    """.env から、ダッシュボードの場所と鍵を読む。足りなければ PeekError（値は出さない）。"""
    load_dotenv(ROOT / ".env")
    names = ("DASHBOARD_URL", id_key, secret_key)
    base, client_id, secret = (os.getenv(k, "").strip() for k in names)
    missing = [k for k, v in zip(names, (base, client_id, secret)) if not v]
    if missing:
        raise PeekError(f".env に {'、'.join(missing)} がない（README の「ダッシュボード」）")
    return base, client_id, secret


def main_cli() -> int:
    parser = argparse.ArgumentParser(prog="python -m cli.peek", description="ダッシュボードを読む（読み取りだけ）")
    parser.add_argument("page", nargs="?", default="overview", choices=PAGES)
    parser.add_argument("-l", "--level", choices=("WARNING", "ERROR"), help="logs: この重さ以上だけ")
    parser.add_argument("-q", "--query", help="logs: この文字を含むものだけ")
    parser.add_argument("-p", "--pages", type=int, default=1, help="logs: 何ページ分さかのぼるか（1ページ200件）")
    args = parser.parse_args()
    try:
        base, client_id, secret = load_keys("DASHBOARD_CLIENT_ID", "DASHBOARD_CLIENT_SECRET")
    except PeekError as e:
        print(e, file=sys.stderr)
        return 2
    path: str | None = f"/{args.page}"
    if args.page == "logs":
        path += "?" + urlencode({k: v for k, v in (("level", args.level), ("q", args.query)) if v})
    try:
        for _ in range(max(1, args.pages)):
            text, path = to_text(fetch(base, path, client_id, secret))
            print(text)
            if not path:
                break
    except PeekError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())
