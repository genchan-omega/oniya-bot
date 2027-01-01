"""ダッシュボードの見た目（ページの枠、CSS、アイコン、Markdown の簡易表示）。中身は pages.py と records.py が作る。"""

from __future__ import annotations

import html
import re
from typing import Any

NAV = [
    ("/", "ホーム", "home"),
    ("/overview", "概要", "gauge"),
    ("/usage", "使用量", "chart"),
    ("/logs", "ログ", "terminal"),
    ("/data", "データ", "database"),
    ("/skills", "スキル", "sparkles"),
    ("/prompts", "プロンプト", "file"),
    ("/tools", "ツール", "wrench"),
]
# スマホの下のタブ（残りはホームのメニューから開く）
MOBILE_NAV = ["/", "/overview", "/usage", "/logs", "/data"]
# lucide 風の線のアイコン（24x24）
ICONS = {
    "home": '<path d="M3 10.5 12 3l9 7.5"/><path d="M5 9.5V21h14V9.5"/><path d="M10 21v-6h4v6"/>',
    "chart": '<path d="M4 20V10"/><path d="M10 20V4"/><path d="M16 20v-7"/><path d="M22 20H2"/>',
    "terminal": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="m7 9 3 3-3 3"/><path d="M13 15h4"/>',
    "database": '<ellipse cx="12" cy="5.5" rx="8" ry="3"/><path d="M4 5.5v13c0 1.7 3.6 3 8 3s8-1.3 8-3v-13"/><path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/>',
    "sparkles": '<path d="M12 3l1.8 4.7L18.5 9.5l-4.7 1.8L12 16l-1.8-4.7L5.5 9.5l4.7-1.8z"/><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z"/>',
    "file": '<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6"/><path d="M8 13h8"/><path d="M8 17h5"/>',
    "wrench": '<path d="M14.7 6.3a4 4 0 0 0 5 5L22 13.6 13.6 22l-2.3-2.3a4 4 0 0 0-5-5L2 10.4 10.4 2z" transform="scale(.92) translate(1 1)"/>',
    "bolt": '<path d="M13 2 4 14h7l-1 8 9-12h-7z"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "alert": '<path d="M12 3 2 20h20z"/><path d="M12 10v4"/><path d="M12 17.5v.5"/>',
    "wallet": '<rect x="3" y="6" width="18" height="14" rx="2"/><path d="M16 13h2"/><path d="M3 10h18"/>',
    "search": '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
    "chev": '<path d="m9 6 6 6-6 6"/>',
    "gauge": '<path d="M4 18a8 8 0 1 1 16 0"/><path d="m12 18 4-5"/><circle cx="12" cy="18" r="1"/>',
    "calendar": '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M3 10h18"/><path d="M8 3v4"/><path d="M16 3v4"/>',
    "gift": '<rect x="3" y="8" width="18" height="4" rx="1"/><path d="M5 12v9h14v-9"/><path d="M12 8v13"/><path d="M12 8c-2-4-6-4-6-1.5S9 8 12 8c3 0 6-1 6-1.5S14 4 12 8"/>',
    "swap": '<path d="M7 4 3 8l4 4"/><path d="M3 8h14"/><path d="m17 20 4-4-4-4"/><path d="M21 16H7"/>',
}


def icon(name: str, size: int = 18) -> str:
    return (f'<svg class="ic" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{ICONS[name]}</svg>')


LOGO_MARK = """<svg class="mark" viewBox="0 0 40 40" aria-hidden="true">
<defs><linearGradient id="lg-ID" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#7c5cff"/><stop offset="1" stop-color="#ff5c8a"/></linearGradient></defs>
<rect width="40" height="40" rx="11" fill="url(#lg-ID)"/>
<path d="M9 17.5h22" stroke="#fff" stroke-width="2.4" stroke-linecap="round"/>
<rect x="9.5" y="16" width="9" height="6.5" rx="3" fill="#0d0b1a"/><rect x="21.5" y="16" width="9" height="6.5" rx="3" fill="#0d0b1a"/>
<path d="M15 28.5c3 1.8 7 1.8 10 0" stroke="#fff" stroke-width="2.2" stroke-linecap="round" fill="none"/>
</svg>"""


def logo(uid: str) -> str:
    """ロゴのマーク。グラデーションの ID は1ページの中で重ならないようにする（隠れた要素の定義は使われないため）。"""
    return LOGO_MARK.replace("lg-ID", f"lg-{uid}")


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def layout(*, title: str, subtitle: str, path: str, body: str, bot_name: str, email: str,
           avatar: str | None, online: bool, status_text: str, brand_img: str | None = None) -> str:
    def is_on(href: str) -> bool:
        return path == href or (href != "/" and path.startswith(href))

    nav = "".join(
        f'<a href="{href}" class="{"on" if is_on(href) else ""}">{icon(ic)}<span>{label}</span></a>'
        for href, label, ic in NAV
    )
    bottom = "".join(
        f'<a href="{href}" class="{"on" if is_on(href) else ""}">{icon(ic, 21)}<span>{label}</span></a>'
        for href, label, ic in NAV if href in MOBILE_NAV
    )
    avatar_html = (f'<img class="avatar" src="{esc(avatar)}" alt="" referrerpolicy="no-referrer">' if avatar
                   else '<span class="avatar ph"></span>')

    def brand(uid: str) -> str:
        """左上の画像。bot の Discord のアイコンがあればそれ、なければロゴのマーク。"""
        if brand_img:
            return f'<img class="mark brandimg" src="{esc(brand_img)}" alt="" referrerpolicy="no-referrer">'
        return logo(uid)
    return f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0b0a12"><title>{esc(title)} · {esc(bot_name)} console</title>
<link rel="icon" href="data:image/svg+xml,{html.escape(logo('fav').replace(chr(10), ''), quote=True).replace('#', '%23')}">
<style>{CSS}</style></head>
<body>
<aside class="side">
  <a class="brand" href="/">{brand('side')}<span class="word"><b>{esc(bot_name)}</b><small>bot console</small></span></a>
  <nav class="nav">{nav}</nav>
  <div class="side-foot"><span class="dot {'ok' if online else 'ng'}"></span>{esc(status_text)}</div>
</aside>
<div class="main">
  <header class="top">
    <a class="brand mini" href="/">{brand('top')}</a>
    <div class="heading"><h1>{esc(title)}</h1><p>{esc(subtitle)}</p></div>
    <div class="me" title="{esc(email)}"><span class="pill"><span class="dot {'ok' if online else 'ng'}"></span>{'オンライン' if online else 'オフライン'}</span>{avatar_html}</div>
  </header>
  <main class="content">{body}</main>
</div>
<nav class="bottombar">{bottom}</nav>
<script>{JS}</script>
</body></html>"""


def card(title: str, body: str, *, icon_name: str | None = None, extra: str = "", cls: str = "") -> str:
    head = f'<div class="card-h">{icon(icon_name, 16) if icon_name else ""}<h2>{esc(title)}</h2>{extra}</div>' if title else ""
    return f'<section class="card {cls}">{head}<div class="card-b">{body}</div></section>'


def kpi(label: str, value: str, *, sub: str = "", icon_name: str = "bolt", tone: str = "") -> str:
    return (f'<div class="kpi {tone}"><div class="kpi-i">{icon(icon_name, 18)}</div><div class="kpi-t">'
            f'<span>{esc(label)}</span><b>{value}</b>{f"<small>{sub}</small>" if sub else ""}</div></div>')


def empty(text: str) -> str:
    return f'<p class="empty">{esc(text)}</p>'


def table(head: list[str], rows: list[list[Any]], *, num_cols: set[int] | None = None, raw: bool = False) -> str:
    if not rows:
        return empty("なし")
    num_cols = num_cols or set()
    th = "".join(f'<th class="{"num" if i in num_cols else ""}">{esc(h)}</th>' for i, h in enumerate(head))
    body = "".join(
        "<tr>" + "".join(f'<td class="{"num" if i in num_cols else ""}">{c if raw else esc(c)}</td>' for i, c in enumerate(r)) + "</tr>"
        for r in rows
    )
    return f'<div class="tw"><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>'


# ---- Markdown（スキル・プロンプトを読みやすく出すための、ごく簡単な変換） ----
_INLINE_CODE = re.compile(r"`([^`]+)`")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")


def _inline(text: str) -> str:
    out = html.escape(text)
    out = _INLINE_CODE.sub(r"<code>\1</code>", out)
    return _BOLD.sub(r"<b>\1</b>", out)


def markdown(text: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    list_tag: str | None = None

    def close_list() -> None:
        nonlocal list_tag
        if list_tag:
            out.append(f"</{list_tag}>")
            list_tag = None

    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            close_list()
            block = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                block.append(lines[i])
                i += 1
            out.append(f"<pre class='code'>{html.escape(chr(10).join(block))}</pre>")
            i += 1
            continue
        m = re.match(r"^(#{1,4})\s+(.*)", line)
        if m:
            close_list()
            level = min(len(m.group(1)) + 1, 5)
            out.append(f"<h{level}>{_inline(m.group(2))}</h{level}>")
        elif re.match(r"^\s*[-*]\s+", line):
            if list_tag != "ul":
                close_list()
                out.append("<ul>")
                list_tag = "ul"
            indent = " sub" if line.startswith(("  ", "\t")) else ""
            out.append(f"<li class='{indent.strip()}'>{_inline(re.sub(r'^\s*[-*]\s+', '', line))}</li>")
        elif re.match(r"^\s*\d+\.\s+", line):
            if list_tag != "ol":
                close_list()
                out.append("<ol>")
                list_tag = "ol"
            out.append(f"<li>{_inline(re.sub(r'^\s*\d+\.\s+', '', line))}</li>")
        elif not line.strip():
            close_list()
        elif line.startswith("|"):
            close_list()
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells):
                    rows.append(cells)
                i += 1
            if rows:
                head = "".join(f"<th>{_inline(c)}</th>" for c in rows[0])
                body = "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in rows[1:])
                out.append(f"<div class='tw'><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>")
            continue
        else:
            close_list()
            out.append(f"<p>{_inline(line)}</p>")
        i += 1
    close_list()
    return "<div class='md'>" + "\n".join(out) + "</div>"


CSS = """
:root{--bg:#f5f5fa;--bg2:#ffffff;--panel:#ffffff;--line:#e7e6ef;--fg:#17151f;--muted:#6e6b80;--soft:#f1f0f7;
--accent:#6d4cff;--accent2:#ff4f86;--ok:#16a36a;--warn:#c27c0e;--err:#d93c4a;--shadow:0 1px 2px rgba(20,16,40,.05),0 6px 24px rgba(20,16,40,.06)}
@media (prefers-color-scheme:dark){:root{--bg:#0b0a12;--bg2:#100f19;--panel:#15131f;--line:#262333;--fg:#ece9f6;--muted:#9a95ad;--soft:#1c1a28;
--accent:#9b85ff;--accent2:#ff6d9a;--ok:#3ccf8e;--warn:#f0a93b;--err:#ff6b78;--shadow:0 1px 0 rgba(255,255,255,.03) inset,0 10px 30px rgba(0,0,0,.35)}}
*{box-sizing:border-box}html,body{margin:0;max-width:100%;overflow-x:hidden;overscroll-behavior-x:none}
img,svg{max-width:100%}body{background:var(--bg);color:var(--fg);font:14px/1.65 ui-sans-serif,system-ui,-apple-system,"Hiragino Sans","Noto Sans JP",sans-serif;-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.ic{flex:none}
/* サイドバー */
.side{position:fixed;inset:0 auto 0 0;width:232px;padding:18px 14px;background:var(--bg2);border-right:1px solid var(--line);display:flex;flex-direction:column;gap:18px;z-index:5}
.brand{display:flex;align-items:center;gap:10px;color:var(--fg);text-decoration:none!important;padding:4px 6px}
.mark{width:36px;height:36px;flex:none;filter:drop-shadow(0 4px 12px rgba(124,92,255,.35))}
.brandimg{width:40px;height:40px;border-radius:12px;object-fit:cover;filter:none;box-shadow:0 0 0 2px var(--bg2),0 0 0 4px var(--accent),0 6px 18px rgba(124,92,255,.35)}
.word{display:flex;flex-direction:column;line-height:1.15}.word b{font-size:17px;letter-spacing:.02em}.word small{color:var(--muted);font-size:11px;letter-spacing:.12em;text-transform:uppercase}
.nav{display:flex;flex-direction:column;gap:2px}
.nav a{display:flex;align-items:center;gap:10px;padding:9px 12px;border-radius:10px;color:var(--muted);font-weight:500;text-decoration:none}
.nav a:hover{background:var(--soft);color:var(--fg)}
.nav a.on{background:linear-gradient(90deg,rgba(124,92,255,.16),rgba(255,92,138,.08));color:var(--fg);box-shadow:inset 2px 0 0 var(--accent)}
.nav a.on .ic{color:var(--accent)}
.side-foot{margin-top:auto;display:flex;align-items:center;gap:8px;color:var(--muted);font-size:12px;padding:8px 10px;border-top:1px solid var(--line)}
.dot{width:8px;height:8px;border-radius:50%;display:inline-block;flex:none}.dot.ok{background:var(--ok);box-shadow:0 0 0 3px rgba(60,207,142,.18)}.dot.ng{background:var(--err)}
/* 上の帯 */
.main{margin-left:232px;min-height:100vh;overflow-x:clip;min-width:0}
.top{position:sticky;top:0;z-index:4;display:flex;align-items:center;gap:14px;padding:16px 32px;background:color-mix(in srgb,var(--bg) 82%,transparent);backdrop-filter:blur(12px);border-bottom:1px solid var(--line)}
.top .mini{display:none}.heading h1{margin:0;font-size:20px;letter-spacing:.01em}.heading p{margin:0;color:var(--muted);font-size:12.5px}
.me{margin-left:auto;display:flex;align-items:center;gap:10px}
.pill{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border:1px solid var(--line);border-radius:999px;font-size:12px;color:var(--muted);background:var(--panel)}
.avatar{width:36px;height:36px;border-radius:50%;object-fit:cover;border:2px solid var(--panel);box-shadow:0 0 0 2px var(--accent)}.avatar.ph{background:var(--soft)}
.bottombar{display:none}
.content{padding:24px 32px 64px;min-width:0;max-width:2000px}
/* カード */
.grid{display:grid;gap:16px;margin-bottom:16px}.grid>*,.kpis>*,.tools>*,.split>*,.tiles>*{min-width:0}.g2{grid-template-columns:repeat(auto-fit,minmax(380px,1fr))}.g3{grid-template-columns:repeat(auto-fit,minmax(280px,1fr))}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow);overflow:hidden;margin-bottom:16px}.grid .card{margin-bottom:0}
.card-h{display:flex;align-items:center;gap:8px;padding:13px 18px;border-bottom:1px solid var(--line);color:var(--muted)}
.card-h h2{margin:0;font-size:13.5px;color:var(--fg);font-weight:600}.card-h .more{margin-left:auto;font-size:12.5px}
.card-b{padding:14px 18px}
.kpi{display:flex;gap:12px;align-items:flex-start;padding:14px 16px;background:var(--panel);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow)}
.kpi-i{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;background:linear-gradient(135deg,rgba(124,92,255,.18),rgba(255,92,138,.14));color:var(--accent)}
.kpi-t{display:flex;flex-direction:column;min-width:0}.kpi-t span{color:var(--muted);font-size:12px}.kpi-t b{font-size:21px;font-variant-numeric:tabular-nums;letter-spacing:-.01em;line-height:1.3;word-break:break-all}
.kpi-t small{color:var(--muted);font-size:11.5px}.kpi.warn .kpi-i{color:var(--warn)}.kpi.err .kpi-i{color:var(--err)}
/* 表 */
.tw{overflow-x:auto;margin:0 -18px;overscroll-behavior-x:contain;-webkit-overflow-scrolling:touch}.tw table{min-width:100%}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:9px 18px;border-bottom:1px solid var(--line);vertical-align:top}
tbody tr:last-child td{border-bottom:0}tbody tr:hover td{background:var(--soft)}
th{color:var(--muted);font-weight:500;font-size:11.5px;letter-spacing:.04em;white-space:nowrap}td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
.kv th{width:38%;font-size:12.5px;letter-spacing:0}.kv td,.kv th{padding:8px 18px}
.nowrap{white-space:nowrap}.muted{color:var(--muted)}.empty{color:var(--muted);margin:6px 0}
.chip{display:inline-flex;align-items:center;gap:6px;padding:5px 12px;border:1px solid var(--line);border-radius:999px;color:var(--muted);background:var(--panel);font-size:12.5px;text-decoration:none!important}
.chip:hover{color:var(--fg)}.chip.on{color:#fff;background:linear-gradient(90deg,var(--accent),var(--accent2));border-color:transparent}
.bar-row{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:16px}
.search{display:flex;align-items:center;gap:6px;padding:0 10px;border:1px solid var(--line);border-radius:999px;background:var(--panel);color:var(--muted)}
.search input{border:0;outline:0;background:transparent;color:var(--fg);padding:7px 2px;min-width:180px;font:inherit}
.badge{display:inline-block;font-size:11px;padding:1px 8px;border-radius:999px;border:1px solid var(--line);color:var(--muted);white-space:nowrap}
.badge.warning{color:var(--warn);border-color:color-mix(in srgb,var(--warn) 45%,transparent);background:color-mix(in srgb,var(--warn) 10%,transparent)}
.badge.error,.badge.critical{color:var(--err);border-color:color-mix(in srgb,var(--err) 45%,transparent);background:color-mix(in srgb,var(--err) 10%,transparent)}
.badge.task{color:var(--accent)}.badge.open{color:var(--ok)}.badge.planned{color:var(--warn)}
/* グラフ */
.chart{display:flex;align-items:flex-end;gap:4px;height:200px;padding:8px 0 22px;position:relative}
.col{flex:1;height:100%;display:flex;flex-direction:column-reverse;position:relative;min-width:5px;border-radius:5px 5px 0 0;overflow:visible}
.col i{display:block;min-height:0}.col i:last-child{border-radius:5px 5px 0 0}.col span{position:absolute;bottom:-20px;left:50%;transform:translateX(-50%);font-size:10px;color:var(--muted);white-space:nowrap}
.col:hover{filter:brightness(1.15)}.chart.dense .col:not(:nth-child(5n+1)) span{display:none}
.legend{display:flex;flex-wrap:wrap;gap:12px;font-size:12px;color:var(--muted);margin-top:6px}.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:5px;vertical-align:-1px}
.share{display:flex;height:8px;border-radius:99px;overflow:hidden;background:var(--soft)}.share i{display:block}
/* ログ */
.logs td{font-size:12.5px}.logs .msg{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;word-break:break-word}
details summary{cursor:pointer;list-style:none}details summary::-webkit-details-marker{display:none}details summary:before{content:"▸ ";color:var(--muted)}details[open] summary:before{content:"▾ "}
pre{white-space:pre-wrap;word-break:break-word;margin:8px 0 0;font:12.5px/1.6 ui-monospace,SFMono-Regular,Menlo,monospace}
/* 2列（スキル・プロンプト） */
.split{display:grid;grid-template-columns:280px minmax(0,1fr);gap:16px;align-items:start}
.home-cols{display:grid;gap:0 20px;grid-template-columns:minmax(0,1fr)}.home-cols>*{min-width:0}
@media (min-width:1500px){.split{grid-template-columns:320px minmax(0,1fr)}.home-cols{grid-template-columns:minmax(0,1.7fr) minmax(0,1fr)}}
.list{display:flex;flex-direction:column;gap:2px;padding:8px}.list a{display:block;padding:8px 10px;border-radius:9px;color:var(--fg);text-decoration:none;word-break:break-all;font-size:13px}
.list a small{display:block;color:var(--muted);font-size:11.5px;line-height:1.4}.list a:hover{background:var(--soft)}.list a.on{background:linear-gradient(90deg,rgba(124,92,255,.16),rgba(255,92,138,.08))}
.list .group{padding:10px 10px 4px;color:var(--muted);font-size:11px;letter-spacing:.08em;text-transform:uppercase}
.md{font-size:14px}.md h2,.md h3,.md h4,.md h5{margin:18px 0 8px;line-height:1.4}.md h2{font-size:18px}.md h3{font-size:15.5px}.md h4{font-size:14px}
.md p{margin:6px 0}.md ul,.md ol{margin:6px 0 6px;padding-left:22px}.md li{margin:3px 0}.md li.sub{margin-left:18px;list-style:circle}
.md code,code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;background:var(--soft);padding:1px 6px;border-radius:5px}
.md pre.code{background:var(--soft);padding:12px 14px;border-radius:10px;border:1px solid var(--line)}
.meta{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px}
/* ホーム */
.hero{position:relative;overflow:hidden;padding:26px 28px;border-radius:18px;border:1px solid var(--line);margin-bottom:16px;
  background:radial-gradient(120% 140% at 0% 0%,rgba(124,92,255,.28),transparent 55%),radial-gradient(90% 120% at 100% 100%,rgba(255,92,138,.22),transparent 60%),var(--panel);box-shadow:var(--shadow)}
.hero h2{margin:0 0 4px;font-size:24px;letter-spacing:.01em}.hero p{margin:0;color:var(--muted)}
.hero .pills{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}.hero .pills .pill{display:inline-flex}
.tiles{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-bottom:16px}
@media (max-width:1250px){.tiles{grid-template-columns:repeat(3,minmax(0,1fr))}}
.tile{display:flex;flex-direction:column;gap:6px;padding:16px 18px;border-radius:14px;border:1px solid var(--line);background:var(--panel);color:var(--fg);
  text-decoration:none!important;box-shadow:var(--shadow);transition:transform .15s,border-color .15s}
.tile:hover{transform:translateY(-2px);border-color:color-mix(in srgb,var(--accent) 50%,var(--line))}
.tile .ti{width:36px;height:36px;border-radius:11px;display:grid;place-items:center;color:#fff;background:linear-gradient(135deg,var(--accent),var(--accent2))}
.tile b{font-size:15px}.tile p{margin:0;color:var(--muted);font-size:12.5px;line-height:1.5}.tile .stat{margin-top:auto;font-size:12px;color:var(--muted)}
.tile .stat strong{color:var(--fg);font-variant-numeric:tabular-nums}
.upnext{list-style:none;margin:0;padding:0}.upnext li{display:flex;gap:12px;align-items:flex-start;padding:10px 0;border-bottom:1px solid var(--line)}
.upnext li:last-child{border-bottom:0}.upnext .when{flex:none;width:96px;color:var(--muted);font-size:12.5px;font-variant-numeric:tabular-nums}
.upnext .what{min-width:0;overflow-wrap:anywhere}
.section-title{margin:22px 0 10px;font-size:13px;color:var(--muted);letter-spacing:.06em}
/* ツール */
.tools{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:12px}
.tool{padding:14px 16px;border:1px solid var(--line);border-radius:12px;background:var(--panel)}
.tool h3{margin:0 0 4px;font-size:14px;display:flex;align-items:center;gap:8px;flex-wrap:wrap}.tool p{margin:0 0 8px;color:var(--muted);font-size:13px}
.params{margin:0;padding:0;list-style:none;display:flex;flex-direction:column;gap:3px;font-size:12.5px}.params code{font-size:12px}.params .req{color:var(--accent2)}
.sect{margin:22px 0 10px;font-size:13px;color:var(--muted);letter-spacing:.06em;display:flex;align-items:center;gap:8px}.sect b{color:var(--fg)}
.anchor-nav{position:sticky;top:76px;z-index:3}
/* データ: クロスは人ごとにまとめる */
.chip.dim{opacity:.55}
.xsum{margin:0 0 6px;color:var(--muted);font-size:12.5px}
.xstock{padding:10px 12px;margin-bottom:8px;border:1px solid var(--line);border-radius:12px;background:var(--bg2)}
.xname{display:flex;justify-content:space-between;align-items:baseline;gap:10px;flex-wrap:wrap;margin-bottom:7px}
.xname .muted{font-size:12px;white-space:nowrap}
.xwho{font-size:15px}
.xlines{display:flex;flex-direction:column}
.xline{display:grid;grid-template-columns:minmax(0,1fr) 130px 120px;gap:10px;align-items:baseline;padding:6px 0;border-top:1px solid var(--line);font-size:13px}
.xline:first-child{border-top:0}.xco{min-width:0;overflow-wrap:anywhere}
.xsh b,.xdate{font-variant-numeric:tabular-nums}.xsh small,.xdate small{color:var(--muted);font-size:11px}
.xdate small{margin-left:4px;color:var(--accent);font-weight:600}.xdate.soon small{color:var(--warn)}.xdate.past small{color:var(--muted)}
.xmemo{margin-top:7px;font-size:12.5px;color:var(--muted)}.xmemo summary{font-size:12px}
.xmemo ul{margin:6px 0 0;padding-left:16px}.xmemo li{margin:3px 0;overflow-wrap:anywhere}.xmemo b{color:var(--fg);font-weight:600}
.xmemo p{margin:6px 0 0;overflow-wrap:anywhere;color:var(--fg)}
.xrem .when{width:112px;display:flex;flex-direction:column}.xrem .when b{color:var(--fg);font-weight:600}.xrem .when small{font-size:11.5px}
.xrem .what p{margin:4px 0 0}.xrem .what .xmemo{margin-top:4px}.xrem .what .xmemo summary{font-size:13px;color:var(--fg)}
@media (max-width:900px){
  .side{display:none}.main{margin-left:0}
  .top{padding:10px 16px;padding-top:max(10px,env(safe-area-inset-top))}.top .mini{display:flex;padding:0}.top .mini .mark{width:32px;height:32px}
  .heading{min-width:0}.heading h1{font-size:17px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.heading p{display:none}.pill{display:none}.avatar{width:32px;height:32px}
  .bottombar{display:grid;grid-template-columns:repeat(5,1fr);position:fixed;left:0;right:0;bottom:0;z-index:6;
    padding:6px 4px calc(6px + env(safe-area-inset-bottom));background:color-mix(in srgb,var(--bg2) 88%,transparent);
    backdrop-filter:blur(14px);border-top:1px solid var(--line)}
  .bottombar a{display:flex;flex-direction:column;align-items:center;gap:2px;padding:4px 0;color:var(--muted);font-size:10.5px;text-decoration:none!important;border-radius:10px}
  .bottombar a.on{color:var(--fg)}.bottombar a.on .ic{color:var(--accent)}
  .content{padding:14px 12px calc(86px + env(safe-area-inset-bottom))}
  .g2,.g3{grid-template-columns:minmax(0,1fr)}.kpis{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
  .kpi{padding:12px;gap:10px}.kpi-i{width:30px;height:30px}.kpi-t b{font-size:17px}
  .split{grid-template-columns:minmax(0,1fr)}.card{border-radius:12px}.card-h{padding:11px 14px}.card-b{padding:12px 14px}
  .tw{margin:0 -14px}th,td{padding:8px 14px}
  .tw table:not(.logs) td,.tw table:not(.logs) th{white-space:nowrap}
  .kv td,.kv th{white-space:normal!important}
  .anchor-nav{position:static;flex-wrap:wrap}
  .xrem .when{width:84px}.xstock{padding:9px 10px}
  .xline{grid-template-columns:minmax(0,1fr) auto;row-gap:2px}.xdate{grid-column:1 / -1;font-size:12px;color:var(--muted)}
  .tools{grid-template-columns:minmax(0,1fr)}
  .search input{min-width:0;width:100%}.search{flex:1 1 200px}
  .tiles{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.tile{padding:14px}.tile p{display:none}
  .hero{padding:18px 16px}.hero h2{font-size:20px}
}
"""


JS = """
document.querySelectorAll('[data-filter]').forEach(function(input){
  var target=document.querySelectorAll(input.dataset.filter);
  input.addEventListener('input',function(){var q=input.value.trim().toLowerCase();
    target.forEach(function(el){el.style.display=!q||el.textContent.toLowerCase().indexOf(q)>=0?'':'none';});});
});
"""


def fmt_int(n: Any) -> str:
    return f"{int(n or 0):,}"
