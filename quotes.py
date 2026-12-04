"""今の株価と市況を Yahoo!ファイナンスから取る（相場の話で、古い検索結果ではなく直近の値を使うため）。

- 個別銘柄: Yahoo!ファイナンス（日本版）の銘柄ページから、現在値・前日比・始値・高値・安値・出来高・
  信用倍率・PER などを読む。直近の日足（終値）はチャートの API から取る。
- 市況: 日経平均・日経先物・ドル円・米国株の指数・SOX 指数・VIX・米10年金利をチャートの API から取る。

どれも短い間だけ覚えておき（QUOTE_TTL / OVERVIEW_TTL 秒）、続けて聞かれても取り直さない。
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from curl_cffi import requests as curl_requests

log = logging.getLogger("oniya-bot.quotes")

PAGE_URL = "https://finance.yahoo.co.jp/quote/{symbol}"
SEARCH_URL = "https://finance.yahoo.co.jp/search/"
CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
QUOTE_TTL = 60  # 個別銘柄を使い回す秒数
OVERVIEW_TTL = 300  # 市況を使い回す秒数
TIMEOUT = 15

# 市況として取るもの (表示名, Yahoo のシンボル)
MARKET_SYMBOLS: list[tuple[str, str]] = [
    ("日経平均", "^N225"),
    ("日経225先物", "NIY=F"),
    ("TOPIX連動ETF(1306)", "1306.T"),
    ("ドル円", "JPY=X"),
    ("NYダウ", "^DJI"),
    ("S&P500", "^GSPC"),
    ("ナスダック総合", "^IXIC"),
    ("SOX指数", "^SOX"),
    ("VIX", "^VIX"),
    ("米10年金利(%)", "^TNX"),
]
# 銘柄ページから読む項目（ページの見出しの語）
PAGE_FIELDS = [
    "前日終値", "始値", "高値", "安値", "出来高", "売買代金", "値幅制限", "時価総額",
    "配当利回り", "PER", "PBR", "信用買残", "信用売残", "信用倍率", "年初来高値", "年初来安値",
]
JP_CODE = re.compile(r"^[0-9][0-9A-Z]{3}$")


def to_symbol(code: str) -> str | None:
    """'7203' → '7203.T'。日本株のコードでも、そのまま使える Yahoo のシンボル（NVDA、^N225 など）でもなければ None。"""
    text = code.strip().upper().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if text.endswith(".T") and JP_CODE.match(text[:-2]):
        return text
    if JP_CODE.match(text):
        return text + ".T"
    if re.fullmatch(r"[\^A-Z][A-Z0-9.=\-^]{0,14}", text):
        return text
    return None


def _num(text: str) -> float | None:
    try:
        return float(text.replace(",", "").replace("+", ""))
    except ValueError:
        return None


def _page_text(raw: str) -> str:
    raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.S)
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    return re.sub(r"\s+", " ", text)


def parse_page(raw: str) -> dict[str, Any]:
    """Yahoo!ファイナンスの銘柄ページから、現在値と各項目を読む。読めなかった項目は入れない。"""
    text = _page_text(raw)
    out: dict[str, Any] = {}
    m = re.search(r"<title>(.+?)【", raw)
    if m:
        out["銘柄名"] = html.unescape(m.group(1)).strip()
    m = re.search(
        r"ポートフォリオに追加 ([\d,.]+) 前日比 ([+\-]?[\d,.]+|---) \( ?([+\-]?[\d.]+|---) ?% ?\) (\S*株価) ([\d:/]+)", text
    )
    if m:
        out["現在値"] = m.group(1)
        out["前日比"] = f"{m.group(2)}（{m.group(3)}%）"
        out["時刻"] = f"{m.group(5)}（{m.group(4)}）"
    m = re.search(r"夜間PTS ([\d,.]+) 東証終値比 ([+\-]?[\d,.]+) \( ?([+\-]?[\d.]+) ?% ?\)", text)
    if m:
        out["夜間PTS"] = f"{m.group(1)}（東証終値比 {m.group(2)}、{m.group(3)}%）"
    for label in PAGE_FIELDS:
        m = re.search(
            re.escape(label) + r"(?: （[^）]*）)? 用語 ((?:[（(]連[）)] )?[^()]+?) \( ?([^()]*?) ?\)", text
        )
        if m and m.group(1).strip() not in {"---", ""}:
            value = re.sub(r"^[（(]連[）)]\s*", "", m.group(1)).strip()
            out[label] = f"{value}（{m.group(2)}）" if m.group(2) and m.group(2) != "--:--" else value
    return out


class Quotes:
    def __init__(self, tz: ZoneInfo) -> None:
        self.tz = tz
        self._cache: dict[str, tuple[float, Any]] = {}

    def _cached(self, key: str, ttl: float) -> Any:
        hit = self._cache.get(key)
        return hit[1] if hit and time.time() - hit[0] < ttl else None

    def _put(self, key: str, value: Any) -> Any:
        self._cache[key] = (time.time(), value)
        return value

    @staticmethod
    def _get(url: str, **params: Any) -> curl_requests.Response:
        return curl_requests.get(url, params=params or None, impersonate="chrome110", timeout=TIMEOUT)

    # ---- 銘柄名からコード ----
    async def search(self, name: str) -> list[str]:
        """会社名から銘柄コードの候補を探す（Yahoo!ファイナンスの検索結果に出た順）。"""
        r = await asyncio.to_thread(self._get, SEARCH_URL, query=name)
        found: list[str] = []
        for code in re.findall(r"/quote/([0-9][0-9A-Z]{3})\.T", r.text):
            if code not in found:
                found.append(code)
        return found[:5]

    # ---- チャート（日足・指数） ----
    def _chart(self, symbol: str, rng: str = "1mo") -> dict[str, Any] | None:
        r = self._get(CHART_URL.format(symbol=symbol), range=rng, interval="1d")
        res = (r.json().get("chart") or {}).get("result") if r.status_code == 200 else None
        return res[0] if res else None

    @staticmethod
    def _exchange_tz(chart: dict[str, Any]) -> ZoneInfo:
        try:
            return ZoneInfo((chart.get("meta") or {}).get("exchangeTimezoneName") or "Asia/Tokyo")
        except Exception:
            return ZoneInfo("Asia/Tokyo")

    def _daily(self, chart: dict[str, Any]) -> list[tuple[str, float]]:
        """日足の (取引所の日付, 終値)。値のない日は除く。"""
        tz = self._exchange_tz(chart)
        quote = (chart.get("indicators") or {}).get("quote") or [{}]
        closes = quote[0].get("close") or []
        days = []
        for ts, close in zip(chart.get("timestamp") or [], closes):
            if close is not None:
                days.append((datetime.fromtimestamp(ts, tz).strftime("%m/%d"), round(close, 2)))
        return days

    def _summary(self, name: str, chart: dict[str, Any]) -> dict[str, Any]:
        meta = chart.get("meta") or {}
        price = meta.get("regularMarketPrice")
        at = datetime.fromtimestamp(meta.get("regularMarketTime") or 0, self.tz)
        days = self._daily(chart)
        # 最後の日足が今の値と同じ取引日の分なら、前日比はその前の日足と比べる（日付は取引所の時間で比べる）
        closes = [c for d, c in days]
        if days and days[-1][0] == at.astimezone(self._exchange_tz(chart)).strftime("%m/%d"):
            closes = closes[:-1]
        out: dict[str, Any] = {"名前": name, "値": price, "時刻": at.strftime("%m/%d %H:%M")}
        if price is not None and closes:
            prev = closes[-1]
            out["前日比"] = f"{price - prev:+,.2f}（{(price / prev - 1) * 100:+.2f}%）"
            if len(closes) >= 5:
                out["5営業日前比"] = f"{(price / closes[-5] - 1) * 100:+.2f}%"
        return out

    async def overview(self) -> list[dict[str, Any]]:
        """市況（指数・為替・金利）。"""
        cached = self._cached("overview", OVERVIEW_TTL)
        if cached is not None:
            return cached

        async def one(name: str, symbol: str) -> dict[str, Any] | None:
            try:
                chart = await asyncio.to_thread(self._chart, symbol, "1mo")
            except Exception as e:  # 1つ取れなくても他は返す
                log.warning("市況 %s を取得できませんでした: %s", symbol, e)
                return None
            return self._summary(name, chart) if chart else None

        rows = await asyncio.gather(*(one(n, s) for n, s in MARKET_SYMBOLS))
        return self._put("overview", [r for r in rows if r])

    async def quote(self, code: str) -> dict[str, Any]:
        """個別銘柄の今の値と、直近の日足。code は銘柄コード（7203、285A）か Yahoo のシンボル（NVDA など）。"""
        symbol = to_symbol(code)
        if symbol is None:
            raise ValueError(f"銘柄コードの形ではありません: {code}")
        cached = self._cached("q:" + symbol, QUOTE_TTL)
        if cached is not None:
            return cached
        page_task = asyncio.to_thread(self._get, PAGE_URL.format(symbol=symbol))
        chart_task = asyncio.to_thread(self._chart, symbol, "1mo")
        page, chart = await asyncio.gather(page_task, chart_task, return_exceptions=True)
        out: dict[str, Any] = {"コード": symbol.removesuffix(".T")}
        if not isinstance(page, BaseException) and page.status_code == 200:
            out.update(parse_page(page.text))
        if not isinstance(chart, BaseException) and chart:
            if "現在値" not in out:  # 日本版のページが読めないとき（米国株など）はチャートの値を使う
                summary = self._summary(out.get("銘柄名") or symbol, chart)
                out.update({"現在値": summary.get("値"), "前日比": summary.get("前日比"), "時刻": summary.get("時刻")})
            days = self._daily(chart)
            out["直近の終値"] = ", ".join(f"{d} {c:,.0f}" if c >= 100 else f"{d} {c:,.2f}" for d, c in days[-10:])
            if len(days) >= 2:
                first, last = days[0][1], days[-1][1]
                out["1か月の変化"] = f"{(last / first - 1) * 100:+.1f}%（{days[0][0]}→{days[-1][0]}）"
        if "現在値" not in out:
            raise ValueError(f"{code} の株価を取得できませんでした")
        out["出典"] = PAGE_URL.format(symbol=symbol)
        return self._put("q:" + symbol, out)

    # ---- 返事に添える直近の市況 ----
    async def brief(self, codes: list[str]) -> str:
        """返事の前に自動で添える「直近の市況」と、話題の銘柄の今の値。取れなかった部分は省く。"""
        tasks = [self.overview(), *(self.quote(c) for c in codes[:3])]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        now = datetime.now(self.tz)
        parts: list[str] = []
        overview = results[0]
        if not isinstance(overview, BaseException) and overview:
            lines = [
                f"- {r['名前']}: {r['値']:,.2f}" + (f" 前日比 {r['前日比']}" if r.get("前日比") else "")
                + (f" 5営業日前比 {r['5営業日前比']}" if r.get("5営業日前比") else "") + f"（{r['時刻']}）"
                for r in overview if r.get("値") is not None
            ]
            parts.append(f"# 直近の市況（{now:%m/%d %H:%M} に Yahoo!ファイナンスから自動で取得）\n" + "\n".join(lines))
        stocks = []
        for code, r in zip(codes[:3], results[1:]):
            if isinstance(r, BaseException):
                log.info("銘柄 %s の株価を取得できませんでした: %s", code, r)
                continue
            items = [f"{k}: {v}" for k, v in r.items() if k not in {"出典", "コード", "銘柄名"} and v]
            stocks.append(f"- {r.get('銘柄名') or code}（{r['コード']}）\n  " + " / ".join(items))
        if stocks:
            parts.append("# 話題の銘柄の今の値（自動で取得）\n" + "\n".join(stocks))
        return "\n\n".join(parts)
