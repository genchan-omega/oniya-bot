"""株の外部データの取得: invest-jp.net（銘柄・優待・逆日歩の履歴）と TDnet（適時開示）。

取得したデータは Store に保存し、DeepSeek にはそこから必要な分だけを関数（tools.py）で渡す。
逆日歩の見込みなどの計算は、DeepSeek ではなくここで行う。
"""

from __future__ import annotations

import asyncio
import logging
import re
import statistics
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests

import investjp_parse
from market_calendar import month_end, rights_schedule

log = logging.getLogger("oniya-bot.market")

INVESTJP_URL = "https://www.invest-jp.net/yuutai/detail/{code}"
INVESTJP_INTERVAL = 5.0  # invest-jp.net へのアクセスの最小間隔（秒）。サイトに負担をかけないため
INVESTJP_TTL = 6 * 3600  # 取得した銘柄ページを使い回す秒数
TDNET_LIST_URL = "https://www.release.tdnet.info/inbs/I_list_{page:03d}_{day}.html"
TDNET_BASE = "https://www.release.tdnet.info/inbs/"
TDNET_MAX_PAGES = 20  # 1日の一覧のページ数の上限（1ページ100件）

CODE_RE = re.compile(r"^[0-9][0-9A-Z]{3}$")

# 開示の題名につけるタグ。(タグ, 題名に含まれる語のどれか)。上から順に判定し、当てはまるものを全て付ける
DISCLOSURE_TAGS: list[tuple[str, tuple[str, ...]]] = [
    ("優待", ("株主優待", "優待制度", "優待の")),
    ("優待廃止", ("株主優待制度の廃止", "株主優待の廃止", "優待制度の廃止")),
    ("分割・併合", ("株式分割", "株式併合")),
    ("配当", ("配当", "剰余金の処分", "増配", "減配", "無配")),
    ("業績修正", ("業績予想の修正", "業績予想修正", "通期業績予想", "予想と実績との差異")),
    ("決算", ("決算短信",)),
    ("上場廃止・TOB", ("上場廃止", "公開買付け", "公開買付", "MBO", "株式交換", "完全子会社化", "スクイーズアウト")),
    ("自社株買い", ("自己株式の取得", "自己株式取得")),
    ("権利", ("基準日", "株主総会")),
]
# 監視している銘柄・保有中の優待の銘柄で、この中のタグが付いた開示が出たら知らせる
ALERT_TAGS = {"優待", "優待廃止", "分割・併合", "配当", "業績修正", "上場廃止・TOB"}


def normalize_code(code: Any) -> str:
    """'7203', '７２０３', '72030'（TDnet の5桁）などを4桁の銘柄コードにする。"""
    text = str(code).strip().upper().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if len(text) == 5 and text.endswith("0"):
        text = text[:4]
    if not CODE_RE.match(text):
        raise ValueError(f"銘柄コードの形ではありません: {code}（4桁で指定する）")
    return text


def tag_title(title: str) -> list[str]:
    return [tag for tag, words in DISCLOSURE_TAGS if any(w in title for w in words)]


@dataclass
class Disclosure:
    id: str  # PDF のファイル名（拡張子なし）。TDnet 内で一意
    code: str
    company: str
    title: str
    url: str
    published_at: int
    exchange: str
    tags: list[str]


class MarketData:
    def __init__(self, store: Any, tz: ZoneInfo) -> None:
        self.store = store
        self.tz = tz
        self._investjp_lock = asyncio.Lock()
        self._last_investjp = 0.0
        self._http: aiohttp.ClientSession | None = None

    async def http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(
                headers={"User-Agent": "Mozilla/5.0 (compatible; oniya-bot)"},
                timeout=aiohttp.ClientTimeout(total=30),
            )
        return self._http

    async def close(self) -> None:
        if self._http and not self._http.closed:
            await self._http.close()

    # ---- invest-jp.net ----
    async def stock(self, code: str, *, refresh: bool = False) -> dict[str, Any]:
        """銘柄ページの内容。保存してから INVESTJP_TTL 秒以内なら取り直さない。"""
        code = normalize_code(code)
        cached = self.store.get_stock_page(code)
        if cached and not refresh and time.time() - cached["fetched_at"] < INVESTJP_TTL:
            return cached["data"]
        async with self._investjp_lock:
            wait = INVESTJP_INTERVAL - (time.monotonic() - self._last_investjp)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                html = await asyncio.to_thread(self._download_investjp, code)
            finally:
                self._last_investjp = time.monotonic()
        data = investjp_parse.parse_html(html) if html else None
        if not data:
            if cached:  # 取り直せなかったときは、古くても保存してある分を使う
                return cached["data"]
            raise ValueError(f"invest-jp.net に銘柄 {code} のページがありません")
        self.store.save_stock_page(code, data)
        return data

    @staticmethod
    def _download_investjp(code: str) -> str | None:
        r = curl_requests.get(INVESTJP_URL.format(code=code), impersonate="chrome110", timeout=30)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.text

    def stock_summary(self, data: dict[str, Any]) -> dict[str, Any]:
        """DeepSeek に渡す銘柄の概要（長い表は直近の分だけ）。"""
        fees = data.get("fees") or []
        return {
            "銘柄": f"{data.get('code')} {data.get('name')}",
            "信用区分": data.get("credit_type"),
            "市場": data.get("market"),
            "業種": data.get("industry"),
            "売買単位": data.get("lot_size"),
            "決算日": data.get("settlement_date"),
            "優待権利日": data.get("benefit_rights_date"),
            "優待": [
                f"{i.get('condition')}: {i.get('content')}" for i in (data.get("benefit_items") or [])
            ] or (data.get("benefit_desc") or "")[:600],
            "優待の注記": [
                s.get("post_text") for s in (data.get("benefit_sections") or []) if s.get("post_text")
            ][:3],
            "配当（直近）": [
                f"{d.get('period')}: {d.get('amount')}円{'（予想）' if d.get('is_forecast') else ''}"
                for d in (data.get("dividends") or [])[:3]
            ],
            "直近の逆日歩（権利付最終日ごと、1株1日あたり円）": [
                {"日付": f["date"], "逆日歩": f["fee"], "最高料率": f["max_fee"], "日数": f["days"],
                 "終値": f["close_price"], "規制": f.get("restriction") or None}
                for f in fees[:4]
            ],
            "直近の日々の品貸料（1株1日あたり円）": [
                {"日付": d["date"], "逆日歩": d["fee"], "最高料率": d["max_fee"], "日数": d["days"],
                 "差引残高": d.get("net_balance")}
                for d in (data.get("daily_lending") or [])[:3]
            ],
            "株式分割・併合": [f"{s.get('date')}: {s.get('description')}" for s in (data.get("splits") or [])[:3]],
            "直近の適時開示": [f"{d.get('date')}: {d.get('content')}" for d in (data.get("disclosures") or [])[:5]],
            "出典": INVESTJP_URL.format(code=data.get("code")),
        }

    def rights_history(self, data: dict[str, Any], month: int | None = None) -> list[dict[str, Any]]:
        rows = data.get("fees") or []
        if month:
            rows = [r for r in rows if _month_of_rights(r["date"]) == month]
        return [
            {"権利付最終日": r["date"], "逆日歩": r["fee"], "最高料率": r["max_fee"], "日数": r["days"],
             "1株の逆日歩の合計": _total(r["fee"], r["days"]), "終値": r["close_price"],
             "権利落ちの値幅": r.get("gap"), "1株配当": r.get("dividend"), "規制": r.get("restriction") or None}
            for r in rows
        ]

    def estimate_gyakuhibu(
        self, data: dict[str, Any], *, shares: int, year: int, month: int
    ) -> dict[str, Any]:
        """その月の権利付最終日に制度信用で売建した場合の逆日歩の見込み。

        - 日数は今年の暦から計算する（連休をまたぐと増える）
        - 「過去並み」は同じ権利月の過去の逆日歩（1株1日あたり）の中央値と最大値
        - 「最高料率に張り付いた場合」は、同じ権利月の直近の最高料率を使う（今の株価は取れないため補正しない）
        """
        sched = rights_schedule(month_end(year, month))
        days = int(sched["逆日歩の日数"])
        same = [r for r in comparable_fees(data, year) if _month_of_rights(r["date"]) == month and r["fee"] is not None]
        result: dict[str, Any] = {
            "銘柄": f"{data.get('code')} {data.get('name')}",
            "信用区分": data.get("credit_type"),
            "日程": sched,
            "株数": shares,
            "前提": f"逆日歩・最高料率は1株1日あたりの円。合計 = 1株1日あたり × 日数 × 株数。過去の値は invest-jp.net の履歴"
                    f"（直近{HISTORY_YEARS}年で、株式分割・併合より後のものだけ）",
        }
        if data.get("credit_type") and "貸借" not in data["credit_type"]:
            result["注意"] = "貸借銘柄ではないため、制度信用の売建ができず逆日歩は発生しない（一般信用なら貸株料がかかる）"
        if not same:
            result["過去の実績"] = f"{month}月の権利付最終日の逆日歩の履歴がありません"
            return result
        fees = [r["fee"] for r in same]
        ratios = [r["fee"] / r["max_fee"] for r in same if r.get("max_fee")]
        latest = same[0]
        result["過去の実績"] = {
            "件数": len(same),
            "逆日歩の中央値": statistics.median(fees),
            "逆日歩の最大": max(fees),
            "最高料率に対する割合の中央値": round(statistics.median(ratios), 3) if ratios else None,
            "最高料率まで付いた回数": sum(1 for r in same if r.get("max_fee") and r["fee"] >= r["max_fee"]),
            "直近": {"権利付最終日": latest["date"], "逆日歩": latest["fee"], "最高料率": latest["max_fee"],
                     "日数": latest["days"], "終値": latest["close_price"]},
        }
        max_now = latest.get("max_fee")
        result["見込み（合計の円）"] = {
            "過去の中央値並み": round(statistics.median(fees) * days * shares),
            "過去の最大並み": round(max(fees) * days * shares),
            "最高料率に張り付いた場合": round(max_now * days * shares) if max_now else None,
        }
        result["最高料率の見積もり"] = {
            "1株1日あたり": max_now,
            "根拠": f"同じ権利月の直近（{latest['date']}、終値 {latest['close_price']} 円）の最高料率をそのまま使った概算。"
                    "実際の最高料率は日証金が株価の区分と売買単位で決めるため、株価が大きく変わっていればずれる。"
                    "権利の時期には平常時より倍率が上がることがある",
        }
        return result

    # ---- TDnet ----
    async def fetch_tdnet_day(self, day: date) -> list[Disclosure]:
        """TDnet のその日の開示一覧（全ページ）。TDnet で見られるのは直近1か月ほど。"""
        session = await self.http()
        out: list[Disclosure] = []
        for page in range(1, TDNET_MAX_PAGES + 1):
            url = TDNET_LIST_URL.format(page=page, day=day.strftime("%Y%m%d"))
            async with session.get(url) as r:
                if r.status == 404:
                    break
                r.raise_for_status()
                html = await r.text(encoding="utf-8", errors="replace")
            rows = self.parse_tdnet(html, day)
            out.extend(rows)
            if f"I_list_{page + 1:03d}_" not in html:
                break
        return out

    def parse_tdnet(self, html: str, day: date) -> list[Disclosure]:
        soup = BeautifulSoup(html, "lxml")
        rows = []
        for tr in soup.find_all("tr"):
            t = tr.find("td", class_="kjTime")
            c = tr.find("td", class_="kjCode")
            n = tr.find("td", class_="kjName")
            title_td = tr.find("td", class_="kjTitle")
            if not (t and c and n and title_td):
                continue
            a = title_td.find("a")
            if not a or not a.get("href"):
                continue
            href = a["href"]
            title = a.get_text(" ", strip=True)
            try:
                code = normalize_code(c.get_text(strip=True))
            except ValueError:
                continue
            hh, mm = (t.get_text(strip=True) + ":0").split(":")[:2]
            published = datetime(day.year, day.month, day.day, int(hh), int(mm), tzinfo=self.tz)
            place = tr.find("td", class_="kjPlace")
            rows.append(Disclosure(
                id=href.rsplit("/", 1)[-1].rsplit(".", 1)[0],
                code=code,
                company=n.get_text(strip=True),
                title=title,
                url=TDNET_BASE + href,
                published_at=int(published.timestamp()),
                exchange=place.get_text(strip=True) if place else "",
                tags=tag_title(title),
            ))
        return rows

    async def read_pdf(self, url: str, max_chars: int) -> str:
        """開示の PDF の本文（文字として読める部分）。"""
        if not url.startswith(TDNET_BASE):
            raise ValueError("読めるのは TDnet の開示の PDF だけです")
        session = await self.http()
        async with session.get(url) as r:
            r.raise_for_status()
            body = await r.read()
        return await asyncio.to_thread(_pdf_text, body, max_chars)


def _pdf_text(body: bytes, max_chars: int) -> str:
    import io

    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(body))
    parts: list[str] = []
    total = 0
    for page in reader.pages:
        text = page.extract_text() or ""
        parts.append(text)
        total += len(text)
        if total >= max_chars:
            break
    text = re.sub(r"[ \t]+", " ", "\n".join(parts)).strip()
    if not text:
        return "（文字として読める部分がありません。画像の PDF の可能性があります）"
    return text[:max_chars] + ("\n…（以下略）" if len(text) > max_chars else "")


HISTORY_YEARS = 10  # 逆日歩の見込みに使う過去の年数


def comparable_fees(data: dict[str, Any], year: int) -> list[dict[str, Any]]:
    """見込みに使える過去の逆日歩。株式分割・併合の前の値は1株あたりの金額が違うので除く。古すぎるものも除く。"""
    cutoff = f"{year - HISTORY_YEARS:04d}-01-01"
    for s in data.get("splits") or []:
        d = str(s.get("date") or "")[:10]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) and d <= date.today().isoformat():
            cutoff = max(cutoff, d)
    return [r for r in data.get("fees") or [] if r.get("date") and r["date"] >= cutoff]


def _month_of_rights(last_cum: str) -> int:
    """権利付最終日から権利月を出す（月末の2営業日前なので、たいていは同じ月。月初なら前月）。"""
    d = date.fromisoformat(last_cum)
    return d.month if d.day > 7 else (d.month - 2) % 12 + 1


def _total(fee: float | None, days: int | None) -> float | None:
    if fee is None or days is None:
        return None
    return round(fee * days, 2)
