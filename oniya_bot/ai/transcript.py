"""DeepSeek に渡す会話の組み立てと、返ってきた文の後始末。API は呼ばない。"""

from __future__ import annotations

import re
from typing import Any

from oniya_bot.ai import signals
from oniya_bot.storage.models import LoggedMessage
from oniya_bot.storage.store import Store

REPLY_PREVIEW_CHARS = 200  # 返信先の本文として表示する最大文字数
LINE_MAX_CHARS = 1500  # 会話の1発言として渡す最大文字数
# DeepSeek が内部で使う関数呼び出しの記法（例: <｜DSML｜function_calls>）。通常は tool_calls として返るが、
# 関数を渡していない呼び出しで関数を使おうとすると、本文に文字として出てくることがある。
TOOL_MARKUP = re.compile(r"<[|｜]+\s*DSML\s*[|｜]+")


def tool_results_note(turns: list[Any]) -> list[dict[str, Any]]:
    """関数の呼び出しと結果のやり取りを、1つのシステムの指示（文章）にまとめる。なければ空。"""
    lines: list[str] = []
    for m in turns:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "assistant":
            for call in m.get("tool_calls") or []:
                fn = call.get("function") or {}
                lines.append(f"## {fn.get('name')}({fn.get('arguments')})")
        elif m.get("role") == "tool":
            lines.append(str(m.get("content"))[:4000])
    return [{"role": "system", "content": "# この返事のためにすでに実行した関数と結果\n" + "\n".join(lines)}] if lines else []


CUT_NOTE = "\n\n（長くなったので、ここで切りました。続きが必要なら「続き」と言ってください）"
SENTENCE_END = re.compile(r"[。！？!?\n]")


def clip_reply(text: str, limit: int) -> str:
    """返事が limit 字を超えたら、文の終わり（。！？や改行）で打ち切り、切ったことを書き添える。"""
    if limit <= 0 or len(text) <= limit:
        return text
    head = text[: limit - len(CUT_NOTE)]
    ends = [m.end() for m in SENTENCE_END.finditer(head)]
    cut = ends[-1] if ends and ends[-1] > len(head) * 0.6 else len(head)  # 文の終わりが前すぎるときは字数で切る
    head = head[:cut].rstrip()
    if head.count("```") % 2:  # コードの枠の途中で切ったら閉じる
        head += "\n```"
    return head + CUT_NOTE


URL_RE = re.compile(r"https?://[^\s\"'<>\\）)」』]+")


def _norm_url(url: str) -> str:
    return url.rstrip("/.,、。").lower()


def filter_sources(text: str, allowed_text: str) -> tuple[str, int]:
    """「<URL>」の形で書かれた参考リンクのうち、検索結果・読んだページ・会話に出てこない URL の行を取り除く。

    モデルが検索せずに、それらしい URL を作ってしまうことがあるため。取り除いた行数も返す。
    """
    allowed = {_norm_url(u) for u in URL_RE.findall(allowed_text)}
    lines, removed = [], 0
    for line in text.splitlines():
        cited = re.findall(r"<(https?://[^>\s]+)>", line)
        if cited and any(_norm_url(u) not in allowed for u in cited):
            removed += 1
            continue
        lines.append(line)
    out = "\n".join(lines)
    # 参考リンクが1つも残らなかった場合は「参考:」の見出しも消す
    out = re.sub(r"\n*参考[:：]\s*$", "", out.rstrip())
    return out, removed


def strip_tool_markup(text: str) -> str:
    """関数呼び出しの記法が始まる位置より後を取り除く。"""
    m = TOOL_MARKUP.search(text)
    return (text[: m.start()] if m else text).strip()


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "…"


BURST_GAP = 120  # 同じ人の発言をまとめる間隔（秒）。これより間が空いたら別の発言として扱う
BURST_MAX = 5
BURST_NOTE = (
    "（同じ人が続けて書いた発言。全部を読んで、1つの返事にまとめて答える。同じ話の続き・言い足しなら1つの答えにし、"
    "別々の話ならそれぞれに短く答える）"
)


def format_line(m: LoggedMessage, store: Store, self_name: str) -> str:
    """1つの発言を「[日時] 〈発言者〉 本文」の形にする。"""
    who = f"{self_name}（あなた）" if m.is_self else m.author_name + ("（bot）" if m.is_bot else "")
    reply = ""
    if m.reply_author is not None:
        preview = _clip(" ".join((m.reply_content or "").split()), REPLY_PREVIEW_CHARS)
        reply = f"（〈{m.reply_author}〉の発言「{preview}」への返信）"
    ts = (store.fmt(m.created_at) or "")[5:]  # 年を省く
    return f"[{ts}] 〈{who}〉{reply} {_clip(m.content, LINE_MAX_CHARS)}"


def format_transcript(messages: list[LoggedMessage], store: Store, self_name: str) -> str:
    return "\n".join(format_line(m, store, self_name) for m in messages)


def history_window(
    messages: list[LoggedMessage], start_id: int | None, max_count: int, keep: int
) -> tuple[list[LoggedMessage], int | None]:
    """渡す履歴を選ぶ。(履歴, 次に使う履歴の始まりの発言 ID) を返す。

    キャッシュは前回と同じ書き出しの部分に効くので、1件ずつずらさず、始まり（start_id）を固定したまま
    新しい発言を後ろに足していく。max_count 件を超えたら、新しい keep 件まで一度に減らして始まりを進める。
    始まりの発言が消された・古すぎて見つからない場合も、新しい keep 件から始め直す。
    """
    if not messages:
        return [], start_id
    ids = [m.id for m in messages]
    if start_id in ids:
        window = messages[ids.index(start_id):]
        if len(window) <= max_count:
            return window, start_id
    window = messages[-keep:]
    return window, window[0].id


def trailing_burst(messages: list[LoggedMessage]) -> list[LoggedMessage]:
    """最後の発言と、その直前に同じ人が続けて書いた発言（間に他の人・bot の発言がなく、BURST_GAP 秒以内の間隔）。
    続けて書かれた発言には、まとめて1つの返事で答えるため。"""
    if not messages:
        return []
    out = [messages[-1]]
    for m in reversed(messages[:-1]):
        if m.is_bot or m.author_id != out[0].author_id or out[0].created_at - m.created_at > BURST_GAP or len(out) >= BURST_MAX:
            break
        out.insert(0, m)
    return out


CORRECTION_LOOKBACK = 6  # 返事をする発言の前、何件以内に bot の答えがあれば「前の答えへの指摘」とみなすか
CORRECTION_NOTE = (
    "（最後の発言は、あなたの前の答えへの指摘・訂正かもしれない。日付・年・数字・制度やサービスの今の状態など"
    "事実についての指摘なら、認める前にも言い返す前にも web_search で確かめ、確かめた内容で答える。"
    "相手の言い分に合わせて、確かめていない年月・数字を書き足さない。調べても分からなければ、そう言う）"
)
NEWS_NOTE = (
    "（最後の発言は、最近の出来事（ニュース）を聞いているかもしれない。相手が具体的な出来事を知っている前提にせず、"
    "道具の使い方の「ニュースを聞かれたら」の手順どおり、広い検索で直近の報道から確かめる）"
)


def asks_news(conversation: list[LoggedMessage]) -> bool:
    """最後の発言（続けて書いた分を含む）が、最近の出来事（ニュース）を聞いているか。"""
    burst = trailing_burst(conversation)
    return bool(burst) and signals.asks_news([m.content for m in burst])


def corrects_answer(conversation: list[LoggedMessage]) -> bool:
    """最後の発言（続けて書いた分を含む）が、直前の bot の答えへの指摘・訂正らしいか。"""
    burst = trailing_burst(conversation)
    if not burst or not signals.corrects([m.content for m in burst]):
        return False
    before = conversation[: len(conversation) - len(burst)][-CORRECTION_LOOKBACK:]
    return any(m.is_self for m in before)


def build_conversation(messages: list[LoggedMessage], store: Store, self_name: str) -> str:
    """会話の履歴、現在の日時、返事をする発言を、この順で1つのユーザーメッセージにまとめる。

    履歴は返事のたびに後ろへ伸びるだけなので、前回の履歴の部分はそのままキャッシュから再利用される。
    毎回変わる現在の日時と返事をする発言は、最後に置く。同じ人が続けて書いた発言は、まとめて返事をする発言にする。
    """
    if not messages:
        return "（会話なし）"
    burst = trailing_burst(messages)
    before = messages[: len(messages) - len(burst)]
    parts = []
    if before:
        parts.append("# このチャンネルの会話（古い順）\n" + format_transcript(before, store, self_name))
    now = store.now()
    head = f"# 返事をする発言（現在の日時: {now:%Y-%m-%d %H:%M}（{store.tz}））\n"
    if len(burst) > 1:
        head += BURST_NOTE + "\n"
    parts.append(head + format_transcript(burst, store, self_name))
    return "\n\n".join(parts)
