"""関数: Web 検索とページの読み取り（DeepSeek の Search API / Fetch API）。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from oniya_bot.tools.context import ToolContext

SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
FETCH_URL = "https://api.deepseek.com/v1/tools/fetch"
FETCH_MAX_CHARS = 12000  # 読み取ったページのうち、モデルに渡す最大文字数


def result_age(stamp: Any, today: date, tz: Any) -> str:
    """検索結果の日付（ISO 形式）が今日から何日前か（「今日」「3日前」）。読めなければ空。"""
    try:
        day = datetime.fromisoformat(str(stamp)).astimezone(tz).date()
    except (TypeError, ValueError):
        return ""
    days = (today - day).days
    if days < 0:
        return ""
    return "今日" if days == 0 else f"{days}日前"


class WebTools:
    """ToolRunner（runner.py） に組み込む部分。"""

    # ---- Web ----
    async def _post(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        s = await self.session()
        async with s.post(url, json=body) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}: {data}")
            return data

    async def _t_web_search(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        count = max(1, min(int(a.get("count") or 5), 10))
        data = await self._post(SEARCH_URL, {"query": str(a["query"])[:128], "count": count})
        today = self.store.now().date()
        out = []
        for r in data.get("results", []):
            item = {k: r.get(k) for k in ("title", "url", "date", "site_name", "snippet", "summary") if r.get(k)}
            age = result_age(r.get("date"), today, self.store.tz)
            if age:
                item["age"] = age  # 記事の新しさを、モデルが日付から数えなくても分かるように
            out.append(item)
        return out

    async def _t_read_url(self, a: dict[str, Any], ctx: ToolContext) -> Any:
        data = await self._post(FETCH_URL, {"url": str(a["url"])})
        content = data.get("content") or ""
        if len(content) > FETCH_MAX_CHARS:
            content = content[:FETCH_MAX_CHARS] + "\n…（以下省略）"
        return {"title": data.get("title"), "content": content}
