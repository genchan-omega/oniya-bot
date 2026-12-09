"""DeepSeek API の呼び出し（回答の生成、返事の要否の判定、会話の要約）。

プロンプトの文章は prompts/ と profiles/ のファイルにあり、ここではそれを組み立てて渡す。
"""

from __future__ import annotations

import asyncio
import json
import re
import logging
from dataclasses import dataclass, field
from typing import Any

from openai import APIStatusError, AsyncOpenAI

import skills
from prompts import PROMPTS_DIR, Profile, load
from store import LoggedMessage, Store
from tools import TASK_TOOL_NAMES, TOOL_DEFS, ToolContext, ToolRunner
import when as when_check

log = logging.getLogger("oniya-bot.llm")

API_BASE = "https://api.deepseek.com"
API_BETA_BASE = "https://api.deepseek.com/beta"  # 途中で止まった回答の続きを生成する機能（Chat Prefix Completion）用
REPLY_PREVIEW_CHARS = 200  # 返信先の本文として表示する最大文字数
LINE_MAX_CHARS = 1500  # 会話の1発言として渡す最大文字数
ANALYZE_CHUNK_CHARS = 30000  # analyze_channel で1回に読ませる記録の文字数
ANALYZE_CONCURRENCY = 4  # analyze_channel で同時に読ませる数
ANALYZE_REDUCE_OVER = 14000  # 抜き出した結果の合計がこれを超えたら、もう1回まとめさせる


@dataclass
class LLMConfig:
    model: str = "deepseek-flash"
    max_tokens: int = 16384
    max_continuations: int = 3
    max_tool_rounds: int = 8
    reply_max_chars: int = 1800  # 返事の最大文字数。超えた分は打ち切る（0 なら打ち切らない）
    # 考えてから答えるモード: "auto"（発言の中身で切り替える）/ "on" / "off"。返事の要否の判定と要約では常にオフ
    thinking: str = "auto"
    web_search: bool = True
    fact_limit: int = 100  # システムの指示に入れる記憶の最大件数
    summary_limit: int = 10  # システムの指示に入れる過去の会話の要約の最大件数


# DeepSeek が内部で使う関数呼び出しの記法（例: <｜DSML｜function_calls>）。通常は tool_calls として返るが、
# 関数を渡していない呼び出しで関数を使おうとすると、本文に文字として出てくることがある。
TOOL_MARKUP = re.compile(r"<[|｜]+\s*DSML\s*[|｜]+")
FINAL_ANSWER_NOTE = (
    "関数を呼べる回数の上限に達しました。ここまでに得た情報だけで、質問に答えてください。"
    "調べきれなかった部分は、何が残っているかを一言書き、「続きを調べて」と言われたら続ける、と添えてください。"
    "関数がないとは書かないでください。関数呼び出しの記法は書かないでください。"
)


# thinking を自動で切り替えるときに、オンにする手がかり（調べもの・計算・判断が要りそうな発言）
THINK_WORDS = re.compile(
    r"調べ|教えて|計算|まとめ|比較|分析|洗い出|見込み|予想|理由|なぜ|何で|なんで|どうして|どうやって|どうすれば|方法|違い|"
    r"おすすめ|判断|確認して|検索|逆日歩|権利|クロス|優待|配当|銘柄|株価|開示|決算|現渡|一般信用|制度信用|"
    r"リマインド|予定|登録|記録|取り消|削除|消して|全部|すべて|チャンネル|スキル|ブリーフィング|https?://"
)
STOCK_CODE = re.compile(r"(?<!\d)\d{4}(?!\d)")
THINK_MIN_CHARS = 60  # これより長い発言は thinking をオンにする
# 相場の話らしい語（今の値動きが関わるので、事前の判定に回す）
MARKET_WORDS = re.compile(
    r"株|相場|市況|日経|TOPIX|ドル円|円安|円高|為替|金利|ダウ|ナスダック|S&P|SOX|指数|先物|寄り|引け|ストップ|"
    r"暴落|急落|急騰|爆上|爆下|上げ|下げ|反発|反落|含み|損切|利確|決算|IPO|PTS|チャート|地合",
    re.IGNORECASE,
)
PLAN_SKIP_MAX_CHARS = 20  # これ以下の短い雑談は、事前の判定をせずに thinking オフで返す
PLAN_CONTEXT_MESSAGES = 8  # 事前の判定に渡す、直近の発言の数
BRIEF_TIMEOUT = 8  # 直近の市況の取得を待つ秒数
SAY_TIMEOUT = 8  # スラッシュコマンドの返事の一言を待つ秒数
BRIEF_NOTE = (
    "（以下は bot が自動で取った今の値。返事の材料で、毎回言うものではない。"
    "聞かれたことに関わる値だけを使い、関係ない値動きを「ちなみに」で付け足さない。"
    "前の返事で言った値は、聞かれない限り繰り返さない）"
)


@dataclass
class Plan:
    """返事の前に決めること: thinking を使うか、直近の市況・銘柄の値を添えるか。"""

    think: bool
    market: bool = False
    codes: list[str] = field(default_factory=list)
    why: str = ""

    @classmethod
    def parse(cls, data: dict[str, Any], why: str = "") -> "Plan":
        codes = [str(c).strip().upper() for c in data.get("codes") or [] if str(c).strip()][:3]
        return cls(bool(data.get("think")), bool(data.get("market")) or bool(codes), codes, str(data.get("why") or why)[:60])


def quick_plan(text: str) -> Plan | None:
    """判定を呼ぶまでもない発言（短い雑談）なら、その場で決める。判定が要るなら None。"""
    body = text.split("[画像の内容]")[0].strip()
    if "[画像の内容]" in text or len(body) > PLAN_SKIP_MAX_CHARS:
        return None
    if THINK_WORDS.search(body) or MARKET_WORDS.search(body) or STOCK_CODE.search(body):
        return None
    return Plan(False, why="短い雑談")


def needs_thinking(text: str) -> tuple[bool, str]:
    """発言の中身から、thinking を使うべきかを決める（短い雑談はオフにして速く返す）。(使うか, 理由)。"""
    body = text.split("[画像の内容]")[0].strip()
    if "[画像の内容]" in text:
        return True, "画像つき"
    if len(body) >= THINK_MIN_CHARS:
        return True, f"長い発言（{len(body)}字）"
    m = THINK_WORDS.search(body)
    if m:
        return True, f"「{m.group(0)}」"
    if STOCK_CODE.search(body):
        return True, "銘柄コードらしい数字"
    return False, "短い雑談"


# 「あとで〜する」「登録した」と書いているのに、予定を登録する関数を呼んでいない返事を見つける手がかり。
# 1つの文の中に「いつ」と「やる・登録した」の両方があるものを、約束とみなす
PROMISE_WHEN = re.compile(
    r"\d{1,2}[:：]\d{2}|\d{1,2}時|明日|明朝|明後日|今夜|今晩|あとで|後で|後ほど|起きたら|出たら|なったら|"
    r"来週|毎日|毎朝|毎晩|毎週|毎月|平日|次から|次回|今後|これから|以降|以後|時間後|分後|[月火水木金土日]曜|[（(][月火水木金土日][）)]|"
    r"\d{1,2}/\d{1,2}|その時刻|その時|その日|朝|昼|夕方|夜"
)
# 文の終わりが「〜するわ」「〜で返すぞ」のような、これからのやり方を引き受ける言い方
PROMISE_END = re.compile(
    r"(する|やる|返す|送る|出す|まとめる|入れる|変える|直す|しとく|やっとく|しておく|そうする|やめる|答える|書く|"
    r"付けない|つけない|言わない|書かない|使わない)(わ|ね|ぞ|よ|な|から)?\s*$"
)
# 「入れといた」「保存した」のように、もう登録・保存したと言っている文（関数を呼んでいなければ事実ではない）
CLAIM_DONE = re.compile(r"入れといた|入れておいた|入れた|入れとく|入れておく|保存し(た|と)|登録し(た|と)|仕込|セットし(た|と)|スキルにし")
PROMISE_DO = re.compile(
    r"仕込|登録し|入れと|入れてお|入れた|セットし|予約し|送る|送っと|送ります|教える|教えと|知らせる|"
    r"報告す|報告しと|まとめと|まとめて置|まとめておく|置いと|置いておく|投稿す|投稿しと|取りに行|見に行|"
    r"リマインドす|リマインドしと|声かけ|まとめる|変える|変えと|直す|直しと|形にする|形で送"
)
PROMISE_NOTE = (
    "確認: 相手があとで・その時刻に何かをするよう頼んでいるか、今の下書きがあとで何かをする（報告する・送る・まとめる・リマインドする）・"
    "これからやり方を変えると約束している・登録したと書いているように見えますが、この返事の中で予定の登録"
    "（schedule_task / create_reminder / create_recurring_post / add_event）も、やり方の保存（set_reply_style / save_skill / remember）も"
    "していません。このままでは、頼まれた時刻に何も起きません。\n"
    "- 頼まれている・約束したなら、今その関数を呼んで登録し、登録した日時を書いた返事に書き直す。\n"
    "- すでにある予定のやり方・中身・時刻・メンションを変える話なら、list_reminders で確かめ、update_reminder で直す。\n"
    "- 予定ではなく、これからの返事の書き方・作業のやり方を変えると引き受けたなら、set_reply_style・save_skill・remember で保存する"
    "（保存しないと次の会話では忘れる）。その指示が登録済みの予定（タスク・定期投稿・リマインダー）にも関わるなら、"
    "list_reminders で探して update_reminder で直す（メンションをやめる、短くする、など）。\n"
    "- 登録しない・できないなら、あとでやるとは書かずに書き直す。\n"
    "- 依頼でも約束でもない（ただの質問への答え、list_reminders で確かめた既存の予定の説明、など）なら、下書きをそのまま出力する。"
)


# あとで・その時刻に何かをしてほしい依頼（「〇時に教えて」「出たら知らせて」「毎朝送って」「明日リマインドして」）。
# 返事で予定を登録していなければ、登録し忘れとして確かめ直させる
SCHEDULE_ASK = re.compile(r"リマインド|教えて|知らせて|報告して|送って|投稿して|まとめて|まとめと|連絡して|調べて|声かけて|通知して")
SCHEDULE_CUE = re.compile(
    r"(出|なっ|来|決まっ|発表され|終わっ|寄っ|始まっ|引け|閉まっ|開い)たら|\d{1,2}[:：]\d{2}に|\d{1,2}時(半)?に|\d{1,2}時(半)?ごろ|"
    r"明日|明朝|今夜|今晩|毎日|毎朝|毎晩|毎週|毎月|平日|[月火水木金土日]曜|来週|あとで|後で|定期的|これから毎|次から"
)


# 今後ずっと守ってほしい指示（「毎回〇〇つけるのやめて」「メンションするなと言っただろ」）。
# 返事で保存していなければ、次の会話で忘れるので確かめ直させる
RULE_ASK = re.compile(
    r"やめて|やめろ|するな|言うな|付けるな|つけるな|書くな|使うな|しないで|言わないで|付けないで|つけないで|書かないで|"
    r"使わないで|控えて"
)
RULE_CUE = re.compile(r"毎回|いつも|次から|今後|これから|二度と|もう|ずっと|言っただろ|言ったよね|言ったはず|前にも")


def asks_rule(text: str) -> bool:
    """これからずっと守ってほしいやり方・禁止の指示か。"""
    body = text.split("[画像の内容]")[0]
    return bool(RULE_ASK.search(body) and RULE_CUE.search(body))


def asks_schedule(text: str) -> bool:
    """あとで・その時刻に何かをする依頼か。"""
    body = text.split("[画像の内容]")[0]
    return bool(SCHEDULE_ASK.search(body) and SCHEDULE_CUE.search(body))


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


CONDITIONAL_OFFER = re.compile(r"くれれば|くれたら|言ってくれ|教えてくれ|なら[、,]|ば[、,]")


def promises_later(text: str) -> bool:
    """「23:45に報告する」「仕込んどく」のように、あとでやると約束している（または登録したと言っている）文があるか。
    「建てたら教えてくれれば、リマインドも入れとくわ」のような、相手が何かしたらやるという申し出は約束に数えない。"""
    for sentence in re.split(r"[。！？!?\n]", text):
        if CONDITIONAL_OFFER.search(sentence):
            continue
        if PROMISE_WHEN.search(sentence) and (PROMISE_DO.search(sentence) or PROMISE_END.search(sentence)):
            return True
        if CLAIM_DONE.search(sentence):
            return True
    return False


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


# bot の前の答えへの指摘・訂正らしい言い方。判定（JUDGE.md / PLAN.md）が見落として thinking オフ・調べずに返すと、
# 相手に合わせて記憶から年月や数字を作ってしまうため、語の手がかりでも拾う
CORRECTION_WORDS = re.compile(
    r"古い|古くな|違う|違く|違わ|ちがう|ちゃう|間違|誤り|嘘|うそ|ウソ|でたらめ|デタラメ|適当(?:な|に|すぎ)|捏造|勘違い|"
    r"訂正|正しくは|もう終わ|終わってる|とっくに|そんなことない|そうじゃな|じゃなくて|ではなく|ちゃんと調べ|調べ直|"
    r"本当[?？に]|ほんと[?？にう]|マジで[?？]|ソースは|根拠は"
)
CORRECTION_LOOKBACK = 6  # 返事をする発言の前、何件以内に bot の答えがあれば「前の答えへの指摘」とみなすか
CORRECTION_NOTE = (
    "（最後の発言は、あなたの前の答えへの指摘・訂正かもしれない。日付・年・数字・制度やサービスの今の状態など"
    "事実についての指摘なら、認める前にも言い返す前にも web_search で確かめ、確かめた内容で答える。"
    "相手の言い分に合わせて、確かめていない年月・数字を書き足さない。調べても分からなければ、そう言う）"
)


def corrects_answer(conversation: list[LoggedMessage]) -> bool:
    """最後の発言（続けて書いた分を含む）が、直前の bot の答えへの指摘・訂正らしいか。"""
    burst = trailing_burst(conversation)
    if not burst or not CORRECTION_WORDS.search(" ".join(m.content.split("[画像の内容]")[0] for m in burst)):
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


class DeepSeek:
    def __init__(self, api_key: str, store: Store, cfg: LLMConfig, profile: Profile) -> None:
        self.client = AsyncOpenAI(api_key=api_key, base_url=API_BASE)
        self.beta = AsyncOpenAI(api_key=api_key, base_url=API_BETA_BASE)
        self.store = store
        self.cfg = cfg
        self.profile = profile
        self.tools = ToolRunner(api_key, store)
        self.tools.llm = self

    @property
    def name(self) -> str:
        return self.profile.name

    # ---- プロンプトの組み立て ----
    def system_prompt(self, ctx: ToolContext) -> str:
        """変わらない部分のシステムの指示（1. 人格と口調、2. 道具の使い方）を返す。

        DeepSeek のキャッシュは、前回と同じ書き出しの部分に効き、変わった箇所より後ろには効かない。
        そのため変わらないものから順に送る。DeepSeek は関数の一覧（API の tools）を1つ目のシステムの指示の
        直後に置くため、1つ目のシステムの指示には変わらないものだけを入れる。送る順番は次のとおり。
          1. 人格と口調、共通の決まり、道具の使い方（1つ目のシステムの指示）: ファイルを書き換えない限り変わらない
          2. 関数の一覧（API の tools）: 変わらない
          3. サーバーの返信スタイル、共有メモリ、会話に出ている人の人物ノート（2つ目のシステムの指示、server_prompt()）:
             設定・記憶の追加・会話の終わりで変わる。人物ノートは会話に新しい人が加わったときにも変わる
          4. 会話の履歴（ユーザーのメッセージ）: 後ろに伸びる。上限を超えたら一度に減らす（history_window()）
          5. 現在の日時と返事をする発言（ユーザーのメッセージの最後）: 毎回変わる
        """
        values = {"name": self.name, "model": self.cfg.model,
                  "max_chars": str(self.cfg.reply_max_chars) if self.cfg.reply_max_chars > 0 else "2000"}

        # 1. 人格と口調
        parts = [load(PROMPTS_DIR / "RULES.md", **values)]
        soul = self.profile.soul(**values)
        if soul:
            parts.append("# 人格（口調・言い回しは「回答の書き方」よりこちらを優先する）\n\n" + soul)
        examples = self.profile.examples(**values)
        if examples:
            parts.append(
                f"# {self.name}の返事の例\n"
                f"「相手」の発言に対する{self.name}の返事の例。言い回しをそのまま繰り返さず、口調・長さ・返し方の参考にする。"
                "例の中の事実（数値や出来事）は、実際の質問への答えに使わない。\n\n" + examples
            )

        # 2. 道具の使い方とスキルの一覧
        parts.append(load(PROMPTS_DIR / "TOOLS.md", **values))
        skill_list = skills.prompt_section()
        if skill_list:
            parts.append(skill_list)
        return "\n\n".join(parts)

    def server_prompt(self, ctx: ToolContext) -> str | None:
        """3. このサーバーの決まりと共有メモリ（変わりやすいものほど後ろ）。何もなければ None。"""
        parts = []
        style = self.store.get_style(ctx.guild_id)
        if style:
            parts.append(f"# このサーバーでの追加の指定（人格より優先する）\n{style}")
        facts = self.store.list_memories(ctx.guild_id, "fact", self.cfg.fact_limit)
        if facts:
            parts.append("# 覚えていること（[id] 内容）\n" + "\n".join(f"[{m['id']}] {m['content']}" for m in facts))
        # 人物ノートは、会話に出ている人の分だけ渡す。ID の順に並べ、会話中に並びが変わらないようにする
        ids = sorted({*ctx.participants.values(), ctx.user_id})
        notes = [r for r in self.store.get_people(ctx.guild_id, ids) if r["note"]]
        if notes:
            parts.append(
                "# 人物ノート（この会話に出ている人について知っていること。〈 〉は表示名）\n"
                + "\n\n".join(f"## 〈{r['name']}〉\n{r['note']}" for r in notes)
            )
        summaries = self.store.list_memories(ctx.guild_id, "summary", self.cfg.summary_limit)
        if summaries:
            parts.append(
                "# 過去の会話の要約（古い順）\n"
                + "\n".join(f"- {self.store.fmt(m['created_at'])}: {m['content']}" for m in summaries)
            )
        return "\n\n".join(parts) or None

    def _tool_defs(self, names: set[str] | None = None) -> list[dict[str, Any]]:
        """渡す関数の一覧。names を指定すると、その関数だけにする。"""
        defs = TOOL_DEFS
        if not self.cfg.web_search:
            defs = [t for t in defs if t["function"]["name"] not in {"web_search", "read_url"}]
        if names is not None:
            defs = [t for t in defs if t["function"]["name"] in names]
        return defs

    def _record(self, kind: str, res: Any) -> None:
        """使用量を DB に残す（ダッシュボード用）。失敗しても返事は止めない。"""
        usage = getattr(res, "usage", None)
        if usage is None:
            return
        try:
            self.store.add_usage(
                "deepseek", kind, getattr(res, "model", self.cfg.model), usage.prompt_tokens or 0,
                getattr(usage, "prompt_cache_hit_tokens", 0) or 0, usage.completion_tokens or 0,
            )
        except Exception:
            log.exception("使用量を記録できませんでした")

    def _use_thinking(self, think: bool | None) -> bool:
        """THINKING が on / off ならそれに従い、auto なら呼び出し側の判断（なければオン）に従う。"""
        if self.cfg.thinking == "on":
            return True
        if self.cfg.thinking == "off":
            return False
        return True if think is None else think

    async def _create(
        self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None, beta: bool = False,
        kind: str = "reply", think: bool | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {}
        if tools:
            kwargs["tools"] = tools
        res = await (self.beta if beta else self.client).chat.completions.create(
            model=self.cfg.model,
            messages=messages,
            max_tokens=self.cfg.max_tokens,
            extra_body={"thinking": {"type": "enabled" if self._use_thinking(think) else "disabled"}},
            **kwargs,
        )
        choice = res.choices[0]
        usage = res.usage
        self._record(kind, res)
        log.info(
            "DeepSeek model=%s finish=%s input=%s (cache_hit=%s) output=%s tool_calls=%d",
            res.model, choice.finish_reason,
            usage.prompt_tokens if usage else "?", getattr(usage, "prompt_cache_hit_tokens", "?"),
            usage.completion_tokens if usage else "?", len(choice.message.tool_calls or []),
        )
        return choice

    # ---- 回答 ----
    async def plan(self, conversation: list[LoggedMessage]) -> Plan:
        """返事の前に、thinking を使うか・直近の市況を添えるかを決める（短い雑談は判定を呼ばずに決める）。"""
        if not conversation:
            return Plan(False, why="会話なし")
        quick = quick_plan(conversation[-1].content)
        if quick is not None:
            return quick
        try:
            res = await self.client.chat.completions.create(
                model=self.cfg.model,
                messages=[
                    {"role": "system", "content": load(PROMPTS_DIR / "PLAN.md", name=self.name)},
                    {"role": "user", "content": build_conversation(conversation[-PLAN_CONTEXT_MESSAGES:], self.store, self.name)},
                ],
                max_tokens=120,
                response_format={"type": "json_object"},
                extra_body={"thinking": {"type": "disabled"}},
            )
            self._record("plan", res)
            return Plan.parse(json.loads(res.choices[0].message.content or "{}"))
        except Exception as e:  # 判定に失敗しても返事は止めない（語の手がかりで決める）
            log.warning("事前の判定に失敗しました: %s", e)
            think, why = needs_thinking(conversation[-1].content)
            return Plan(think, market=bool(MARKET_WORDS.search(conversation[-1].content)), why=why)

    async def market_brief(self, plan: Plan) -> str:
        """直近の市況と話題の銘柄の今の値。取れなければ空。"""
        if not plan.market:
            return ""
        try:
            return await asyncio.wait_for(self.tools.quotes.brief(plan.codes), BRIEF_TIMEOUT)
        except Exception as e:
            log.warning("直近の市況を取得できませんでした: %s", e)
            return ""

    async def answer(self, conversation: list[LoggedMessage], ctx: ToolContext, *, plan: Plan | None = None) -> str:
        """会話の最後の発言への返事を生成する。関数の呼び出しを処理し、出力上限で止まった場合は続きを生成する。

        plan（thinking を使うか、直近の市況を添えるか）が渡されなければ、ここで決める。
        """
        if plan is None:
            plan = await self.plan(conversation)
        correcting = corrects_answer(conversation)
        if correcting and not plan.think:
            plan.think, plan.why = True, "前の答えへの指摘"
        log.info("thinking=%s 市況=%s 銘柄=%s（%s）", "オン" if self._use_thinking(plan.think) else "オフ",
                 plan.market, ",".join(plan.codes) or "-", plan.why)
        messages: list[dict[str, Any]] = [{"role": "system", "content": self.system_prompt(ctx)}]
        server = self.server_prompt(ctx)
        if server:
            messages.append({"role": "system", "content": server})
        content = build_conversation(conversation, self.store, self.name)
        if correcting:
            content += "\n\n" + CORRECTION_NOTE
        brief = await self.market_brief(plan)
        if brief:  # 毎回変わる内容なので、キャッシュが効くよう最後に置く
            content += "\n\n" + BRIEF_NOTE + "\n" + brief
        messages.append({"role": "user", "content": content})
        base_len = len(messages)
        tools = self._tool_defs()
        text = await self._complete(messages, ctx, tools, think=plan.think)
        asked = bool(conversation) and (asks_schedule(conversation[-1].content) or asks_rule(conversation[-1].content))
        if not ctx.in_task and not ctx.scheduled and not ctx.recorded and (asked or promises_later(text)):
            # 頼まれた予定を登録していない・口で約束しただけ（その時刻に何も起きない）の返事は、登録させるか書き直させる
            log.warning("予定の依頼・約束なのに登録していないため、確かめ直させます（依頼=%s）: %s", asked, text[:100])
            # 確かめ直しは、関数を確実に呼ばせるため thinking を使う。thinking なしで関数を呼んだ履歴をそのまま渡すと
            # thinking モードでは使えない（前の考えの内容を返す決まりがある）ので、関数の結果は文章にまとめて渡す
            retry = [*messages[:base_len], *tool_results_note(messages[base_len:]),
                     {"role": "system", "content": f"{PROMISE_NOTE}\n\n# 下書き\n{text}"}]
            text = await self._complete(retry, ctx, tools, think=True)
            if not ctx.scheduled and not ctx.recorded and promises_later(text):
                log.warning("確かめ直させても予定を登録しませんでした: %s", text[:100])
        for note in ctx.scheduled:  # 登録できた予定はログで確かめる（チャンネルには書かない）
            log.info("予定を登録しました: %s", note)
        text, fixed = when_check.fix_weekdays(text, self.store.now().date())
        if fixed:
            log.warning("返事の中の曜日を直しました: %s", "、".join(fixed))
        return text

    async def _complete(
        self, messages: list[dict[str, Any]], ctx: ToolContext, tools: list[dict[str, Any]], *, kind: str = "reply",
        think: bool | None = None,
    ) -> str:
        """関数の呼び出しを繰り返して回答を作る。出力上限で止まった場合は続きを生成する。

        messages の最後はユーザーのメッセージ（会話や、実行する予定の内容）にする。
        """
        base = list(messages)
        tool_log: list[str] = []  # 続きの生成で使う、関数の実行結果の記録
        choice = None
        for _ in range(self.cfg.max_tool_rounds):
            choice = await self._create(messages, tools=tools, kind=kind, think=think)
            calls = choice.message.tool_calls or []
            if not calls:
                break
            messages.append(choice.message.model_dump(exclude_none=True))
            for call in calls:
                result = await self.tools.run(call.function.name, call.function.arguments, ctx)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
                tool_log.append(f"## {call.function.name}({call.function.arguments})\n{result}")
        else:
            # 関数の呼び出しが上限回数まで続いた場合は、関数なしで答えさせる
            log.warning("関数の呼び出しが %d 回続いたため、関数なしで答えさせます", self.cfg.max_tool_rounds)
            choice = await self._create([*messages, {"role": "system", "content": FINAL_ANSWER_NOTE}], tools=None, kind=kind, think=think)

        text = choice.message.content or ""
        if TOOL_MARKUP.search(text):
            # モデルが関数呼び出しを文字として書いてしまった場合は、関数なしでもう一度答えさせる
            log.warning("回答に関数呼び出しの記法が含まれていたため、答え直させます")
            retry = await self._create([*messages, {"role": "system", "content": FINAL_ANSWER_NOTE}], tools=None, kind=kind, think=think)
            text = strip_tool_markup(retry.message.content or "")
            choice = retry
            if not text:
                text = "調べきれませんでした。質問を具体的にしてもう一度送ってください。"
        finish = choice.finish_reason
        # 続きの生成（prefix）は関数呼び出しを含む履歴と一緒に使えないため、実行結果を文章にして渡す
        cont_base = base + (
            [{"role": "system", "content": "# この回答のために実行した関数の結果\n" + "\n\n".join(tool_log)}] if tool_log else []
        )
        for _ in range(self.cfg.max_continuations):
            if finish != "length":
                break
            if self.cfg.reply_max_chars > 0 and len(text) >= self.cfg.reply_max_chars:
                break  # どうせ打ち切るので、続きは生成しない（トークンのむだ）
            try:
                cont = await self._create(
                    [*cont_base, {"role": "assistant", "content": text, "prefix": True}], tools=None, beta=True, kind=kind, think=think
                )
            except APIStatusError as e:
                log.warning("続きの生成に失敗しました (%s): %s", e.status_code, e.message)
                break
            text += cont.message.content or ""
            finish = cont.finish_reason
        if finish == "length" and not (self.cfg.reply_max_chars > 0 and len(text) >= self.cfg.reply_max_chars):
            text += "\n\n（出力できる文字数の上限に達したため、ここで終わっています）"
        text, removed = filter_sources(text, "\n".join(tool_log) + "\n" + messages[len(base) - 1]["content"])
        if removed:
            log.warning("検索結果にない参考リンクを %d 件取り除きました", removed)
        clipped = clip_reply(text.strip(), self.cfg.reply_max_chars)
        if clipped != text.strip():
            log.info("返事が長すぎるため打ち切りました: %d字 → %d字", len(text.strip()), len(clipped))
        return clipped or "(空の応答)"

    async def should_reply(self, conversation: list[LoggedMessage], *, proactive: bool = False) -> tuple[bool, bool, Plan]:
        """メンションされていない最後の発言に返事をすべきかを判定する。(reply, end, plan) を返す。

        plan は、返事に thinking を使うか・直近の市況を添えるか（PLAN.md と同じ決め方を、判定と一緒に行う）。

        proactive が True のチャンネルでは、邪魔になる場合以外は返事をする判定（JUDGE_PROACTIVE.md）を使う。
        """
        res = await self.client.chat.completions.create(
            model=self.cfg.model,
            messages=[
                {"role": "system", "content": load(PROMPTS_DIR / ("JUDGE_PROACTIVE.md" if proactive else "JUDGE.md"), name=self.name)},
                {"role": "user", "content": build_conversation(conversation, self.store, self.name)},
            ],
            max_tokens=150,
            response_format={"type": "json_object"},
            extra_body={"thinking": {"type": "disabled"}},
        )
        self._record("judge", res)
        try:
            data = json.loads(res.choices[0].message.content or "{}")
        except json.JSONDecodeError:
            log.warning("判定の出力を読めませんでした: %r", res.choices[0].message.content)
            return False, False, Plan(False)
        return bool(data.get("reply")), bool(data.get("end")), Plan.parse(data, why="判定")

    async def summarize(self, conversation: list[LoggedMessage]) -> str | None:
        """会話を要約する。残す価値がなければ None を返す。"""
        res = await self.client.chat.completions.create(
            model=self.cfg.model,
            messages=[
                {"role": "system", "content": load(PROMPTS_DIR / "SUMMARY.md", name=self.name)},
                {"role": "user", "content": format_transcript(conversation, self.store, self.name)},
            ],
            max_tokens=400,
            extra_body={"thinking": {"type": "disabled"}},
        )
        self._record("summary", res)
        text = (res.choices[0].message.content or "").strip()
        return None if not text or text.startswith("なし") else text

    async def _plain(
        self, system: list[str], user: str, *, max_tokens: int, json_mode: bool = False, kind: str = "other"
    ) -> str:
        """関数も thinking も使わない、短い生成。system は先頭から順にシステムの指示として送る。"""
        kwargs: dict[str, Any] = {"response_format": {"type": "json_object"}} if json_mode else {}
        res = await self.client.chat.completions.create(
            model=self.cfg.model,
            messages=[*({"role": "system", "content": t} for t in system), {"role": "user", "content": user}],
            max_tokens=max_tokens,
            extra_body={"thinking": {"type": "disabled"}},
            **kwargs,
        )
        self._record(kind, res)
        usage = res.usage
        log.info(
            "DeepSeek (plain) kind=%s input=%s (cache_hit=%s) output=%s", kind,
            usage.prompt_tokens if usage else "?", getattr(usage, "prompt_cache_hit_tokens", "?"),
            usage.completion_tokens if usage else "?",
        )
        return (res.choices[0].message.content or "").strip()

    # ---- チャンネルの分析 ----
    async def analyze_lines(self, lines: list[str], instruction: str, *, channel_name: str) -> dict[str, Any]:
        """チャンネルの発言（1行1発言）を区切って読ませ、指示に合う内容を抜き出してまとめる。"""
        chunks: list[list[str]] = [[]]
        size = 0
        for line in lines:
            if size + len(line) > ANALYZE_CHUNK_CHARS and chunks[-1]:
                chunks.append([])
                size = 0
            chunks[-1].append(line)
            size += len(line) + 1
        sem = asyncio.Semaphore(ANALYZE_CONCURRENCY)

        async def read(i: int, chunk: list[str]) -> str:
            system = load(PROMPTS_DIR / "ANALYZE_MAP.md", channel=channel_name, instruction=instruction,
                          part=f"{len(chunks)}個のうち{i + 1}個目")
            async with sem:
                try:
                    out = await self._plain([system], "# 発言の記録（古い順）\n" + "\n".join(chunk),
                                            max_tokens=3000, kind="analyze")
                except APIStatusError as e:
                    log.warning("analyze: 区切り %d を読めませんでした: %s", i + 1, e.message)
                    return f"（{chunk[0][:18]}〜の区切りは読めませんでした）"
            return "" if out.strip() in {"", "なし"} else out.strip()

        parts = await asyncio.gather(*(read(i, c) for i, c in enumerate(chunks)))
        found = [p for p in parts if p]
        merged = "\n".join(found)
        if len(found) > 1 and len(merged) > ANALYZE_REDUCE_OVER:
            system = load(PROMPTS_DIR / "ANALYZE_REDUCE.md", channel=channel_name, instruction=instruction)
            merged = await self._plain([system], "# 係たちの結果\n\n" + "\n\n".join(found), max_tokens=6000, kind="analyze")
        log.info("analyze: channel=%s lines=%d chunks=%d found=%d chars=%d",
                 channel_name, len(lines), len(chunks), len(found), len(merged))
        return {"区切り": len(chunks), "抜き出した内容": merged or "（指示に合う内容は見つかりませんでした）"}

    # ---- 気にかけること ----
    async def checkin(
        self, ctx: ToolContext, *, name: str, topic: str, context: str | None, registered_at: int,
        since_lines: list[LoggedMessage],
    ) -> str | None:
        """登録しておいた「気にかけること」について、本人にかける一言を作る。声をかけない方がよければ None。"""
        # 1つ目のシステムの指示は返事のときと同じにして、人格の部分にキャッシュを効かせる
        system = [self.system_prompt(ctx)]
        server = self.server_prompt(ctx)
        if server:
            system.append(server)
        system.append(load(PROMPTS_DIR / "CHECKIN.md", name=self.name))
        lines = format_transcript(since_lines, self.store, self.name) if since_lines else "（なし）"
        now = self.store.now()
        user = (
            f"# 声をかける相手\n〈{name}〉\n\n"
            f"# 気にかけていたこと\n{topic}\n"
            + (f"（きっかけ: {context}）\n" if context else "")
            + f"（登録した日時: {self.store.fmt(registered_at)}）\n\n"
            f"# 登録した後の、このチャンネルでの〈{name}〉の発言\n{lines}\n\n"
            f"# 現在の日時\n{now:%Y-%m-%d %H:%M}（{self.store.tz}）"
        )
        text = strip_tool_markup(await self._plain(system, user, max_tokens=300, kind="checkin"))
        return None if not text or text.startswith("なし") else text

    # ---- スラッシュコマンドの返事 ----
    async def say(self, ctx: ToolContext, what: str, *, keep: tuple[str, ...] = ()) -> str:
        """スラッシュコマンドの返事の一言を、人格の口調で書く。keep の語（時刻など）が抜けたら、失敗したら what をそのまま返す。"""
        system = [self.system_prompt(ctx), load(PROMPTS_DIR / "COMMAND.md", name=self.name)]
        try:
            text = strip_tool_markup(await asyncio.wait_for(
                self._plain(system, f"# 伝えること\n{what}", max_tokens=200, kind="command"), SAY_TIMEOUT,
            ))
        except Exception as e:  # 返事の言い回しだけなので、失敗しても元の文で返す
            log.warning("スラッシュコマンドの返事を作れませんでした: %s", e)
            return what
        if not text or any(k not in text for k in keep):
            return what
        return text

    # ---- 人物ノート ----
    async def update_notes(
        self, session: list[LoggedMessage], people: dict[int, tuple[str, str | None]]
    ) -> dict[int, str]:
        """会話を読み、参加した人の人物ノートを書き直す。people は {ID: (表示名, 今のノート)}。

        書き直したノートだけを {ID: ノート} で返す（変える必要がない人は含めない）。
        """
        if not people:
            return {}
        current = "\n\n".join(
            f"## id={uid} 〈{name}〉\n{note or '（まだなし）'}" for uid, (name, note) in people.items()
        )
        user = (
            "# 今の人物ノート\n" + current + "\n\n# 今回の会話（古い順）\n"
            + format_transcript(session, self.store, self.name)
        )
        raw = await self._plain(
            [load(PROMPTS_DIR / "NOTES.md", name=self.name)], user, max_tokens=1500, json_mode=True, kind="notes"
        )
        try:
            data = json.loads(raw or "{}")
        except json.JSONDecodeError:
            log.warning("人物ノートの出力を読めませんでした: %r", raw[:200])
            return {}
        out: dict[int, str] = {}
        for key, note in (data.get("notes") or {}).items():
            try:
                uid = int(key)
            except (TypeError, ValueError):
                continue
            if uid in people and isinstance(note, str) and note.strip() and note.strip() != (people[uid][1] or ""):
                out[uid] = note.strip()[:400]
        return out

    # ---- 予定のタスク ----
    async def extract_benefits(self, text: str, *, author: str, posted_at: str) -> list[dict[str, Any]]:
        """「報告する場」の投稿から、取得した株主優待を読み取る。優待の報告でなければ空の一覧を返す。"""
        user = f"# 投稿（投稿日時: {posted_at}、投稿者: 〈{author}〉）\n{text}"
        raw = await self._plain(
            [load(PROMPTS_DIR / "BENEFITS.md", name=self.name)], user, max_tokens=1500, json_mode=True, kind="benefits"
        )
        try:
            data = json.loads(raw or "{}")
        except json.JSONDecodeError:
            log.warning("優待の読み取りの出力を読めませんでした: %r", raw)
            return []
        items = data.get("items") if isinstance(data, dict) else None
        return [i for i in items or [] if isinstance(i, dict) and i.get("company") and i.get("content")]

    async def extract_cross_events(self, text: str, *, author: str, posted_at: str) -> list[dict[str, Any]]:
        """「報告する場」の投稿から、クロスを建てた・予定・現渡しなどの出来事を読み取る。"""
        user = f"# 投稿（投稿日時: {posted_at}、投稿者: 〈{author}〉）\n{text}"
        raw = await self._plain(
            [load(PROMPTS_DIR / "CROSS_EVENTS.md", name=self.name)], user, max_tokens=1500, json_mode=True, kind="benefits"
        )
        try:
            data = json.loads(raw or "{}")
        except json.JSONDecodeError:
            log.warning("クロスの読み取りの出力を読めませんでした: %r", raw[:200])
            return []
        events = data.get("events") if isinstance(data, dict) else None
        return [e for e in events or [] if isinstance(e, dict) and e.get("action") in {"open", "planned", "closed", "half"}]

    async def run_task(self, ctx: ToolContext, *, instruction: str, owner: str, registered_at: int, repeat: str) -> str | None:
        """登録しておいたタスクを、その時刻に関数を使って実行し、投稿する文章を返す。投稿しない場合は None。"""
        messages: list[dict[str, Any]] = [{"role": "system", "content": self.system_prompt(ctx)}]
        server = self.server_prompt(ctx)
        if server:
            messages.append({"role": "system", "content": server})
        messages.append({"role": "system", "content": load(PROMPTS_DIR / "TASK.md", name=self.name)})
        now = self.store.now()
        # 予定を登録した後に覚えたこと（「ブリーフィングは短く」など）は、予定の指示より新しいので、すぐ前に並べて優先させる
        newer = [m for m in self.store.list_memories(ctx.guild_id, "fact", self.cfg.fact_limit) if m["created_at"] > registered_at]
        later = ""
        if newer:
            later = (
                "# 予定を登録した後に決まったこと（下の「実行する予定」と食い違うところは、こちらに従う）\n"
                + "\n".join(f"- {m['content']}" for m in newer) + "\n\n"
            )
        messages.append({
            "role": "user",
            "content": (
                f"{later}# 実行する予定\n{instruction}\n\n"
                f"- 頼んだ人: 〈{owner}〉\n- 登録した日時: {self.store.fmt(registered_at)}\n- 繰り返し: {repeat}\n\n"
                f"# 現在の日時\n{now:%Y-%m-%d %H:%M}（{self.store.tz}）"
            ),
        })
        text = (await self._complete(messages, ctx, self._tool_defs(TASK_TOOL_NAMES), kind="task")).strip()
        # メンションは bot が付けるので、モデルが書いた「<@名前>」のような偽のメンションは取り除く
        text = re.sub(r"<@!?[^\d>][^>]*>\s*", "", text).strip()
        text, fixed = when_check.fix_weekdays(text, self.store.now().date())
        if fixed:
            log.warning("タスクの結果の中の曜日を直しました: %s", "、".join(fixed))
        return None if text in {"", "なし", "(空の応答)"} else text
